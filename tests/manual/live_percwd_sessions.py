"""Live demo: a pass through two package cwds, one managed session per cwd.

Drives the **real** ``loop.run_task`` over the **real** provider adapter
(``--provider``, claude by default) and the **real** ``spawn.run_turn``, so all
four managed turns are actual CLI processes. The only scripted part is the
operator: a function that answers each call with a fixed verdict (``next``
objects carrying a prompt and, for three of them, a cwd) and keeps every prompt
it was given.

The run happens in a throwaway temp workspace (``tempfile.mkdtemp``), never in
the repo it is invoked from, with the real ``HOME``: the CLI's login and its
session store live there. The workspace holds ``src/PkgA`` and ``src/PkgB``,
each with a ``WHOAMI`` file, and the lane ``.backseat/tasks/live-percwd``.

Turns (two ``run_task`` calls)::

    run 1  plan      -> turn 1 in src/PkgA  (remember token T, write probe.md
                        under the ROOT's task docs from the package cwd)
           review 1  -> turn 2 in src/PkgB  (a different session: no T)
           review 2  -> turn 3 in src/PkgA  (resumed: knows T)
           review 3  -> max_iterations=3 ends run 1 with a prompt queued
    run 2  plan      -> turn 4 in src/PkgA  (no cwd in the verdict: stay in
                        the current cwd; the session is compacted, compact_threshold_bytes=1)
           review 4  -> done

Checks (each printed as PASS or FAIL; the exit code is 1 on any FAIL, 2 when
the provider's CLI is not on PATH):

  1 docs written from a package cwd     5 operator reviews the session that ran
  2 spawn cwd and resume per turn       6 compaction input from a package cwd
  3 sessions are separate, resume real  7 ledger cwd and next.cwd
  4 binding.json after run 2            8 registry identical before and after
                                        9 chat search finds both sessions' ids

Check 9 needs the temp workspace registered for its second half (a package-cwd
chat resolves to its lane only through a registered ancestor), so the script
registers it and removes it again in a ``finally``. It does that only when the
lane ended ``complete``: the installed daemon adopts a registered workspace and
runs any lane that is ``continue``. It never signals, restarts or reinstalls
the daemon.

    uv run python tests/manual/live_percwd_sessions.py [--provider P] [--agent A] [raw]

Costs four real turns on the operator's own account. The temp workspace is left
in place for inspection; the CLI keeps its sessions under that path.
"""

from __future__ import annotations

import argparse
import io
import json
import secrets
import shutil
import sqlite3
import sys
import tempfile
import traceback
from contextlib import redirect_stderr
from dataclasses import dataclass, field, replace
from pathlib import Path

from backseat_harness import db, marker, storage
from backseat_harness.config import Config, TaskPaths
from backseat_harness.loop import run_task
from backseat_harness.models import TaskResult, TaskStatus
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import Provider, SpawnSpec, TurnResult
from backseat_harness.spawn import resolve_argv, run_turn
from backseat_harness.web.services import chat_search

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW = (
    REPO_ROOT
    / ".backseat"
    / "tasks"
    / "goals-file-template-per-cwd-sessions"
    / "docs"
    / "10-percwd-live-raw.txt"
)

SLUG = "live-percwd"
PKG_A = "src/PkgA"
PKG_B = "src/PkgB"
ROOT_KEY = "."
PROBE_REL = f".backseat/tasks/{SLUG}/docs/probe.md"
#: The same file as the managed agent in a package cwd has to write it.
PROBE_FROM_PKG = f"../../{PROBE_REL}"

#: A phrase only turn 2's prompt holds, so a session's chat can be told apart.
P2_PHRASE = "Per-cwd live check, turn 2"
COMPACT_HEADER = "## Prior session (compacted"


