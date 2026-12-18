"""Live demo: a task generated from a goals file, in the running product.

Runs the real CLI (``generate-task --goals-file PATH --detach``) against a real manager
provider, on a disposable workspace, and shows from the outside that the manager read
the staging snapshot and not the original after the original was edited. Nothing is
mocked: the manager, its reviewer and the detached child are the product's own.

Under a disposable home (see ``_demo_support``) there is no daemon, so ``--detach``
takes its not-daemon-owned path: the CLI spawns the generation child itself. The
daemon-owned handoff is covered by the slow real-daemon test
``test_e2e_handoff.py::test_goals_file_detach_survives_the_session_tree_and_reads_its_snapshot``.

Sequence (``t`` = the time the CLI returned)::

    register-workspace WS                     real CLI, disposable registry
    write requirements.md OUTSIDE the workspace (ORIGINAL wording)
    generate-task --goals-file F --detach     real CLI; staging/goals-source.md holds F
    wait until the child runs, then OVERWRITE F with different (EDITED) wording
    generate-task --goals-file F --detach     a second run on the same file
    render the workspace page                 the generating row, in the real web app
    wait for the generation to promote (or park)
    read goal.md, the manager's output, the promoted task page

Checks (each printed as PASS or FAIL; exit 1 on any FAIL, 2 when the manager's CLI is
not on PATH, nothing run):

  1 the manager's source is the snapshot made when the generation started
  2 the promoted goal.md carries the ORIGINAL wording and none of the edit
  3 the manager never opened the original path (manager.json's source_key echo is fine)
  4 a second --goals-file run on the same file is refused as a duplicate
  5 the file: source shows as a path (generating row) and no chat link
  6 the generation promoted to a task holding goal.md and manager.json only
  7 the real ~/.backseat/db.sqlite is untouched

    uv run python tests/manual/live_goals_file.py [raw_capture_path]
        [--provider NAME] [--timeout SECONDS]

Costs one real manager run (a draft and one or more reviewer rounds) on the owner's
account. The temp workspace, the goals file and the disposable home are left in place.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from _demo_support import (
    Capture,
    Check,
    CliRun,
    clip,
    isolated_home,
    missing_executable,
    read_registry,
    registry_check,
    run_cli,
    write_workspace_config,
)

from backseat_harness import db, history, manager, spawn
from backseat_harness.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW = (
    REPO_ROOT
    / ".backseat"
    / "tasks"
    / "goals-file-template-per-cwd-sessions"
    / "docs"
    / "10-goals-file-live-raw.txt"
)
PORT = 8080
DEFAULT_TIMEOUT_S = 3600
POLL_S = 2.0
HEARTBEAT_S = 60.0
#: How long to wait for the child to start running before the edit is made anyway.
RUNNING_WAIT_S = 90

ORIGINAL = """\
# Goals: the `zoo-report` command line tool

We want a small command line tool called `zoo-report`. It reads a CSV file of animals
(one animal per row, first column the name) and prints a summary.

## Requirements

- The tool must exit with code 73 when the input file is missing. This is a hard
  requirement: our shell scripts test for exactly that code.
- The tool must accept a `--zebra-mode` flag. With it, only animals whose name starts
  with the letter Z are printed.
- The output is plain text, one animal per line, sorted alphabetically.
- It is documented in a README with one usage example.
- Any CSV parsing library is fine. We happen to like the standard library `csv` module,
  but that is a preference, not a rule.

## Not wanted

- No web interface and no database.
"""

EDITED = """\
# EDITED-9137: goals for the `giraffe-report` tool

