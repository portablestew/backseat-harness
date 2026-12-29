"""Live end-to-end check: a managed lane whose first operator prompt is a slash command.

Drives the **real** ``loop.run_task`` over the **real** provider adapter (``--provider``)
and the **real** ``spawn.run_turn``, so every managed turn is an actual CLI process and
every prompt, marker included, is the one ``loop.py`` built. The only scripted part is the
operator: a function that answers each call with a fixed verdict. No ``first_prompt`` is
passed, so each lane's first prompt is the operator's plan verdict.

The run happens in a throwaway temp workspace that holds one throwaway skill whose body,
and nowhere else, holds a random nonce (the probe's ``Fixture``), with the real ``HOME``:
the CLI's login and its session store live there. Two lanes, five managed turns::

    slash-e2e  compact_threshold_bytes=10**9, so turn 2 can only resume
        plan      -> turn 1: /bsprobe-<hex> alpha beta       (first turn, marker #1)
        review 1  -> turn 2: Reply with the single word SECOND.   (resumed, no marker)
        review 2  -> done
    plain-e2e  compact_threshold_bytes=1, so every turn after the first would compact
        plan      -> turn 1: Reply with the single word PLAIN.    (first turn, marker #1)
        review 1  -> turn 2: ... RESET., reset_context            (new session, marker #2)
        review 2  -> turn 3: ... THIRD.                           (compaction, marker #3)
        review 3  -> done

Checks (``docs/3-plan.md`` section 5.2 of the slash-command-first-prompt task), one block
each. The first word of a block is its result:

  PASS            every item of the check holds
  FAIL            an item does not hold, or could not be read (the item says which)
  ACCEPTED-LIMIT  E7 on claude only, and the only passing result there: the CLI stored the
                  command wrapper, so the web excerpt shows the wrapper (decision (ii))
  RECORDED        E2b on kiro only: kiro-cli never dispatches a command itself, so the
                  route is printed and does not gate

  RUN  both lanes ended ``complete`` and every managed turn exited cleanly
  E1   slash turn 1: the spawned prompt is the command, a blank line, marker #1; no resume
  E2a  slash turn 1: the reply holds the nonce
  E2b  slash turn 1: the CLI dispatched the command (claude; kiro recorded only)
  E3   slash turn 1: binding.json holds the id the CLI reported; the marker finds it
  E4   slash turn 2: resumes that id, the prompt is unmarked, the reply is SECOND
  E5   slash: chat search lists the session as this lane's backseat task
  E6   plain turn 1: prompt, blank line, marker #1; stored as sent; excerpt is the prompt
  E7   slash: the web excerpt (kiro: the command, no marker; claude: ACCEPTED-LIMIT)
  E8   plain turn 2: reset, marker #2, a new session that the marker now finds
  E9   plain turn 3: compaction, marker #3 last, read back although the fork quotes #2

Exit codes: 0 every check passed (ACCEPTED-LIMIT and RECORDED count as passed); 1 a check
failed or a turn did not finish; 2 the provider's CLI is not on PATH (nothing was run).

The workspace is not registered and the daemon is not signalled: nothing here reads or
writes ``~/.backseat``. The workspace is deleted at the end. The provider sessions are NOT
deleted: every path is printed, and the choice is the owner's.

    uv run python tests/manual/live_slash_e2e.py --provider claude
    uv run python tests/manual/live_slash_e2e.py --provider kiro --agent personal_unattended \\
        --model claude-sonnet-5.5

Costs 5 provider calls per provider, each a one-line reply, on the operator's own account.
If a managed turn fails, the scripted operator stops that lane instead of sending the next.
"""

from __future__ import annotations

import argparse
import io
import json
import secrets
import sys
import tempfile
import traceback
from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
from pathlib import Path

from _demo_support import Capture, Check, clip, missing_executable
from live_percwd_sessions import COMPACT_HEADER, Turn, read_json, resume_flag
from live_slash_probe import (
    DEFAULT_OUT_DIR,
    PROVIDERS,
    REPLY_PREFIX,
    SKILL_PREFIX,
    Fixture,
    advertised,
    claude_route,
    cli_version,
    kiro_route,
    observe_b,
    observe_b_text,
    raw_user_line,
    read_events,
    session_file,
    short,
    user_text,
)

from backseat_harness import history, marker
from backseat_harness.config import Config, TaskPaths
from backseat_harness.loop import run_task
from backseat_harness.models import TaskResult, TaskStatus
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import Provider, SpawnSpec, TurnResult
from backseat_harness.spawn import run_turn
from backseat_harness.web.services import chat_search

