"""jobrun: the file logic (run directories, ordering, retention, records) and the runner.

The first half starts no process. The runner half runs real ``#!/bin/sh`` or python
scripts and, where a test needs a runner of its own, a real python subprocess calling
``run_job`` or the ``run-job`` command. Evidence is on disk: lanes, run records,
logs, marker files, and pids that really are gone. Every process a test starts is
registered with the ``strays`` fixture, which fails the test if one outlives it.
"""

from __future__ import annotations

import json
import logging
import os
import select
import shlex
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from backseat_harness import __version__, db, jobrun, jobs, spawn, storage
from backseat_harness.cli import main
from backseat_harness.config import TaskPaths
from backseat_harness.daemon import _job_runner_argv
from backseat_harness.models import TaskState, TaskStatus

#: 2026-01-06 06:00:07 UTC.
NOW = 1767679207.0
STAMP = "20260106-060007"


@pytest.fixture
def far_tz(monkeypatch):
    """A local zone 14 hours from UTC, so local and UTC stamps cannot coincide."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only")
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _runs(workspace: Path) -> Path:
    runs = jobrun.runs_dir(workspace, "nightly")
    runs.mkdir(parents=True)
    return runs


def _record(**overrides) -> jobrun.RunRecord:
    base = {
        "run": STAMP,
        "started_at": NOW,
        "timeout_s": 1800.0,
        "runner_pid": 4242,
        "runner_start": 99.5,
    }
    return jobrun.RunRecord(**{**base, **overrides})


# --- layout ----------------------------------------------------------------------


def test_runs_live_under_job_runs_outside_tasks_and_jobs(workspace: Path):
    runs = jobrun.runs_dir(workspace, "nightly")

    assert runs == workspace / ".backseat" / "job-runs" / "nightly"
    assert not runs.exists()  # a path, not a creation
    for template_or_lane_root in ("tasks", "jobs"):
        assert (workspace / ".backseat" / template_or_lane_root) not in runs.parents


# --- next_run_name ---------------------------------------------------------------


def test_next_run_name_is_the_utc_stamp_and_creates_nothing(workspace: Path, far_tz):
    runs = jobrun.runs_dir(workspace, "nightly")

    name = jobrun.next_run_name(runs, NOW)

    assert name == STAMP
    # The local rendering differs here, so a localtime implementation fails this.
    assert time.strftime(jobs._STAMP_FORMAT, time.localtime(NOW)) != STAMP
    assert not runs.exists()  # picking a name made no directory, not even the parent


def test_next_run_name_suffixes_a_taken_stamp(workspace: Path):
    runs = _runs(workspace)
    (runs / STAMP).mkdir()
    assert jobrun.next_run_name(runs, NOW) == f"{STAMP}-2"
    (runs / f"{STAMP}-2").mkdir()
    assert jobrun.next_run_name(runs, NOW) == f"{STAMP}-3"
    # A different second is its own stamp, untouched by the collision.
    assert jobrun.next_run_name(runs, NOW + 1) == "20260106-060008"


def test_next_run_name_defaults_to_the_current_time(workspace: Path):
    before = time.strftime(jobs._STAMP_FORMAT, time.gmtime())
    name = jobrun.next_run_name(jobrun.runs_dir(workspace, "nightly"))
    after = time.strftime(jobs._STAMP_FORMAT, time.gmtime())
    assert before <= name <= after


# --- ordering and retention --------------------------------------------------------


def test_runs_order_by_stamp_then_integer_suffix(workspace: Path):
    runs = _runs(workspace)
    older, newer = "20260105-235959", "20260106-060008"
    for name in (older, STAMP, f"{STAMP}-2", f"{STAMP}-9", f"{STAMP}-10", newer):
        (runs / name).mkdir()
    # Not runs: the claim file, the runner log, a stray file and directories whose
    # names are not run names.
    (runs / "running.json").write_text("{}", encoding="utf-8")
    (runs / "runner.log").write_text("", encoding="utf-8")
    (runs / f"{STAMP}.txt").write_text("", encoding="utf-8")
    (runs / "notes").mkdir()
    (runs / "20260106").mkdir()

    assert [p.name for p in jobrun.list_runs(runs)] == [
        newer,
        f"{STAMP}-10",  # numeric, so after -9; a name sort would put it before -2
        f"{STAMP}-9",
        f"{STAMP}-2",
        STAMP,
        older,
    ]


def test_list_runs_of_a_missing_directory_is_empty(workspace: Path):
    assert jobrun.list_runs(jobrun.runs_dir(workspace, "never-ran")) == []


def test_prune_keeps_the_newest_ten_by_stamp_and_integer_suffix(workspace: Path):
    runs = _runs(workspace)
    older = "20260105-235959"
    (runs / older).mkdir()
    # Thirteen runs in one second: STAMP, then -2 .. -13, each a real directory
    # picked the way a run picks it.
    names = []
    for _ in range(13):
        name = jobrun.next_run_name(runs, NOW)
        (runs / name).mkdir()
        (runs / name / "run.json").write_text("{}", encoding="utf-8")
        names.append(name)
    assert names[0] == STAMP and names[-1] == f"{STAMP}-13"
    (runs / "running.json").write_text("{}", encoding="utf-8")
    (runs / "runner.log").write_text("log", encoding="utf-8")
    (runs / "notes").mkdir()

    jobrun.prune_runs(runs)

    survivors = sorted(p.name for p in runs.iterdir() if p.is_dir() and p.name != "notes")
    assert jobs.RUN_KEEP == 10
    # The newest ten are -4 .. -13; a name sort would have kept -2 and -3 instead.
    assert survivors == sorted(f"{STAMP}-{n}" for n in range(4, 14))
    assert not (runs / older).exists()
    assert not (runs / STAMP).exists() and not (runs / f"{STAMP}-2").exists()
    # Only run directories count and only they go: the rest is left alone.
    assert (runs / "running.json").is_file()
    assert (runs / "runner.log").read_text(encoding="utf-8") == "log"
    assert (runs / "notes").is_dir()


def test_prune_with_fewer_runs_than_the_limit_deletes_nothing(workspace: Path):
    runs = _runs(workspace)
    for n in range(1, 4):
        (runs / f"2026010{n}-060000").mkdir()
    jobrun.prune_runs(runs)
    assert len(jobrun.list_runs(runs)) == 3
    jobrun.prune_runs(jobrun.runs_dir(workspace, "missing"))  # absent dir: a no-op


def test_prune_warns_and_carries_on_when_one_delete_fails(workspace: Path, monkeypatch, caplog):
    runs = _runs(workspace)
    for n in range(1, 6):
        (runs / f"2026010{n}-060000").mkdir()
    real_rmtree = jobrun.shutil.rmtree

    def flaky(path, *args, **kwargs):
        if Path(path).name == "20260102-060000":
            raise OSError("locked")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(jobrun.shutil, "rmtree", flaky)

    with caplog.at_level(logging.WARNING, logger="daemon"):
        jobrun.prune_runs(runs, keep=2)

    assert sorted(p.name for p in jobrun.list_runs(runs)) == [
        "20260102-060000",  # the one that would not go
        "20260104-060000",
        "20260105-060000",
    ]
    messages = [r.getMessage() for r in caplog.records]
    assert any("cannot delete" in m and "locked" in m for m in messages)


# --- the run record --------------------------------------------------------------


def test_a_record_round_trips_through_atomic_json(workspace: Path):
    path = jobrun.runs_dir(workspace, "nightly") / jobrun.RUNNING_NAME
    record = _record(script_pid=4343, script_start=100.25)

    jobrun.write_record(path, record)  # creates the parents, like storage.atomic_write

    assert jobrun.read_record(path) == record
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["run"] == STAMP and on_disk["outcome"] is None and on_disk["exit_code"] is None
    assert path.read_text(encoding="utf-8").endswith("\n")
    assert [p.name for p in path.parent.iterdir()] == [jobrun.RUNNING_NAME]  # no temp debris

    final = _record(
        script_pid=4343,
        script_start=100.25,
        outcome="failed",
        exit_code=7,
        ended_at=NOW + 3,
    )
    jobrun.write_record(path, final)  # a rewrite replaces, it does not append
    assert jobrun.read_record(path) == final


def test_a_record_ignores_unknown_keys_but_needs_its_required_ones():
    ok = json.dumps({**_record().__dict__, "added_later": 1})
    assert jobrun.RunRecord.from_json(ok) == _record()

    missing = {k: v for k, v in _record().__dict__.items() if k != "runner_pid"}
    with pytest.raises(ValueError, match="bad run record"):
        jobrun.RunRecord.from_json(json.dumps(missing))


@pytest.mark.parametrize("text", ["", "{", "[1, 2]", "null", "\"x\""])
def test_a_record_that_is_not_a_record_is_a_value_error(text: str):
    with pytest.raises(ValueError):
        jobrun.RunRecord.from_json(text)


def test_reading_a_missing_record_is_an_os_error(workspace: Path):
    with pytest.raises(OSError):
        jobrun.read_record(workspace / "nope.json")


def test_next_run_name_does_not_reuse_a_pruned_plain_stamp(workspace: Path):
    """After pruning removes the plain stamp, a same-second run must sort newest."""
    runs = _runs(workspace)
    for suffix in ("-2", "-3"):
        (runs / f"{STAMP}{suffix}").mkdir()

    assert jobrun.next_run_name(runs, NOW) == f"{STAMP}-4"


# --- the runner: helpers ----------------------------------------------------------

posix_only = pytest.mark.skipif(os.name == "nt", reason="real #!/bin/sh scripts")

#: A script that holds its run open until a ``release`` file appears, with a
#: background child of its own to prove the whole tree is killed. ``fast`` makes
#: it return at once (for a second run that must not wait).
HOLD = """\
echo x >> counter
echo $$ > script.pid
[ -e fast ] && exit 0
sleep 600 &
echo $! > child.pid
while [ ! -e release ]; do sleep 0.1; done
kill $! 2>/dev/null
"""

#: A python process that calls run_job the way the ``run-job`` command will, with
#: the echo written straight to its own stdout and stderr.
RUNNER_SRC = textwrap.dedent(
    """\
    import signal, sys
    signal.signal(signal.SIGINT, signal.default_int_handler)
    from backseat_harness import jobrun

    def echo(stream, data):
        out = sys.stdout if stream == "stdout" else sys.stderr
        out.buffer.write(data)
        out.buffer.flush()

    try:
        result = jobrun.run_job(sys.argv[1], sys.argv[2], echo=echo)
    except KeyboardInterrupt:
        sys.exit(130)
    print("RESULT", result.outcome, result.detail, file=sys.stderr, flush=True)
    """
)


def _alive(pid: int) -> bool:
    """Running, as opposed to gone or a zombie (which both pid_exists and pid_live read live)."""
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_for(predicate: Callable[[], object], what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _wait_gone(pid: int, what: str, timeout: float = 10.0) -> None:
    _wait_for(lambda: not _alive(pid), f"{what} (pid {pid}) to be gone", timeout)


class Strays:
    """Every process a test starts, checked at teardown: a test that leaves one fails.

    Covers the real runners and wrappers a test launches, and every script or
    child it ran: a script runs with the workspace as its cwd, so any live process
    whose cwd is the workspace is one of the test's, whatever pid files and
    records say (a second run overwrites those).
    """

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.procs: list[subprocess.Popen] = []

    def launch(self, argv: list[str], **kwargs) -> subprocess.Popen:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, **kwargs)
        self.procs.append(proc)
        return proc

    def runner(self, slug: str, cwd: Path | None = None) -> subprocess.Popen:
        argv = [sys.executable, "-c", RUNNER_SRC, str(self.workspace), slug]
        return self.launch(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd)

    def _in_workspace(self) -> list[int]:
        found = []
        for proc in psutil.process_iter():
            try:
                if proc.pid == os.getpid() or proc.status() == psutil.STATUS_ZOMBIE:
                    continue
                if Path(proc.cwd()).resolve() == self.workspace:
                    found.append(proc.pid)
            except (psutil.Error, OSError):
                continue
        return found

    def check_and_clean(self) -> list[int]:
        leaked = [p.pid for p in self.procs if p.poll() is None]
        leaked += [pid for pid in self._in_workspace() if pid not in leaked]
        for pid in leaked:
            spawn.kill_pid_tree(pid)
        for proc in self.procs:
            try:
                proc.communicate(timeout=10)
            except (subprocess.TimeoutExpired, ValueError):
                proc.kill()
        return leaked


@pytest.fixture
def strays(tmp_path: Path):
    root = tmp_path.resolve()
    (root / ".backseat" / "tasks").mkdir(parents=True)
    registry = Strays(root)
    yield registry
    leaked = registry.check_and_clean()
    assert not leaked, f"test left processes running: {leaked}"


@pytest.fixture
def ws(strays: Strays) -> Path:
    return strays.workspace


def _make_job(
    ws: Path,
    slug: str = "checks",
    body: str = "exit 0\n",
    *,
    goal: bool = True,
    timeout: str | None = None,
    shebang: str = "#!/bin/sh\n",
    executable: bool = True,
) -> Path:
    job_dir = ws / ".backseat" / "jobs" / slug
    job_dir.mkdir(parents=True)
    spec = 'schedule = "hourly"\nscript = "check.sh"\n'
    if timeout is not None:
        spec += f'timeout = "{timeout}"\n'
    (job_dir / "job.toml").write_text(spec, encoding="utf-8")
    script = job_dir / "check.sh"
    script.write_text(shebang + body, encoding="utf-8")
    script.chmod(0o755 if executable else 0o644)
    if goal:
        (job_dir / "goal.md").write_text("Look at the checks.\n", encoding="utf-8")
    return job_dir


def _lanes(ws: Path, slug: str = "checks") -> list[Path]:
    return sorted((ws / ".backseat" / "tasks").glob(f"job-{slug}-*"))


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _dead_process() -> tuple[int, float]:
    """A pid and start that name a process which has exited and been reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    start = db.process_start(proc.pid)
    proc.wait()
    return proc.pid, start