Everything here replaces the earlier text. The tool is called `giraffe-report`. It must
exit with code 91 when the input file is missing, and it takes a `--giraffe-mode` flag
that prints only animals whose name starts with the letter G. Output is JSON.
"""

#: Words only the original holds, and words only the edit holds. The manager is told to
#: keep a user's hard requirements word for word, so these survive into goal.md.
ORIGINAL_TOKENS = (("zebra-mode", r"zebra-mode"), ("73", r"\b73\b"))
EDITED_TOKENS = (
    ("giraffe-mode", r"giraffe-mode"),
    ("91", r"\b91\b"),
    ("EDITED-9137", r"EDITED-9137"),
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def has(pattern: str, text: str) -> bool:
    return re.search(pattern, text) is not None


@dataclass
class Facts:
    """Everything the checks read: what ran, and what is on disk afterwards."""

    ws: Path
    goals: Path
    key: str
    original: bytes
    edited: bytes
    events: list[str] = field(default_factory=list)
    register: CliRun | None = None
    start: CliRun | None = None
    dup: CliRun | None = None
    staging: Path | None = None
    manifest_at_edit: dict | None = None
    manifest_at_dup: dict | None = None
    first_live_at_dup: bool = False
    snapshot_at_start: bytes | None = None
    snapshot_last_seen: bytes | None = None
    goals_at_end: bytes | None = None
    staging_before_dup: list[str] = field(default_factory=list)
    staging_after_dup: list[str] = field(default_factory=list)
    ws_id: int | None = None
    page: tuple[int, str] | None = None
    outcome: str = "not started"
    reason: str = ""
    lane: Path | None = None
    lane_files: list[str] = field(default_factory=list)
    lane_manifest: dict | None = None
    goal_text: str | None = None
    goal_from: str = ""
    task_page: tuple[int, str] | None = None
    evidence: dict[str, str] = field(default_factory=dict)
    transcript: str | None = None
    error: str | None = None

    def log(self, t0: float, message: str) -> None:
        line = f"t+{time.monotonic() - t0:7.1f}s {message}"
        self.events.append(line)
        print(line, flush=True)

    def manager_output(self) -> str:
        """The manager's own output: its per-call logs, plus its stored session when readable."""
        logs = [text for name, text in self.evidence.items() if name.startswith("logs/")]
        return "\n".join([*logs, self.transcript or ""])


# --- watching the generation --------------------------------------------------


def staging_names(tasks_dir: Path) -> list[str]:
    return sorted(p.name for p in tasks_dir.glob(f"{manager.STAGING_PREFIX}*"))


def copy_evidence(staging: Path, seen: dict[str, tuple[int, int]], out: dict[str, str]) -> None:
    """Keep the last-seen text of every staging file: promotion deletes the directory."""
    try:
        paths = [p for p in staging.rglob("*") if p.is_file()]
    except OSError:
        return
    for path in paths:
        try:
            stat = path.stat()
            sig = (stat.st_size, stat.st_mtime_ns)
            rel = path.relative_to(staging).as_posix()
            if seen.get(rel) == sig:
                continue
            out[rel] = path.read_text(encoding="utf-8", errors="replace")
            seen[rel] = sig
        except OSError:
            continue  # promoted away between the listing and the read


def watch_generation(facts: Facts, t0: float, timeout_s: float) -> None:
    """Poll until the staging dir is promoted away, parks, dies or the timeout passes."""
    staging = facts.staging
    assert staging is not None
    seen: dict[str, tuple[int, int]] = {}
    deadline = time.monotonic() + timeout_s
    last_status = None
    last_beat = time.monotonic()
    while True:
        if time.monotonic() - last_beat >= HEARTBEAT_S:
            last_beat = time.monotonic()
            rounds = (manager.read_manifest(staging) or {}).get("rounds")
            facts.log(t0, f"still generating (reviewer rounds so far: {rounds})")
        gone = not staging.exists()
        if not gone:
            copy_evidence(staging, seen, facts.evidence)
            snapshot = staging / manager.GOALS_SNAPSHOT
            if snapshot.is_file():
                facts.snapshot_last_seen = snapshot.read_bytes()
        data = None if gone else manager.read_manifest(staging)
        status = (data or {}).get("status")
        if status != last_status:
            shown = status or ("gone" if gone else "unreadable")
            facts.log(t0, f"staging manifest status: {shown}")
            last_status = status
        if gone:
            facts.outcome = "promoted"
            return
        if status == "failed":
            facts.outcome, facts.reason = "parked", str((data or {}).get("reason", ""))
            return
        pid = (data or {}).get("pid")
        if status in ("queued", "running") and pid and not db.pid_live(
            pid, (data or {}).get("pid_start")
        ):
            copy_evidence(staging, seen, facts.evidence)
            facts.outcome, facts.reason = "died", f"generation process {pid} is gone"
            return
        if time.monotonic() > deadline:
            facts.outcome, facts.reason = "timeout", f"no result after {timeout_s:.0f}s"
            return
        time.sleep(POLL_S)


