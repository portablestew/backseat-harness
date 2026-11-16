"""Plan session seeding and launch (the ✨ Plan button, 2-plan.md Steps 4-5).

Mirrors ``ask.py``'s pure half: the plan seed prompt is an argv argument at
launch -- never a delayed PTY write, which raced the TUI startup -- and it
carries the ``PLAN SESSION`` marker with the session's freshly minted uuid.
That one uuid appears exactly twice: in the marker (``marker.format_plan_marker``)
and in the prompt's ``generate-task --plan <uuid> --detach`` invocation, so a
later generation (step 6) can resolve the uuid out of this session's stored
transcript back to its ``provider:conversation_id``.

There is no task lane yet when planning starts, so unlike the Ask seeding
nothing is written under ``.backseat/tasks/``: the session's own stored
transcript is the record, and the marker in its first user message is the
identity every later lookup reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

from backseat_harness import marker, spawn
from backseat_harness.config import load_config
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import ProviderError, agent_args
from backseat_harness.web.routes.ask import (
    _ASK_AUTO_APPROVE,
    _ASK_BASE,
    _ASK_MODEL_AGENT_UNSUPPORTED,
    _ASK_PROMPT_FLAG,
    _ASK_SINGLE_LINE,
    _render_argv,
    _warn_unsupported_model_agent,
)
from backseat_harness.web.services import task as task_service

router = APIRouter()


def plan_invocation(ws_path: Path, plan_uuid: str) -> str:
    """The rendered generation command the seed teaches the session to run.

    Self-invoked via ``spawn.cli_argv``: the exact current interpreter and
    package, never a bare ``backseat-harness`` name that PATH could resolve
    elsewhere. ``--plan`` names this session's marker uuid -- how the
    generation finds the session's stored ``provider:conversation_id`` -- and
    ``--detach`` makes the run asynchronous and independent of this session's
    lifetime: the child survives the plan session being destroyed.
    """
    argv = spawn.cli_argv(
        "-C", str(ws_path), "generate-task", "--plan", plan_uuid, "--detach"
    )
    return _render_argv(argv)


def _plan_prompt_body(ws_path: Path, plan_uuid: str) -> str:
    """The plan seed body (2-plan.md Part B, the reviewed verbatim wording).

    Three things ride in it by design: the requirements sweep the session
    works through with the owner (goal, scope, behavior, acceptance
    criteria), the read-only premise, and the prompt-enforced confirmation
    gate (owner decision on the 2a blocker): the session never runs the
    generator unprompted and recommends it only once every requirements
    question is answered, while implementation-detail questions stay open.
    """
    return (
        "You are planning a new backseat-harness task in the workspace "
        f"`{ws_path}`. Ask the owner what task they want to plan. Work "
        "through the requirements with them until the goal, scope, behavior, "
        "acceptance criteria, and any ambiguities are nailed down. Questions "
        "that will be figured out on the fly during implementation are fine "
        "— library choice, file layout, naming, and test mechanics may stay "
        "open; do not block generation on them.\n\n"
        "You are read-only. Do not create or edit workspace files, and do not "
        "run the task. Your only action is the generation command below.\n\n"
        "When, and only when, every requirements question is answered, post a "
        "short plan summary, tell the owner you are ready to generate the "
        "task, and ask for explicit confirmation. Do not run the command "
        "unprompted, and do not run it until the owner clearly says yes. "
        "Generation is asynchronous: after you run it, report \"started\", "
        "not a final task slug.\n\n"
        "To generate the task after the owner confirms, run:\n\n"
        f"{plan_invocation(ws_path, plan_uuid)}"
    )


def seed_plan_session(ws_path: Path, plan_uuid: str) -> str:
    """The plan seed prompt: the PLAN SESSION marker over the plan body.

    ``plan_uuid`` is minted once by the route and rides both the marker and
    the invocation, so the transcript's first user message is the source the
    step-6 ``--plan`` lookup parses the uuid from.
    """
    return (
        marker.format_plan_marker(plan_uuid) + "\n\n" + _plan_prompt_body(ws_path, plan_uuid)
    )


def build_plan_command(
    provider: str,
    prompt: str,
    extra_args: Sequence[str] = (),
    model: str | None = None,
    agent: str | None = None,
) -> list[str]:
    """The plan launch argv: the grant, the ``[ask]``-profile extras, the seed.

    ``build_ask_command``'s shape with ``resume_id=None``: a Plan click always
    starts a fresh session (2-plan.md's recorded position), and the seed
    prompt always rides -- it carries the marker and the invocation, so this
    builder has no prompt-dropping fallback. The auto-approve grant is the
    shared ``_ASK_AUTO_APPROVE`` mapping imported from ``ask.py`` (hard
    decision 4), and ``model``/``agent``/``extra_args`` are the resolved
    ``[ask]`` profile's (the plan session's config comes from ``[ask]``),
    composed exactly as the Ask builder composes them, including the one-time
    warning for a provider whose TUI rejects the flags (opencode).
    """
    if provider not in _ASK_BASE:
        raise ValueError(f"Unknown ask provider: {provider}")
    if provider in _ASK_SINGLE_LINE:
        # One line, no double quotes: the provider's ``.cmd`` shim truncates a
        # quoted argv argument at its first newline (ask.py's recorded V9
        # evidence), and the marker must survive the shim to be parseable
        # later.
        prompt = " ".join(prompt.split()).replace('"', "")
    cmd = list(_ASK_BASE[provider])
    cmd += list(_ASK_AUTO_APPROVE[provider])
    if provider in _ASK_MODEL_AGENT_UNSUPPORTED:
        if model or agent:
            _warn_unsupported_model_agent(provider, model, agent)
    else:
        cmd += list(agent_args(get_provider(provider), agent))
        if model:
            cmd += ["--model", model]
    cmd += list(extra_args)
    flag = _ASK_PROMPT_FLAG.get(provider)
    cmd += [flag, prompt] if flag else [prompt]
    return cmd


@router.post("/ws/{ws_id}/plan", response_class=HTMLResponse)
def workspace_plan(ws_id: int):
    """Open a fresh planning session: mint the uuid, seed, launch, redirect.

    The launch is the fork flow's PTY path (``ask.py``): build the argv,
    resolve it against PATH (never a bare name, so npm ``.cmd`` shims launch
    on Windows), start the session in the workspace, and 303 to the shell
    page whose back link returns to the workspace. No provider CLI on PATH
    gives the Ask route's readable 400; the workspace page's button stays
    visible either way.
    """
    ws_path = task_service.resolve_workspace(ws_id)
    if ws_path is None:
        return HTMLResponse("Workspace not found", status_code=404)

    profile = load_config(ws_path).ask_profile()
    plan_uuid = marker.new_root_uuid()
    prompt = seed_plan_session(ws_path, plan_uuid)
    try:
        argv = build_plan_command(
            profile.provider,
            prompt,
            profile.extra_args,
            model=profile.model,
            agent=profile.agent,
        )
        argv = spawn.resolve_argv(argv)
    except (ProviderError, ValueError) as exc:
        return HTMLResponse(f"<p><strong>error:</strong> {exc}</p>", status_code=400)

    from backseat_harness.web.routes.shell import get_manager  # local: no import cycle

    session_id = get_manager().create_session(argv, ws_path)
    params = urlencode({"from": f"/ws/{ws_id}", "label": ws_path.name, "title": "Plan"})
    return RedirectResponse(url=f"/shell/{session_id}?{params}", status_code=303)
