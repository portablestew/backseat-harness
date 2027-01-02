"""Triggered jobs (jobs.py + the daemon wiring): schedule math, guard, cleanup, copy.

Hermetic like its siblings: schedule math runs on fake epochs (never a real
wait), one fake clock serves both the scheduler's deadlines and the daemon's
wall seam so the two stay in lockstep, the pump is driven by a scripted
``_wait`` that advances that clock instead of sleeping, every psutil consult
fails loudly, and nothing is ever spawned — the fire protocol is pure files.
Each test file is self-contained (tests/test_scheduler.py's convention), so
the clock, pump helpers, and registry helper are restated here.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backseat_harness import db, jobs, storage
from backseat_harness.config import TaskPaths
from backseat_harness.daemon import Daemon, trigger_job
from backseat_harness.models import TaskState, TaskStatus
from backseat_harness.scheduler import Scheduler

GOAL_TEXT = "Do the thing.\n"


class FakeClock:
    """A clock nothing advances unless a test says so."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def no_real_psutil(monkeypatch):
    """Any code path that would ask the real OS about a pid fails loudly."""

    def _boom(pid):
        raise AssertionError(f"test consulted the real psutil for pid {pid!r}")

    monkeypatch.setattr(db, "_process", _boom)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def daemon(clock: FakeClock) -> Daemon:
    """A daemon whose wall seam shares the scheduler's fake clock (lockstep)."""
    instance = Daemon(
        sched=Scheduler(clock=clock),
        pid=777,
        start=5000.0,
        file_interval=0.01,
        wall=clock,
    )
    yield instance
    instance.stop()
    assert not any(t.is_alive() for t in instance._sched._watchers), "watcher leaked"


def _register(workspace: Path) -> str:
    """List the workspace in the registry; returns its stored (resolved) form."""
    with db.open_db() as conn:
        db.add_workspace(conn, workspace)
    return str(workspace.resolve())


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


def _write_job(workspace: Path, slug: str, *, spec: str | None = None) -> Path:
    job_dir = workspace / ".backseat" / "jobs" / slug
    job_dir.mkdir(parents=True)
    (job_dir / "goal.md").write_text(GOAL_TEXT, encoding="utf-8")
    if spec is not None:
        (job_dir / "job.toml").write_text(spec, encoding="utf-8")
    return job_dir


def _lane(tasks: Path, name: str, *, status: TaskStatus | None = None) -> Path:
    """A destination lane; ``status=None`` leaves no state.json at all."""
    lane = tasks / name
    lane.mkdir(parents=True)
    (lane / "goal.md").write_text(GOAL_TEXT, encoding="utf-8")
    if status is not None:
        _complete(lane, status=status)
    return lane


def _complete(lane: Path, *, status: TaskStatus = TaskStatus.COMPLETE) -> None:
    storage.save_state(TaskPaths(lane), TaskState(slug=lane.name, status=status))


def _spy_fire(monkeypatch, daemon: Daemon) -> list[Path]:
    """Record each fire as it happens and stop the pump on the first one."""
    fired: list[Path] = []
    real_fire = jobs.fire

    def spy(workspace, slug, **kwargs):
        lane = real_fire(workspace, slug, **kwargs)
        fired.append(lane)
        daemon.stop()
        return lane

    monkeypatch.setattr(jobs, "fire", spy)
    return fired


# --- schedule registration and firing (goal:64-67, 2-plan §6) ------------------


