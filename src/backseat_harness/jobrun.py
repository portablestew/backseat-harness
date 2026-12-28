"""Script-job runs: the on-disk layout, the run record and the runner.

The layout, per job::

    .backseat/job-runs/[slug]/
        running.json          in-flight claim and record (present only while a run is
                              in flight, or its runner died)
        [stamp][-N]/          one directory per run, stamped in UTC
            stdout.log  stderr.log  run.json

The tree sits outside ``tasks/`` (so it is never mistaken for a lane) and outside
``jobs/`` (so it is never copied into one). The first half of the module is file
logic only (paths, the record, naming, ordering, retention). The second half is
the runner, :func:`run_job`: the one function behind both the scheduled fire (the
daemon spawns ``run-job``) and the foreground command, so the two cannot drift.

Run directories are named by the lane stamp format in UTC, so a local clock step
(DST, say) cannot make new runs sort among older ones, and are ordered by
``(stamp, integer suffix)``: a same-second collision gets ``-2``, ``-3``, … and
``-10`` must come after ``-9`` rather than before ``-2``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

import psutil

from backseat_harness import db, jobs, spawn, storage

RUNS_DIR_NAME = "job-runs"
RUNNING_NAME = "running.json"
RECORD_NAME = "run.json"
STDOUT_LOG_NAME = "stdout.log"
STDERR_LOG_NAME = "stderr.log"

_RUN_NAME_RE = re.compile(r"^(?P<stamp>\d{8}-\d{6})(?:-(?P<suffix>\d+))?$")


@dataclass
class RunRecord:
    """One run's record: ``running.json`` while in flight, ``run.json`` after.

    ``outcome`` is None until the run has one, then ``ok``, ``failed``,
    ``timeout`` or ``orphaned``; ``exit_code`` is None unless the script exited;
    ``detail`` carries a start error message, a Ctrl-C note or a reconcile reason.
    """

    #: The run directory name.
    run: str
    #: Wall epoch of the claim, and the timeout in force for the run.
    started_at: float
    timeout_s: float
    #: The ``run-job`` process: its pid and ``db.process_start``.
    runner_pid: int
    runner_start: float
    #: The script's pid and start; None before it launched.
    script_pid: int | None = None
    script_start: float | None = None
    outcome: str | None = None
    exit_code: int | None = None
    ended_at: float | None = None
    detail: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> RunRecord:
        """Parse a record; ``ValueError`` on anything that is not one.

        Unknown keys are ignored, so a record written by a newer harness still
        reads. A missing required key is an error, not a default.
        """
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError(f"run record must be a JSON object, got {type(data).__name__}")
        known = {f.name for f in fields(cls)}
        try:
            return cls(**{key: value for key, value in data.items() if key in known})
        except TypeError as exc:
            raise ValueError(f"bad run record: {exc}") from exc


def runs_dir(workspace: Path | str, slug: str) -> Path:
    """``.backseat/job-runs/[slug]`` (not created)."""
    return Path(workspace) / ".backseat" / RUNS_DIR_NAME / slug


def read_record(path: Path) -> RunRecord:
    """Read ``running.json`` or a ``run.json``; ``OSError`` or ``ValueError`` if unusable."""
    return RunRecord.from_json(path.read_text(encoding="utf-8"))


def write_record(path: Path, record: RunRecord) -> None:
    """Atomically write ``record`` to ``path`` (creating its parents)."""
    storage.atomic_write(path, record.to_json())


def next_run_name(runs: Path, now: float | None = None) -> str:
    """The next free run directory name under ``runs``; nothing is created.

    The UTC lane stamp, with a ``-2``, ``-3``, … suffix when the stamp is taken.
    The suffix goes one past the highest one in use, not into the first gap:
    after pruning removes the plain stamp, a same-second run must not reuse it,
    because it would sort as the oldest and be pruned straight away. It only
    picks: the claim comes first and the directory is made after it, so a run
    that loses the claim leaves no debris.
    """
    stamp = time.strftime(jobs._STAMP_FORMAT, time.gmtime(now if now is not None else time.time()))
    highest = 0
    if runs.is_dir():
        for path in runs.iterdir():
            match = _RUN_NAME_RE.match(path.name)
            if match is not None and match.group("stamp") == stamp:
                highest = max(highest, int(match.group("suffix") or 1))
    return stamp if highest == 0 else f"{stamp}-{highest + 1}"


def _run_key(path: Path) -> tuple[str, int]:
    match = _RUN_NAME_RE.match(path.name)
    assert match is not None  # list_runs only passes matching names
    return match.group("stamp"), int(match.group("suffix") or 1)


def list_runs(runs: Path) -> list[Path]:
    """Run directories under ``runs``, newest first by ``(stamp, integer suffix)``.

    Only directories with a run name count: ``running.json`` and anything else a
    person drops in the directory are not runs.
    """
    if not runs.is_dir():
        return []
    found = [p for p in runs.iterdir() if p.is_dir() and _RUN_NAME_RE.match(p.name)]
    return sorted(found, key=_run_key, reverse=True)


def prune_runs(runs: Path, keep: int = jobs.RUN_KEEP) -> None:
    """Delete all but the newest ``keep`` run directories, warning on failure.

    The shape of ``KEEP_COMPLETED`` pruning in :func:`jobs.fire`.
    """
    for stale in list_runs(runs)[keep:]:
        try:
            shutil.rmtree(stale)
        except OSError as exc:
            logging.getLogger("daemon").warning("jobs: cannot delete %s: %s", stale, exc)


# --- the runner ---------------------------------------------------------------

#: Past ``started_at + timeout_s`` plus this, a record is expired whatever its pids
#: say. Also how long an empty or unparseable ``running.json`` (the instant between
#: its create and its first write) is trusted to be a claim in progress.
ORPHAN_GRACE_S = 60.0
#: How often a running script's logs are echoed and its deadline checked.
POLL_S = 0.2
#: How long to wait for a killed script to be reaped.
KILL_WAIT_S = 10.0

#: ``echo(stream, data)``: ``stream`` is ``"stdout"`` or ``"stderr"``; ``data`` the
#: new bytes the script wrote since the last call.
Echo = Callable[[str, bytes], None]

_logger = logging.getLogger("daemon")


class JobNotRunnable(Exception):
    """The job is unknown, deleted or invalid (``load_job`` warned). The CLI's rc 2."""


