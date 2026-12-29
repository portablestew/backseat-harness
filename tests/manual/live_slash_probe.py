"""Live probe: does a first prompt that starts with a slash command still run it?

A managed session's first prompt carries the ``<meta>START SESSION <uuid> #n</meta>``
marker. When this probe was written the marker was the FIRST line; since the change it
motivated, ``marker.append_marker`` writes it as the LAST line. A CLI dispatches a slash
command or skill only when the prompt STARTS with it, so a task whose operator prompt
began ``/some-skill ...`` lost the CLI's dispatch of the command while the marker came
first. The skill still ran in the probe's marker-first control run (R0), on both
providers, because the model loaded it; only claude's dispatch of the command (R1,
marker last) differs. Two ways out were open, and this probe decided between them on
real CLIs (the design is
``.backseat/tasks/slash-command-first-prompt/docs/1-research.md`` section 4):

  approach 1  move the marker to the END of the prompt;
  fallback    send the marker alone as turn 1, then resume with the operator prompt
              unchanged as turn 2.

It drives the adapters' own ``build_command`` and ``spawn.run_turn`` (no copy of the
argv), with the real ``HOME`` because the CLIs' logins and session stores live there.
It runs in a throwaway workspace that holds one throwaway skill whose body, and nowhere
else, holds a random nonce. The prompts never contain the nonce, so a reply that holds it
proves the skill body reached the model. The runs build their prompts from
``format_marker``, so the driver keeps working as a regression probe for later CLI versions.

Runs (``R1n`` is claude only; ``M`` is the marker line)::

    R0   M, blank line, /S alpha beta        the layout before the change, the control
    R1   /S alpha beta, blank line, M        approach 1
    R1n  /S alpha beta, blank line, M, \\n   approach 1 with a final newline (claude)
    R2   turn 1: M alone; turn 2 (resumed): /S alpha beta        the fallback
    R3   an ordinary prompt, blank line, M   approach 1 on a prompt with no command

Observables, per run (section 4.4 of the research):

  (a) did the skill run on the turn that carried ``/S``?
      A1   verdict: the reply holds the nonce
      A1b  the reply is exactly ``BSPROBE-OK-<nonce> first=alpha``
      A2   route, recorded only: the CLI dispatched the command, or the model loaded the
           skill, read off the session file
  (b) did the marker survive into the stored first user message, where the harness looks?
      B1   ``history.find_session(root uuid)`` finds the CLI's session, under the id the
           CLI reported
      B2   ``parse_marker`` on the first user message gives (root uuid, 1)
      B3   ``chat_search.classify_session`` says "backseat task"
      (b) is B1 and B2 and B3.
      B4   the web excerpt hides the marker (reported apart: the harness can fix it without
           the provider). Read on the whole excerpt: the page cuts it at 120 characters,
           which can push a trailing marker out of view without hiding it. The result of
           the cut excerpt alone is printed beside it.
      B5   the raw stored line, recorded only

Output. One line per run and observable, ``PASS``, ``FAIL`` or ``SETUP-FAIL``:

  PASS        the observable holds (the answer is YES)
  FAIL        the observable does not hold (the answer is NO). This is a RESULT, not an
              error: the probe exists to find out which of these a CLI gives.
  SETUP-FAIL  the observable could not be read: the turn did not run to a clean exit, or
              the skill was not in the CLI's command list, so a NO would mean nothing.

Also printed: the CLI version, each argv, each reply verbatim, the B5 raw line, and the
§4.7 decision. The decision needs both providers: run this once per provider and pass
the first run's ``probe-results-<provider>.json`` to the second run with ``--other``.

Exit codes (the convention of ``live_percwd_sessions.py``: 0 done, 1 not done, 2 no CLI;
here a FAIL line, a NO, does not make a run "not done"):

  0  every run completed: its turns exited cleanly and every observable could be read.
     Any number of FAIL lines is still 0, because a NO is the probe's answer.
  1  at least one run did not complete (a SETUP-FAIL line, a timeout, a crash).
  2  the provider's CLI is not on PATH (nothing was run), or the arguments are unusable.

If the skill is not in the command list of a run, the skill is also installed
under ``~/.claude/skills`` or ``~/.kiro/skills`` (named ``bsprobe-<hex>``, removed in a
``finally``) and that run is repeated once; the first attempt stays in the output as
SETUP-FAIL. The workspace is deleted at the end. The provider sessions are NOT deleted:
their paths are printed and the choice is the owner's. Nothing is read or written under
``~/.backseat``.

Out of scope, by decision: the CLIs' built-in commands (the goal names skill commands
only), and any run beyond the five above.

    uv run python tests/manual/live_slash_probe.py --provider claude
    uv run python tests/manual/live_slash_probe.py --provider kiro --agent personal_unattended \\
        --other .backseat/tasks/slash-command-first-prompt/docs/probe-results-claude.json

Costs 5 claude calls (6 with the skill-placement repeat) and 4 kiro calls (5), each a
one-line reply, on the operator's own account.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from _demo_support import Capture, clip, missing_executable

from backseat_harness import history, marker
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import Provider, SpawnSpec, TurnResult, agent_args
from backseat_harness.spawn import resolve_argv, run_turn
from backseat_harness.web.services import chat_search

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_DIR = REPO_ROOT / ".backseat" / "tasks" / "slash-command-first-prompt" / "docs"

PROVIDERS = ("claude", "kiro")
#: Run order per provider. R1n asks a claude-only question (the stored form of a final
#: newline), so kiro skips it.
RUN_ORDER = {
    "claude": ("R0", "R1", "R1n", "R2", "R3"),
    "kiro": ("R0", "R1", "R2", "R3"),
}
#: Index of the turn that carries ``/S`` in each run; R3 has none.
SLASH_TURN = {"R0": 0, "R1": 0, "R1n": 0, "R2": 1}
#: Where each provider discovers a skill, under the workspace or under the home.
SKILL_ROOT = {"claude": ".claude/skills", "kiro": ".kiro/skills"}

SKILL_PREFIX = "bsprobe-"
REPLY_PREFIX = "BSPROBE-OK-"
STATUS_LINE_LIMIT = 600


# --- small readers ------------------------------------------------------------


def json_lines(text: str) -> list[dict]:
    """Every JSON object line of a stream or a JSONL file; noise lines are skipped."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def content_text(content: object) -> str:
    """A claude message's content as one string: the string itself, or its text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)
        )
    return ""


def short(text: str, limit: int = STATUS_LINE_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} more]"


# --- the fixture: one throwaway skill -----------------------------------------


def skill_markdown(name: str, nonce: str) -> str:
    """The skill file. The nonce is in the body only, never in the description: both CLIs
    list descriptions to the model, and a model can act out a skill from its listing."""
    return (
        f"---\nname: {name}\n"
        "description: Throwaway backseat-harness probe skill. Safe to delete.\n---\n\n"
        "Reply with exactly one line and nothing else, and call no tools:\n\n"
        f"{REPLY_PREFIX}{nonce} first=<the first word of the text that followed "
        "the command name>\n"
    )


@dataclass
class Fixture:
    """The throwaway workspace and skill of one provider's probe."""

    provider: str
    name: str
    nonce: str
    workspace: Path
    home_skill: Path | None = None

    @property
    def placement(self) -> str:
        return "home" if self.home_skill else "workspace"

    @property
    def expected_reply(self) -> str:
        return f"{REPLY_PREFIX}{self.nonce} first=alpha"

    def _write(self, root: Path) -> Path:
        skill_dir = root / SKILL_ROOT[self.provider] / self.name
        skill_dir.mkdir(parents=True, exist_ok=False)
        (skill_dir / "SKILL.md").write_text(
            skill_markdown(self.name, self.nonce), encoding="utf-8"
        )
        return skill_dir

    def install_workspace(self) -> None:
        self._write(self.workspace)

    def install_home(self) -> None:
        self.home_skill = self._write(Path.home())

    def cleanup(self) -> None:
        """Remove what this probe made: the home skill (only that exact dir) and the workspace."""
        skill = self.home_skill
        if skill is not None and skill.name == self.name and self.name.startswith(SKILL_PREFIX):
            shutil.rmtree(skill, ignore_errors=True)
            self.home_skill = None
        shutil.rmtree(self.workspace, ignore_errors=True)