def test_a_schedule_fires_once_and_rearms_for_the_next_occurrence(
    workspace: Path, daemon: Daemon, clock: FakeClock, monkeypatch
):
    _write_job(workspace, "nightly", spec='schedule = "interval"\ninterval = "1h"\n')
    ws = _register(workspace)
    daemon.discover()  # adopt, with its immediate check-in
    daemon.check_in(ws)  # goal:64-66: the job's next fire lands on the pump
    job_id = trigger_job(ws, "nightly")
    # Wall 1000 is inside the 0..3600 interval, so the first boundary is 3600.
    assert daemon._sched._jobs[job_id].deadline == 3600.0

    fired = _spy_fire(monkeypatch, daemon)
    timeouts: list[float | None] = []

    def advancing_wait(timeout: float | None) -> bool:
        # The pump's sleep is always deadline - now; advance by exactly that.
        assert timeout is not None, "pump idled with deadlines pending"
        timeouts.append(timeout)
        clock.advance(timeout)
        return False

    daemon._sched._wait = advancing_wait
    daemon._sched.run()

    assert len(fired) == 1 and fired[0] is not None
    tasks = workspace / ".backseat" / "tasks"
    assert sorted(tasks.glob("job-nightly-*")) == [fired[0]]
    # One fire, then the re-arm is the NEXT boundary: the pump would sleep
    # 3600 more rather than re-fire at the timestamp it just ran.
    assert daemon._sched._jobs[job_id].deadline == 7200.0
    assert timeouts == [1800.0, 800.0]  # to the check-in, then to the fire


def test_a_downtime_gap_fires_once_instead_of_catching_up(
    workspace: Path, daemon: Daemon, clock: FakeClock, monkeypatch
):
    """goal:67 — the daemon was down across two intervals; neither is replayed."""
    _write_job(workspace, "nightly", spec='schedule = "interval"\ninterval = "1h"\n')
    ws = _register(workspace)
    daemon.discover()
    daemon.check_in(ws)
    job_id = trigger_job(ws, "nightly")
    assert daemon._sched._jobs[job_id].deadline == 3600.0

    fired = _spy_fire(monkeypatch, daemon)
    clock.advance(10000)  # downtime: 3600 and 7200 both pass with no pump

    def no_sleep(timeout: float | None) -> bool:
        raise AssertionError("the due fire must run before the pump sleeps")

    daemon._sched._wait = no_sleep
    daemon._sched.run()

    assert len(fired) == 1 and fired[0] is not None
    tasks = workspace / ".backseat" / "tasks"
    assert sorted(tasks.glob("job-nightly-*")) == [fired[0]]
    # The re-arm is the next future boundary (4 * 3600), never 7200/10800.
    assert daemon._sched._jobs[job_id].deadline == 14400.0


def test_next_fire_skips_missed_occurrences_rather_than_catching_up():
    quoted = jobs.parse_job("daily", 'schedule = "daily"\nat = "06:00"\n')
    native = jobs.parse_job("daily", 'schedule = "daily"\nat = 06:00:00\n')

    def at(day: int, hour: int) -> float:
        # Expectations ride the parsed job's own tz, so they hold on any box.
        return datetime(2026, 1, day, hour, 0, tzinfo=quoted.tz).timestamp()

    assert jobs.next_fire(quoted, at(1, 0)) == at(1, 6)
    assert jobs.next_fire(native, at(1, 0)) == at(1, 6)  # toml's time literal too

    # Down across four 06:00s: the answer is the next one, not the four passed.
    down = at(4, 12)
    assert jobs.next_fire(quoted, down) == at(5, 6)
    assert jobs.next_fire(quoted, down) > down
    # Landing exactly on an occurrence re-arms for the following day (goal:67).
    assert jobs.next_fire(quoted, at(5, 6)) == at(6, 6)


# --- the fire protocol (goal:70-75) -------------------------------------------


def test_a_non_complete_destination_blocks_the_fire(workspace: Path):
    _write_job(workspace, "report")
    tasks = workspace / ".backseat" / "tasks"
    inflight = _lane(tasks, "job-report-20260101-060000")  # no state.json yet
    started = _lane(tasks, "job-report-20260102-060000", status=TaskStatus.CONTINUE)
    moment = _utc(2026, 1, 3, 6)

    assert jobs.fire(workspace, "report", now=moment) is None
    assert sorted(p.name for p in tasks.glob("job-report-*")) == [
        inflight.name,
        started.name,
    ]

    # Completing one is not enough: any single non-complete lane holds the gate.
    _complete(inflight)
    assert jobs.fire(workspace, "report", now=moment) is None

    # All complete -> the fire lands (goal:70 is a hold-off, not a cancel).
    _complete(started)
    assert jobs.fire(workspace, "report", now=moment) is not None
    assert len(list(tasks.glob("job-report-*"))) == 3


