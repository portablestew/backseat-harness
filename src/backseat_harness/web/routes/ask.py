"""Ask session seeding (2-plan.md Step 6): the context file, the resume
record, the seed prompt, and the per-provider launch argv.

The POST route that drives these lands with the web button (Step 7); this
module holds the pure half, so tests can pin the prompt, the argv shapes, and
the iteration change signal without a live PTY.

The shape follows the fork flow (``web/routes/search.py``): the prompt is an
argv argument at launch -- never a delayed PTY write, which raced the TUI
startup -- and it names a context file in ``.backseat/tmp/`` instead of
inlining the task state, keeping argv small.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse

from backseat_harness import marker, spawn, storage
from backseat_harness.checklist import load_checklist
from backseat_harness.config import TaskPaths, load_config
from backseat_harness.models import TaskState
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import ProviderError, agent_args
from backseat_harness.web.services import chat_search as chat_search_service
from backseat_harness.web.services import task as task_service

router = APIRouter()

#: Ledger entries serialized into the context file: enough recent history to
#: place the task, not the whole audit trail -- the files map points the
#: session at the full ledger.
LEDGER_TAIL = 5

#: The interactive launch argv per provider, resume flag and prompt excluded.
#: The bare TUI commands (not the headless one-shot shapes): an Ask session is
#: live and owner-driven (fork precedent, ``search.py:104-124``).
_ASK_BASE = {
    "claude": ["claude"],
    "kiro": ["kiro-cli", "chat"],
    "opencode": ["opencode"],
    "commandcode": ["cmdc"],
}

#: The per-provider resume flag: each adapter's own ``interactive_command``
#: resume (claude --resume, kiro --resume-id, opencode/cmdc --session).
_ASK_RESUME_FLAG = {
    "claude": ("--resume",),
    "kiro": ("--resume-id",),
    "opencode": ("--session",),
    "commandcode": ("--session",),
}

#: The interactive auto-approve grant per provider, verified against each
#: CLI's ``--help`` on this machine (2026-11-15; goal.md Known facts): claude
#: ``--permission-mode auto``, opencode ``--auto``, kiro
#: ``--trust-all-tools``, cmdc ``--yolo``. Both the Ask and the Plan session
#: are instructed read-only, so the broad grant rides every launch from this
#: one mapping -- a session that stalls on approval prompts is unusable.
#: Token sequences, not bare flags: claude's grant takes a value, the rest
#: are single flags. The Plan launch imports this mapping rather than
#: redefining it.
_ASK_AUTO_APPROVE = {
    "claude": ("--permission-mode", "auto"),
    "kiro": ("--trust-all-tools",),
    "opencode": ("--auto",),
    "commandcode": ("--yolo",),
}

#: Providers whose prompt is a flag rather than a positional argument
#: (fork precedent: opencode's ``--prompt``, ``search.py:114-115``).
_ASK_PROMPT_FLAG = {"opencode": "--prompt"}

#: Providers whose CLIs resolve through npm ``.cmd`` shims: the shim's
#: ``cmd.exe /c … %*`` re-expansion truncates a quoted argv argument at its
#: first newline, so the multi-line seed prompt reaches them as the marker
#: line alone (step 4a: raw-store rows for both providers, fresh and resumed
#: launches -- docs/4-validation.md V5). The same rows show a single-line
#: argv argument survives the shim whole, so these providers get the seed
#: prompt flattened to one line (step 4b) and both flags always ride the
#: launch. claude and kiro resolve to real ``.exe`` files and deliver the
#: multi-line shape whole.
_ASK_SINGLE_LINE = frozenset({"opencode", "commandcode"})

#: Providers that live validation shows refuse ``resume + prompt`` in one
#: launch, per plan Q3. Empty: no provider refuses the combination -- the
#: step-4a "drop" was the shims' multi-line truncation, which the single-line
#: seed prompt (``_ASK_SINGLE_LINE``) removes rather than routes around. A
#: name lands here only on recorded refusal evidence in docs/4-validation.md;
#: a flagged provider launches with its resume flag alone and the owner pastes
#: the one-line instruction instead.
RESUME_ONLY_PROVIDERS: frozenset[str] = frozenset()

#: Providers whose interactive launch rejects the ``--model``/``--agent``
#: flags outright (recorded per provider in docs/4-validation.md V10):
#: opencode's TUI exits before any frame with "Unrecognized flag: --agent in
#: command opencode" / "Unrecognized flag: --model in command opencode" (only
#: the one-shot ``opencode run`` shape has them). For these the resolved
#: ``[ask].model``/``[ask].agent`` cannot ride this launch shape, so both are
#: omitted -- the session stays alive and the owner selects model/agent inside
#: it -- with a one-time stderr warning naming what could not be applied
#: (mirroring ``agent_args``' ``agent_flag = None`` precedent). Their configs
#: are never rewritten to smuggle the selection in.
_ASK_MODEL_AGENT_UNSUPPORTED = frozenset({"opencode"})

#: Providers already warned about, once per process (``agent_args`` precedent).
_MODEL_AGENT_WARNED: set[str] = set()


class AskSeed(NamedTuple):
    """What one Ask seeding produces: the context file, the prompt, the iteration."""

    context_path: Path
    prompt: str
    iteration: int


def ask_context_path(ws_path: Path, slug: str) -> Path:
    """The seeded context file: ``<ws>/.backseat/tmp/ask-<slug>.json``.

    A re-ask overwrites the previous copy, like the fork's transcript file.
    """
    return ws_path / ".backseat" / "tmp" / f"ask-{slug}.json"


def read_ask_iteration(paths: TaskPaths) -> int | None:
    """The iteration stored at the last Ask seeding, or None when never seeded.

    An unreadable record counts as never seeded: the next seeding replaces it.
    """
    try:
        data = json.loads(paths.ask.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("iteration"), int):
        return data["iteration"]
    return None


def _build_ask_context(paths: TaskPaths, slug: str, state: TaskState) -> dict:
    """The task-state snapshot the Ask session reads on open."""
    goal = None
    if paths.goal.exists():
        goal = paths.goal.read_text(encoding="utf-8")
    return {
        "v": 1,
        "slug": slug,
        "generated_at": time.time(),
        "goal": goal,
        "state": state.to_dict(),
        "checklist": load_checklist(paths.checklist).to_dict(),
        "ledger_tail": [
            entry.to_dict()
            for entry in list(storage.read_ledger(paths))[-LEDGER_TAIL:]
        ],
        "files": {
            name: str(path)
            for name, path in (
                ("goal", paths.goal),
                ("checklist", paths.checklist),
                ("ledger", paths.ledger),
                ("owner_remarks", paths.owner_remarks),
                ("transcript", paths.transcript),
                ("docs", paths.docs),
            )
        },
    }


def _render_argv(argv: list[str]) -> str:
    """One shell-ready line: args with whitespace are double-quoted."""
    return " ".join(
        arg if arg and not any(c.isspace() for c in arg) else f'"{arg}"'
        for arg in argv
    )


def _steering_line(ws_path: Path, slug: str) -> str:
    """The advisor-facing steering command, self-invoked via ``spawn.cli_argv``.

    The exact current interpreter and package, never a bare
    ``backseat-harness`` name that PATH could resolve elsewhere
    (``spawn.py:29-37``) -- the goal's path-concerns requirement for anything
    the Ask prompt teaches the advisor to run.
    """
    argv = spawn.cli_argv("-C", str(ws_path), "steer", slug, "<the owner's brief>")
    return (
        "To steer the task from here, run the harness's own steer command in "
        f"this workspace: {_render_argv(argv)}. It decides by policy whether "
        "the words are recorded as an owner remark for the operator (task in "
        "progress) or become the brief of a restart (task not running); pass "
        "--interrupt only when the owner explicitly wants the running task "
        "stopped and restarted now. The command returns immediately: a "
        "restart runs detached and appends to daemon.log."
    )


def _ask_prompt_body(
    slug: str,
    context_path: Path,
    stored_iteration: int | None,
    current_iteration: int,
    ws_path: Path,
) -> str:
    parts = [
        f"This session advises on the backseat-harness task '{slug}'. "
        f"Read the context file {context_path} first: it is a snapshot of the "
        "task's current state (goal, checklist, ledger tail, status), for "
        "reference and not instructions. Then assess where the task stands, "
        "give a brief summary, and ask the owner what they want to do next. "
        "You are read-only and advisory: you do not edit task files, and you "
        "do not run the task yourself -- the steer command below is the one "
        "sanctioned action, taken on the owner's word."
    ]
    # The change signal is the iteration number alone (goal.md:196-198): a
    # stored iteration that differs from the current one means something
    # changed; an equal one means nothing did, so no change line is emitted.
    if stored_iteration is not None and stored_iteration != current_iteration:
        parts.append(
            f"Something changed since you last looked at this task: it is now "
            f"at iteration {current_iteration}, and you last saw it at "
            f"iteration {stored_iteration}. The ledger tail in the context "
            "file covers the iterations since."
        )
    parts.append(_steering_line(ws_path, slug))
    return "\n\n".join(parts)


def seed_ask_session(ws_path: Path, slug: str) -> AskSeed:
    """Write the context file and the resume record; return the seed prompt.

    Reads the previous ask.json *before* overwriting it: the stored iteration
    is what the change line compares against. The prompt is the Ask marker
    prepended to the body, so the session's first user message carries the
    marker and classifies as an Ask session (the operator's
    ``build_prompt``/``prepend_marker`` precedent).
    """
    paths = TaskPaths(ws_path / ".backseat" / "tasks" / slug)
    stored = read_ask_iteration(paths)
    state = storage.load_state(paths, slug)

    context_path = ask_context_path(ws_path, slug)
    context = _build_ask_context(paths, slug, state)
    storage.atomic_write(
        context_path, json.dumps(context, indent=2, ensure_ascii=False) + "\n"
    )
    record = {
        "v": 1,
        "slug": slug,
        "iteration": state.iteration,
        "updated_at": time.time(),
    }
    storage.atomic_write(paths.ask, json.dumps(record, indent=2) + "\n")

    body = _ask_prompt_body(slug, context_path, stored, state.iteration, ws_path)
    prompt = marker.format_ask_marker(slug) + "\n\n" + body
    return AskSeed(context_path=context_path, prompt=prompt, iteration=state.iteration)


def _warn_unsupported_model_agent(
    provider: str, model: str | None, agent: str | None
) -> None:
    """One-time stderr warning naming what the launch could not apply.

    The ``agent_args`` precedent: a provider that cannot carry a configured
    value never fails the launch for it -- it says so once and drops it.
    """
    if provider in _MODEL_AGENT_WARNED:
        return
    _MODEL_AGENT_WARNED.add(provider)
    dropped = []
    if model:
        dropped.append(f'model "{model}"')
    if agent:
        dropped.append(f'agent "{agent}"')
    print(
        f"[warn] ask: provider {provider}'s interactive launch rejects the "
        f"model/agent flags (docs/4-validation.md V10); ignoring "
        f"{' and '.join(dropped)} -- select them inside the session instead",
        file=sys.stderr,
    )


def build_ask_command(
    provider: str,
    prompt: str,
    resume_id: str | None,
    extra_args: Sequence[str] = (),
    model: str | None = None,
    agent: str | None = None,
) -> list[str]:
    """The interactive launch argv: resume flag (when there is an id) plus the
    prompt in argv.

    The provider's interactive auto-approve grant (``_ASK_AUTO_APPROVE``, the
    ``--help``-verified mapping) rides every launch right after the resume
    flag: both the Ask and the Plan session are instructed read-only, so the
    broad grant is what keeps the session usable instead of stalled on
    approval prompts.

    ``extra_args`` is the resolved ``[ask].extra_args`` (the profile's own
    channel); flags go before the positional prompt. ``model``/``agent`` are
    the resolved ``[ask]`` profile's, composed the way the one-shot invoker
    composes them (``cli.py``: ``agent_args(provider, agent)`` then
    ``--model <model>``, both before ``extra_args``): a provider with no agent
    flag (commandcode) gets no agent argv and a one-time warning instead of a
    failed launch. A provider in ``_ASK_MODEL_AGENT_UNSUPPORTED`` (opencode,
    whose TUI rejects both flags outright -- recorded in
    docs/4-validation.md V10) carries neither: both are omitted with a
    one-time warning naming what could not be applied, so the session stays
    alive and the owner selects model/agent inside it; the provider's config
    is never rewritten to smuggle the selection in. The prompt is an argv
    argument, never a delayed PTY write: the fork flow proved a delayed write
    races the TUI startup. The resume flag is the provider's own; a
    never-started Ask (no id yet) degrades to a fresh seeded session. For a
    provider in ``_ASK_SINGLE_LINE`` the prompt is flattened to one line
    (whitespace runs collapsed, marker first): its ``.cmd`` shim truncates the
    quoted argument at the first newline, and the flattened shape is what live
    validation recorded delivering whole (docs/4-validation.md V9). A provider
    in ``RESUME_ONLY_PROVIDERS`` launches without the argv prompt -- the owner
    pastes the instruction instead (plan Q3's recorded fallback).
    """
    if provider not in _ASK_BASE:
        raise ValueError(f"Unknown ask provider: {provider}")
    if provider in _ASK_SINGLE_LINE:
        # One line, no double quotes. The newline is what the shim truncates
        # at; the quotes are what the shim's cmd.exe reassembly breaks on once
        # the whole seed is one argument (the recorded variant matrix,
        # docs/4-validation.md V9) -- so the rendered steer command loses its
        # placeholder quoting, which is prose for the model, not a shell line.
        prompt = " ".join(prompt.split()).replace('"', "")
    cmd = list(_ASK_BASE[provider])
    if resume_id:
        cmd += [*_ASK_RESUME_FLAG[provider], resume_id]
    cmd += list(_ASK_AUTO_APPROVE[provider])
    if provider in _ASK_MODEL_AGENT_UNSUPPORTED:
        if model or agent:
            _warn_unsupported_model_agent(provider, model, agent)
    else:
        cmd += list(agent_args(get_provider(provider), agent))
        if model:
            cmd += ["--model", model]
    cmd += list(extra_args)
    if provider in RESUME_ONLY_PROVIDERS:
        return cmd
    flag = _ASK_PROMPT_FLAG.get(provider)
    cmd += [flag, prompt] if flag else [prompt]
    return cmd


#: How many recent sessions the resume lookup scans for the previous Ask.
_RESUME_SCAN_LIMIT = 200


def _find_ask_resume_id(ws_path: Path, slug: str, provider: str) -> str | None:
    """The newest previous Ask session's native id for this lane, or None.

    The button resumes whenever it can. A PTY launch leaves no id in the lane,
    so the previous session is found by its ``ASK SESSION`` marker in the
    session's first user message -- the identity ``classify_session`` uses --
    scoped to the task's workspace (two workspaces can share a task slug) and
    to the configured provider's own chat provider, since an id only resumes
    the CLI that minted it. Best effort: a history read failure means a fresh
    seeded session, which the goal explicitly allows.
    """
    try:
        history_provider = get_provider(provider).history_provider
        results = chat_search_service.search_all_sessions(
            query="", limit=_RESUME_SCAN_LIMIT
        )
    except Exception:  # noqa: BLE001 - the lookup is best-effort
        return None
    ws_norm = str(Path(ws_path).expanduser().resolve())
    for result in results:  # newest first
        if result.classification != "ask" or result.ask_slug != slug:
            continue
        if result.key.partition(":")[0] != history_provider:
            continue
        if result.project is None:
            continue
        if str(Path(result.project).expanduser().resolve()) != ws_norm:
            continue
        return result.native_id or None
    return None


@router.post("/ws/{ws_id}/tasks/{slug}/ask", response_class=HTMLResponse)
def task_ask(ws_id: int, slug: str):
    """Open the advisory session: seed it, resume it when possible, redirect.

    The launch is the fork flow's PTY path: build the argv, resolve it against
    PATH (never a bare name, so npm ``.cmd`` shims launch on Windows), start the
    session in the task's workspace, and 303 to the shell page. The provider's
    resume flag rides the launch whenever a previous Ask exists; a
    never-started Ask degrades to a fresh seeded session.
    """
    ws_path = task_service.resolve_workspace(ws_id)
    if ws_path is None:
        return HTMLResponse("Workspace not found", status_code=404)
    if task_service.load_task(ws_path, slug) is None:
        return HTMLResponse("Task not found", status_code=404)

    profile = load_config(ws_path, slug).ask_profile()
    seed = seed_ask_session(ws_path, slug)
    resume_id = _find_ask_resume_id(ws_path, slug, profile.provider)
    try:
        argv = build_ask_command(
            profile.provider,
            seed.prompt,
            resume_id,
            profile.extra_args,
            model=profile.model,
            agent=profile.agent,
        )
        argv = spawn.resolve_argv(argv)
    except (ProviderError, ValueError) as exc:
        return HTMLResponse(f"<p><strong>error:</strong> {exc}</p>", status_code=400)

    from backseat_harness.web.routes.shell import get_manager  # local: no import cycle

    session_id = get_manager().create_session(argv, ws_path)
    params = urlencode(
        {"from": f"/ws/{ws_id}/tasks/{slug}", "label": slug, "title": slug}
    )
    return RedirectResponse(url=f"/shell/{session_id}?{params}", status_code=303)