def build_prompts(token: str) -> dict[str, str]:
    """The four managed prompts. Only P1 holds the token."""
    return {
        "P1": (
            f"Per-cwd live check, turn 1. Remember this token for the rest of this "
            f"conversation: {token}. Then write the file {PROBE_FROM_PKG} (a path "
            "relative to your working directory) with exactly two lines: the token "
            "on the first line and the content of ./WHOAMI on the second. Reply "
            "with your working directory and nothing else."
        ),
        "P2": (
            f"{P2_PHRASE}. Read ./WHOAMI and do not read or search any other file. "
            "Reply with three things: the content of ./WHOAMI, your working "
            "directory, and any token you were given earlier in this conversation "
            "(write NONE if there is no such token)."
        ),
        "P3": (
            "Per-cwd live check, turn 3. Do not read or write any file. Reply with "
            "the token you were given earlier in this conversation and your "
            "working directory."
        ),
        "P4": (
            "Per-cwd live check, turn 4. Do not read or write any file. Reply with "
            "the token you were given earlier in this conversation and your "
            "working directory."
        ),
    }


def build_verdicts(prompts: dict[str, str]) -> list[dict]:
    """The six operator answers, in call order across both runs."""

    def cont(prompt: str, cwd: str | None = None, note: str = "") -> dict:
        nxt: dict = {"prompt": prompt}
        if cwd is not None:
            nxt["cwd"] = cwd
        return {"verdict": "continue", "notes": note, "next": nxt}

    return [
        cont(prompts["P1"], PKG_A, "run 1 plan: first turn in PkgA"),
        cont(prompts["P2"], PKG_B, "review 1: second turn in PkgB"),
        cont(prompts["P3"], PKG_A, "review 2: back to PkgA"),
        cont(prompts["P4"], None, "review 3: queue P4, no cwd; run 1 ends at its cap"),
        cont(prompts["P4"], None, "run 2 plan: P4 with no cwd (stays in PkgA)"),
        {"verdict": "done", "notes": "review 4: done", "next": None},
    ]


def resume_flag(provider: Provider) -> str:
    """The flag the provider puts before a resumed id (``--resume``, ``--resume-id``...).

    Read from the adapter's own ``build_command``: the token before a probe id, so
    no flag is written here as a literal.
    """
    probe = "RESUME-PROBE-ID"
    spec = SpawnSpec(prompt="", cwd=Path.cwd(), resume_native_id=probe)
    argv = provider.build_command(spec)
    return argv[argv.index(probe) - 1]


@dataclass
class Turn:
    """One managed turn: the spec the loop built, and what the CLI returned."""

    index: int
    provider: Provider
    spec: SpawnSpec
    result: TurnResult

    @property
    def argv(self) -> list[str]:
        # Rebuilt by the real provider from the spec the loop built, so this is
        # the command line that was actually exec'd.
        return resolve_argv(self.provider.build_command(self.spec))

    @property
    def resume_id(self) -> str | None:
        argv, flag = self.argv, resume_flag(self.provider)
        return argv[argv.index(flag) + 1] if flag in argv else None

    @property
    def marker(self) -> tuple[str, int] | None:
        return marker.parse_marker(self.spec.prompt)

    @property
    def reply(self) -> str:
        return self.provider.extract_text(self.result.stdout)


@dataclass
class OperatorCall:
    """One operator call: the prompt and what was on disk while it ran."""

    index: int
    prompt: str
    transcript: str | None  # transcript.md as the operator would read it
    probe: str | None  # docs/probe.md at that moment


class ScriptedOperator:
    """The only scripted part: fixed verdicts, every prompt and disk view kept."""

    def __init__(self, paths: TaskPaths, verdicts: list[dict]):
        self.paths = paths
        self.verdicts = verdicts
        self.calls: list[OperatorCall] = []

    def __call__(self, prompt: str) -> str:
        n = len(self.calls)
        transcript, probe = self.paths.transcript, self.paths.docs / "probe.md"
        self.calls.append(
            OperatorCall(
                index=n + 1,
                prompt=prompt,
                transcript=(
                    transcript.read_text(encoding="utf-8") if transcript.exists() else None
                ),
                probe=probe.read_text(encoding="utf-8") if probe.exists() else None,
            )
        )
        if n < len(self.verdicts):
            return json.dumps(self.verdicts[n])
        return json.dumps(
            {"verdict": "ask_human", "notes": "unexpected extra operator call", "next": None}
        )


def recording_runner(turns: list[Turn]):
    """The real spawn, wrapped only to record the spec and the result."""

    def runner(provider: Provider, spec: SpawnSpec) -> TurnResult:
        result = run_turn(provider, spec)
        turns.append(Turn(len(turns) + 1, provider, spec, result))
        return result

    return runner