def test_fire_keeps_only_the_newest_three_completed_destinations(workspace: Path):
    _write_job(workspace, "report")
    tasks = workspace / ".backseat" / "tasks"
    old = [
        _lane(tasks, f"job-report-2026010{i}-060000", status=TaskStatus.COMPLETE)
        for i in range(1, 6)
    ]

    new = jobs.fire(workspace, "report", now=_utc(2026, 1, 6, 6))

    assert new is not None
    assert not old[0].exists() and not old[1].exists()  # the oldest two, deleted
    assert all(lane.exists() for lane in old[2:])  # newest three kept (goal:71)
    assert new.exists()
    assert len(list(tasks.glob("job-report-*"))) == 4


def test_goal_md_is_copied_last_and_lands_with_the_newest_mtime(workspace: Path):
    job_dir = _write_job(workspace, "nightly")
    (job_dir / "config.toml").write_text('[models]\nprimary = "opus"\n', encoding="utf-8")
    (job_dir / "checklist.json").write_text('{"steps": {}, "remarks": []}', encoding="utf-8")
    for entry in job_dir.iterdir():
        os.utime(entry, (1000, 1000))  # every source equally old

    dest = jobs.fire(workspace, "nightly", now=_utc(2026, 1, 6, 6))

    assert dest is not None
    assert dest.parent == workspace / ".backseat" / "tasks"
    mtimes = {path.name: path.stat().st_mtime for path in dest.iterdir()}
    assert set(mtimes) == {"goal.md", "config.toml", "checklist.json"}
    # copy2 kept the siblings' pinned mtimes; goal.md, copied last with a plain
    # copy, is the fresh one — the validity signal the picker's scan reads.
    assert mtimes["config.toml"] == 1000
    assert mtimes["checklist.json"] == 1000
    assert mtimes["goal.md"] > 1000
    assert mtimes["goal.md"] == max(mtimes.values())
    # config.toml rides along byte-for-byte (goal:75: the task layer applies it).
    assert (dest / "config.toml").read_text(encoding="utf-8") == (
        '[models]\nprimary = "opus"\n'
    )
    assert (dest / "goal.md").read_text(encoding="utf-8") == GOAL_TEXT


def test_guard_blocks_legitimate_fresh_lane(workspace: Path):
    """A fresh legitimate lane (goal.md present, no state.json) must block."""
    _write_job(workspace, "report")
    tasks = workspace / ".backseat" / "tasks"
    fresh_lane = _lane(tasks, "job-report-20260105-060000")  # no state.json
    # The partial/debris case: a lane with no goal.md should NOT block.
    debris = tasks / "job-report-20260104-060000-debris"
    debris.mkdir(parents=True)
    # No goal.md, no state.json => interrupted debris; must be ignored.
    # A legitimate unfinished lane (fresh) still holds the guard.
    assert jobs.fire(workspace, "report", now=_utc(2026, 1, 6, 6)) is None
    # After the fresh lane completes, the guard releases.
    _complete(fresh_lane)
    # The debris lane (no goal.md) does not block a new fire.
    result = jobs.fire(workspace, "report", now=_utc(2026, 1, 7, 6))
    assert result is not None