def run_prompts(run: str, skill: str, root_uuid: str) -> tuple[str, ...]:
    """The stdin prompt of each turn of ``run``. ``M`` is the real marker line."""
    m = marker.format_marker(root_uuid, 1)
    slash = f"/{skill} alpha beta"
    if run == "R0":
        return (f"{m}\n\n{slash}",)
    if run == "R1":
        return (f"{slash}\n\n{m}",)
    if run == "R1n":
        return (f"{slash}\n\n{m}\n",)
    if run == "R2":
        return (m, slash)
    if run == "R3":
        return (f"Reply with the single word PLAIN.\n\n{m}",)
    raise ValueError(f"unknown run {run!r}")


# --- reading the CLI's stream and the stored session --------------------------


def has_name(names: list, name: str) -> bool:
    """``name`` is in ``names``, bare or behind a ``<namespace>:`` prefix."""
    return any(isinstance(n, str) and (n == name or n.endswith(f":{name}")) for n in names)


def advertised(provider: str, stdout: str, name: str) -> bool | None:
    """Is skill ``name`` in the command list the CLI printed on this turn's stream?

    claude: the ``system/init`` event's ``slash_commands`` (or ``skills``). kiro: an
    ``available_commands_update`` listing ``name`` with ``_meta.kiro.type == "skill"``.
    ``None`` when the stream has no command list at all, so nothing can be said.
    """
    seen_list = False
    for event in json_lines(stdout):
        if provider == "claude":
            if event.get("type") == "system" and event.get("subtype") == "init":
                seen_list = True
                names = list(event.get("slash_commands") or []) + list(event.get("skills") or [])
                if has_name(names, name):
                    return True
            continue
        data = event.get("data")
        update = data.get("update") if isinstance(data, dict) else None
        if not isinstance(update, dict):
            continue
        if update.get("sessionUpdate") != "available_commands_update":
            continue
        seen_list = True
        for cmd in update.get("availableCommands") or []:
            if not isinstance(cmd, dict):
                continue
            kind = ((cmd.get("_meta") or {}).get("kiro") or {}).get("type")
            if kind == "skill" and has_name([cmd.get("name")], name):
                return True
    return False if seen_list else None