SLASH_LANE = "slash-e2e"
PLAIN_LANE = "plain-e2e"
#: The session key of a turn that runs in the workspace root, as binding.json writes it.
ROOT_KEY = "."
#: Managed turns each lane is scripted to run.
EXPECTED_TURNS = {SLASH_LANE: 2, PLAIN_LANE: 3}
#: Set explicitly on both lanes. A one-turn claude session is already about 0.6 MB against
#: the 1 MB default, so the slash lane must not be left to the default: a compaction on its
#: turn 2 would fail E4 for a reason that has nothing to do with the marker.
COMPACT_THRESHOLD = {SLASH_LANE: 10**9, PLAIN_LANE: 1}

PASS, FAIL, ACCEPTED_LIMIT, RECORDED = "PASS", "FAIL", "ACCEPTED-LIMIT", "RECORDED"
GOAL = "Check that a managed lane's first prompt may start with a slash command.\n"


def word_prompt(word: str) -> str:
    return f"Reply with the single word {word}."


def slash_prompt(skill: str) -> str:
    return f"/{skill} alpha beta"


def build_verdicts(skill: str) -> dict[str, list[dict]]:
    """The scripted operator's answers per lane, in call order: the plan, then each review."""

    def cont(prompt: str, note: str, *, reset: bool = False) -> dict:
        nxt: dict = {"prompt": prompt}
        if reset:
            nxt["reset_context"] = True
        return {"verdict": "continue", "notes": note, "next": nxt}

    done = {"verdict": "done", "notes": "scripted: done", "next": None}
    return {
        SLASH_LANE: [
            cont(slash_prompt(skill), "plan: the first prompt is a slash command"),
            cont(word_prompt("SECOND"), "review 1: a second turn in the same session"),
            done,
        ],
        PLAIN_LANE: [
            cont(word_prompt("PLAIN"), "plan: an ordinary first prompt"),
            cont(word_prompt("RESET"), "review 1: abandon the session", reset=True),
            cont(word_prompt("THIRD"), "review 2: a third turn (the lane compacts)"),
            done,
        ],
    }


# --- the scripted operator and the recording runner ---------------------------


@dataclass
class LaneTurn(Turn):
    """One managed turn: the spec ``loop.run_task`` built, the CLI's result, and two reads
    taken around the spawn."""

    #: binding.json as it was on disk when the loop spawned this turn. The loop saves the
    #: binding after each review, so this is the state the turn before left.
    binding_before: dict | None = None
    #: ``history.find_session(root uuid)`` right after the turn, where the loop itself
    #: looks the session up. Later turns of the lane can make another session the newest.
    found_after: history.SessionInfo | None = None

    @property
    def clean(self) -> bool:
        return self.result.exit_code == 0 and not self.result.timed_out


def binding_session(binding: dict | None) -> dict:
    """The root-cwd session of a binding.json, or an empty dict."""
    sessions = (binding or {}).get("sessions")
    found = sessions.get(ROOT_KEY) if isinstance(sessions, dict) else None
    return found if isinstance(found, dict) else {}


def binding_generations(binding: dict | None) -> list[dict]:
    gens = binding_session(binding).get("generations")
    return [g for g in gens if isinstance(g, dict)] if isinstance(gens, list) else []


def recording_runner(turns: list[LaneTurn], binding_path: Path):
    """The real spawn, wrapped only to record the spec the loop built and the result.

    ``spec`` is the ``SpawnSpec`` ``loop.run_task`` hands its managed runner: its prompt
    is passed to ``spawn.run_turn`` untouched and kept as it came.
    """

    def runner(provider: Provider, spec: SpawnSpec) -> TurnResult:
        before = read_json(binding_path)
        result = run_turn(provider, spec)
        root = binding_session(before).get("root_uuid")
        found = history.find_session(root, provider.history_provider) if root else None
        turn = LaneTurn(len(turns) + 1, provider, spec, result, before, found)
        turns.append(turn)
        print(
            f"   turn {turn.index}: exit {result.exit_code}, timed_out {result.timed_out}, "
            f"{result.duration_s:.1f}s, session id {result.native_session_id}",
            flush=True,
        )
        return result

    return runner


class ScriptedOperator:
    """The only scripted part: fixed verdicts, every prompt it was given kept.

    It stops the lane (``ask_human``) when the managed turn it is asked to review did not
    finish, so a failing CLI costs one call per lane, not the rest of the script.
    """

    def __init__(self, verdicts: list[dict], turns: list[LaneTurn]):
        self.verdicts = verdicts
        self.turns = turns
        self.calls: list[str] = []

    def __call__(self, prompt: str) -> str:
        n = len(self.calls)
        self.calls.append(prompt)
        note = "unexpected extra operator call"
        if self.turns and not self.turns[-1].clean:
            note = f"managed turn {self.turns[-1].index} did not finish; the script stops"
        elif n < len(self.verdicts):
            return json.dumps(self.verdicts[n])
        return json.dumps({"verdict": "ask_human", "notes": note, "next": None})