def test_partial_lane_without_goal_md_ignored_by_guard(workspace: Path):
    """An interrupted partial copy (dir present, goal.md absent) is debris
    and must not permanently block future fires."""
    _write_job(workspace, "report")
    tasks = workspace / ".backseat" / "tasks"
    # Partial/interrupted copy: dir exists but no goal.md (copied last).
    partial = tasks / "job-report-partial"
    partial.mkdir(parents=True)
    # No goal.md, no state.json => interrupted debris; ignored by guard.
    # A completed lane exists alongside, so fire should succeed.
    _lane(tasks, "job-report-20260101-060000", status=TaskStatus.COMPLETE)
    result = jobs.fire(workspace, "report", now=_utc(2026, 1, 3, 6))
    assert result is not None
    # The partial debris remains but does not block.
    assert partial.exists() and not (partial / "goal.md").exists()


def test_a_timestamp_collision_gets_a_counter_suffix_instead_of_overwriting(
    workspace: Path,
):
    _write_job(workspace, "nightly")
    tasks = workspace / ".backseat" / "tasks"
    now = time.time()  # both fires name themselves from this same second

    first = jobs.fire(workspace, "nightly", now=now)
    assert first is not None and first.exists()
    # The fresh copy has no state yet, so the guard holds until it completes.
    assert jobs.fire(workspace, "nightly", now=now) is None

    _complete(first)
    second = jobs.fire(workspace, "nightly", now=now)
    assert second is not None
    assert second.name == f"{first.name}-2"
    assert first.exists() and (first / "goal.md").read_text(encoding="utf-8") == GOAL_TEXT

    _complete(second)
    third = jobs.fire(workspace, "nightly", now=now)
    assert third is not None and third.name == f"{first.name}-3"
    assert len(list(tasks.glob("job-nightly-*"))) == 3


# --- script jobs: validity and parsing ----------------------------------------