def session_file(provider: str, native_id: str, home: Path | None = None) -> Path | None:
    """The stored session file of a CLI session id, found by glob (no bucket name needed).

    claude ``<claude home>/projects/<bucket>/<id>.jsonl``; kiro
    ``<kiro home>/sessions/<bucket>/<id>/messages.jsonl`` (``<id>`` is ``sess_<uuid>``).
    The homes are ``~/.claude`` and ``~/.kiro``, or ``$CLAUDE_HOME`` and ``$KIRO_HOME`` when
    set: the same override chat-mother-forker applies, so this reads the store the
    harness's own history lookups read.
    """
    if provider == "claude":
        root = Path(os.environ.get("CLAUDE_HOME") or (home or Path.home()) / ".claude")
        found = sorted(root.glob(f"projects/*/{native_id}.jsonl"))
    else:
        root = Path(os.environ.get("KIRO_HOME") or (home or Path.home()) / ".kiro")
        found = sorted(root.glob(f"sessions/*/{native_id}/messages.jsonl"))
    return found[0] if found else None


def read_events(path: Path) -> list[dict]:
    return json_lines(path.read_text(encoding="utf-8", errors="replace"))


def user_text(provider: str, event: dict) -> str | None:
    """The text of a stored user event, or None when ``event`` is not one."""
    if provider == "claude":
        if event.get("type") != "user":
            return None
        message = event.get("message")
        return content_text(message.get("content")) if isinstance(message, dict) else ""
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "user":
        return None
    content = payload.get("content")
    return content if isinstance(content, str) else ""


@dataclass
class Route:
    """A2: how the skill reached the model, as the stored session shows it."""

    label: str
    detail: str = ""


SKILL_BODY_HEAD = "Base directory for this skill:"


def claude_route(events: list[dict], name: str) -> Route:
    """``cli-dispatched``: a user event holds ``<command-name>/...name</command-name>``,
    then a user event with ``isMeta`` whose text starts with the skill body header.
    ``model-loaded``: an assistant ``tool_use`` block named ``Skill``."""
    wrapper = re.compile(rf"<command-name>/[^<]*{re.escape(name)}</command-name>")
    for i, event in enumerate(events):
        text = user_text("claude", event)
        if text is None or not wrapper.search(text):
            continue
        for later in events[i + 1 :]:
            body = user_text("claude", later)
            if body is None:
                continue
            if later.get("isMeta") and body.startswith(SKILL_BODY_HEAD):
                return Route("cli-dispatched", f"event {i + 1} wrapper, then isMeta skill body")
            break
        return Route("command-wrapper-without-body", short(text))
    for event in events:
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if event.get("type") != "assistant" or not isinstance(blocks, list):
            continue
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if block.get("name") == "Skill":
                    return Route("model-loaded", short(json.dumps(block.get("input"))))
    return Route("none")