# --- checks ---------------------------------------------------------------


@dataclass
class Check:
    """One numbered check: every item must hold for a PASS. Notes never gate."""

    number: int
    title: str
    items: list[tuple[bool, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def expect(self, ok: object, text: str) -> bool:
        self.items.append((bool(ok), text))
        return bool(ok)

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def passed(self) -> bool:
        # An empty check proves nothing, so it cannot pass.
        return bool(self.items) and all(ok for ok, _ in self.items)

    def render(self) -> list[str]:
        head = f"{'PASS' if self.passed else 'FAIL'} check {self.number}: {self.title}"
        lines = [head]
        lines += [f"    {'ok  ' if ok else 'FAIL'} {text}" for ok, text in self.items]
        lines += [f"    note {text}" for text in self.notes]
        return lines


@dataclass
class Ctx:
    """Everything the checks read: what ran, and what is on disk afterwards."""

    ws: Path
    paths: TaskPaths
    token: str
    prompts: dict[str, str]
    turns: list[Turn]
    calls: list[OperatorCall]
    results: list[TaskResult]
    probe_before: bool
    binding: dict | None
    ledger: list[dict]

    def turn(self, n: int) -> Turn | None:
        return self.turns[n - 1] if len(self.turns) >= n else None

    def call(self, n: int) -> OperatorCall | None:
        return self.calls[n - 1] if len(self.calls) >= n else None

    def session(self, key: str) -> dict | None:
        sessions = (self.binding or {}).get("sessions")
        found = sessions.get(key) if isinstance(sessions, dict) else None
        return found if isinstance(found, dict) else None

    def uuid(self, key: str) -> str | None:
        session = self.session(key)
        return session.get("root_uuid") if session else None

    def generations(self, key: str) -> list[dict]:
        session = self.session(key)
        gens = session.get("generations") if session else None
        return [g for g in gens if isinstance(g, dict)] if isinstance(gens, list) else []


def same_dir(a: object, b: object) -> bool:
    try:
        return Path(str(a)).resolve() == Path(str(b)).resolve()
    except OSError:
        return False


def managed_section(prompt: str) -> str | None:
    """The operator prompt's managed-session section: heading through the chat.

    It ends at the next fixed heading the template writes after the chat. A
    plain ``## `` is not used: the chat itself can hold markdown headings.
    """
    start = prompt.find("## Managed session so far")
    if start < 0:
        return None
    ends = [
        i
        for h in (
            "\n## Full session transcript",
            "\n## Verification commands",
            "\n## Model slots",
            "\n## Your task",
        )
        if (i := prompt.find(h, start)) >= 0
    ]
    return prompt[start : min(ends) if ends else len(prompt)]


def heading(prompt: str, prefix: str) -> str:
    return next((ln for ln in prompt.splitlines() if ln.startswith(prefix)), "")


def check_docs_from_package_cwd(ctx: Ctx) -> Check:
    c = Check(1, "the docs write from a package cwd (probe.md under the root's task docs)")
    c.expect(not ctx.probe_before, "probe.md did not exist before run 1")
    plan = ctx.call(1)
    c.expect(
        plan is not None and plan.probe is None,
        "probe.md absent in the plan call, just before turn 1",
    )
    review1 = ctx.call(2)
    c.expect(
        review1 is not None and review1.probe is not None,
        "probe.md exists in review 1, right after turn 1",
    )
    text = review1.probe if review1 and review1.probe else ""
    c.expect(ctx.token in text, f"probe.md holds the token {ctx.token}")
    c.expect("PkgA" in text, "probe.md holds PkgA (the content of PkgA's WHOAMI)")
    t1 = ctx.turn(1)
    c.expect(
        t1 is not None and same_dir(t1.spec.cwd, ctx.ws / PKG_A),
        f"turn 1 SpawnSpec.cwd is <tmp>/{PKG_A} (got {t1.spec.cwd if t1 else None})",
    )
    c.note(f"probe.md on disk now: {(ctx.ws / PROBE_REL).exists()} at {ctx.ws / PROBE_REL}")
    return c


#: The managed provider for this run; main() sets it from ``--provider``.
PROVIDER = "claude"


def check_spawn_cwd_and_resume(ctx: Ctx) -> Check:
    c = Check(2, "spawn cwd and resume, from each recorded spec and argv")
    uuid_a, uuid_b = ctx.uuid(PKG_A), ctx.uuid(PKG_B)
    c.expect(uuid_a and uuid_b and uuid_a != uuid_b, "the two sessions have different root UUIDs")
    t1 = ctx.turn(1)
    first_id = t1.result.native_session_id if t1 else None
    c.expect(first_id, f"turn 1 reported a {PROVIDER} session id ({first_id})")
    expected = {
        1: (PKG_A, None, (uuid_a, 1)),
        2: (PKG_B, None, (uuid_b, 1)),
        3: (PKG_A, first_id, None),
        4: (PKG_A, None, (uuid_a, 2)),
    }
    for n, (key, resume, mark) in expected.items():
        t = ctx.turn(n)
        if t is None:
            c.expect(False, f"turn {n} ran")
            continue
        c.expect(t.result.exit_code == 0 and not t.result.timed_out, f"turn {n} exit 0, no timeout")
        c.expect(
            same_dir(t.spec.cwd, ctx.ws / key),
            f"turn {n} cwd is <tmp>/{key} (got {t.spec.cwd})",
        )
        c.expect(
            t.resume_id == resume,
            f"turn {n} {resume_flag(t.provider)} is "
            f"{'the id turn 1 reported' if resume else 'absent'} "
            f"(argv: {t.resume_id})",
        )
        c.expect(
            t.marker == mark,
            f"turn {n} marker is {mark if mark else 'absent'} (got {t.marker})",
        )
    t3 = ctx.turn(3)
    if t3 is not None:
        c.note(f"turn 3 reported session id {t3.result.native_session_id} (turn 1: {first_id})")
    return c


def check_sessions_separate(ctx: Ctx) -> Check:
    c = Check(3, "the sessions are separate, and the resume is real")
    t2, t3 = ctx.turn(2), ctx.turn(3)
    c.expect(t3 is not None and ctx.token in t3.reply, "turn 3's reply holds the token")
    c.expect(
        t2 is not None and bool(t2.reply.strip()) and ctx.token not in t2.reply,
        "turn 2's reply is non-empty and lacks the token",
    )
    for n in (1, 2, 3, 4):
        t = ctx.turn(n)
        c.note(f"turn {n} reply: {(t.reply if t else '(no turn)').strip()[:200]!r}")
    return c


def check_binding(ctx: Ctx) -> Check:
    c = Check(4, "binding.json after run 2")
    b = ctx.binding
    c.expect(isinstance(b, dict) and b.get("v") == 3, 'binding.json has "v": 3')
    sessions = (b or {}).get("sessions")
    keys = sorted(sessions) if isinstance(sessions, dict) else []
    c.expect(keys == [PKG_A, PKG_B], f"sessions are exactly {[PKG_A, PKG_B]} (got {keys})")
    c.expect(ROOT_KEY not in keys, "no '.' session")
    c.expect(
        [g.get("n") for g in ctx.generations(PKG_A)] == [1, 2],
        f"PkgA has generations [1, 2] (got {[g.get('n') for g in ctx.generations(PKG_A)]})",
    )
    c.expect(
        [g.get("n") for g in ctx.generations(PKG_B)] == [1],
        f"PkgB has generation [1] (got {[g.get('n') for g in ctx.generations(PKG_B)]})",
    )
    for key in (PKG_A, PKG_B):
        for g in ctx.generations(key):
            native = g.get("native_id")
            c.expect(
                isinstance(native, str) and native and g.get("provider") == PROVIDER,
                f"{key} gen {g.get('n')} has a {PROVIDER} session id ({native})",
            )
    current = (b or {}).get("current")
    c.expect(current == PKG_A, f"current is {PKG_A} (got {current})")
    root = ctx.session(ROOT_KEY)
    if root is not None:
        gens = len(ctx.generations(ROOT_KEY))
        c.note(
            f"the '.' session holds {gens} generations and last_iteration "
            f"{root.get('last_iteration')}"
        )
    return c


def check_operator_review(ctx: Ctx) -> Check:
    c = Check(5, f"the operator reviews the session that just ran, read from {PROVIDER}'s store")
    r2, r3 = ctx.call(3), ctx.call(4)  # review of turn 2, review of turn 3
    p2 = ctx.prompts["P2"]
    for call, key, turn_n in ((r2, PKG_B, 2), (r3, PKG_A, 3)):
        label = f"review {turn_n}"
        if call is None:
            c.expect(False, f"{label} operator call happened")
            continue
        task_line = heading(call.prompt, "## Your task: review managed turn")
        fork_line = heading(call.prompt, "## Managed session so far")
        c.expect(
            f"turn {turn_n} " in task_line and f"cwd `{key}`" in task_line,
            f"{label}: the task heading names turn {turn_n} and cwd `{key}` ({task_line!r})",
        )
        c.expect(
            f"cwd `{key}`" in fork_line,
            f"{label}: the managed-session heading names cwd `{key}` ({fork_line!r})",
        )
        section = managed_section(call.prompt) or ""
        c.expect(bool(section), f"{label}: the prompt has a managed-session section")
        text = call.transcript or ""
        c.expect(bool(text), f"{label}: transcript.md existed during the operator call")
        if key == PKG_B:
            c.expect(
                P2_PHRASE in section and p2[:40] in section,
                f"{label}: section holds P2's text",
            )
            c.expect(ctx.token not in section, f"{label}: section lacks the token")
            c.expect(P2_PHRASE in text, f"{label}: transcript.md holds P2's text")
            c.expect(ctx.token not in text, f"{label}: transcript.md lacks the token")
        else:
            c.expect(ctx.token in section, f"{label}: section holds the token")
            c.expect(ctx.token in text, f"{label}: transcript.md holds the token")
    uuids = [u for u in (ctx.uuid(PKG_A), ctx.uuid(PKG_B)) if u]
    c.expect(len(uuids) == 2, "both root UUIDs are known from binding.json")
    leaked = [call.index for call in ctx.calls if any(u in call.prompt for u in uuids)]
    c.expect(not leaked, f"no operator prompt holds UUID-A or UUID-B (leaks in calls {leaked})")
    c.note(f"operator calls made: {len(ctx.calls)} (expected 6)")
    return c


def check_compaction_input(ctx: Ctx) -> Check:
    c = Check(6, "compaction input from a package-cwd session (turn 4)")
    c.expect(ctx.token not in ctx.prompts["P4"], "P4 itself does not hold the token")
    t4 = ctx.turn(4)
    if t4 is None:
        c.expect(False, "turn 4 ran")
        return c
    prompt = t4.spec.prompt
    at = prompt.find(COMPACT_HEADER)
    c.expect(at >= 0, f"turn 4's prompt holds {COMPACT_HEADER!r}")
    c.expect(
        at >= 0 and ctx.token in prompt[at:],
        "the token appears after that header, inside the fork",
    )
    c.expect(ctx.prompts["P4"] in prompt, "turn 4's prompt still carries P4")
    c.note(f"turn 4 prompt is {len(prompt)} chars; the header is at offset {at}")
    c.note(f"turn 4 reply holds the token: {ctx.token in t4.reply}")
    return c


def check_ledger(ctx: Ctx) -> Check:
    c = Check(7, "ledger: cwd of the review lines, next.cwd of the plan lines")
    reviews = [ln for ln in ctx.ledger if ln.get("phase") == "review"]
    plans = [ln for ln in ctx.ledger if ln.get("phase") == "plan"]
    got = [ln.get("cwd") for ln in reviews]
    want = [PKG_A, PKG_B, PKG_A, PKG_A]
    c.expect(got == want, f"review cwds are {want} (got {got})")
    c.expect(len(plans) == 2, f"two plan lines (got {len(plans)})")
    if len(plans) == 2:
        n1, n2 = plans[0].get("next"), plans[1].get("next")
        c.expect(
            isinstance(n1, dict) and n1.get("cwd") == PKG_A,
            f"run 1 plan next.cwd is {PKG_A} (got {n1})",
        )
        c.expect(
            isinstance(n2, dict) and n2.get("cwd") is None,
            f"run 2 plan next.cwd is null (got {n2})",
        )
    return c


def id_forms(native_id: object) -> tuple[str, ...]:
    """The ids a stored session can go by: kiro reports ``sess_<uuid>``, and the
    chat store's own id for the same session is ``<uuid>``. Both are accepted."""
    if not isinstance(native_id, str) or not native_id:
        return ()
    return tuple(dict.fromkeys((native_id, native_id.removeprefix("sess_"))))


def find_hit(hits: dict, native_id: object):
    """The search hit for a binding's native id, under either id form, or None."""
    return next((hits[f] for f in id_forms(native_id) if f in hits), None)


def check_chat_search(ctx: Ctx, lane_complete: bool) -> Check:
    """Both sessions' native ids come back from the real search over the CLI's store.

    The search is the one the web app runs: ``search_all_sessions`` (the
    chat-mother-forker ``find_chats`` over the CLI's own real store), and
    ``homepage_search`` on top of it. The query is a session's root UUID, the
    marker the harness itself finds sessions by. No project path is passed in:
    each hit's directory is recovered from the CLI's own store.
    """
    c = Check(
        9, f"chat search finds both sessions' native ids (real search, real {PROVIDER} store)"
    )
    if ctx.binding is None:
        c.expect(False, "binding.json is missing, so no ids to look for")
        return c
    for key in (PKG_A, PKG_B):
        uuid, gens = ctx.uuid(key), ctx.generations(key)
        if not uuid or not gens:
            c.expect(False, f"{key} has a root UUID and a generation in binding.json")
            continue
        hits = {h.native_id: h for h in chat_search.search_all_sessions(uuid, limit=50)}
        for g in gens:
            nid = g.get("native_id")
            hit = find_hit(hits, nid)
            c.expect(
                hit is not None,
                f"{key} gen {g.get('n')}: search_all_sessions({key}'s root UUID) "
                f"returns native id {nid} (hits: {sorted(hits)})",
            )
            if hit is None:
                continue
            c.expect(
                hit.classification == "backseat task" and hit.marker_id == uuid,
                f"{key} gen {g.get('n')}: classified {hit.classification!r} with "
                f"{key}'s root UUID as its marker",
            )
            c.expect(
                bool(hit.project) and same_dir(hit.project, ctx.ws / key),
                f"{key} gen {g.get('n')}: the store gives the session's directory "
                f"<tmp>/{key} (got {hit.project})",
            )
            direct = any(
                find_hit({h.native_id: h}, nid) is not None
                for h in chat_search.search_all_sessions(nid, limit=50)
            )
            c.note(
                f"{key} gen {g.get('n')}: a search for the native id itself "
                f"also finds it: {direct}"
            )
    if not lane_complete:
        c.expect(
            False,
            "the lane did not end complete, so the workspace was not registered "
            "(the installed daemon runs a lane that is `continue`)",
        )
        return c
    ws_id: int | None = None
    try:
        with db.open_db() as conn:
            db.add_workspace(conn, ctx.ws)
            ids = [i for i, p in db.list_workspaces_with_ids(conn) if same_dir(p, ctx.ws)]
            ws_id = ids[0] if ids else None
        c.expect(ws_id is not None, "the temp workspace is registered for the homepage search")
        want = f"/ws/{ws_id}/tasks/{SLUG}"
        for key in (PKG_A, PKG_B):
            uuid = ctx.uuid(key)
            rows = chat_search.homepage_search(uuid, limit=20) if uuid else []
            hrefs = [r.href for r in rows]
            c.expect(
                hrefs.count(want) == 1,
                f"homepage_search({key}'s root UUID): exactly one row links to {want}, "
                f"although the task has several chats (rows: {hrefs})",
            )
    except Exception:  # noqa: BLE001 - a failed search is a FAIL, not a crash
        c.expect(False, f"the registered search raised:\n{traceback.format_exc()}")
    finally:
        with db.open_db() as conn:
            removed = db.unregister_workspace(conn, ctx.ws)
            left = [p for _, p in db.list_workspaces_with_ids(conn) if same_dir(p, ctx.ws)]
        c.expect(removed and not left, "the temp workspace is unregistered again")
    return c


def read_registry() -> dict:
    """The workspace rows (and the change counter) of the real registry, read-only."""
    path = db.db_path()
    if not path.exists():
        return {"exists": False, "workspaces": [], "version": None}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = [
                [r[0], r[1]] for r in conn.execute("SELECT id, path FROM workspaces ORDER BY id")
            ]
            row = conn.execute(
                "SELECT value FROM kv WHERE key = ?", (db.WORKSPACES_VERSION_KEY,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    return {"exists": True, "workspaces": rows, "version": row[0] if row else None}


def check_registry(before: dict, after: dict) -> Check:
    c = Check(8, "the workspace rows of ~/.backseat/db.sqlite are identical before and after")
    c.expect(
        "error" not in before and "error" not in after,
        f"both reads succeeded (before: {before.get('error')}, after: {after.get('error')})",
    )
    c.expect(
        before.get("workspaces") == after.get("workspaces"),
        f"rows before {before.get('workspaces')} == rows after {after.get('workspaces')}",
    )
    c.note(
        f"change counter before {before.get('version')}, after {after.get('version')} "
        "(add and remove each bump it)"
    )
    return c


# --- run ------------------------------------------------------------------


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_ledger(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def write_raw(path: Path, ctx: Ctx, extra: dict[str, str], checks: list[Check]) -> None:
    """Each turn's argv, cwd and stream, each operator prompt, and the end state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:

        def section(title: str, body: str) -> None:
            fh.write(f"########## {title} ##########\n{body}")
            if not body.endswith("\n"):
                fh.write("\n")

        prompt_lines = "".join(f"{k}: {v}\n" for k, v in ctx.prompts.items())
        section("SETUP", f"workspace: {ctx.ws}\ntoken: {ctx.token}\n{prompt_lines}")
        for t in ctx.turns:
            head = (
                f"# argv: {json.dumps(t.argv)}\n# cwd: {t.spec.cwd}\n"
                f"# resume id: {t.resume_id}\n# marker: {t.marker}\n"
                f"# exit_code: {t.result.exit_code}  timed_out: {t.result.timed_out}\n"
                f"# native_session_id: {t.result.native_session_id}\n"
                f"# reply: {t.reply.strip()!r}\n"
                f"# prompt sent on stdin ({len(t.spec.prompt)} chars):\n{t.spec.prompt}\n"
            )
            section(f"TURN {t.index}", head)
            section(f"TURN {t.index} STDOUT", t.result.stdout)
            section(f"TURN {t.index} STDERR", t.result.stderr or "(empty)\n")
        for call in ctx.calls:
            section(f"OPERATOR CALL {call.index} PROMPT", call.prompt)
            body = f"probe.md during this call: {call.probe!r}\n"
            body += "transcript.md during this call:\n" + (call.transcript or "(absent)\n")
            section(f"OPERATOR CALL {call.index} DISK VIEW", body)
        for title, body in extra.items():
            section(title, body)
        section("BINDING.JSON", json.dumps(ctx.binding, indent=2) + "\n")
        section("LEDGER.JSONL", "".join(json.dumps(ln) + "\n" for ln in ctx.ledger))
        section("CHECKS", "\n".join(line for c in checks for line in c.render()) + "\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Live pass through two package cwds, one managed session per cwd."
    )
    parser.add_argument(
        "raw_capture_path",
        nargs="?",
        type=Path,
        default=DEFAULT_RAW,
        help=f"where the raw capture goes (default: {DEFAULT_RAW})",
    )
    parser.add_argument(
        "--provider",
        default="claude",
        help="CLI for the managed turns (default: claude)",
    )
    parser.add_argument(
        "--agent",
        default=None,
        help="agent for the managed turns (default: none, the CLI's own default)",
    )
    args = parser.parse_args(argv[1:])
    global PROVIDER
    PROVIDER = args.provider
    executable = get_provider(PROVIDER).build_command(SpawnSpec(prompt="", cwd=Path.cwd()))[0]
    if shutil.which(executable) is None:
        print(f"{executable} is not on PATH; nothing was run", file=sys.stderr)
        return 2

    registry_before = read_registry()
    ws = Path(tempfile.mkdtemp(prefix="live-percwd-")).resolve()
    for pkg in ("PkgA", "PkgB"):
        (ws / "src" / pkg).mkdir(parents=True)
        (ws / "src" / pkg / "WHOAMI").write_text(f"{pkg}\n", encoding="utf-8")
    config = replace(Config(workspace_root=ws), provider=PROVIDER, agent=args.agent)
    paths = config.task_paths(SLUG)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text(
        "Check that managed turns run in package directories and write the task "
        "docs under the workspace root.\n",
        encoding="utf-8",
    )
    token = f"PERCWD-{secrets.token_hex(6)}"
    prompts = build_prompts(token)
    operator = ScriptedOperator(paths, build_verdicts(prompts))
    turns: list[Turn] = []
    probe_before = (ws / PROBE_REL).exists()

    print(f"workspace (disposable temp)  : {ws}")
    print(f"managed provider / agent     : {PROVIDER} / {args.agent}")
    print(f"token                        : {token}")
    print(f"registry rows before the run : {registry_before.get('workspaces')}")
    print("operator                     : scripted, 6 answers over two run_task calls")

    results: list[TaskResult] = []
    stderr_runs = {"RUN 1 STDERR": io.StringIO(), "RUN 2 STDERR": io.StringIO()}
    run_error: str | None = None
    try:
        for buf, cfg in zip(
            stderr_runs.values(),
            (replace(config, max_iterations=3), replace(config, compact_threshold_bytes=1)),
            strict=True,
        ):
            with redirect_stderr(buf):
                results.append(
                    run_task(SLUG, cfg, get_provider(PROVIDER), recording_runner(turns), operator)
                )
    except Exception:  # noqa: BLE001 - kept in the capture; the checks then FAIL
        run_error = traceback.format_exc()

    ctx = Ctx(
        ws=ws,
        paths=paths,
        token=token,
        prompts=prompts,
        turns=turns,
        calls=operator.calls,
        results=results,
        probe_before=probe_before,
        binding=read_json(paths.binding),
        ledger=read_ledger(paths.ledger),
    )
    print(f"managed turns spawned        : {len(turns)}  (operator calls: {len(operator.calls)})")
    for i, r in enumerate(results, 1):
        print(f"run {i}: {r.status.value} after {r.iterations} iterations ({r.reason})")
    if run_error:
        print("RUN RAISED:\n" + run_error)

    lane_complete = (
        len(results) == 2
        and results[-1].status is TaskStatus.COMPLETE
        and storage.load_state(paths, SLUG).status is TaskStatus.COMPLETE
    )
    checks = [
        check_docs_from_package_cwd(ctx),
        check_spawn_cwd_and_resume(ctx),
        check_sessions_separate(ctx),
        check_binding(ctx),
        check_operator_review(ctx),
        check_compaction_input(ctx),
        check_ledger(ctx),
    ]
    # Check 9 registers the workspace and unregisters it again; check 8 reads
    # the registry after that, so it sees the end state.
    checks.append(check_chat_search(ctx, lane_complete))
    checks.append(check_registry(registry_before, read_registry()))
    checks.sort(key=lambda c: c.number)

    extra = {name: buf.getvalue() or "(empty)\n" for name, buf in stderr_runs.items()}
    extra["RUN RESULTS"] = "".join(
        f"run {i}: status={r.status.value} iterations={r.iterations} reason={r.reason}\n"
        for i, r in enumerate(results, 1)
    ) or "(no run finished)\n"
    if run_error:
        extra["RUN ERROR"] = run_error
    probe = ws / PROBE_REL
    extra["PROBE.MD"] = probe.read_text(encoding="utf-8") if probe.exists() else "(absent)\n"
    after = json.dumps(read_registry())
    extra["REGISTRY"] = f"before: {json.dumps(registry_before)}\nafter : {after}\n"
    write_raw(args.raw_capture_path, ctx, extra, checks)

    print()
    for check in checks:
        print("\n".join(check.render()))
    failed = [c.number for c in checks if not c.passed]
    print()
    summary = f"{len(checks) - len(failed)} PASS, {len(failed)} FAIL"
    print(summary + (f" (checks {failed})" if failed else ""))
    print(f"raw capture written to: {args.raw_capture_path}")
    print(f"temp workspace left at: {ws}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