def _write_spec_job(
    workspace: Path,
    slug: str,
    spec: str,
    *,
    goal: str | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    """A job directory with exactly the files named: no implicit goal.md."""
    job_dir = workspace / ".backseat" / "jobs" / slug
    job_dir.mkdir(parents=True)
    (job_dir / "job.toml").write_text(spec, encoding="utf-8")
    if goal is not None:
        (job_dir / "goal.md").write_text(goal, encoding="utf-8")
    for name, body in (files or {}).items():
        target = job_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return job_dir


HOURLY = 'schedule = "hourly"\n'
BAD_TIMEOUT = HOURLY + 'script = "a.sh"\ntimeout = "abc"\n'
ZERO_TIMEOUT = HOURLY + 'script = "a.sh"\ntimeout = "0m"\n'


def test_a_job_may_have_a_script_a_goal_or_both(workspace: Path):
    _write_spec_job(workspace, "goal-only", HOURLY, goal=GOAL_TEXT)
    _write_spec_job(
        workspace,
        "script-only",
        HOURLY + 'script = "check.sh"\n',
        files={"check.sh": "#!/bin/sh\n"},
    )
    _write_spec_job(
        workspace,
        "both",
        HOURLY + 'script = "bin/check.sh"\ntimeout = "45m"\n',
        goal=GOAL_TEXT,
        files={"bin/check.sh": "#!/bin/sh\n"},
    )

    found = jobs.load_jobs(workspace)

    assert sorted(found) == ["both", "goal-only", "script-only"]
    # Goal-only is the job it always was: no script, the default timeout.
    assert found["goal-only"].script is None
    assert found["goal-only"].timeout_s == jobs.DEFAULT_TIMEOUT_S == 1800.0
    assert found["script-only"].script == "check.sh"
    assert found["script-only"].timeout_s == 1800.0
    # The timeout takes the interval vocabulary: "45m" is 2700 seconds.
    assert (found["both"].script, found["both"].timeout_s) == ("bin/check.sh", 2700.0)


@pytest.mark.parametrize(
    ("variant", "spec", "goal", "files", "reason"),
    [
        ("nothing", HOURLY, None, None, "script or a non-empty goal.md"),
        ("blank-goal", HOURLY, " \n\t\n", None, "script or a non-empty goal.md"),
        ("traversal", HOURLY + 'script = "../x.sh"\n', None, None, "outside the job directory"),
        ("missing", HOURLY + 'script = "nope.sh"\n', GOAL_TEXT, None, "not a file"),
        ("a-directory", HOURLY + 'script = "bin"\n', None, {"bin/x": ""}, "not a file"),
        ("empty-script", HOURLY + 'script = ""\n', GOAL_TEXT, None, "non-empty string"),
        ("script-not-a-string", HOURLY + "script = 5\n", GOAL_TEXT, None, "non-empty string"),
        ("bad-timeout", BAD_TIMEOUT, None, {"a.sh": ""}, "timeout must look like"),
        ("zero-timeout", ZERO_TIMEOUT, None, {"a.sh": ""}, "timeout must be positive"),
    ],
)
def test_an_invalid_job_is_warned_about_and_skipped(
    workspace: Path, caplog, variant, spec, goal, files, reason
):
    job_dir = _write_spec_job(workspace, variant, spec, goal=goal, files=files)
    # A real file just outside the job directory, so "traversal" fails on the
    # path rule and not on the file being missing.
    (job_dir.parent / "x.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="daemon"):
        found = jobs.load_jobs(workspace)
        single = jobs.load_job(workspace, variant)

    assert variant not in found and single is None
    # The warning repeats on every load, so assert presence, not a count.
    assert any(
        record.name == "daemon"
        and "jobs: cannot load" in record.getMessage()
        and reason in record.getMessage()
        for record in caplog.records
    ), [record.getMessage() for record in caplog.records]


def test_an_absolute_script_outside_the_job_directory_is_refused(workspace: Path, tmp_path: Path):
    outside = tmp_path / "elsewhere.sh"
    outside.write_text("#!/bin/sh\n", encoding="utf-8")
    _write_spec_job(workspace, "abs", HOURLY + f'script = "{outside.as_posix()}"\n')

    assert jobs.load_job(workspace, "abs") is None


def test_has_goal_matches_the_pickers_non_empty_test(tmp_path: Path):
    assert not jobs.has_goal(tmp_path)  # no goal.md at all
    (tmp_path / "goal.md").write_text("  \n", encoding="utf-8")
    assert not jobs.has_goal(tmp_path)  # whitespace only is not a goal
    (tmp_path / "goal.md").write_text(GOAL_TEXT, encoding="utf-8")
    assert jobs.has_goal(tmp_path)


def test_an_invalid_job_is_never_armed_by_the_daemon(
    workspace: Path, daemon: Daemon, caplog
):
    _write_spec_job(workspace, "empty", 'schedule = "interval"\ninterval = "1h"\n')
    _write_job(workspace, "fine", spec='schedule = "interval"\ninterval = "1h"\n')
    ws = _register(workspace)

    with caplog.at_level(logging.WARNING, logger="daemon"):
        daemon.discover()
        daemon.check_in(ws)

    assert trigger_job(ws, "fine") in daemon._sched._jobs
    assert trigger_job(ws, "empty") not in daemon._sched._jobs
    assert not list((workspace / ".backseat" / "tasks").glob("job-*"))
    assert any("jobs: cannot load" in r.getMessage() for r in caplog.records)


# --- script jobs: the guard, the stdout tail, the lane file set ---------------


def test_unfinished_lane_names_the_lane_that_holds_the_fire_off(workspace: Path):
    _write_job(workspace, "report")
    tasks = workspace / ".backseat" / "tasks"
    assert jobs.unfinished_lane(workspace, "report") is None  # no lanes at all

    done = _lane(tasks, "job-report-20260101-060000", status=TaskStatus.COMPLETE)
    assert jobs.unfinished_lane(workspace, "report") is None  # complete holds nothing

    # Interrupted debris (no goal.md) never holds the guard.
    (tasks / "job-report-20260102-060000-debris").mkdir()
    assert jobs.unfinished_lane(workspace, "report") is None

    fresh = _lane(tasks, "job-report-20260103-060000")  # goal.md, no state.json yet
    assert jobs.unfinished_lane(workspace, "report") == fresh
    # The prefix rule of destinations(): another job's lane is not this job's.
    other = _lane(tasks, "job-report-tickets-20260104-060000")
    _complete(fresh)
    assert jobs.unfinished_lane(workspace, "report") is None
    assert jobs.unfinished_lane(workspace, "report-tickets") == other
    assert done.exists()


def test_read_tail_returns_the_last_bytes_or_the_whole_file(tmp_path: Path):
    path = tmp_path / "out.log"
    path.write_bytes(b"0123456789")
    assert jobs.read_tail(path, 4) == b"6789"
    assert jobs.read_tail(path, 10) == b"0123456789"
    assert jobs.read_tail(path, 99) == b"0123456789"
    path.write_bytes(b"")
    assert jobs.read_tail(path, 4) == b""
    with pytest.raises(OSError):
        jobs.read_tail(tmp_path / "missing.log", 4)


def test_the_stdout_tail_lands_in_the_lane_capped_at_65536_bytes(workspace: Path):
    _write_job(workspace, "checks")
    out = b"HEAD\n" + b"filler 0123456789\n" * 4500 + b"TAIL\n"
    assert len(out) > jobs.STDOUT_TAIL_BYTES == 65536
    log = workspace / "stdout.log"
    log.write_bytes(out)

    lane = jobs.fire(
        workspace,
        "checks",
        now=_utc(2026, 1, 6, 6),
        script_stdout=jobs.read_tail(log, jobs.STDOUT_TAIL_BYTES),
    )

    assert lane is not None
    body = (lane / jobs.JOB_STDOUT_NAME).read_bytes()
    assert len(body) == 65536
    assert body == out[-65536:]  # byte for byte the end of the log
    assert body.endswith(b"TAIL\n") and b"HEAD" not in body
    # fire caps on its own too, so an oversized argument cannot widen the file.
    _complete(lane)
    again = jobs.fire(workspace, "checks", now=_utc(2026, 1, 8, 6), script_stdout=out)
    assert again is not None
    assert (again / jobs.JOB_STDOUT_NAME).read_bytes() == out[-65536:]


def test_a_tail_cut_inside_a_multibyte_character_is_written_as_cut(workspace: Path):
    _write_job(workspace, "checks")
    out = ("\u20ac" * 30000).encode("utf-8")  # three bytes each: 90000 bytes
    tail = out[-jobs.STDOUT_TAIL_BYTES :]
    assert 0x80 <= tail[0] < 0xC0  # starts on a continuation byte: cut mid-character

    lane = jobs.fire(workspace, "checks", now=_utc(2026, 1, 6, 6), script_stdout=tail)

    assert lane is not None
    body = (lane / jobs.JOB_STDOUT_NAME).read_bytes()
    assert body == tail
    assert body.decode("utf-8", errors="ignore").strip("\u20ac") == ""  # nothing to choke on


def test_the_stdout_file_is_written_before_goal_md_and_only_when_given(
    workspace: Path, monkeypatch
):
    job_dir = _write_job(workspace, "checks")
    (job_dir / "config.toml").write_text('[models]\nprimary = "opus"\n', encoding="utf-8")
    (job_dir / "checklist.json").write_text('{"steps": {}, "remarks": []}', encoding="utf-8")
    for entry in job_dir.iterdir():
        os.utime(entry, (1000, 1000))
    seen: list[bool] = []
    real_copy = jobs.shutil.copy

    def spy_copy(src, dst, **kwargs):
        if Path(dst).name == "goal.md":  # the signal file: the stdout must already be there
            seen.append((Path(dst).parent / jobs.JOB_STDOUT_NAME).exists())
        return real_copy(src, dst, **kwargs)

    monkeypatch.setattr(jobs.shutil, "copy", spy_copy)

    with_stdout = jobs.fire(
        workspace, "checks", now=_utc(2026, 1, 6, 6), script_stdout=b"hello\n"
    )

    assert seen == [True]
    assert with_stdout is not None
    mtimes = {path.name: path.stat().st_mtime for path in with_stdout.iterdir()}
    assert set(mtimes) == {"goal.md", "config.toml", "checklist.json", jobs.JOB_STDOUT_NAME}
    assert mtimes["goal.md"] == max(mtimes.values())  # goal.md still lands last
    assert (with_stdout / jobs.JOB_STDOUT_NAME).read_bytes() == b"hello\n"

    # No stdout argument, no file: a goal-only lane is exactly the template, and
    # an empty stdout still says "a script ran" with an empty file.
    _complete(with_stdout)
    plain = jobs.fire(workspace, "checks", now=_utc(2026, 1, 7, 6))
    assert plain is not None
    assert {path.name for path in plain.iterdir()} == {"goal.md", "config.toml", "checklist.json"}
    _complete(plain)
    empty = jobs.fire(workspace, "checks", now=_utc(2026, 1, 8, 6), script_stdout=b"")
    assert empty is not None and (empty / jobs.JOB_STDOUT_NAME).read_bytes() == b""
    assert not (workspace / ".backseat" / "job-runs").exists()  # fire never makes run dirs


def test_fire_leaves_the_template_directory_pristine(workspace: Path):
    job_dir = _write_spec_job(
        workspace,
        "checks",
        HOURLY + 'script = "check.sh"\n',
        goal=GOAL_TEXT,
        files={"check.sh": "#!/bin/sh\necho hi\n"},
    )

    def snapshot() -> dict[str, bytes]:
        files = sorted(p for p in job_dir.rglob("*") if p.is_file())
        return {str(p.relative_to(job_dir)): p.read_bytes() for p in files}

    before = snapshot()
    lane = jobs.fire(workspace, "checks", now=_utc(2026, 1, 6, 6), script_stdout=b"hi\n")

    assert lane is not None
    assert snapshot() == before  # nothing written into the template
    assert sorted(p.name for p in job_dir.iterdir()) == ["check.sh", "goal.md", "job.toml"]
    # The script and job.toml travel with the lane copy, plus the stdout file.
    assert {p.name for p in lane.iterdir()} == {
        "check.sh",
        "goal.md",
        "job.toml",
        jobs.JOB_STDOUT_NAME,
    }
    assert not (workspace / ".backseat" / "job-runs").exists()


# --- the job lane name and the first-prompt block -----------------------------


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("job-nightly-20260101-060000", "nightly"),
        ("job-nightly-20260101-060000-2", "nightly"),  # a same-second fire's suffix
        ("job-a-b-20260101-060000", "a-b"),  # hyphens belong to the slug
        ("job-nightly", None),
        ("job--20260101-060000", None),  # no slug
        ("nightly-20260101-060000", None),
        ("xjob-nightly-20260101-060000", None),
        ("job-nightly-20260101-060000.bak", None),
        ("demo", None),
    ],
)
def test_job_lane_slug_reads_the_name_a_fire_gives_its_lane(name: str, slug: str | None):
    assert jobs.job_lane_slug(name) == slug