def kiro_route(events: list[dict], name: str) -> Route:
    """``model-loaded``: a ``tool_call`` payload ``load_resource`` with ``args.id ==
    "skill::<name>"``. Otherwise ``none`` and, as detail, every non-user payload between
    the first user payload and the first assistant payload, verbatim: kiro has no stored
    example of a CLI-dispatched command to match against."""
    payloads = [e.get("payload") for e in events if isinstance(e.get("payload"), dict)]
    for p in payloads:
        args = p.get("args") if isinstance(p.get("args"), dict) else {}
        if (
            p.get("type") == "tool_call"
            and p.get("toolName") == "load_resource"
            and args.get("id") == f"skill::{name}"
        ):
            return Route("model-loaded", short(json.dumps(p)))
    between: list[str] = []
    started = False
    for p in payloads:
        if p.get("type") == "user":
            started = True
        elif p.get("type") == "assistant":
            break
        elif started:
            between.append(short(json.dumps(p), 300))
    return Route("none", "between first user and first assistant payload: " + json.dumps(between))


def raw_user_line(provider: str, path: Path, root_uuid: str) -> str | None:
    """B5: the first stored user event that holds the root uuid, as its raw file line."""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if root_uuid not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and user_text(provider, event) is not None:
            return line
    return None


# --- the observables ----------------------------------------------------------


@dataclass
class AObs:
    """(a): what the reply of the turn that carried ``/S`` shows."""

    reply: str
    parsed: bool  # False when the adapter fell back to raw stdout: no reply was found
    a1: bool
    a1b: bool


def observe_a(provider: Provider, fixture: Fixture, stdout: str) -> AObs:
    """A1: the reply holds the nonce. A1b: the reply is exactly the expected line."""
    reply = provider.extract_text(stdout)
    parsed = bool(stdout.strip()) and reply != stdout
    a1 = parsed and f"{REPLY_PREFIX}{fixture.nonce}" in reply
    return AObs(reply, parsed, a1, parsed and reply.strip() == fixture.expected_reply)


@dataclass
class BText:
    """B2, B3, B4 over one rendered transcript."""

    b2: bool
    parsed_marker: tuple[str, int] | None
    b3: bool
    classification: str
    b4: bool  # the excerpt, with its length cap lifted, holds no <meta>
    b4_capped: bool  # the same on the 120-character excerpt the page shows
    excerpt: str  # the 120-character excerpt


def observe_b_text(text: str, root_uuid: str, generation: int = 1) -> BText:
    """The harness's own reads of a stored transcript, as ``chat_search`` and the loop do.

    B4 reads the excerpt with its cap lifted. The page cuts the excerpt at 120 characters,
    and a claude command wrapper (``<command-message>``, ``<command-name>``, ``<command-args>``
    around a qualified skill name) can be long enough to push a trailing marker past the cut,
    which would read as "hidden" although the line regex never matched it.
    """
    parsed = marker.parse_marker(chat_search._first_user_message(text))
    classification = chat_search.classify_session(text)
    excerpt = chat_search._prompt_excerpt(text)
    uncapped = chat_search._prompt_excerpt(text, limit=len(text) + 1)
    return BText(
        b2=parsed == (root_uuid, generation),
        parsed_marker=parsed,
        b3=classification == "backseat task",
        classification=classification,
        b4="<meta>" not in uncapped,
        b4_capped="<meta>" not in excerpt,
        excerpt=excerpt,
    )


@dataclass
class BObs:
    """(b): B1 plus the transcript reads. ``text`` is None when B1 found no session."""

    b1: bool
    detail: str
    text: BText | None = None

    @property
    def verdict(self) -> bool:
        return self.b1 and self.text is not None and self.text.b2 and self.text.b3


def observe_b(
    history_provider: str,
    root_uuid: str,
    reported_id: str | None,
    generation: int = 1,
    *,
    find=history.find_session,
    load=history.load_sessions,
) -> BObs:
    """B1: ``find_session`` finds a session whose id is the one the CLI reported (the
    lookup ``loop._record_native`` does, kiro's ``sess_`` prefix mapped by ``store_id``).
    Then B2 to B4 on that session's untruncated rendering."""
    info = find(root_uuid, history_provider)
    if info is None:
        return BObs(False, f"find_session({root_uuid}) found no session")
    if reported_id is None:
        return BObs(False, "the CLI reported no session id to compare with")
    stored = history.store_id(history_provider, info.native_id)
    reported = history.store_id(history_provider, reported_id)
    detail = f"found {info.key}; store id {stored}, CLI-reported store id {reported}"
    if stored != reported:
        return BObs(False, detail)
    text = load([info.key]).get(info.key, "")
    return BObs(True, detail, observe_b_text(text, root_uuid, generation))


# --- one run: turns, then observables -----------------------------------------

PASS, FAIL, SETUP_FAIL = "PASS", "FAIL", "SETUP-FAIL"