def _stale_record(run: str = "20260101-050000", **overrides) -> jobrun.RunRecord:
    pid, start = _dead_process()
    fields = {
        "run": run,
        "started_at": time.time() - 100,
        "timeout_s": 1800.0,
        "runner_pid": pid,
        "runner_start": start,
    }
    return jobrun.RunRecord(**{**fields, **overrides})


def _plant(ws: Path, record: jobrun.RunRecord, slug: str = "checks") -> Path:
    path = jobrun.runs_dir(ws, slug) / jobrun.RUNNING_NAME
    jobrun.write_record(path, record)
    return path


def _expire(path: Path) -> None:
    """Rewrite the claim as started long enough ago to be past timeout plus grace."""
    record = jobrun.read_record(path)
    age = record.timeout_s + jobrun.ORPHAN_GRACE_S + 5
    expired = jobrun.RunRecord(**{**record.__dict__, "started_at": time.time() - age})
    jobrun.write_record(path, expired)


def _lane_with_goal(ws: Path, name: str, status: TaskStatus | None = None) -> Path:
    lane = ws / ".backseat" / "tasks" / name
    lane.mkdir(parents=True)
    (lane / "goal.md").write_text("Do the thing.\n", encoding="utf-8")
    if status is not None:
        storage.save_state(TaskPaths(lane), TaskState(slug=lane.name, status=status))
    return lane