def test_every_lane_fire_creates_is_a_job_lane(workspace: Path):
    _write_job(workspace, "report")

    first = jobs.fire(workspace, "report", now=_utc(2026, 1, 1, 6))
    _complete(first)
    second = jobs.fire(workspace, "report", now=_utc(2026, 1, 1, 6))  # the same second

    assert first is not None and second is not None and first != second
    assert [jobs.job_lane_slug(lane.name) for lane in (first, second)] == ["report", "report"]


def test_prompt_block_is_empty_for_a_lane_that_is_not_a_job_lane(tmp_path: Path):
    (tmp_path / jobs.JOB_STDOUT_NAME).write_bytes(b"output\n")

    assert jobs.prompt_block("demo", tmp_path) == ""


def test_prompt_block_reads_what_fire_wrote(workspace: Path):
    _write_job(workspace, "report")
    lane = jobs.fire(workspace, "report", now=_utc(2026, 1, 1, 6), script_stdout=b"row 1\nrow 2\n")
    assert lane is not None

    block = jobs.prompt_block(lane.name, lane)

    assert block == (
        'This session was triggered by an automated job ("report"), '
        "not by a person typing a request now.\n\n"
        "Job script state:\n---\nrow 1\nrow 2\n\n---"
    )


def test_prompt_block_leaves_the_note_alone_when_the_output_cannot_be_read(tmp_path: Path):
    (tmp_path / jobs.JOB_STDOUT_NAME).mkdir()  # exists, but is not a file

    block = jobs.prompt_block("job-report-20260101-060000", tmp_path)

    assert block.startswith("This session was triggered by an automated job")
    assert "Job script state:" not in block