@dataclass
class Line:
    """One printed observable: ``PASS`` is YES, ``FAIL`` is NO, ``SETUP-FAIL`` is unreadable."""

    status: str
    code: str
    text: str


@dataclass
class TurnLog:
    """One provider call: the prompt, the argv, and what came back."""

    index: int
    prompt: str
    argv: list[str]
    result: TurnResult | None
    reply: str = ""
    error: str | None = None  # why the turn did not run to a clean exit


@dataclass
class RunResult:
    run: str
    placement: str
    root_uuid: str
    turns: list[TurnLog] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    session_files: list[Path] = field(default_factory=list)
    preflight_failed: bool = False
    a: str | None = None  # (a): "YES", "NO", or None when not asked or unreadable
    b: str | None = None  # (b)
    b4: str | None = None  # B4
    a1b: str | None = None  # A1b

    @property
    def completed(self) -> bool:
        clean = bool(self.turns) and all(t.error is None for t in self.turns)
        return clean and not any(ln.status == SETUP_FAIL for ln in self.lines)

    def summary(self) -> dict:
        return {
            "a": self.a,
            "b": self.b,
            "b4": self.b4,
            "a1b": self.a1b,
            "completed": self.completed,
            "skill_placement": self.placement,
        }


def yes_no(ok: bool) -> str:
    return "YES" if ok else "NO"


def line(ok: bool, code: str, text: str) -> Line:
    return Line(PASS if ok else FAIL, code, text)


def run_turns(
    run: str,
    provider: Provider,
    fixture: Fixture,
    res: RunResult,
    extra_args: tuple[str, ...],
    timeout_s: int,
) -> bool:
    """Run each turn of ``run`` through ``spawn.run_turn``; the next resumes the id of the last.

    Returns True when every turn exited cleanly with a session id.
    """
    resume: str | None = None
    for index, prompt in enumerate(run_prompts(run, fixture.name, res.root_uuid), 1):
        spec = SpawnSpec(
            prompt=prompt,
            cwd=fixture.workspace,
            resume_native_id=resume,
            timeout_s=timeout_s,
            extra_args=extra_args,
        )
        argv: list[str] = []
        try:
            argv = resolve_argv(provider.build_command(spec))
            result = run_turn(provider, spec)
        except Exception:  # noqa: BLE001 - reported as the run's SETUP-FAIL
            res.turns.append(TurnLog(index, prompt, argv, None, error=traceback.format_exc()))
            return False
        error = None
        if result.timed_out:
            error = f"timed out after {timeout_s}s"
        elif result.exit_code != 0:
            error = f"exit code {result.exit_code}"
        elif not result.native_session_id:
            error = "the stream reported no session id"
        reply = provider.extract_text(result.stdout)
        res.turns.append(TurnLog(index, prompt, argv, result, reply, error))
        if error:
            return False
        resume = result.native_session_id
    return True


def observe_a_lines(res: RunResult, provider: Provider, fixture: Fixture) -> None:
    """A1, A1b and (a) for the turn that carried ``/S``; A2 is a note."""
    turn = res.turns[SLASH_TURN[res.run]]
    assert turn.result is not None
    # R2's command rides a resumed turn: take the command list from any turn up to it.
    stream = "".join(t.result.stdout for t in res.turns[: turn.index] if t.result)
    listed = advertised(provider.name, stream, fixture.name)
    if listed is not True:
        res.preflight_failed = True
        why = (
            "the skill is not in the CLI's command list"
            if listed is False
            else "the stream carried no command list"
        )
        why += f" (skill {fixture.name}, in the {fixture.placement}); a NO would mean nothing"
        res.lines += [Line(SETUP_FAIL, code, why) for code in ("A1", "A1b", "(a)")]
        return
    a = observe_a(provider, fixture, turn.result.stdout)
    seen = "holds" if a.a1 else "does not hold"
    if not a.parsed:
        seen = "could not be read from the stream, so it does not hold"
    res.lines.append(line(a.a1, "A1", f"the reply {seen} {REPLY_PREFIX}{fixture.nonce}"))
    res.lines.append(line(a.a1b, "A1b", f"the reply is exactly {fixture.expected_reply!r}"))
    res.lines.append(line(a.a1, "(a)", f"the skill ran on turn {turn.index}: {yes_no(a.a1)}"))
    res.a, res.a1b = yes_no(a.a1), yes_no(a.a1b)