def wait_until_running(staging: Path, timeout_s: float) -> dict | None:
    """The staging manifest once the child reports it is running, else None at the timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        data = manager.read_manifest(staging)
        if data is not None and data.get("status") == "running":
            return data
        time.sleep(0.2)
    return None


# --- the sequence ---------------------------------------------------------------


def web_get(path: str) -> tuple[int, str]:
    """A GET against the real web app, in this process, under the disposable registry."""
    from fastapi.testclient import TestClient

    from backseat_harness.web.main import create_app

    client = TestClient(create_app(port=PORT), base_url=f"http://localhost:{PORT}")
    response = client.get(path)
    return response.status_code, response.text


def find_lane(tasks_dir: Path, key: str) -> Path | None:
    """The promoted task whose manager.json records ``key`` as its source."""
    for path in sorted(tasks_dir.iterdir()):
        if path.name.startswith(manager.STAGING_PREFIX) or not path.is_dir():
            continue
        data = manager.read_manifest(path)
        if data is not None and data.get("source_key") == key:
            return path
    return None


def start_generation(facts: Facts, t0: float) -> bool:
    """Register the workspace and start the generation. False when it did not start."""
    ws, goals = facts.ws, facts.goals
    facts.register = run_cli(ws, "register-workspace", str(ws))
    facts.log(t0, f"register-workspace: exit code {facts.register.returncode}")
    if facts.register.returncode != 0:
        facts.outcome = "register-workspace failed"
        return False
    facts.start = run_cli(ws, "generate-task", "--goals-file", str(goals), "--detach")
    facts.log(t0, f"generate-task --goals-file --detach: exit code {facts.start.returncode}")
    staging = (facts.start.json() or {}).get("staging")
    if facts.start.returncode != 0 or not staging:
        facts.outcome = "generate-task --detach did not start a generation"
        return False
    facts.staging = Path(staging)
    snapshot = facts.staging / manager.GOALS_SNAPSHOT
    facts.snapshot_at_start = snapshot.read_bytes() if snapshot.is_file() else None
    facts.log(t0, f"snapshot read back at once: {len(facts.snapshot_at_start or b'')} bytes")
    return True


def edit_and_repeat(facts: Facts, tasks_dir: Path, t0: float) -> None:
    """Overwrite the original at once, then try the same file again once the child runs.

    The edit comes first, before the child can have read anything, so a generation that
    read the original instead of its snapshot would see the edited text.
    """
    assert facts.staging is not None
    facts.goals.write_text(EDITED, encoding="utf-8")
    facts.manifest_at_edit = manager.read_manifest(facts.staging)
    then = (facts.manifest_at_edit or {}).get("status")
    facts.log(t0, f"original overwritten ({sha(facts.edited)}); generation status then: {then}")
    facts.manifest_at_dup = wait_until_running(facts.staging, RUNNING_WAIT_S)
    running = facts.manifest_at_dup
    if running is None:
        facts.log(t0, f"the child was not running after {RUNNING_WAIT_S}s")
    else:
        facts.log(t0, f"the child is running (pid {running.get('pid')})")
        facts.first_live_at_dup = db.pid_live(running.get("pid"), running.get("pid_start"))
    facts.staging_before_dup = staging_names(tasks_dir)
    facts.dup = run_cli(facts.ws, "generate-task", "--goals-file", str(facts.goals), "--detach")
    facts.staging_after_dup = staging_names(tasks_dir)
    facts.log(t0, f"second --goals-file run: exit code {facts.dup.returncode}")
    with db.open_db() as conn:
        ids = {path: ws_id for ws_id, path in db.list_workspaces_with_ids(conn)}
    facts.ws_id = ids.get(str(facts.ws))
    if facts.ws_id is not None:
        facts.page = web_get(f"/ws/{facts.ws_id}")
        facts.log(t0, f"workspace page rendered: HTTP {facts.page[0]}")


def collect_result(facts: Facts, tasks_dir: Path, t0: float) -> None:
    """What is on disk now: the promoted lane (or the parked draft), the manager's session."""
    facts.goals_at_end = facts.goals.read_bytes() if facts.goals.is_file() else None
    manifest = None
    if facts.outcome == "promoted":
        facts.lane = find_lane(tasks_dir, facts.key)
        if facts.lane is not None:
            facts.lane_files = sorted(p.name for p in facts.lane.iterdir())
            facts.lane_manifest = manifest = manager.read_manifest(facts.lane)
            goal = facts.lane / manager.GOAL_FILE
            facts.goal_from = manager.GOAL_FILE
            facts.goal_text = goal.read_text(encoding="utf-8") if goal.is_file() else None
            if facts.ws_id is not None:
                facts.task_page = web_get(f"/ws/{facts.ws_id}/tasks/{facts.lane.name}")
    elif facts.staging is not None and facts.staging.exists():
        manifest = manager.read_manifest(facts.staging)
        draft = facts.staging / manager.GOAL_DRAFT
        facts.goal_from = f"{manager.GOAL_DRAFT} (the generation did not promote)"
        facts.goal_text = draft.read_text(encoding="utf-8") if draft.is_file() else None
    session = (manifest or {}).get("manager_session")
    if isinstance(session, str) and session:
        # The key holds the id the CLI reported (kiro's is ``sess_<uuid>``); the store
        # lists the session without the prefix.
        key = history.normalize_key(session)
        try:
            facts.transcript = history.load_sessions([key]).get(key)
        except Exception as exc:  # noqa: BLE001 - the capture says why, the checks use the logs
            facts.log(t0, f"manager session {session} unreadable: {exc!r}")
        else:
            facts.log(t0, f"manager session {session}: {len(facts.transcript or '')} chars")