# --- an invalid job never reaches the pump ------------------------------------


def test_the_pump_never_fires_an_invalid_job_past_its_would_be_time(
    workspace: Path, daemon: Daemon, clock: FakeClock, monkeypatch
):
    """Every invalid variant stays unarmed, and nothing of it shows on disk."""
    spec = 'schedule = "interval"\ninterval = "1h"\n'
    (workspace / ".backseat" / "jobs").mkdir(parents=True)
    (workspace / ".backseat" / "jobs" / "x.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    _write_spec_job(workspace, "no-script-no-goal", spec)
    _write_spec_job(workspace, "blank-goal", spec, goal=" \n\t\n")
    _write_spec_job(workspace, "traversal", spec + 'script = "../x.sh"\n', goal=GOAL_TEXT)
    _write_spec_job(workspace, "missing-script", spec + 'script = "nope.sh"\n', goal=GOAL_TEXT)
    _write_spec_job(
        workspace, "bad-timeout", spec + 'script = "a.sh"\ntimeout = "abc"\n', files={"a.sh": ""}
    )
    _write_job(workspace, "fine", spec=spec)  # the control: its fire proves the pump got there
    invalid = [
        "no-script-no-goal", "blank-goal", "traversal", "missing-script", "bad-timeout",
    ]
    ws = _register(workspace)
    daemon.discover()
    daemon.check_in(ws)
    assert trigger_job(ws, "fine") in daemon._sched._jobs
    for slug in invalid:
        assert trigger_job(ws, slug) not in daemon._sched._jobs, slug

    fired: list[str] = []
    real_fire = jobs.fire

    def recording_fire(workspace_arg, slug, **kwargs):
        fired.append(slug)
        return real_fire(workspace_arg, slug, **kwargs)

    monkeypatch.setattr(jobs, "fire", recording_fire)

    def advancing_wait(timeout: float | None) -> bool:
        if clock.now >= 3600.0:  # every fire due at the 3600 boundary has been served
            daemon.stop()
            return False
        assert timeout is not None, "pump idled with deadlines pending"
        clock.advance(timeout)
        return False

    daemon._sched._wait = advancing_wait
    daemon._sched.run()

    assert clock.now >= 3600.0 and fired == ["fine"]
    tasks = workspace / ".backseat" / "tasks"
    (lane,) = tasks.glob("job-*")  # one lane, and it is the control job's
    assert lane.name.startswith("job-fine-")
    assert not (workspace / ".backseat" / "job-runs").exists()


def test_load_jobs_unreadable_jobs_dir_is_empty(workspace: Path, monkeypatch):
    """An unreadable ``.backseat/jobs`` counts as no jobs: the daemon's
    check-in cannot die on it (2-plan §1 Req 3, best-effort like the watch)."""
    root = workspace / ".backseat" / "jobs"
    root.mkdir(parents=True)

    def boom(self):
        raise OSError("jobs dir unreadable")

    monkeypatch.setattr(Path, "iterdir", boom)

    assert jobs.load_jobs(workspace) == {}