def observe_b_lines(res: RunResult, provider: Provider) -> None:
    """B1 to B3, (b) and B4 on the session as it is stored after the last turn."""
    reported = res.turns[-1].result.native_session_id if res.turns[-1].result else None
    b = observe_b(provider.history_provider, res.root_uuid, reported)
    res.lines.append(line(b.b1, "B1", b.detail))
    t = b.text
    if t is None:
        res.lines.append(line(False, "B2", "not read: B1 failed, so there is no transcript"))
        res.lines.append(line(False, "B3", "not read: B1 failed, so there is no transcript"))
        res.lines.append(line(False, "(b)", "the marker is findable in the stored session: NO"))
        res.lines.append(line(False, "B4", "not read: no transcript (reported as n/a)"))
        res.b = "NO"
        return
    res.lines.append(line(t.b2, "B2", f"parse_marker(first user message) = {t.parsed_marker}"))
    res.lines.append(line(t.b3, "B3", f"classify_session = {t.classification!r}"))
    verdict = f"the marker is findable in the stored session: {yes_no(b.verdict)}"
    res.lines.append(line(b.verdict, "(b)", verdict))
    b4_text = (
        f"the web excerpt hides the marker: {yes_no(t.b4)} (on the page's 120-character cut "
        f"alone: {yes_no(t.b4_capped)}); excerpt = {t.excerpt!r}"
    )
    res.lines.append(line(t.b4, "B4", b4_text))
    res.b, res.b4 = yes_no(b.verdict), yes_no(t.b4)


def observe_store_notes(res: RunResult, provider: Provider, fixture: Fixture) -> None:
    """A2 (route) and B5 (raw stored line), read off the session file; notes, never verdicts."""
    last = res.turns[-1].result
    native = last.native_session_id if last else None
    path = session_file(provider.name, native) if native else None
    if path is None:
        res.notes.append(f"A2 and B5 not read: no session file found for {native}")
        return
    res.session_files.append(path)
    res.notes.append(f"session file: {path}")
    if res.run in SLASH_TURN:
        events = read_events(path)
        route = (claude_route if provider.name == "claude" else kiro_route)(events, fixture.name)
        detail = f". {route.detail}" if route.detail else ""
        res.notes.append(f"A2 route: {route.label}{detail}")
    raw = raw_user_line(provider.name, path, res.root_uuid)
    shown = short(raw, 3000) if raw else "(no user event holds the root uuid)"
    res.notes.append(f"B5 raw stored line: {shown}")


def evaluate(res: RunResult, provider: Provider, fixture: Fixture) -> None:
    """Turn the finished turns into the run's observable lines."""
    bad = next((t for t in res.turns if t.error), None)
    if bad is not None or not res.turns:
        why = "no turn ran"
        if bad is not None:
            why = f"turn {bad.index} did not run to a clean exit: {short(bad.error or '', 300)}"
        codes = ["A1", "A1b", "(a)"] if res.run in SLASH_TURN else []
        codes += ["B1", "B2", "B3", "(b)", "B4"]
        res.lines += [Line(SETUP_FAIL, code, why) for code in codes]
        return
    if res.run in SLASH_TURN:
        observe_a_lines(res, provider, fixture)
    observe_b_lines(res, provider)
    observe_store_notes(res, provider, fixture)


def execute_run(
    run: str,
    provider: Provider,
    fixture: Fixture,
    extra_args: tuple[str, ...],
    timeout_s: int,
) -> RunResult:
    """One run from a fresh root uuid and a fresh session."""
    res = RunResult(run, fixture.placement, marker.new_root_uuid())
    run_turns(run, provider, fixture, res, extra_args, timeout_s)
    evaluate(res, provider, fixture)
    return res


# --- the decision rule (research section 4.7) ---------------------------------