@dataclass
class LaneRun:
    """One lane: what ran, and what is on disk afterwards."""

    slug: str
    config: Config
    paths: TaskPaths
    turns: list[LaneTurn] = field(default_factory=list)
    operator_calls: list[str] = field(default_factory=list)
    result: TaskResult | None = None
    stderr: str = ""
    error: str | None = None  # run_task raised
    binding: dict | None = None

    def turn(self, n: int) -> LaneTurn | None:
        return self.turns[n - 1] if len(self.turns) >= n else None

    @property
    def root(self) -> str | None:
        root = binding_session(self.binding).get("root_uuid")
        return root if isinstance(root, str) and root else None

    @property
    def generations(self) -> list[dict]:
        return binding_generations(self.binding)

    def generation(self, n: int) -> dict | None:
        return next((g for g in self.generations if g.get("n") == n), None)

    def native_id(self, n: int) -> str | None:
        """The CLI's id of generation ``n``: binding.json's, else the id the turn reported.

        The slash lane has one generation, and in the plain lane turn ``n`` starts
        generation ``n``, so the same number names both.
        """
        gen, turn = self.generation(n), self.turn(n)
        native = gen.get("native_id") if gen else None
        if not native and turn is not None:
            native = turn.result.native_session_id
        return native if isinstance(native, str) and native else None


def run_lane(slug: str, base: Config, provider: Provider, verdicts: list[dict]) -> LaneRun:
    """One ``loop.run_task`` call over the real adapter and spawn, the operator scripted."""
    config = replace(base, compact_threshold_bytes=COMPACT_THRESHOLD[slug])
    paths = config.task_paths(slug)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text(GOAL, encoding="utf-8")
    lane = LaneRun(slug, config, paths)
    operator = ScriptedOperator(verdicts, lane.turns)
    buf = io.StringIO()
    try:
        with redirect_stderr(buf):
            lane.result = run_task(
                slug, config, provider, recording_runner(lane.turns, paths.binding), operator
            )
    except Exception:  # noqa: BLE001 - kept in the output; the checks then FAIL
        lane.error = traceback.format_exc()
    lane.stderr = buf.getvalue()
    lane.operator_calls = operator.calls
    lane.binding = read_json(paths.binding)
    return lane


# --- checks -------------------------------------------------------------------


@dataclass
class ECheck(Check):
    """A plan section 5.2 check, printed under its code (E1 to E9) instead of a number."""

    code: str = ""
    #: What a pass prints as: PASS, or ACCEPTED-LIMIT for E7 on claude.
    pass_label: str = PASS
    #: kiro's E2b: printed, never gates.
    recorded_only: bool = False

    @property
    def status(self) -> str:
        if self.recorded_only:
            return RECORDED
        return self.pass_label if self.passed else FAIL

    @property
    def ok(self) -> bool:
        return self.recorded_only or self.passed

    def render(self) -> list[str]:
        lines = [f"{self.status} {self.code}: {self.title}"]
        lines += [f"    {'ok  ' if ok else 'FAIL'} {text}" for ok, text in self.items]
        lines += [f"    note {text}" for text in self.notes]
        return lines


@dataclass
class Ctx:
    """Everything the checks read."""

    provider: Provider
    fixture: Fixture
    ws: Path
    slash: LaneRun
    plain: LaneRun

    @property
    def hp(self) -> str:
        return self.provider.history_provider

    @property
    def lanes(self) -> tuple[LaneRun, LaneRun]:
        return (self.slash, self.plain)

    def same_session(self, a: str | None, b: str | None) -> bool:
        """Two session ids name one stored session. Compared through ``history.store_id``:
        on kiro the binding holds ``sess_<uuid>`` and the store lists ``<uuid>``."""
        return bool(a) and bool(b) and history.store_id(self.hp, a) == history.store_id(self.hp, b)

    def stored_first_user(self, native_id: str | None) -> tuple[Path | None, str | None]:
        """The session file of ``native_id`` and the text of its first stored user event."""
        path = session_file(self.provider.name, native_id) if native_id else None
        if path is None:
            return None, None
        for event in read_events(path):
            text = user_text(self.provider.name, event)
            if text is not None:
                return path, text
        return path, None

    def rendered(self, native_id: str | None) -> str:
        """The stored session as the web pages render it (``history.load_sessions``)."""
        if not native_id:
            return ""
        key = f"{self.hp}:{history.store_id(self.hp, native_id)}"
        return history.load_sessions([key]).get(key, "")


def need_turn(c: ECheck, lane: LaneRun, n: int) -> LaneTurn | None:
    """Turn ``n`` of ``lane`` and its root uuid, or a FAIL item saying what is missing."""
    turn = lane.turn(n)
    if turn is None:
        c.expect(False, f"not read: {lane.slug} turn {n} did not run")
        return None
    if lane.root is None:
        c.expect(False, f"not read: {lane.slug}/binding.json names no root uuid")
        return None
    return turn