# --- the runner: run, gate, record --------------------------------------------------


@posix_only
def test_exit_zero_with_a_goal_creates_the_lane_holding_the_stdout(ws: Path):
    _make_job(ws, body="echo hello\ntouch marker\n")

    result = jobrun.run_job(ws, "checks")

    assert (result.outcome, result.exit_code, result.detail) == ("ok", 0, None)
    (lane,) = _lanes(ws)
    assert result.lane == lane
    assert (lane / jobs.JOB_STDOUT_NAME).read_bytes() == b"hello\n"
    mtimes = {p.name: p.stat().st_mtime for p in lane.iterdir()}
    assert set(mtimes) == {"goal.md", "job.toml", "check.sh", jobs.JOB_STDOUT_NAME}
    assert mtimes["goal.md"] == max(mtimes.values())  # goal.md still lands last
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code, record.run) == ("ok", 0, result.run_dir.name)
    assert record.runner_pid == os.getpid() and record.script_pid is not None
    assert (result.run_dir / jobrun.STDOUT_LOG_NAME).read_bytes() == b"hello\n"
    assert (ws / "marker").exists()  # the script really ran, in the workspace root
    assert not (jobrun.runs_dir(ws, "checks") / jobrun.RUNNING_NAME).exists()


@posix_only
def test_a_non_zero_exit_is_failed_and_creates_no_lane(ws: Path):
    _make_job(ws, body="echo boom >&2\ntouch marker\nexit 7\n")

    result = jobrun.run_job(ws, "checks")

    assert (result.outcome, result.exit_code, result.lane) == ("failed", 7, None)
    assert (ws / "marker").exists()  # it did run
    assert _lanes(ws) == []
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code) == ("failed", 7)
    assert (result.run_dir / jobrun.STDERR_LOG_NAME).read_bytes() == b"boom\n"
    assert not (jobrun.runs_dir(ws, "checks") / jobrun.RUNNING_NAME).exists()


@posix_only
def test_a_timeout_kills_the_whole_tree_and_creates_no_lane(ws: Path):
    _make_job(ws, body="echo $$ > script.pid\nsleep 600 &\necho $! > child.pid\nwait\n")

    started = time.monotonic()
    result = jobrun.run_job(ws, "checks", timeout_s=0.5)
    elapsed = time.monotonic() - started

    assert (result.outcome, result.exit_code, result.lane) == ("timeout", None, None)
    assert elapsed < 10
    script_pid = int((ws / "script.pid").read_text(encoding="utf-8"))
    child_pid = int((ws / "child.pid").read_text(encoding="utf-8"))
    # The grandchild is gone too: the tree was killed, not just the direct child.
    _wait_gone(script_pid, "the script", timeout=5)
    _wait_gone(child_pid, "the script's child", timeout=5)
    assert _lanes(ws) == []
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code) == ("timeout", None)


@posix_only
@pytest.mark.parametrize("status", [None, TaskStatus.CONTINUE])
def test_an_unfinished_lane_skips_the_fire_before_the_script_starts(
    ws: Path, status, capsys
):
    _make_job(ws, body="touch marker\n")
    lane = _lane_with_goal(ws, "job-checks-20260101-060000", status)
    stale = _plant(ws, _stale_record())
    before = stale.read_bytes()

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "skipped" and lane.name in (result.detail or "")
    assert not (ws / "marker").exists()  # the script never started
    # The lane guard ran first: the stale claim was not even looked at.
    assert stale.read_bytes() == before
    assert [p.name for p in jobrun.list_runs(stale.parent)] == []
    assert "orphaned" not in capsys.readouterr().err

    storage.save_state(TaskPaths(lane), TaskState(slug=lane.name, status=TaskStatus.COMPLETE))
    again = jobrun.run_job(ws, "checks")
    assert again.outcome == "ok"
    assert (ws / "marker").exists()
    assert len(_lanes(ws)) == 2


@posix_only
@pytest.mark.parametrize(("code", "outcome"), [(0, "ok"), (1, "failed")])
def test_a_script_only_job_leaves_a_record_and_no_lane(ws: Path, code: int, outcome: str):
    _make_job(ws, body=f"exit {code}\n", goal=False)

    result = jobrun.run_job(ws, "checks")

    assert (result.outcome, result.exit_code, result.lane) == (outcome, code, None)
    assert _lanes(ws) == []
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code) == (outcome, code)


@posix_only
def test_a_goal_only_job_fires_as_before_and_makes_no_run_files(ws: Path):
    job_dir = ws / ".backseat" / "jobs" / "report"
    job_dir.mkdir(parents=True)
    (job_dir / "job.toml").write_text('schedule = "hourly"\n', encoding="utf-8")
    (job_dir / "goal.md").write_text("Report.\n", encoding="utf-8")
    (job_dir / "config.toml").write_text('[models]\nprimary = "opus"\n', encoding="utf-8")
    (job_dir / "checklist.json").write_text('{"steps": {}, "remarks": []}', encoding="utf-8")

    result = jobrun.run_job(ws, "report")

    assert result.outcome == "ok" and result.lane is not None
    assert {p.name for p in result.lane.iterdir()} == {
        "goal.md",
        "job.toml",
        "config.toml",
        "checklist.json",
    }
    assert not (ws / ".backseat" / "job-runs").exists()


@posix_only
def test_a_lane_that_appears_during_the_run_is_skipped_but_the_run_is_recorded(ws: Path):
    """``fire`` re-checks its guard inside the claim: it must not make a second lane."""
    lane = ".backseat/tasks/job-checks-20260101-060000"
    _make_job(ws, body=f"mkdir -p {lane}\necho goal > {lane}/goal.md\necho hi\n")

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "skipped" and result.detail == "lane appeared during the run"
    assert [p.name for p in _lanes(ws)] == ["job-checks-20260101-060000"]
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code) == ("ok", 0)
    assert not (jobrun.runs_dir(ws, "checks") / jobrun.RUNNING_NAME).exists()