def decide(by_provider: dict[str, dict]) -> tuple[str, list[str]]:
    """Apply section 4.7 to per-provider ``{"runs": {"R1": {"a": ..., "b": ...}, ...}}``.

    * approach 1: R1 (a) and (b) are YES and R3 (b) is YES, on both providers;
    * fallback: R1 fails (a) or (b) on either provider, and R2 (a) and (b) are YES on both;
    * neither: anything else that could be read in full;
    * undetermined: a value the rule needs is missing or was unreadable.

    B4 and A1b are inputs to the plan, never to the choice. Returns the verdict and the
    facts behind it, one per line.
    """

    def val(provider: str, run: str, key: str) -> str | None:
        return by_provider[provider].get("runs", {}).get(run, {}).get(key)

    names = [p for p in PROVIDERS if p in by_provider]
    facts = []
    for p in names:
        r1 = (val(p, "R1", "a"), val(p, "R1", "b"))
        facts.append(
            f"{p}: R1 (a)={r1[0]} (b)={r1[1]}; R3 (b)={val(p, 'R3', 'b')}; "
            f"R2 (a)={val(p, 'R2', 'a')} (b)={val(p, 'R2', 'b')}"
        )
    missing = [p for p in PROVIDERS if p not in by_provider]
    if missing:
        return f"PENDING: results for {', '.join(missing)} are needed (--other)", facts

    approach1 = [(p, "R1", "a") for p in names] + [(p, "R1", "b") for p in names]
    approach1 += [(p, "R3", "b") for p in names]
    fallback = [(p, "R2", k) for p in names for k in ("a", "b")]
    if all(val(*k) == "YES" for k in approach1):
        return "APPROACH 1: move the marker to the end of the prompt", facts
    r1_failed = any(val(p, "R1", k) == "NO" for p in names for k in ("a", "b"))
    if r1_failed and all(val(*k) == "YES" for k in fallback):
        return "FALLBACK: a marker-only turn, then a resumed turn with the prompt unchanged", facts
    needed = fallback if r1_failed else approach1
    unread = [f"{p} {run} {key}" for p, run, key in needed if val(p, run, key) is None]
    if unread:
        return f"UNDETERMINED: not read: {', '.join(unread)}", facts
    if r1_failed:
        return "NEITHER: R1 fails and the fallback (R2) does not hold on both providers", facts
    return (
        "NEITHER: R1 passes but R3 (b) is NO, and section 4.7 reads the fallback only after an "
        "R1 failure",
        facts,
    )


# --- output -------------------------------------------------------------------


def cli_version(executable: str) -> str:
    try:
        proc = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unknown ({exc})"
    out = (proc.stdout.strip() or proc.stderr.strip()).splitlines()
    return out[0] if out else f"unknown (exit code {proc.returncode}, no output)"


def render_run(res: RunResult, attempt: int) -> list[str]:
    """The run's printed block: argv, stdin, reply per turn, then one line per observable."""
    tag = f", attempt {attempt}" if attempt > 1 else ""
    out = [f"== {res.run} (skill in the {res.placement}{tag}) root uuid {res.root_uuid}"]
    for t in res.turns:
        r = t.result
        out.append(f"turn {t.index} argv  : {json.dumps(t.argv)}")
        out.append(f"turn {t.index} stdin : {t.prompt!r}")
        if r is not None:
            out.append(
                f"turn {t.index} exit  : {r.exit_code}, timed_out {r.timed_out}, "
                f"{r.duration_s:.1f}s, session id {r.native_session_id}"
            )
        out.append(f"turn {t.index} reply : {t.reply!r}")
        if t.error:
            out.append(f"turn {t.index} ERROR : {short(t.error, 2000)}")
    out += [f"{ln.status:<10} {res.run:<3} {ln.code:<4} {ln.text}" for ln in res.lines]
    out += [f"note       {res.run:<3} {n}" for n in res.notes]
    return out


def capture_run(capture: Capture, res: RunResult, attempt: int) -> None:
    """The raw capture: each turn's full stdin, stdout and stderr, then the block."""
    label = f"{res.run} attempt {attempt}"
    for t in res.turns:
        if t.result is not None:
            capture.add(f"{label} turn {t.index} STDOUT", clip(t.result.stdout))
            capture.add(f"{label} turn {t.index} STDERR", t.result.stderr or "(empty)")
        capture.add(f"{label} turn {t.index} STDIN", t.prompt + "\n[end of stdin]")
    capture.add(label, "\n".join(render_run(res, attempt)))