def no_resume(c: ECheck, turn: LaneTurn) -> None:
    flag = resume_flag(turn.provider)
    c.expect(
        turn.spec.resume_native_id is None and turn.resume_id is None,
        f"no resume id (SpawnSpec.resume_native_id {turn.spec.resume_native_id}, "
        f"argv {flag} {turn.resume_id})",
    )


def check_run(ctx: Ctx) -> ECheck:
    c = ECheck(0, "both lanes ended complete and every managed turn exited cleanly", code="RUN")
    for lane in ctx.lanes:
        r = lane.result
        c.expect(lane.error is None, f"{lane.slug}: run_task did not raise")
        c.expect(
            r is not None and r.status is TaskStatus.COMPLETE,
            f"{lane.slug}: status complete (got "
            f"{r.status.value + ', ' + repr(r.reason) if r else None})",
        )
        want = EXPECTED_TURNS[lane.slug]
        c.expect(
            len(lane.turns) == want,
            f"{lane.slug}: {want} managed turns ran (got {len(lane.turns)})",
        )
        for t in lane.turns:
            c.expect(
                t.clean,
                f"{lane.slug} turn {t.index}: exit 0, no timeout (exit {t.result.exit_code}, "
                f"timed_out {t.result.timed_out})",
            )
        c.note(
            f"{lane.slug}: compact_threshold_bytes={lane.config.compact_threshold_bytes}, "
            f"operator calls {len(lane.operator_calls)} (scripted)"
        )
    return c


def check_e1(ctx: Ctx) -> ECheck:
    c = ECheck(1, "slash turn 1: the spawned prompt is command, blank line, marker #1", code="E1")
    lane = ctx.slash
    turn = need_turn(c, lane, 1)
    if turn is None:
        return c
    want = f"{slash_prompt(ctx.fixture.name)}\n\n{marker.format_marker(lane.root, 1)}"
    c.expect(
        turn.spec.prompt == want,
        f"SpawnSpec.prompt == {want!r} (got {short(repr(turn.spec.prompt))})",
    )
    no_resume(c, turn)
    c.note(f"root uuid, read from {lane.slug}/binding.json: {lane.root}")
    return c


def check_e2a(ctx: Ctx) -> ECheck:
    c = ECheck(2, "slash turn 1: the skill body reached the model", code="E2a")
    turn = need_turn(c, ctx.slash, 1)
    if turn is None:
        return c
    token = f"{REPLY_PREFIX}{ctx.fixture.nonce}"
    reply = turn.reply.strip()
    c.expect(token in reply, f"the reply holds {token} (reply: {short(repr(reply))})")
    exact = reply == ctx.fixture.expected_reply
    c.note(f"the reply is exactly {ctx.fixture.expected_reply!r}: {exact}")
    listed = advertised(ctx.provider.name, turn.result.stdout, ctx.fixture.name)
    c.note(f"the skill is in the command list the CLI printed on this turn: {listed}")
    return c


def check_e2b(ctx: Ctx) -> ECheck:
    claude = ctx.provider.name == "claude"
    title = "slash turn 1: the CLI dispatched the command"
    if not claude:
        title = "slash turn 1: how the skill was started (kiro-cli never dispatches)"
    c = ECheck(3, title, code="E2b", recorded_only=not claude)
    native = ctx.slash.native_id(1)
    path = session_file(ctx.provider.name, native) if native else None
    if path is None:
        text = f"not read: no session file found for session id {native}"
        c.expect(False, text) if claude else c.note(text)
        return c
    route = (claude_route if claude else kiro_route)(read_events(path), ctx.fixture.name)
    detail = f". {route.detail}" if route.detail else ""
    if claude:
        c.expect(
            route.label == "cli-dispatched",
            f"claude_route is cli-dispatched (got {route.label}{detail}); a model-loaded "
            "skill is a FAIL here",
        )
    else:
        c.note(f"kiro_route: {route.label}{detail}")
    return c


def check_e3(ctx: Ctx) -> ECheck:
    c = ECheck(4, "slash turn 1: binding.json holds the id the CLI reported", code="E3")
    lane = ctx.slash
    turn = need_turn(c, lane, 1)
    if turn is None:
        return c
    reported = turn.result.native_session_id
    c.expect(reported, f"turn 1 reported a session id ({reported})")
    gen = lane.generation(1) or {}
    c.expect(
        reported and gen.get("native_id") == reported,
        f"binding.json session '.' generation 1 has that id (got {gen.get('native_id')})",
    )
    size = gen.get("transcript_bytes")
    c.expect(isinstance(size, int) and size > 0, f"its transcript_bytes is above 0 (got {size})")
    b = observe_b(ctx.hp, lane.root, reported)
    c.expect(b.b1, f"history.find_session(root uuid) returns that session: {b.detail}")
    return c