def stop_leftover(facts: Facts, t0: float) -> None:
    """Kill a generation that is still running after a timeout or an error."""
    staging = facts.staging
    data = manager.read_manifest(staging) if staging is not None and staging.exists() else None
    pid = (data or {}).get("pid")
    if pid and db.pid_live(pid, (data or {}).get("pid_start")):
        spawn.kill_pid_tree(pid)
        facts.log(t0, f"killed the unfinished generation (pid {pid})")


# --- checks ---------------------------------------------------------------------


def check_snapshot(f: Facts) -> Check:
    c = Check(1, "the manager's source is the snapshot made when the generation started")
    payload = (f.start.json() if f.start else None) or {}
    c.expect(
        f.start is not None and f.start.returncode == 0 and payload.get("status") == "started",
        "generate-task --goals-file --detach exited 0 and printed status 'started' "
        f"(exit {f.start.returncode if f.start else None}, status {payload.get('status')!r})",
    )
    c.expect(
        f.snapshot_at_start == f.original,
        f"{manager.GOALS_SNAPSHOT}, read the moment the CLI returned, equals the original "
        f"as written (original {sha(f.original)}, snapshot "
        f"{sha(f.snapshot_at_start) if f.snapshot_at_start is not None else 'absent'})",
    )
    c.expect(
        f.goals_at_end == f.edited,
        "the original on disk was overwritten and holds the edited text "
        f"(edited {sha(f.edited)}, on disk now "
        f"{sha(f.goals_at_end) if f.goals_at_end is not None else 'absent'})",
    )
    c.expect(
        f.snapshot_last_seen == f.original,
        f"the snapshot, as last seen while the generation ran, is still the original "
        f"(last seen {sha(f.snapshot_last_seen) if f.snapshot_last_seen else 'never'}): "
        "it did not follow the edit",
    )
    then = (f.manifest_at_edit or {}).get("status")
    c.expect(
        then in ("queued", "running"),
        f"the original was overwritten while the generation was in flight (status {then!r})",
    )
    return c