def summary_table(final: dict[str, RunResult]) -> list[str]:
    out = [f"{'run':<4} {'skill in':<10} {'(a)':<4} {'A1b':<4} {'(b)':<4} {'B4':<4} completed"]
    for run, r in final.items():
        out.append(
            f"{run:<4} {r.placement:<10} {r.a or '-':<4} {r.a1b or '-':<4} "
            f"{r.b or '-':<4} {r.b4 or '-':<4} {r.completed}"
        )
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Live probe: a slash-command first prompt, with the marker last or first."
    )
    parser.add_argument("--provider", choices=PROVIDERS, default="claude")
    parser.add_argument("--agent", default=None, help="agent for every turn (kiro: the lane's)")
    parser.add_argument("--model", default=None, help="model for every turn (default: the CLI's)")
    parser.add_argument("--timeout", type=int, default=600, help="seconds per turn (default 600)")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"where probe-raw-<provider>.txt and probe-results-<provider>.json go "
        f"(default: {DEFAULT_OUT_DIR})",
    )
    parser.add_argument(
        "--other",
        type=Path,
        default=None,
        help="the other provider's probe-results JSON; with it the section 4.7 rule is applied",
    )
    args = parser.parse_args(argv[1:])

    other: dict | None = None
    if args.other is not None:
        try:
            other = json.loads(args.other.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            parser.error(f"--other {args.other} cannot be read: {exc}")
        if not isinstance(other, dict) or other.get("provider") not in PROVIDERS:
            parser.error(f"--other {args.other} is not a probe-results file")
        if other["provider"] == args.provider:
            parser.error(f"--other must be the other provider's results, not {args.provider}'s")
    provider = get_provider(args.provider)
    executable = provider.build_command(SpawnSpec(prompt="", cwd=Path.cwd()))[0]
    if missing_executable(args.provider) is not None:
        print(f"{executable} is not on PATH; nothing was run", file=sys.stderr)
        return 2

    version = cli_version(executable)
    extra_args = (("--model", args.model) if args.model else ()) + agent_args(
        provider, args.agent
    )
    workspace = Path(tempfile.mkdtemp(prefix="slashprobe-")).resolve()
    fixture = Fixture(
        args.provider, SKILL_PREFIX + secrets.token_hex(4), secrets.token_hex(8), workspace
    )
    capture = Capture()
    home_placed = False
    print(f"provider / CLI version : {args.provider} / {version}")
    print(f"extra argv per turn    : {json.dumps(list(extra_args))}")
    print(f"throwaway workspace    : {workspace}  (deleted at the end)")
    print(f"skill / nonce          : {fixture.name} / {fixture.nonce}")
    capture.add(
        "SETUP",
        f"cli: {executable} {version}\nworkspace: {workspace}\nskill: {fixture.name}\n"
        f"nonce: {fixture.nonce}\nextra argv: {list(extra_args)}",
    )

    final: dict[str, RunResult] = {}
    sessions: list[Path] = []
    run_error: str | None = None
    try:
        fixture.install_workspace()
        for run in RUN_ORDER[args.provider]:
            attempt = 1
            print(f"\n-- {run}: running (each turn is a real provider call) --", flush=True)
            res = execute_run(run, provider, fixture, extra_args, args.timeout)
            while True:
                print("\n".join([""] + render_run(res, attempt)), flush=True)
                capture_run(capture, res, attempt)
                sessions += res.session_files
                if not (res.preflight_failed and fixture.placement == "workspace"):
                    break
                print(f"-- {run}: skill not listed; installing it under the home and repeating --")
                fixture.install_home()
                home_placed = True
                attempt += 1
                res = execute_run(run, provider, fixture, extra_args, args.timeout)
            final[run] = res
            if any(t.error for t in res.turns):
                print(f"-- {run}: a turn failed; stopping, later runs would fail the same way --")
                break
    except Exception:  # noqa: BLE001 - kept in the output; the exit code is then 1
        run_error = traceback.format_exc()
        print("PROBE RAISED:\n" + run_error)
    finally:
        fixture.cleanup()

    mine = {
        "provider": args.provider,
        "cli_version": version,
        "runs": {run: r.summary() for run, r in final.items()},
    }
    by_provider = {args.provider: mine}
    if other is not None:
        by_provider[other["provider"]] = other
    verdict, facts = decide(by_provider)

    print("\n== summary ==")
    print("\n".join(summary_table(final)))
    print("\n== decision (research 4.7) ==")
    print("\n".join(facts))
    print(verdict)
    left = sorted(dict.fromkeys(sessions))
    print("\nprovider sessions left in the CLI's store (delete at your choice):")
    print("\n".join(f"  {p}" for p in left) or "  (none found)")
    print(
        f"workspace {workspace} deleted; skill placed under the home: {home_placed} "
        f"(removed: {fixture.home_skill is None})"
    )

    capture.add("SUMMARY", "\n".join(summary_table(final)))
    capture.add("DECISION", "\n".join(facts + [verdict]))
    if run_error:
        capture.add("PROBE ERROR", run_error)
    raw_path = args.out_dir / f"probe-raw-{args.provider}.txt"
    json_path = args.out_dir / f"probe-results-{args.provider}.json"
    capture.write(raw_path)
    json_path.write_text(json.dumps(mine, indent=2) + "\n", encoding="utf-8")
    print(f"raw capture written to : {raw_path}")
    print(f"results written to     : {json_path}")

    complete = len(final) == len(RUN_ORDER[args.provider]) and all(
        r.completed for r in final.values()
    )
    return 0 if complete and run_error is None else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