def check_e4(ctx: Ctx) -> ECheck:
    c = ECheck(5, "slash turn 2: resumes the session, unmarked prompt, reply SECOND", code="E4")
    lane = ctx.slash
    first, turn = lane.turn(1), need_turn(c, lane, 2)
    if turn is None or first is None:
        return c
    reported = first.result.native_session_id
    flag = resume_flag(turn.provider)
    c.expect(
        reported and turn.resume_id == reported,
        f"the argv resumes the id turn 1 reported: {flag} {turn.resume_id} (turn 1: {reported})",
    )
    want = word_prompt("SECOND")
    c.expect(
        turn.spec.prompt == want,
        f"SpawnSpec.prompt == {want!r} (got {short(repr(turn.spec.prompt))})",
    )
    reply = turn.reply.strip()
    c.expect(reply == "SECOND", f"the reply is SECOND (got {short(repr(reply))})")
    return c


def check_e5(ctx: Ctx) -> ECheck:
    c = ECheck(6, "slash: chat search lists the session as this lane's backseat task", code="E5")
    lane = ctx.slash
    root, native = lane.root, lane.native_id(1)
    if root is None or native is None:
        c.expect(False, f"not read: root uuid {root}, session id {native}")
        return c
    rows = chat_search.search_all_sessions(root, limit=50)
    row = next((r for r in rows if ctx.same_session(r.native_id, native)), None)
    c.expect(
        row is not None,
        f"search_all_sessions(root uuid) returns the stored session {native} "
        f"(rows: {[r.key for r in rows]})",
    )
    if row is not None:
        c.expect(
            row.classification == "backseat task",
            f"its classification is 'backseat task' (got {row.classification!r})",
        )
        c.expect(row.marker_id == root, f"its marker_id is the root uuid (got {row.marker_id!r})")
    found = chat_search._lane_index(str(ctx.ws)).get(root)
    c.expect(
        found == lane.paths.root,
        f"_lane_index(workspace) maps the root uuid to the lane directory (got {found})",
    )
    return c


def check_e6(ctx: Ctx) -> ECheck:
    c = ECheck(7, "plain turn 1: prompt, blank line, marker #1; stored as sent", code="E6")
    lane = ctx.plain
    turn = need_turn(c, lane, 1)
    if turn is None:
        return c
    prompt = word_prompt("PLAIN")
    want = f"{prompt}\n\n{marker.format_marker(lane.root, 1)}"
    c.expect(
        turn.spec.prompt == want,
        f"SpawnSpec.prompt == {want!r} (got {short(repr(turn.spec.prompt))})",
    )
    native = lane.native_id(1)
    _, stored = ctx.stored_first_user(native)
    c.expect(
        stored == want,
        f"the stored first user message's content equals it (got {short(repr(stored))})",
    )
    reply = turn.reply.strip()
    c.expect(reply == "PLAIN", f"the reply is PLAIN (got {short(repr(reply))})")
    excerpt = observe_b_text(ctx.rendered(native), lane.root, 1).excerpt
    c.expect(excerpt == prompt, f"the web excerpt is {prompt!r} (got {excerpt!r})")
    return c


def check_e7(ctx: Ctx) -> ECheck:
    claude = ctx.provider.name == "claude"
    c = ECheck(8, "slash: the web excerpt of the session", code="E7")
    lane = ctx.slash
    root, native = lane.root, lane.native_id(1)
    text = ctx.rendered(native)
    if root is None or not text:
        c.expect(False, f"not read: root uuid {root}, no rendered session for id {native}")
        return c
    command = slash_prompt(ctx.fixture.name)
    shown = observe_b_text(text, root, 1)
    uncapped = chat_search._prompt_excerpt(text, limit=len(text) + 1)
    path, stored = ctx.stored_first_user(native)
    if claude:
        # A dispatched command is stored as the three-tag wrapper with the marker inside
        # <command-args>, so the excerpt shows the wrapper: the accepted limit. A stored
        # message that is the prompt as sent means the CLI did not dispatch the command.
        c.pass_label = ACCEPTED_LIMIT
        wrapped = bool(stored) and stored.lstrip().startswith("<command-message>")
        c.expect(
            wrapped and f"<command-name>/{ctx.fixture.name}</command-name>" in stored,
            "the stored first user message is the command wrapper (got "
            f"{short(repr(stored), 300)}); a prompt stored as sent is a FAIL here",
        )
        c.note(f"the excerpt the page shows: {shown.excerpt!r}")
        c.note(f"with its cap lifted the excerpt holds <meta>: {not shown.b4}")
    else:
        c.expect(
            uncapped == command,
            f"the excerpt with its cap lifted is {command!r} (got {short(repr(uncapped))})",
        )
        c.expect(shown.b4, f"it holds no <meta> (holds one: {not shown.b4})")
    raw = raw_user_line(ctx.provider.name, path, root) if path else None
    c.note(f"stored first user message, raw line: {short(raw, 3000) if raw else None}")
    return c