def check_goal_wording(f: Facts) -> Check:
    c = Check(2, "the promoted goal.md carries the ORIGINAL wording and none of the edit")
    why = f": {f.reason}" if f.reason else ""
    c.expect(f.outcome == "promoted", f"the generation promoted (outcome: {f.outcome}{why})")
    text = f.goal_text
    c.expect(bool(text and text.strip()), f"{f.goal_from or 'goal text'} was found, not empty")
    if text:
        for label, pattern in ORIGINAL_TOKENS:
            c.expect(has(pattern, text), f"it contains {label!r} (original wording)")
        for label, pattern in EDITED_TOKENS:
            c.expect(not has(pattern, text), f"it does not contain {label!r} (edited wording)")
        c.note(f"{f.goal_from}: {len(text.splitlines())} lines, {len(text)} chars")
    return c


def original_references(out: str, f: Facts) -> list[str]:
    """Where ``out`` names the original's directory, once ``manager.json``'s own key is cut out.

    ``manager.json`` records the original path as ``source_key``, and the manager reads
    and rewrites that file, so the key shows up in its output without the manager having
    opened the original. Every copy of the key is removed first. What is left is a
    reference the manager made itself: a path it read, listed or passed on. The directory
    is searched, not only the file, so ``ls`` on it counts. Each hit is returned with the
    text around it, because a log line is a whole event.
    """
    rest = out.replace(f.key, "")
    needle = str(f.goals.parent)
    return [
        rest[max(0, m.start() - 70) : m.end() + 70].replace("\n", " ")
        for m in re.finditer(re.escape(needle), rest)
    ]


def check_manager_output(f: Facts) -> Check:
    c = Check(3, "the manager never opened the original path (the source_key echo does not count)")
    logs = [name for name in f.evidence if name.startswith("logs/")]
    out = f.manager_output()
    c.expect(
        bool(out.strip()),
        f"the manager's output was captured ({len(logs)} call log(s); stored session "
        f"{len(f.transcript or '')} chars)",
    )
    c.expect(manager.GOALS_SNAPSHOT in out, f"it names {manager.GOALS_SNAPSHOT}")
    label, pattern = ORIGINAL_TOKENS[0]
    c.expect(has(pattern, out), f"it read the document (its output has {label!r})")
    echoes = out.count(f.key)
    c.note(f"manager.json's source_key appears {echoes} time(s) in its output, not counted")
    refs = original_references(out, f)
    c.expect(
        not refs,
        f"apart from that key, it never names the original's directory {f.goals.parent}"
        + (f" (found {len(refs)}: {refs[:3]})" if refs else ""),
    )
    for label, pattern in EDITED_TOKENS:
        c.expect(not has(pattern, out), f"it does not contain {label!r} (edited wording)")
    if f.transcript is None:
        c.note("the manager's stored session could not be read; only the call logs were checked")
    return c


def check_duplicate(f: Facts) -> Check:
    c = Check(4, "a second --goals-file run on the same file is refused as a duplicate")
    run = f.dup
    payload = (run.json() if run else None) or {}
    error = str(payload.get("error", ""))
    code = run.returncode if run else None
    c.expect(code == 2, f"it exited 2 (exit {code})")
    status = payload.get("status")
    c.expect(status == "error", f"it printed status 'error' ({status!r})")
    c.expect("already running" in error, f"the error says one is already running: {error!r}")
    c.expect(f.key in error, f"the error names the source key {f.key}")
    c.expect(
        f.first_live_at_dup,
        f"the first generation's process (pid {(f.manifest_at_dup or {}).get('pid')}) was "
        "alive and 'running' when the second was tried",
    )
    c.expect(
        len(f.staging_after_dup) == 1 and f.staging_before_dup == f.staging_after_dup,
        "no second staging dir was made "
        f"(before {f.staging_before_dup}, after {f.staging_after_dup})",
    )
    return c