@dataclass
class JobRunResult:
    """What one :func:`run_job` call did.

    ``outcome`` is ``ok``, ``failed``, ``timeout`` or ``skipped``. ``skipped`` means
    a guard held (``detail`` says which) or the lane could not be created after a
    good run; nothing else ran, or, for the second case, the run record says ``ok``.
    """

    outcome: str
    exit_code: int | None = None
    #: The agent lane created for this run, if any.
    lane: Path | None = None
    run_dir: Path | None = None
    detail: str | None = None


@dataclass(frozen=True)
class RunStatus:
    """A job's last run as the web page shows it (read-only)."""

    label: str
    started_at: float | None = None
    run: str | None = None


def _warn(what: str, exc: BaseException) -> None:
    _logger.warning("jobs: %s: %s", what, exc)


def _note(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _claim(path: Path, record: RunRecord) -> bool:
    """Exclusive-create ``running.json`` holding ``record``; False if it exists.

    The exclusive create of one fixed name is the only atomic claim that works
    without file locks (which Windows lacks): of two runs, exactly one wins.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(record.to_json())
    return True


def _running(pid: int | None, start: float | None) -> bool:
    """``db.pid_live``, except that a zombie (exited, not yet reaped) is not running.

    ``pid_live`` reads a zombie as live, and a script whose parent died may sit as a
    zombie under a PID 1 that never reaps. It has ended, so it must not hold the
    job's claim until the expiry arm.
    """
    if not db.pid_live(pid, start):
        return False
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def claim_state(runs: Path, now: float) -> tuple[str, RunRecord | None]:
    """Judge a found ``running.json``: ``none``, ``in_flight``, ``stale`` or ``expired``.

    Expired is past ``started_at + timeout_s + ORPHAN_GRACE_S``, whatever the pids
    say: the arm that ends an orphan that hangs. Otherwise the claim is in flight
    while its runner or its script is running (a zombie is not), and stale once
    neither is. An empty or unparseable file counts as in flight until it is
    ``ORPHAN_GRACE_S`` old, and a ``PermissionError`` on read (Windows, another
    process has it open) as in flight. The record is None when it could not be read.
    """
    path = runs / RUNNING_NAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "none", None
    except OSError:
        return "in_flight", None
    try:
        record = RunRecord.from_json(raw.decode("utf-8"))
        if _RUN_NAME_RE.match(record.run) is None:
            raise ValueError(f"not a run name: {record.run!r}")
        expired = now >= record.started_at + record.timeout_s + ORPHAN_GRACE_S
    except (ValueError, TypeError):
        try:
            age = now - path.stat().st_mtime
        except OSError:
            return "none", None
        return ("in_flight" if age < ORPHAN_GRACE_S else "stale"), None
    if expired:
        return "expired", record
    if _running(record.runner_pid, record.runner_start) or (
        record.script_pid is not None and _running(record.script_pid, record.script_start)
    ):
        return "in_flight", record
    return "stale", record


def _same_claim(path: Path, record: RunRecord | None) -> bool:
    """Does ``running.json`` still hold the claim judged stale? (compare-before-unlink)

    A mismatch means another process reconciled and claimed in between.
    """
    try:
        current = read_record(path)
    except (OSError, ValueError, TypeError):
        return record is None
    return record is not None and (current.run, current.runner_pid) == (
        record.run,
        record.runner_pid,
    )


def _kill_leftovers(record: RunRecord) -> bool:
    """Kill what an expired record still names; True if anything live was signalled.

    Each pid is checked against its recorded start first, so a recycled pid is never
    signalled. The runner dies first, by pid alone, so a stalled runner cannot wake
    later and publish into a claim it no longer owns; it is never killed by process
    group, because a runner started by hand shares its shell's group and the group
    kill would take the owner's wrapper shell with it. The script is always its
    own session leader, so its whole tree goes.
    """
    killed = False
    if record.runner_pid != os.getpid() and _running(record.runner_pid, record.runner_start):
        try:
            psutil.Process(record.runner_pid).kill()
            killed = True
        except psutil.Error:
            pass
    if record.script_pid is not None and _running(record.script_pid, record.script_start):
        spawn.kill_pid_tree(record.script_pid)
        killed = True
    return killed


def reconcile(runs: Path, slug: str, state: str, record: RunRecord | None, now: float) -> bool:
    """Retire a stale or expired ``running.json``; True when the claim path is free.

    A record that already holds an ``outcome`` is published as it stands: a runner
    that died after recording it must not have ``orphaned`` written over a good
    run. Otherwise the record is stamped ``orphaned`` (after killing what an
    expired one still names), the orphan's agent part is skipped, and one
    ``orphaned`` line goes to stderr. Publishing is ``os.replace`` into the run
    directory, preceded by a re-read that must still show the same claim: if
    another process reconciled and claimed in the meantime, this one stands down.
    The microsecond between that re-read and the replace is accepted.
    """
    path = runs / RUNNING_NAME
    if record is None:
        if not _same_claim(path, None):
            return False
        _logger.warning("jobs: removing unreadable %s", path)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            _warn(f"cannot remove {path}", exc)
            return False
        return True
    orphaned = record.outcome is None
    if orphaned:
        killed = _kill_leftovers(record) if state == "expired" else False
        if state != "expired":
            detail = "runner died and the script ended"
        elif killed:
            detail = "run outlived its timeout and was killed"
        else:
            detail = "run outlived its timeout; nothing was left running"
        if not _same_claim(path, record):
            return False
        try:
            write_record(path, replace(record, outcome="orphaned", ended_at=now, detail=detail))
        except OSError as exc:
            _warn(f"cannot stamp {path}", exc)
            return False
    if not _same_claim(path, record):  # compare-before-unlink
        return False
    run_dir = runs / record.run
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        os.replace(path, run_dir / RECORD_NAME)
    except OSError as exc:
        _warn(f"cannot publish {path}", exc)
        return False
    if orphaned:
        _note(f"orphaned: job {slug} run {record.run}: {detail}")
    return True


def _label(record: RunRecord) -> str:
    if record.outcome == "ok":
        return f"ok (exit {record.exit_code})"
    if record.outcome == "failed":
        if record.exit_code is None:
            return "failed (no exit status)"
        return f"failed (exit {record.exit_code})"
    if record.outcome == "timeout":
        return "timed out"
    return record.outcome or "running"


def run_status(workspace: Path | str, slug: str, now: float) -> RunStatus:
    """The last run of ``slug`` for display; reads only, never kills or rewrites.

    A ``running.json`` decides: its record's own outcome if it has one, else
    ``running`` while it is in flight and ``orphaned`` once it is not. With none,
    the newest run directory that has a ``run.json`` decides; a directory with
    neither (a run that lost its claim, or died before its record) is ignored.
    """
    runs = runs_dir(workspace, slug)
    state, record = claim_state(runs, now)
    if state != "none":
        if record is not None and record.outcome is not None:
            return RunStatus(_label(record), record.started_at, record.run)
        label = "running" if state == "in_flight" else "orphaned"
        if record is None:
            return RunStatus(label)
        return RunStatus(label, record.started_at, record.run)
    for run in list_runs(runs):
        try:
            found = read_record(run / RECORD_NAME)
        except (OSError, ValueError, TypeError):
            continue
        return RunStatus(_label(found), found.started_at, run.name)
    return RunStatus("never run")


def _detach_kwargs() -> dict:
    """Popen kwargs giving the script its own session (POSIX) or process group (Windows).

    The timeout kill is by process group (``spawn.kill_pid_tree``), which refuses to
    signal the caller's own group, so the script must not share the runner's.
    The same split ``daemon._detach_kwargs`` and the other launch sites inline.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _env(workspace: Path, job_dir: Path, slug: str, run_dir: Path) -> dict[str, str]:
    """The script's environment: the runner's, plus the ``BACKSEAT_*`` five and ``PWD``.

    ``PWD`` is set because ``cwd=`` alone leaves the inherited one naming the
    caller's directory when the runner was started from elsewhere.
    """
    env = dict(os.environ)
    env.update(
        BACKSEAT_JOB_DIR=str(job_dir),
        BACKSEAT_WORKSPACE=str(workspace),
        BACKSEAT_JOB_SLUG=slug,
        BACKSEAT_JOB_RUN_DIR=str(run_dir),
        # The CLI is launched as ``[sys.executable, "-m", "backseat_harness.cli"]``
        # and never by bare name (spawn.cli_argv), so the interpreter is the thing
        # to hand a script that wants to call it.
        BACKSEAT_PYTHON=sys.executable,
        PWD=str(workspace),
    )
    return env


class _Drain:
    """Feeds ``echo`` the bytes a running script has added to its two logs."""

    def __init__(self, run_dir: Path, echo: Echo | None) -> None:
        self._echo = echo
        self._streams = [
            ["stdout", run_dir / STDOUT_LOG_NAME, 0],
            ["stderr", run_dir / STDERR_LOG_NAME, 0],
        ]

    def pump(self) -> None:
        if self._echo is None:
            return
        for entry in self._streams:
            try:
                with open(entry[1], "rb") as handle:
                    handle.seek(entry[2])
                    data = handle.read()
            except OSError:
                continue
            if data:
                entry[2] += len(data)
                self._echo(entry[0], data)


def _kill_script(proc: subprocess.Popen) -> None:
    """Kill the script's whole tree and reap it."""
    spawn.kill_pid_tree(proc.pid)
    try:
        proc.wait(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.kill()


def _launch(
    workspace: Path, job: jobs.Job, job_dir: Path, run_dir: Path
) -> tuple[subprocess.Popen | None, str | None]:
    """Start the script with its output going straight into the run's two logs.

    The descriptors are the script's own, not a pipe through this process, so its
    output survives the runner. An ``OSError`` (not executable, bad interpreter
    line) is a recorded failure, returned as its message.
    """
    assert job.script is not None
    with open(run_dir / STDOUT_LOG_NAME, "wb") as out, open(run_dir / STDERR_LOG_NAME, "wb") as err:
        try:
            script = jobs.script_path(job_dir, job.script)
            proc = subprocess.Popen(
                [str(script)],
                cwd=workspace,
                env=_env(workspace, job_dir, job.slug, run_dir),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                **_detach_kwargs(),
            )
        except (OSError, ValueError) as exc:
            return None, f"cannot start the script: {exc}"
    return proc, None


def _wait(
    proc: subprocess.Popen, timeout_s: float, drain: _Drain
) -> tuple[str, int | None, str | None]:
    """Wait for the script, echoing as it goes; (outcome, exit_code, detail)."""
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        try:
            code = proc.wait(timeout=max(0.0, min(POLL_S, remaining)))
            break
        except subprocess.TimeoutExpired:
            drain.pump()
            if time.monotonic() >= deadline:
                _kill_script(proc)
                drain.pump()
                return "timeout", None, f"killed after {timeout_s:g}s"
    drain.pump()
    if code == 0:
        return "ok", 0, None
    if code < 0:
        return "failed", None, f"killed by signal {-code}"
    return "failed", code, None


def _acquire(
    runs: Path, slug: str, timeout_s: float, now: float | None
) -> RunRecord | JobRunResult:
    """Claim the job: its new record, or a ``skipped`` result.

    A found claim that is in flight skips. One that is stale or expired is
    reconciled and the claim tried once more; losing that second try skips too.
    """
    for _ in range(2):
        record = RunRecord(
            run=next_run_name(runs, now),
            started_at=time.time(),
            timeout_s=timeout_s,
            runner_pid=os.getpid(),
            runner_start=db.process_start(os.getpid()),
        )
        if _claim(runs / RUNNING_NAME, record):
            return record
        wall = time.time()
        state, found = claim_state(runs, wall)
        if state == "in_flight":
            return JobRunResult("skipped", detail="still running")
        if state in ("stale", "expired") and not reconcile(runs, slug, state, found, wall):
            return JobRunResult("skipped", detail="still running")
    return JobRunResult("skipped", detail="lost the claim to another run")


def _finalize(
    workspace: Path,
    job_dir: Path,
    slug: str,
    record: RunRecord,
    run_dir: Path,
    outcome: str,
    exit_code: int | None,
    detail: str | None,
    now: float | None,
) -> JobRunResult:
    """Steps 7 to 10 of the run: record, gate, publish, prune. Each stands alone.

    One failing must not skip the rest, least of all the publish that releases
    the claim. The gate runs inside the claim, so a second run cannot pass the
    lane guard in the gap between "script done" and "lane exists".
    """
    runs = run_dir.parent
    running = runs / RUNNING_NAME
    final = replace(
        record, outcome=outcome, exit_code=exit_code, ended_at=time.time(), detail=detail
    )
    try:
        write_record(running, final)
    except OSError as exc:
        _warn(f"cannot record the outcome in {running}", exc)
    lane: Path | None = None
    skip: str | None = None
    if outcome == "ok" and jobs.has_goal(job_dir):
        try:
            tail = jobs.read_tail(run_dir / STDOUT_LOG_NAME, jobs.STDOUT_TAIL_BYTES)
            lane = jobs.fire(workspace, slug, now=now, script_stdout=tail)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the publish below must run
            _warn(f"cannot create the lane for {slug}", exc)
            skip = f"could not create the lane: {exc}"
        else:
            if lane is None:
                skip = "lane appeared during the run"
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        os.replace(running, run_dir / RECORD_NAME)
    except OSError as exc:
        # The record already holds its outcome, so the next reconcile publishes it.
        _warn(f"cannot publish {running}", exc)
    try:
        prune_runs(runs)
    except OSError as exc:
        _warn(f"cannot prune {runs}", exc)
    if skip is not None:
        return JobRunResult("skipped", exit_code, None, run_dir, skip)
    return JobRunResult(outcome, exit_code, lane, run_dir, detail)


def run_job(
    workspace: Path | str,
    slug: str,
    *,
    timeout_s: float | None = None,
    now: float | None = None,
    echo: Echo | None = None,
) -> JobRunResult:
    """Run one job's fire, blocking until it is done: the single entry point.

    Both the daemon's spawned ``run-job`` and the foreground command call this,
    so a scheduled fire and a manual one go through the same guards and steps:

    1. an unknown or invalid job raises :class:`JobNotRunnable`, with no side effects;
    2. an unfinished agent lane of the job skips the fire before anything runs;
    3. a job with no script just fires (:func:`jobs.fire`), as it always did;
    4. claim ``running.json`` (one run per job at a time; a stale claim is reconciled);
    5. make the run directory;
    6. run the script, echoing its output to ``echo`` as it appears, killing its
       tree at the timeout;
    7. record the outcome into ``running.json``;
    8. exit 0 with a ``goal.md``: ``jobs.fire`` with the stdout tail, inside the claim;
    9. ``os.replace`` ``running.json`` to ``<run>/run.json``, which also releases the claim;
    10. prune to the newest :data:`jobs.RUN_KEEP` runs.

    Steps 7 to 10 always happen once the claim is held, including for Ctrl-C (the
    script's tree is killed, the run is recorded ``failed`` with ``detail`` ``Ctrl-C``
    and the interrupt is re-raised afterwards). ``timeout_s`` overrides the job's;
    ``now`` only fixes the names the run and the lane are stamped with.
    """
    workspace = Path(workspace).resolve()
    job = jobs.load_job(workspace, slug)
    if job is None:
        raise JobNotRunnable(f"{slug}: unknown or invalid job")
    blocking = jobs.unfinished_lane(workspace, slug)
    if blocking is not None:
        return JobRunResult("skipped", detail=f"unfinished lane {blocking.name}")
    if job.script is None:
        lane = jobs.fire(workspace, slug, now=now)
        if lane is None:
            return JobRunResult("skipped", detail="nothing to fire")
        return JobRunResult("ok", lane=lane)

    runs = runs_dir(workspace, slug)
    claimed = _acquire(runs, slug, timeout_s if timeout_s is not None else job.timeout_s, now)
    if isinstance(claimed, JobRunResult):
        return claimed
    record = claimed
    run_dir = runs / record.run
    job_dir = workspace / ".backseat" / "jobs" / slug
    outcome, exit_code, detail = "failed", None, "the run did not complete"
    pending: BaseException | None = None
    drain: _Drain | None = None
    proc: subprocess.Popen | None = None
    try:
        run_dir.mkdir(parents=True)
        drain = _Drain(run_dir, echo)
        proc, launch_error = _launch(workspace, job, job_dir, run_dir)
        if proc is None:
            outcome, exit_code, detail = "failed", None, launch_error
        else:
            record = _record_script(runs, record, proc)
            outcome, exit_code, detail = _wait(proc, record.timeout_s, drain)
    except BaseException as exc:  # noqa: BLE001 - recorded, then re-raised below
        pending = exc
        outcome, exit_code = "failed", None
        detail = "Ctrl-C" if isinstance(exc, KeyboardInterrupt) else f"runner error: {exc!r}"
        if proc is not None:
            _kill_script(proc)
    finally:
        if drain is not None:
            drain.pump()
        result = _finalize(
            workspace, job_dir, slug, record, run_dir, outcome, exit_code, detail, now
        )
    if pending is not None:
        raise pending
    return result


def _record_script(runs: Path, record: RunRecord, proc: subprocess.Popen) -> RunRecord:
    """Add the script's pid and start to the claim, so a later run can find it."""
    try:
        start: float | None = db.process_start(proc.pid)
    except (psutil.Error, OSError):
        start = None  # already gone: a pid with no start is checked for existence only
    updated = replace(record, script_pid=proc.pid, script_start=start)
    try:
        write_record(runs / RUNNING_NAME, updated)
    except OSError as exc:
        _warn(f"cannot record the script pid in {runs / RUNNING_NAME}", exc)
        return record
    return updated