def check_e8(ctx: Ctx) -> ECheck:
    c = ECheck(9, "plain turn 2: reset, marker #2, a new session the marker finds", code="E8")
    lane = ctx.plain
    turn = need_turn(c, lane, 2)
    if turn is None:
        return c
    no_resume(c, turn)
    want = f"{word_prompt('RESET')}\n\n{marker.format_marker(lane.root, 2)}"
    c.expect(
        turn.spec.prompt == want,
        f"SpawnSpec.prompt == {want!r} (got {short(repr(turn.spec.prompt))})",
    )
    reply = turn.reply.strip()
    c.expect(reply == "RESET", f"the reply is RESET (got {short(repr(reply))})")
    # binding.json as turn 2's review left it: read when turn 3 was spawned, or the final
    # file when the lane ended before that.
    third = lane.turn(3)
    gens = binding_generations(third.binding_before) if third else lane.generations
    ids = [g.get("native_id") for g in gens]
    c.expect(
        [g.get("n") for g in gens] == [1, 2] and all(ids) and ids[0] != ids[1],
        f"binding.json after turn 2 has generations [1, 2] with different ids "
        f"(got {[(g.get('n'), g.get('native_id')) for g in gens]})",
    )
    second = ids[1] if len(ids) > 1 else None
    found = turn.found_after
    c.expect(
        found is not None and ctx.same_session(found.native_id, second),
        f"history.find_session(root uuid) right after turn 2 returns generation 2's id "
        f"(found {found.key if found else None}, generation 2 {second})",
    )
    return c


def check_e9(ctx: Ctx) -> ECheck:
    c = ECheck(10, "plain turn 3: compaction, marker #3 last and read back", code="E9")
    lane = ctx.plain
    turn = need_turn(c, lane, 3)
    if turn is None:
        return c
    prompt, third = turn.spec.prompt, word_prompt("THIRD")
    if turn.spec.resume_native_id is not None and COMPACT_HEADER not in prompt:
        # The loop resumed instead of compacting: the fork came back empty (its notice is
        # printed below), or the size of the session was never read from the store.
        c.expect(
            False,
            "not read: turn 3 resumed instead of compacting (resume id "
            f"{turn.spec.resume_native_id}, prompt {short(repr(prompt), 200)})",
        )
        for ln in lane.stderr.splitlines():
            if "[warn]" in ln:
                c.note(f"loop notice: {ln.strip()}")
        return c
    no_resume(c, turn)
    c.expect(
        prompt.startswith(COMPACT_HEADER),
        f"SpawnSpec.prompt starts with {COMPACT_HEADER!r} (starts {prompt[:60]!r})",
    )
    final = marker.format_marker(lane.root, 3)
    tail = f"{third}\n\n{final}"
    c.expect(
        prompt.endswith(tail),
        f"SpawnSpec.prompt ends with {tail!r} (ends {prompt[-len(tail) - 20:]!r})",
    )
    older = marker.format_marker(lane.root, 2)
    c.expect(
        older in prompt[: -len(final)],
        f"the fork quotes the older marker {older!r} ahead of it",
    )
    reply = turn.reply.strip()
    c.expect(reply == "THIRD", f"the reply is THIRD (got {short(repr(reply))})")
    ns = [g.get("n") for g in lane.generations]
    c.expect(ns == [1, 2, 3], f"binding.json has generations [1, 2, 3] (got {ns})")
    b = observe_b(ctx.hp, lane.root, turn.result.native_session_id, 3)
    c.expect(b.b1, f"history.find_session(root uuid) returns turn 3's session: {b.detail}")
    if b.text is None:
        c.expect(False, "not read: no stored session to classify")
        return c
    c.expect(b.text.b3, f"classify_session = {b.text.classification!r}")
    c.expect(
        b.text.b2,
        f"parse_marker(stored first user message) = {b.text.parsed_marker} "
        f"(want {(lane.root, 3)})",
    )
    c.note(f"turn 3 prompt is {len(prompt)} chars")
    return c


CHECKS = (
    ("RUN", check_run),
    ("E1", check_e1),
    ("E2a", check_e2a),
    ("E2b", check_e2b),
    ("E3", check_e3),
    ("E4", check_e4),
    ("E5", check_e5),
    ("E6", check_e6),
    ("E7", check_e7),
    ("E8", check_e8),
    ("E9", check_e9),
)


def run_checks(ctx: Ctx) -> list[ECheck]:
    """Every check, each in its own try: one that raises is a FAIL, not a lost run."""
    out = []
    for code, fn in CHECKS:
        try:
            out.append(fn(ctx))
        except Exception:  # noqa: BLE001 - reported as that check's FAIL
            c = ECheck(len(out), "the check raised", code=code)
            c.expect(False, f"raised:\n{traceback.format_exc()}")
            out.append(c)
    return out