def check_source_display(f: Facts) -> Check:
    c = Check(5, "the file: source shows as a path, with no chat link")
    status, text = f.page or (None, "")
    shown = f"From goals file <code>{html.escape(str(f.goals))}</code>"
    c.expect(status == 200, f"the workspace page answered HTTP 200 (got {status})")
    c.expect(shown in text, f"its generating row reads: {shown}")
    c.expect('data-status="generating"' in text, "the row's badge is 'generating'")
    c.expect("/chat/file" not in text and "From chat" not in text, "it has no chat link")
    c.expect(
        (f.manifest_at_edit or {}).get("source_key") == f.key,
        f"the staging manifest records source_key {f.key}",
    )
    c.expect(
        (f.lane_manifest or {}).get("source_key") == f.key,
        "the promoted task's manager.json records the same source_key",
    )
    task_status, task_text = f.task_page or (None, "")
    c.expect(
        task_status == 200 and "/chat/file" not in task_text,
        f"the promoted task's page answered HTTP 200 with no /chat/file link (got {task_status})",
    )
    return c


def check_promotion(f: Facts) -> Check:
    c = Check(6, "the generation promoted to a task holding goal.md and manager.json only")
    why = f": {f.reason}" if f.reason else ""
    c.expect(f.outcome == "promoted", f"outcome: {f.outcome}{why}")
    c.expect(f.staging is not None and not f.staging.exists(), "the staging dir is gone")
    c.expect(f.lane is not None, "a task directory records this source_key")
    c.expect(
        f.lane_files == [manager.GOAL_FILE, manager.MANIFEST],
        f"it holds exactly {[manager.GOAL_FILE, manager.MANIFEST]} (holds {f.lane_files}): "
        "no copy of the goals document is kept",
    )
    c.expect(
        (f.lane_manifest or {}).get("status") == "promoted",
        f"its manager.json status is 'promoted' ({(f.lane_manifest or {}).get('status')!r})",
    )
    return c


# --- the capture ------------------------------------------------------------------


def build_capture(f: Facts, home: Path, registries: str, checks: list[Check]) -> Capture:
    cap = Capture()
    cap.add(
        "SETUP",
        f"workspace: {f.ws}\ngoals file: {f.goals}\nsource key: {f.key}\n"
        f"disposable home: {home}\noriginal sha {sha(f.original)}, edited sha {sha(f.edited)}\n",
    )
    cap.add("ORIGINAL (as written before the generation)", ORIGINAL)
    cap.add("EDITED (written over the original once the child ran)", EDITED)
    cap.add("TIMELINE", "\n".join(f.events))
    for title, run in (
        ("CLI register-workspace", f.register),
        ("CLI generate-task --goals-file --detach (first)", f.start),
        ("CLI generate-task --goals-file --detach (second, same file)", f.dup),
    ):
        cap.add(title, run.render() if run else "(not run)")
    snapshot = f.snapshot_at_start
    cap.add("SNAPSHOT read right after the CLI returned", _text(snapshot))
    cap.add("SNAPSHOT last seen while the generation ran", _text(f.snapshot_last_seen))
    status, page = f.page or (None, "")
    row = re.search(r'<tr class="generation-row">.*?</tr>', page, re.DOTALL)
    cap.add(f"WORKSPACE PAGE generating row (HTTP {status})", row.group(0) if row else "(absent)")
    for name, text in sorted(f.evidence.items()):
        cap.add(f"STAGING FILE {name} (last seen)", clip(text))
    cap.add("MANAGER SESSION (stored transcript)", clip(f.transcript or "(not readable)"))
    cap.add(f"GOAL from {f.goal_from or 'nowhere'}", f.goal_text or "(none)")
    cap.add("PROMOTED manager.json", json.dumps(f.lane_manifest, indent=2))
    task_status, task_page = f.task_page or (None, "")
    cap.add(f"PROMOTED TASK PAGE (HTTP {task_status}), first 3000 chars", task_page[:3000])
    cap.add("REGISTRIES", registries)
    if f.error:
        cap.add("DRIVER ERROR", f.error)
    cap.add("CHECKS", "\n".join(line for c in checks for line in c.render()))
    return cap