def test_an_unknown_or_invalid_job_is_refused_with_no_side_effects(ws: Path):
    empty = ws / ".backseat" / "jobs" / "empty"
    empty.mkdir(parents=True)
    (empty / "job.toml").write_text('schedule = "hourly"\n', encoding="utf-8")

    for slug in ("empty", "nope"):
        with pytest.raises(jobrun.JobNotRunnable):
            jobrun.run_job(ws, slug)
    assert not (ws / ".backseat" / "job-runs").exists()
    assert _lanes(ws, "empty") == []


# --- the runner: concurrency and orphans --------------------------------------------


def _held_run(strays: Strays, slug: str = "checks") -> subprocess.Popen:
    """A real runner process whose script is up and holding the run open."""
    proc = strays.runner(slug)
    ws = strays.workspace
    _wait_for(lambda: (ws / "child.pid").exists(), "the script to start")
    return proc


@posix_only
def test_a_second_run_while_the_first_is_live_is_skipped(ws: Path, strays: Strays):
    _make_job(ws, body=HOLD, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    first = _held_run(strays)
    (name,) = [p.name for p in jobrun.list_runs(runs)]

    # A bounded timeout, so a regression that starts the script fails instead of hanging.
    result = jobrun.run_job(ws, "checks", timeout_s=5)

    assert (result.outcome, result.detail) == ("skipped", "still running")
    assert _lines(ws / "counter") == 1  # the second run never started the script
    # It made no directory: the claim comes before the mkdir.
    assert [p.name for p in jobrun.list_runs(runs)] == [name]
    assert jobrun.read_record(runs / jobrun.RUNNING_NAME).run == name

    (ws / "release").write_text("", encoding="utf-8")
    _, err = first.communicate(timeout=15)
    assert first.returncode == 0 and b"RESULT ok" in err
    assert not (runs / jobrun.RUNNING_NAME).exists()
    third = jobrun.run_job(ws, "checks")
    assert third.outcome == "ok"
    assert _lines(ws / "counter") == 2  # once the first was done, the script ran again


@posix_only
def test_a_dead_runner_leaves_a_live_script_to_run_then_it_is_published_orphaned(
    ws: Path, strays: Strays, capsys
):
    _make_job(ws, body=HOLD)
    runs = jobrun.runs_dir(ws, "checks")
    runner = _held_run(strays)
    record = jobrun.read_record(runs / jobrun.RUNNING_NAME)
    runner.kill()
    runner.wait(timeout=10)
    # The script outlives its runner: it is still running, not a zombie.
    assert _alive(record.script_pid)

    skipped = jobrun.run_job(ws, "checks", timeout_s=5)

    assert (skipped.outcome, skipped.detail) == ("skipped", "still running")
    assert _lines(ws / "counter") == 1  # not started a second time
    assert (runs / jobrun.RUNNING_NAME).is_file()  # nothing was killed early
    assert _alive(record.script_pid)

    (ws / "release").write_text("", encoding="utf-8")
    _wait_gone(record.script_pid, "the orphaned script")
    assert _lanes(ws) == []
    capsys.readouterr()

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok" and result.run_dir.name > record.run
    orphan = jobrun.read_record(runs / record.run / jobrun.RECORD_NAME)
    assert orphan.outcome == "orphaned"
    assert orphan.detail == "runner died and the script ended"
    assert "orphaned" in capsys.readouterr().err
    assert not (runs / jobrun.RUNNING_NAME).exists()
    assert _lines(ws / "counter") == 2
    # Only the new run made a lane; the orphan's agent part was skipped.
    assert _lanes(ws) == [result.lane]


@posix_only
def test_a_run_past_its_timeout_and_grace_is_killed_by_the_next_run(ws: Path, strays: Strays):
    _make_job(ws, body=HOLD, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    runner = _held_run(strays)
    record = jobrun.read_record(runs / jobrun.RUNNING_NAME)
    child_pid = int((ws / "child.pid").read_text(encoding="utf-8"))
    runner.kill()
    runner.wait(timeout=10)
    _expire(runs / jobrun.RUNNING_NAME)
    (ws / "fast").write_text("", encoding="utf-8")  # the new run's script returns at once

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok"
    _wait_gone(record.script_pid, "the expired script")
    _wait_gone(child_pid, "the expired script's child")
    orphan = jobrun.read_record(runs / record.run / jobrun.RECORD_NAME)
    assert orphan.outcome == "orphaned"
    assert orphan.detail == "run outlived its timeout and was killed"
    assert _lines(ws / "counter") == 2


@posix_only
def test_an_expired_runner_is_killed_by_pid_not_by_its_shared_process_group(
    ws: Path, strays: Strays
):
    """A runner started by hand shares its shell's group; the owner's shell must live."""
    _make_job(ws, body=HOLD, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    runner_argv = [sys.executable, "-c", RUNNER_SRC, str(ws), "checks"]
    wrapper = strays.launch(
        ["sh", "-c", f"{shlex.join(runner_argv)} & sleep 600"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_for(lambda: (ws / "child.pid").exists(), "the script to start")
    record = jobrun.read_record(runs / jobrun.RUNNING_NAME)
    assert record.runner_pid != wrapper.pid
    assert os.getpgid(record.runner_pid) == os.getpgid(wrapper.pid)  # the premise
    _expire(runs / jobrun.RUNNING_NAME)
    (ws / "fast").write_text("", encoding="utf-8")

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok"
    _wait_gone(record.runner_pid, "the expired runner")
    _wait_gone(record.script_pid, "the expired script")
    assert _alive(wrapper.pid)  # a group kill would have taken the shell with it
    assert jobrun.read_record(runs / record.run / jobrun.RECORD_NAME).outcome == "orphaned"
    spawn.kill_pid_tree(wrapper.pid)  # the test's own cleanup, by group
    wrapper.wait(timeout=10)


@posix_only
def test_a_record_that_already_has_its_outcome_is_published_not_orphaned(ws: Path, capsys):
    _make_job(ws, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    done = _stale_record(outcome="ok", exit_code=0, ended_at=time.time() - 50)
    (runs / done.run).mkdir(parents=True)
    _plant(ws, done)

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok"
    assert jobrun.read_record(runs / done.run / jobrun.RECORD_NAME) == done  # untouched
    assert "orphaned" not in capsys.readouterr().err
    assert not (runs / jobrun.RUNNING_NAME).exists()


@posix_only
def test_a_claim_that_died_before_its_directory_is_published_orphaned(ws: Path):
    _make_job(ws, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    record = _stale_record()
    _plant(ws, record)
    assert not (runs / record.run).exists()

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok"
    published = jobrun.read_record(runs / record.run / jobrun.RECORD_NAME)
    assert published.outcome == "orphaned" and published.script_pid is None


@posix_only
def test_an_unreadable_claim_blocks_while_young_and_is_removed_once_old(ws: Path):
    _make_job(ws, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    runs.mkdir(parents=True)
    claim = runs / jobrun.RUNNING_NAME
    claim.write_text("", encoding="utf-8")  # the instant between create and write

    young = jobrun.run_job(ws, "checks")

    assert (young.outcome, young.detail) == ("skipped", "still running")
    assert claim.exists()
    old = time.time() - jobrun.ORPHAN_GRACE_S - 5
    os.utime(claim, (old, old))
    assert jobrun.run_job(ws, "checks").outcome == "ok"
    assert not claim.exists()


@posix_only
def test_reconcile_stands_down_when_the_claim_changed_hands(ws: Path, monkeypatch):
    """Compare-before-unlink: the stale judgment is re-checked before the claim is retired."""
    runs = jobrun.runs_dir(ws, "checks")
    stale = _stale_record()
    _plant(ws, stale)
    winner = jobrun.RunRecord(
        run="20260101-060000",
        started_at=time.time(),
        timeout_s=1800.0,
        runner_pid=os.getpid(),
        runner_start=db.process_start(os.getpid()),
    )
    real_write = jobrun.write_record

    def lose_the_race(path, record):
        real_write(path, record)  # our orphaned stamp lands ...
        real_write(path, winner)  # ... and another process wins the claim after it

    monkeypatch.setattr(jobrun, "write_record", lose_the_race)
    state, found = jobrun.claim_state(runs, time.time())
    assert state == "stale"

    freed = jobrun.reconcile(runs, "checks", state, found, time.time())

    assert freed is False
    assert jobrun.read_record(runs / jobrun.RUNNING_NAME) == winner  # theirs, untouched
    assert not (runs / stale.run / jobrun.RECORD_NAME).exists()


# --- the runner: output, retention, environment, Ctrl-C -----------------------------

PYTHON = f"#!{sys.executable}\n"


@posix_only
def test_the_stdout_tail_in_the_lane_is_the_last_65536_bytes_of_the_log(ws: Path):
    body = (
        "import sys\n"
        "sys.stdout.write('HEAD\\n')\n"
        "sys.stdout.write('filler line 0123456789\\n' * 4000)\n"
        "sys.stdout.write('TAIL\\n')\n"
    )
    _make_job(ws, body=body, shebang=PYTHON)

    result = jobrun.run_job(ws, "checks")

    log = (result.run_dir / jobrun.STDOUT_LOG_NAME).read_bytes()
    assert len(log) > jobs.STDOUT_TAIL_BYTES
    tail = (result.lane / jobs.JOB_STDOUT_NAME).read_bytes()
    assert len(tail) == 65536 and tail == log[-65536:]
    assert tail.endswith(b"TAIL\n") and b"HEAD" not in tail


@posix_only
def test_a_tail_cut_inside_a_multibyte_character_is_kept_as_cut(ws: Path):
    body = "import sys\nsys.stdout.buffer.write(('\\u20ac' * 30000).encode('utf-8'))\n"
    _make_job(ws, body=body, shebang=PYTHON)

    result = jobrun.run_job(ws, "checks")

    log = (result.run_dir / jobrun.STDOUT_LOG_NAME).read_bytes()
    tail = (result.lane / jobs.JOB_STDOUT_NAME).read_bytes()
    assert tail == log[-65536:] and 0x80 <= tail[0] < 0xC0  # cut mid-character, byte for byte
    tail.decode("utf-8", errors="ignore")  # and decoding it for a prompt raises nothing


@posix_only
def test_real_runs_keep_the_newest_ten_run_directories(ws: Path):
    _make_job(ws, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    runs.mkdir(parents=True)
    (runs / "runner.log").write_text("log", encoding="utf-8")
    (runs / "notes.txt").write_text("mine", encoding="utf-8")

    names = [jobrun.run_job(ws, "checks").run_dir.name for _ in range(12)]

    assert len(set(names)) == 12  # same-second runs got their own suffixed directories
    assert sorted(p.name for p in runs.iterdir() if p.is_dir()) == sorted(names[2:])
    assert [p.name for p in jobrun.list_runs(runs)] == names[:1:-1]  # newest first
    assert (runs / "runner.log").read_text(encoding="utf-8") == "log"
    assert (runs / "notes.txt").read_text(encoding="utf-8") == "mine"
    assert not (runs / jobrun.RUNNING_NAME).exists()
    for name in names[2:]:
        assert (runs / name / jobrun.RECORD_NAME).is_file()


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


@posix_only
def test_runs_never_write_into_the_job_template_or_its_lanes(ws: Path):
    _make_job(ws, "good", body="echo fine\n")
    _make_job(ws, "bad", body="exit 3\n")
    _make_job(ws, "only", body="echo only\n", goal=False)
    templates = ws / ".backseat" / "jobs"
    before = _tree(templates)

    results = [jobrun.run_job(ws, slug) for slug in ("good", "bad", "only")]

    assert [r.outcome for r in results] == ["ok", "failed", "ok"]
    assert _tree(templates) == before  # not a file added, removed or changed
    (lane,) = _lanes(ws, "good")
    assert not {p.name for p in lane.iterdir()} & {"job-runs", "stdout.log", "run.json"}
    for slug in ("good", "bad", "only"):
        runs = ws / ".backseat" / "job-runs" / slug
        (run,) = jobrun.list_runs(runs)
        assert (run / jobrun.STDOUT_LOG_NAME).is_file() and (run / jobrun.RECORD_NAME).is_file()


@posix_only
@pytest.mark.parametrize(
    ("variant", "shebang", "executable"),
    [
        ("no-execute-bit", "#!/bin/sh\n", False),
        ("bad-interpreter", "#!/nonexistent/interp\n", True),
    ],
)
def test_a_script_that_cannot_start_is_a_recorded_failure(
    ws: Path, variant: str, shebang: str, executable: bool
):
    _make_job(ws, body="exit 0\n", shebang=shebang, executable=executable)

    result = jobrun.run_job(ws, "checks")  # no exception reaches the caller

    assert (result.outcome, result.exit_code, result.lane) == ("failed", None, None)
    assert result.detail and "cannot start the script" in result.detail
    record = jobrun.read_record(result.run_dir / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code, record.detail) == ("failed", None, result.detail)
    assert record.script_pid is None
    assert _lanes(ws) == []
    assert not (jobrun.runs_dir(ws, "checks") / jobrun.RUNNING_NAME).exists()


@posix_only
def test_echo_receives_each_stream_as_the_script_writes_it(ws: Path):
    _make_job(ws, body="echo out1\necho err1 >&2\necho out2\n", goal=False)
    seen: dict[str, bytes] = {"stdout": b"", "stderr": b""}

    def echo(stream: str, data: bytes) -> None:
        seen[stream] += data

    result = jobrun.run_job(ws, "checks", echo=echo)

    assert seen == {"stdout": b"out1\nout2\n", "stderr": b"err1\n"}
    assert (result.run_dir / jobrun.STDOUT_LOG_NAME).read_bytes() == seen["stdout"]
    assert (result.run_dir / jobrun.STDERR_LOG_NAME).read_bytes() == seen["stderr"]


@posix_only
def test_a_runner_echoes_a_line_while_the_script_is_still_running(ws: Path, strays: Strays):
    body = "echo first\nwhile [ ! -e release ]; do sleep 0.1; done\necho last\n"
    _make_job(ws, body=body, goal=False)
    runner = strays.runner("checks")
    assert runner.stdout is not None
    fd = runner.stdout.fileno()

    got = b""
    deadline = time.monotonic() + 15
    while b"first\n" not in got and time.monotonic() < deadline:
        if select.select([fd], [], [], 0.2)[0]:
            got += os.read(fd, 4096)

    # The line arrived over the pipe before the script was allowed to finish, so
    # the echo is live and not an end-of-run dump.
    assert got == b"first\n" and not (ws / "release").exists()
    (ws / "release").write_text("", encoding="utf-8")
    out, _ = runner.communicate(timeout=15)
    assert out == b"last\n" and runner.returncode == 0


@posix_only
def test_the_script_gets_the_workspace_as_cwd_and_the_job_environment(ws: Path):
    body = (
        "import json, os, subprocess\n"
        "version = subprocess.run(\n"
        "    [os.environ['BACKSEAT_PYTHON'], '-m', 'backseat_harness.cli', '--version'],\n"
        "    capture_output=True, text=True,\n"
        ")\n"
        "keys = ['PWD', 'BACKSEAT_JOB_DIR', 'BACKSEAT_WORKSPACE', 'BACKSEAT_JOB_SLUG',\n"
        "        'BACKSEAT_JOB_RUN_DIR', 'BACKSEAT_PYTHON']\n"
        "print(json.dumps({'cwd': os.getcwd(), 'version': [version.returncode, version.stdout],\n"
        "                  **{k: os.environ.get(k) for k in keys}}))\n"
    )
    _make_job(ws, body=body, shebang=PYTHON, goal=False)
    assert Path.cwd().resolve() != ws  # the runner is elsewhere: PWD must still be the workspace

    result = jobrun.run_job(ws, "checks")

    assert result.outcome == "ok", result.detail
    seen = json.loads((result.run_dir / jobrun.STDOUT_LOG_NAME).read_text(encoding="utf-8"))
    assert Path(seen["cwd"]).resolve() == ws and seen["PWD"] == str(ws)
    assert seen["BACKSEAT_WORKSPACE"] == str(ws)
    assert seen["BACKSEAT_JOB_DIR"] == str(ws / ".backseat" / "jobs" / "checks")
    assert seen["BACKSEAT_JOB_SLUG"] == "checks"
    assert seen["BACKSEAT_JOB_RUN_DIR"] == str(result.run_dir) and result.run_dir.is_dir()
    assert seen["BACKSEAT_PYTHON"] == sys.executable
    code, text = seen["version"]  # the interpreter it was given really runs the harness CLI
    assert code == 0 and __version__ in text


@posix_only
def test_ctrl_c_in_the_foreground_kills_the_script_and_records_the_run(
    ws: Path, strays: Strays
):
    _make_job(ws, body=HOLD)
    runs = jobrun.runs_dir(ws, "checks")
    runner = _held_run(strays)
    script_pid = int((ws / "script.pid").read_text(encoding="utf-8"))
    child_pid = int((ws / "child.pid").read_text(encoding="utf-8"))

    runner.send_signal(signal.SIGINT)
    runner.communicate(timeout=15)

    assert runner.returncode == 130
    _wait_gone(script_pid, "the script")
    _wait_gone(child_pid, "the script's child")
    (run,) = jobrun.list_runs(runs)
    record = jobrun.read_record(run / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code, record.detail) == ("failed", None, "Ctrl-C")
    assert not (runs / jobrun.RUNNING_NAME).exists()
    assert _lanes(ws) == []  # the agent part was skipped


@posix_only
def test_a_zombie_runner_does_not_hold_the_claim(ws: Path):
    """An exited but unreaped process reads live through db.pid_live; it has ended."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        _wait_for(
            lambda: psutil.Process(proc.pid).status() == psutil.STATUS_ZOMBIE, "a zombie"
        )
        start = db.process_start(proc.pid)
        assert db.pid_live(proc.pid, start)  # the trap: pid_live says it is still there
        runs = jobrun.runs_dir(ws, "checks")
        record = jobrun.RunRecord("20260101-050000", time.time(), 1800.0, proc.pid, start)
        jobrun.write_record(runs / jobrun.RUNNING_NAME, record)

        state, _ = jobrun.claim_state(runs, time.time())
    finally:
        proc.wait(timeout=10)

    assert state == "stale"


# --- run_status (the web page's reading of a job's last run) ---------------------------


@pytest.mark.parametrize(
    ("fields", "label"),
    [
        ({"outcome": "ok", "exit_code": 0}, "ok (exit 0)"),
        ({"outcome": "failed", "exit_code": 7}, "failed (exit 7)"),
        ({"outcome": "failed", "detail": "cannot start"}, "failed (no exit status)"),
        ({"outcome": "timeout"}, "timed out"),
        ({"outcome": "orphaned"}, "orphaned"),
    ],
)
def test_run_status_labels_the_newest_published_run(workspace: Path, fields, label):
    runs = _runs(workspace)
    older = jobrun.RunRecord("20260101-050000", NOW, 60.0, 1, 1.0, outcome="failed", exit_code=1)
    newer = jobrun.RunRecord(STAMP, NOW, 60.0, 1, 1.0, **fields)
    for record in (older, newer):
        (runs / record.run).mkdir()
        jobrun.write_record(runs / record.run / jobrun.RECORD_NAME, record)
    (runs / "20260107-000000").mkdir()  # newer still, but no run.json: ignored

    status = jobrun.run_status(workspace, "nightly", NOW + 1)

    assert (status.label, status.run, status.started_at) == (label, STAMP, NOW)


def test_run_status_of_a_job_that_never_ran(workspace: Path):
    assert jobrun.run_status(workspace, "nightly", NOW).label == "never run"
    _runs(workspace)
    assert jobrun.run_status(workspace, "nightly", NOW).label == "never run"


def test_run_status_reads_a_claim_without_touching_it(workspace: Path):
    runs = _runs(workspace)
    path = runs / jobrun.RUNNING_NAME
    live = jobrun.RunRecord(STAMP, time.time(), 1800.0, os.getpid(), db.process_start(os.getpid()))
    jobrun.write_record(path, live)
    assert jobrun.run_status(workspace, "nightly", time.time()).label == "running"

    pid, start = _dead_process()
    dead = jobrun.RunRecord(STAMP, time.time() - 100, 1800.0, pid, start)
    jobrun.write_record(path, dead)
    before = path.read_bytes()
    assert jobrun.run_status(workspace, "nightly", time.time()).label == "orphaned"
    assert path.read_bytes() == before and not (runs / STAMP).exists()  # read-only

    finished = jobrun.RunRecord(**{**dead.__dict__, "outcome": "ok", "exit_code": 0})
    jobrun.write_record(path, finished)
    assert jobrun.run_status(workspace, "nightly", time.time()).label == "ok (exit 0)"


# --- the run-job command ------------------------------------------------------------


def _run_job_cli(ws: Path, slug: str = "checks") -> int:
    return main(["-C", str(ws), "run-job", slug])


def _raw_job(ws: Path, slug: str, toml: str, files: dict[str, str] | None = None) -> None:
    job_dir = ws / ".backseat" / "jobs" / slug
    job_dir.mkdir(parents=True)
    (job_dir / "job.toml").write_text(toml, encoding="utf-8")
    for name, text in (files or {}).items():
        (job_dir / name).write_text(text, encoding="utf-8")


@posix_only
def test_run_job_exit_zero_with_a_goal_echoes_stdout_and_creates_the_lane(ws: Path, capsys):
    _make_job(ws, body="echo hello\ntouch marker\n")

    rc = _run_job_cli(ws)

    out, err = capsys.readouterr()
    assert rc == 0
    assert out == "hello\n"  # stdout is the script's stdout and nothing else
    (lane,) = _lanes(ws)
    assert (ws / "marker").exists()
    assert err.strip().splitlines() == [f"ok: checks (exit 0, lane {lane.name})"]
    assert (lane / jobs.JOB_STDOUT_NAME).read_text(encoding="utf-8") == "hello\n"
    (run,) = jobrun.list_runs(jobrun.runs_dir(ws, "checks"))
    record = jobrun.read_record(run / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code) == ("ok", 0)


@posix_only
def test_run_job_with_a_failing_script_is_rc_1_and_creates_no_lane(ws: Path, capsys):
    _make_job(ws, body="echo boom >&2\ntouch marker\nexit 7\n")

    rc = _run_job_cli(ws)

    out, err = capsys.readouterr()
    assert rc == 1 and out == ""
    assert err.splitlines() == ["boom", "failed: checks (exit 7)"]
    assert (ws / "marker").exists() and _lanes(ws) == []


@posix_only
def test_run_job_with_a_timeout_is_rc_1_and_kills_the_tree(ws: Path, capsys, monkeypatch):
    _make_job(ws, body="echo $$ > script.pid\nsleep 600 &\necho $! > child.pid\nwait\n")
    real = jobrun.run_job
    # job.toml cannot say less than a minute; the command passes no timeout of its own.
    monkeypatch.setattr(jobrun, "run_job", lambda *a, **kw: real(*a, timeout_s=0.5, **kw))

    rc = _run_job_cli(ws)

    _, err = capsys.readouterr()
    assert rc == 1
    assert err.strip() == "timeout: checks (killed after 0.5s)"
    _wait_gone(int((ws / "script.pid").read_text(encoding="utf-8")), "the script")
    _wait_gone(int((ws / "child.pid").read_text(encoding="utf-8")), "the script's child")
    assert _lanes(ws) == []


@posix_only
def test_run_job_with_a_script_that_cannot_start_is_rc_1(ws: Path, capsys):
    _make_job(ws, body="exit 0\n", executable=False)

    rc = _run_job_cli(ws)

    _, err = capsys.readouterr()
    assert rc == 1 and err.startswith("failed: checks (") and _lanes(ws) == []


def test_run_job_of_an_unknown_job_is_rc_2_and_touches_nothing(ws: Path, capsys):
    rc = _run_job_cli(ws, "nope")

    out, err = capsys.readouterr()
    assert rc == 2 and out == ""
    assert "nope: unknown or invalid job" in err
    assert not (ws / ".backseat" / "job-runs").exists()


@pytest.mark.parametrize(
    ("toml", "files"),
    [
        ('schedule = "hourly"\n', {}),  # no script and no goal.md
        ('schedule = "hourly"\n', {"goal.md": " \n\t\n"}),  # a goal.md with nothing in it
        ('schedule = "hourly"\nscript = "../x"\n', {"goal.md": "Goal.\n"}),
        ('schedule = "hourly"\nscript = "missing.sh"\n', {"goal.md": "Goal.\n"}),
        ('schedule = "hourly"\nscript = "s.sh"\ntimeout = "abc"\n', {"s.sh": "exit 0\n"}),
    ],
    ids=["nothing", "blank-goal", "outside", "missing-script", "bad-timeout"],
)
def test_run_job_of_an_invalid_job_is_rc_2_with_no_side_effects(
    ws: Path, capsys, toml: str, files: dict[str, str]
):
    _raw_job(ws, "bad", toml, files)

    rc = _run_job_cli(ws, "bad")

    _, err = capsys.readouterr()
    assert rc == 2 and "bad: unknown or invalid job" in err
    assert not (ws / ".backseat" / "job-runs").exists() and _lanes(ws, "bad") == []


@posix_only
def test_run_job_of_a_goal_only_job_creates_its_lane_through_jobs_fire(
    ws: Path, capsys, monkeypatch
):
    _raw_job(ws, "nightly", 'schedule = "hourly"\n', {"goal.md": "Review.\n"})
    calls: list[tuple] = []
    real_fire = jobs.fire

    def spy(workspace, slug, **kwargs):
        calls.append((Path(workspace), slug, kwargs))
        return real_fire(workspace, slug, **kwargs)

    monkeypatch.setattr(jobs, "fire", spy)

    rc = _run_job_cli(ws, "nightly")

    out, err = capsys.readouterr()
    (lane,) = _lanes(ws, "nightly")
    assert rc == 0 and out == ""
    assert err.strip() == f"ok: nightly (lane {lane.name})"
    # The one call is the plain fire a scheduled goal-only job makes: no script tail.
    assert [(w, s, "script_stdout" in kw) for w, s, kw in calls] == [(ws, "nightly", False)]
    assert not (ws / ".backseat" / "job-runs").exists()


@posix_only
@pytest.mark.parametrize("status", [None, TaskStatus.CONTINUE])
def test_run_job_skips_on_an_unfinished_lane_before_anything_starts(
    ws: Path, capsys, status: TaskStatus | None
):
    _make_job(ws, body="touch marker\n")
    lane = _lane_with_goal(ws, "job-checks-20260101-060000", status)
    # A stale claim that a reconcile would act on: the lane guard must come first.
    stale = _plant(ws, _stale_record())
    before = stale.read_bytes()

    rc = _run_job_cli(ws)

    out, err = capsys.readouterr()
    assert rc == 0 and out == ""
    assert err.strip() == f"skipped: unfinished lane {lane.name}"
    assert not (ws / "marker").exists()
    assert stale.read_bytes() == before
    assert jobrun.list_runs(jobrun.runs_dir(ws, "checks")) == []

    # Once the lane is complete the same command runs the script and makes a new lane.
    storage.save_state(TaskPaths(lane), TaskState(slug=lane.name, status=TaskStatus.COMPLETE))
    assert _run_job_cli(ws) == 0
    assert (ws / "marker").exists() and len(_lanes(ws)) == 2


# The same command as a real process, started with the argv the daemon builds for a
# scheduled script fire (``Daemon._job_runner_argv``): what the daemon spawns is what runs.


def _restore_sigint() -> None:
    """A terminal's child has the default SIGINT; a test runner's may have it ignored."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _daemon_runner(strays: Strays, slug: str = "checks") -> subprocess.Popen:
    argv = _job_runner_argv(str(strays.workspace), slug)
    return strays.launch(
        argv,
        cwd=strays.workspace,  # the daemon spawns it in the workspace
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=_restore_sigint,
    )


@posix_only
@pytest.mark.parametrize(("body", "rc"), [("echo hi\ntouch marker\n", 0), ("echo hi\nexit 7\n", 1)])
def test_the_runner_argv_the_daemon_builds_runs_a_job_for_real(
    ws: Path, strays: Strays, body: str, rc: int
):
    _make_job(ws, body=body)

    proc = _daemon_runner(strays)
    out, err = proc.communicate(timeout=30)

    assert proc.returncode == rc and out == b"hi\n"
    assert b"Traceback" not in err
    if rc == 0:
        (lane,) = _lanes(ws)
        assert (ws / "marker").exists()
        assert err.decode().strip() == f"ok: checks (exit 0, lane {lane.name})"
        assert (lane / jobs.JOB_STDOUT_NAME).read_text(encoding="utf-8") == "hi\n"
    else:
        assert err.decode().strip() == "failed: checks (exit 7)" and _lanes(ws) == []
    (run,) = jobrun.list_runs(jobrun.runs_dir(ws, "checks"))
    assert jobrun.read_record(run / jobrun.RECORD_NAME).exit_code == (0 if rc == 0 else 7)


@posix_only
def test_run_job_echoes_a_line_while_the_script_is_still_running(ws: Path, strays: Strays):
    """stdout is a pipe here, so only a flush after each chunk gets the line out."""
    body = "echo first\nwhile [ ! -e release ]; do sleep 0.1; done\necho last\n"
    _make_job(ws, body=body, goal=False)
    proc = _daemon_runner(strays)
    assert proc.stdout is not None
    fd = proc.stdout.fileno()

    got = b""
    deadline = time.monotonic() + 15
    while b"first\n" not in got and time.monotonic() < deadline:
        if select.select([fd], [], [], 0.2)[0]:
            got += os.read(fd, 4096)

    # The line crossed the pipe while the script was still held, not at the end of the run.
    assert got == b"first\n" and not (ws / "release").exists()
    (ws / "release").write_text("", encoding="utf-8")
    out, err = proc.communicate(timeout=15)
    assert out == b"last\n" and proc.returncode == 0
    assert err.decode().strip() == "ok: checks (exit 0)"


@posix_only
def test_a_second_run_job_while_the_first_is_live_is_skipped_with_rc_0(
    ws: Path, strays: Strays, capsys
):
    _make_job(ws, body=HOLD, goal=False)
    runs = jobrun.runs_dir(ws, "checks")
    first = _daemon_runner(strays)
    _wait_for(lambda: (ws / "child.pid").exists(), "the script to start")
    (name,) = [p.name for p in jobrun.list_runs(runs)]

    rc = _run_job_cli(ws)

    out, err = capsys.readouterr()
    assert rc == 0 and out == "" and err == "skipped: still running\n"
    assert _lines(ws / "counter") == 1  # the second run never started the script
    assert [p.name for p in jobrun.list_runs(runs)] == [name]
    assert jobrun.read_record(runs / jobrun.RUNNING_NAME).run == name

    (ws / "release").write_text("", encoding="utf-8")
    first.communicate(timeout=15)
    assert first.returncode == 0
    assert _run_job_cli(ws) == 0 and _lines(ws / "counter") == 2


@posix_only
def test_ctrl_c_on_run_job_is_rc_130_with_no_traceback(ws: Path, strays: Strays):
    _make_job(ws, body=HOLD)
    runs = jobrun.runs_dir(ws, "checks")
    proc = _daemon_runner(strays)
    _wait_for(lambda: (ws / "child.pid").exists(), "the script to start")
    script_pid = int((ws / "script.pid").read_text(encoding="utf-8"))
    child_pid = int((ws / "child.pid").read_text(encoding="utf-8"))

    proc.send_signal(signal.SIGINT)
    _, err = proc.communicate(timeout=15)

    assert proc.returncode == 130
    assert b"Traceback" not in err and b"KeyboardInterrupt" not in err
    assert err.decode().strip() == "interrupted: checks (recorded as failed)"
    _wait_gone(script_pid, "the script")
    _wait_gone(child_pid, "the script's child")
    (run,) = jobrun.list_runs(runs)
    record = jobrun.read_record(run / jobrun.RECORD_NAME)
    assert (record.outcome, record.exit_code, record.detail) == ("failed", None, "Ctrl-C")
    assert not (runs / jobrun.RUNNING_NAME).exists() and _lanes(ws) == []


@posix_only
def test_run_job_accepts_a_relative_workspace(ws: Path, capsys, monkeypatch):
    _make_job(ws, body="pwd > where\n", goal=False)
    monkeypatch.chdir(ws)

    rc = main(["-C", ".", "run-job", "checks"])

    assert rc == 0 and capsys.readouterr().err.strip() == "ok: checks (exit 0)"
    assert (ws / "where").read_text(encoding="utf-8").strip() == str(ws)


@posix_only
def test_run_job_of_an_invalid_job_as_a_process_names_the_reason_on_stderr(
    ws: Path, strays: Strays
):
    _raw_job(ws, "bad", 'schedule = "hourly"\n')

    proc = _daemon_runner(strays, "bad")
    out, err = proc.communicate(timeout=30)

    assert proc.returncode == 2 and out == b""
    text = err.decode()
    assert "bad: unknown or invalid job" in text and "Traceback" not in text
    # The loader's own warning says why, on the same stream, with no logging set up.
    assert "cannot load" in text and "script or a non-empty goal.md" in text


# --- a skip leaves no trace; a run is named by its UTC instant ----------------------


@posix_only
@pytest.mark.parametrize("status", [None, TaskStatus.CONTINUE])
def test_an_unfinished_lane_makes_no_claim_and_no_run_directory(
    ws: Path, capsys, status: TaskStatus | None
):
    """With no stale claim in the way, the skip leaves no trace under job-runs/."""
    _make_job(ws, body="touch marker\n")
    lane = _lane_with_goal(ws, "job-checks-20260101-060000", status)

    rc = _run_job_cli(ws)

    out, err = capsys.readouterr()
    assert rc == 0 and out == ""
    assert err.strip() == f"skipped: unfinished lane {lane.name}"
    assert not (ws / "marker").exists()  # the script never started
    assert not (ws / ".backseat" / "job-runs").exists()  # no claim, no run directory


@posix_only
def test_a_real_run_is_named_by_the_fixed_utc_instant_whatever_the_local_zone(ws: Path, far_tz):
    """The run directory name is the gmtime rendering of ``now``, TZ far from UTC."""
    _make_job(ws, goal=False)
    assert time.strftime(jobs._STAMP_FORMAT, time.localtime(NOW)) != STAMP  # the premise
    runs = jobrun.runs_dir(ws, "checks")

    first = jobrun.run_job(ws, "checks", now=NOW)
    second = jobrun.run_job(ws, "checks", now=NOW)  # the same second: a suffixed run

    assert first.run_dir == runs / STAMP
    assert second.run_dir == runs / f"{STAMP}-2"
    assert STAMP == time.strftime("%Y%m%d-%H%M%S", time.gmtime(NOW))
    for run in (first, second):
        assert jobrun.read_record(run.run_dir / jobrun.RECORD_NAME).run == run.run_dir.name