# --- output -------------------------------------------------------------------


def head_tail(text: str, head: int = 600, tail: int = 300) -> str:
    """``repr(text)``, or its two ends when long: a compaction prompt's marker is at the end."""
    if len(text) <= head + tail:
        return repr(text)
    return f"{text[:head]!r} ... [{len(text) - head - tail} chars cut] ... {text[-tail:]!r}"


def render_lane(lane: LaneRun) -> list[str]:
    """The lane's printed block: how it ended, then argv, stdin, exit and reply per turn."""
    r = lane.result
    ended = "run_task did not return"
    if r is not None:
        ended = f"{r.status.value} after {r.iterations} managed turns ({r.reason or 'no reason'})"
    threshold = lane.config.compact_threshold_bytes
    out = [f"== lane {lane.slug} (compact_threshold_bytes={threshold}): {ended}"]
    for t in lane.turns:
        res = t.result
        out.append(f"turn {t.index} argv  : {json.dumps(t.argv)}")
        out.append(f"turn {t.index} stdin : {head_tail(t.spec.prompt)}")
        out.append(
            f"turn {t.index} exit  : {res.exit_code}, timed_out {res.timed_out}, "
            f"{res.duration_s:.1f}s, session id {res.native_session_id}"
        )
        out.append(f"turn {t.index} reply : {short(repr(t.reply))}")
    out.append(f"root uuid : {lane.root}")
    gens = [(g.get("n"), g.get("native_id")) for g in lane.generations]
    out.append(f"binding.json generations : {gens}")
    out += [f"loop stderr: {ln.strip()}" for ln in lane.stderr.splitlines() if "[warn]" in ln]
    if lane.error:
        out.append("run_task RAISED:\n" + lane.error)
    return out


def sessions_left(ctx: Ctx) -> list[str]:
    """One line per provider session this run left in the CLI's store, for the cleanup.

    Every id binding.json names and every id a turn reported. claude: the session file.
    kiro: the session directory, which holds ``messages.jsonl`` and its siblings. The last
    lines name the store directory the CLI made for the throwaway workspace.
    """
    out: list[str] = []
    seen: set[str] = set()
    buckets: list[Path] = []
    for lane in ctx.lanes:
        ids = [(g.get("native_id"), f"generation {g.get('n')}") for g in lane.generations]
        ids += [(t.result.native_session_id, f"turn {t.index}") for t in lane.turns]
        for native, label in ids:
            if not isinstance(native, str) or not native:
                continue
            store = history.store_id(ctx.hp, native)
            if store in seen:
                continue
            seen.add(store)
            path = session_file(ctx.provider.name, native)
            if path is None:
                out.append(f"(no file found for session id {native})  [{lane.slug}, {label}]")
                continue
            left = path if ctx.provider.name == "claude" else path.parent
            out.append(f"{left}  [{lane.slug}, {label}]")
            if left.parent not in buckets:
                buckets.append(left.parent)
    out += [f"{b}  [the store directory that holds them]" for b in buckets]
    return out


def capture_lane(capture: Capture, lane: LaneRun) -> None:
    """The raw capture of one lane: each turn's full stdin, stdout and stderr, each
    operator prompt, the loop's stderr, binding.json, then the printed block."""
    for t in lane.turns:
        label = f"{lane.slug} turn {t.index}"
        capture.add(f"{label} STDIN", t.spec.prompt + "\n[end of stdin]")
        capture.add(f"{label} STDOUT", clip(t.result.stdout))
        capture.add(f"{label} STDERR", t.result.stderr or "(empty)")
    for i, prompt in enumerate(lane.operator_calls, 1):
        capture.add(f"{lane.slug} OPERATOR CALL {i} PROMPT", clip(prompt))
    capture.add(f"{lane.slug} RUN_TASK STDERR", lane.stderr or "(empty)")
    capture.add(f"{lane.slug} BINDING.JSON", json.dumps(lane.binding, indent=2))
    capture.add(f"{lane.slug}", "\n".join(render_lane(lane)))