def _text(data: bytes | None) -> str:
    return "(absent)" if data is None else data.decode("utf-8", errors="replace")


# --- main ----------------------------------------------------------------------


def run_demo(args: argparse.Namespace, real_home: Path, home: Path, before: dict) -> int:
    ws = Path(tempfile.mkdtemp(prefix="live-goalsfile-ws-")).resolve()
    (ws / ".backseat" / "tasks").mkdir(parents=True)
    config_text = write_workspace_config(ws, provider=args.provider, agent=args.agent)
    provider_name = str(load_config(ws).manager_profile().provider)
    missing = missing_executable(provider_name)
    if missing is not None:
        print(f"{missing!r} ({provider_name}) is not on PATH; nothing was run", file=sys.stderr)
        shutil.rmtree(ws)
        shutil.rmtree(home)  # symlinks only: rmtree unlinks them, never follows them
        return 2
    src = Path(tempfile.mkdtemp(prefix="live-goalsfile-src-")).resolve()
    goals = src / "requirements.md"
    goals.write_text(ORIGINAL, encoding="utf-8")
    facts = Facts(
        ws=ws,
        goals=goals,
        key=manager.file_source_key(goals),
        original=goals.read_bytes(),
        edited=EDITED.encode("utf-8"),
    )
    tasks_dir = ws / ".backseat" / "tasks"
    print(f"workspace (disposable temp)  : {ws}")
    print(f"goals file (outside the ws)  : {goals}")
    print(f"disposable home (registry)   : {home}")
    print(f"manager provider             : {provider_name}")
    print(f"real registry rows before    : {before.get('workspaces')}")
    t0 = time.monotonic()
    try:
        if start_generation(facts, t0):
            edit_and_repeat(facts, tasks_dir, t0)
            watch_generation(facts, t0, args.timeout)
            collect_result(facts, tasks_dir, t0)
    except Exception:  # noqa: BLE001 - kept in the capture; the checks then FAIL
        facts.error = traceback.format_exc()
        print("RUN RAISED:\n" + facts.error)
    finally:
        stop_leftover(facts, t0)
    print(f"generation outcome           : {facts.outcome} {facts.reason}".rstrip())

    after_real, after_demo = read_registry(real_home), read_registry(home)
    checks = [
        check_snapshot(facts),
        check_goal_wording(facts),
        check_manager_output(facts),
        check_duplicate(facts),
        check_source_display(facts),
        check_promotion(facts),
        registry_check(7, before, after_real, real_home),
    ]
    registries = (
        f"real before: {json.dumps(before)}\nreal after : {json.dumps(after_real)}\n"
        f"disposable ({home}) after: {json.dumps(after_demo)}\n"
        f"workspace config written: {config_text or '(none)'}\n"
    )
    build_capture(facts, home, registries, checks).write(args.raw_capture_path)

    print()
    for check in checks:
        print("\n".join(check.render()))
    failed = [c.number for c in checks if not c.passed]
    print()
    summary = f"{len(checks) - len(failed)} PASS, {len(failed)} FAIL"
    print(summary + (f" (checks {failed})" if failed else ""))
    print(f"raw capture written to: {args.raw_capture_path}")
    print(f"left in place: {ws}  {src}  {home}")
    print("(rm -r on the home removes its symlinks, not what they point to)")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Generate a task from a goals file in the running product."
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
        default=None,
        help="CLI for the manager and its reviewer (default: what ~/.backseat/config.toml says)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"seconds to wait for the generation (default: {DEFAULT_TIMEOUT_S})",
    )
    parser.add_argument(
        "--agent",
        default=None,
        help="agent for the manager and its reviewer; '' clears one inherited from "
        "~/.backseat/config.toml (for a --provider whose global agent is another CLI's)",
    )
    args = parser.parse_args(argv[1:])
    real_home = Path.home()
    before = read_registry(real_home)
    with isolated_home(real_home) as home:
        return run_demo(args, real_home, home, before)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