def lane_summary(lane: LaneRun) -> dict:
    r = lane.result
    return {
        "status": r.status.value if r else None,
        "reason": r.reason if r else None,
        "compact_threshold_bytes": lane.config.compact_threshold_bytes,
        "root_uuid": lane.root,
        "generations": [
            {"n": g.get("n"), "native_id": g.get("native_id")} for g in lane.generations
        ],
        "turns": [
            {
                "index": t.index,
                "exit_code": t.result.exit_code,
                "timed_out": t.result.timed_out,
                "native_session_id": t.result.native_session_id,
                "resume_native_id": t.spec.resume_native_id,
                "reply": t.reply.strip(),
            }
            for t in lane.turns
        ],
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Live end-to-end check: a managed lane whose first prompt is a slash command."
    )
    parser.add_argument("--provider", choices=PROVIDERS, default="claude")
    parser.add_argument("--agent", default=None, help="agent for the managed turns")
    parser.add_argument("--model", default=None, help="model for the managed turns")
    parser.add_argument("--timeout", type=int, default=600, help="seconds per turn (default 600)")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"where e2e-raw-<provider>.txt and e2e-results-<provider>.json go "
        f"(default: {DEFAULT_OUT_DIR})",
    )
    args = parser.parse_args(argv[1:])

    provider = get_provider(args.provider)
    executable = provider.build_command(SpawnSpec(prompt="", cwd=Path.cwd()))[0]
    if missing_executable(args.provider) is not None:
        print(f"{executable} is not on PATH; nothing was run", file=sys.stderr)
        return 2

    version = cli_version(executable)
    ws = Path(tempfile.mkdtemp(prefix="slash-e2e-")).resolve()
    fixture = Fixture(args.provider, SKILL_PREFIX + secrets.token_hex(4), secrets.token_hex(8), ws)
    # Config is built here, not loaded: no layer of ~/.backseat/config.toml is read.
    base = replace(
        Config(workspace_root=ws),
        provider=args.provider,
        agent=args.agent,
        model=args.model,
        turn_timeout_s=args.timeout,
    )
    verdicts = build_verdicts(fixture.name)
    capture = Capture()
    print(f"provider / CLI version : {args.provider} / {version}")
    print(f"agent / model          : {args.agent} / {args.model}")
    print(f"throwaway workspace    : {ws}  (deleted at the end)")
    print(f"skill / nonce          : {fixture.name} / {fixture.nonce}")
    capture.add(
        "SETUP",
        f"cli: {executable} {version}\nworkspace: {ws}\nskill: {fixture.name}\n"
        f"nonce: {fixture.nonce}\nagent: {args.agent}\nmodel: {args.model}",
    )

    lanes: dict[str, LaneRun] = {}
    checks: list[ECheck] = []
    left: list[str] = []
    run_error: str | None = None
    try:
        fixture.install_workspace()
        for slug in (SLASH_LANE, PLAIN_LANE):
            print(
                f"\n-- lane {slug}: running, compact_threshold_bytes={COMPACT_THRESHOLD[slug]} "
                "(each managed turn is a real provider call) --",
                flush=True,
            )
            lanes[slug] = run_lane(slug, base, provider, verdicts[slug])
            print("\n".join([""] + render_lane(lanes[slug])), flush=True)
            capture_lane(capture, lanes[slug])
        ctx = Ctx(provider, fixture, ws, lanes[SLASH_LANE], lanes[PLAIN_LANE])
        # Before the workspace goes: E5 reads the lane directories.
        checks = run_checks(ctx)
        left = sessions_left(ctx)
    except Exception:  # noqa: BLE001 - kept in the output; the exit code is then 1
        run_error = traceback.format_exc()
        print("DRIVER RAISED:\n" + run_error)
    finally:
        fixture.cleanup()

    rendered = [ln for c in checks for ln in c.render()]
    statuses = "  ".join(f"{c.code} {c.status}" for c in checks) or "(no check ran)"
    failed = [c.code for c in checks if not c.ok]
    code = 0 if checks and not failed and run_error is None else 1
    print("\n== checks ==")
    print("\n".join(rendered))
    print("\n== summary ==")
    print(statuses)
    print(f"failed: {', '.join(failed) if failed else 'none'}")
    print("\nprovider sessions left in the CLI's store (delete at your choice):")
    print("\n".join(f"  {ln}" for ln in left) or "  (none found)")
    print(f"workspace {ws} deleted: {not ws.exists()}")

    capture.add("CHECKS", "\n".join(rendered) or "(no check ran)")
    capture.add("SUMMARY", f"{statuses}\nexit code: {code}")
    capture.add("SESSIONS LEFT", "\n".join(left) or "(none found)")
    if run_error:
        capture.add("DRIVER ERROR", run_error)
    results = {
        "provider": args.provider,
        "cli_version": version,
        "agent": args.agent,
        "model": args.model,
        "skill": fixture.name,
        "nonce": fixture.nonce,
        "lanes": {slug: lane_summary(lane) for slug, lane in lanes.items()},
        "checks": {
            c.code: {"status": c.status, "title": c.title, "items": c.items, "notes": c.notes}
            for c in checks
        },
        "sessions_left": left,
        "exit_code": code,
    }
    raw_path = args.out_dir / f"e2e-raw-{args.provider}.txt"
    json_path = args.out_dir / f"e2e-results-{args.provider}.json"
    capture.write(raw_path)
    json_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"raw capture written to : {raw_path}")
    print(f"results written to     : {json_path}")
    print(f"exit code              : {code}")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
