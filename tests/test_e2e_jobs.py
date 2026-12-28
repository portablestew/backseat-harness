"""End to end for script jobs: the real ``run-job`` command (Part A) and a real daemon (Part B).

Part A: each test starts ``python -m backseat_harness.cli -C <ws> run-job <slug>`` as its own
process on a scratch workspace, from a different working directory, with no daemon and
no in-process call into ``jobrun`` or ``cli``. The evidence is what the command leaves
behind: its rc, stdout and stderr, ``run.json`` and the logs, whether a lane exists, and
whether the script's pids are alive. Run with ``-s -v`` to see each case's evidence
(the ``.backseat`` tree, every ``run.json``, the logs).

In Part A only A6 is ``slow`` (pass ``--run-slow``): it waits out a real ``timeout = "1m"``.
Part B runs a real daemon over a scratch workspace and is ``slow`` throughout.

The conventions are those of ``test_e2e_handoff.py``: the ``fake_home`` fixture and a
``HOME``/``USERPROFILE`` in the child environment keep the registry hermetic, a stub
provider is on ``PATH`` so that no real model could ever be called, and teardown
tree-kills whatever is left and fails the test if anything was. ``gone(pid)`` counts a
zombie as gone, because a killed child whose parent is a PID 1 that does not reap stays
a zombie, and ``psutil.pid_exists`` reads it as live.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psutil
import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="real #!/bin/sh scripts and POSIX signals"
)

#: The stub provider of test_e2e_handoff.py: no job in Part A ever runs a lane, so there it
#: only guarantees that no real model is called. Part B's picked-up lane really runs it.
_PROVIDER_STUB = r"""
import os, sys, time
from pathlib import Path

with Path(os.environ["E2E_STUB_MARKER"]).open("a", encoding="utf-8") as fh:
    fh.write(f"call pid={os.getpid()} argv={sys.argv[1:]}\n")
sys.stdin.buffer.read()
time.sleep(float(os.environ.get("E2E_STUB_SLEEP", "5")))
print('{"sessionID":"stub-ses-e2e","type":"text","part":{"id":"1","text":"STUB_PROVIDER_RAN"}}')
"""

#: A script that holds its run open until a ``release`` file appears, with a background
#: child of its own to prove the whole tree is killed. ``counter`` gets one line per
#: start, so a second start of the script is observable. ``fast`` makes it return at once.
HOLD = """\
echo x >> counter
echo $$ > script.pid
[ -e fast ] && exit 0
sleep 600 &
echo $! > child.pid
while [ ! -e release ]; do sleep 0.1; done
kill $! 2>/dev/null
"""


def _alive(pid: int) -> bool:
    """Running, as opposed to gone or a zombie."""
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def gone(pid: int) -> bool:
    return not _alive(pid)


def _wait_for(predicate, what: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _wait_gone(pid: int, what: str, timeout: float = 10.0) -> None:
    _wait_for(lambda: gone(pid), f"{what} (pid {pid}) to be gone", timeout)


def _tree_kill(pid: int) -> None:
    """Kill ``pid``'s process group; fall back to the pid alone."""
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _default_sigint() -> None:
    """In the child: SIGINT as a terminal would leave it, whatever pytest was started with."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _write_provider_stub(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "provider_stub.py"
    stub.write_text(_PROVIDER_STUB, encoding="utf-8")
    exe = bin_dir / "opencode"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
    exe.chmod(0o755)


@dataclass
class Done:
    rc: int
    out: str
    err: str


class Scene:
    """A scratch workspace, a hermetic child environment, and every process a test starts."""

    def __init__(self, ws: Path, elsewhere: Path, env: dict[str, str]) -> None:
        self.ws = ws
        self.elsewhere = elsewhere
        self.env = env
        self.procs: list[subprocess.Popen] = []

    # --- building jobs ---------------------------------------------------------

    def job(
        self,
        slug: str,
        body: str | None = None,
        *,
        goal: str | None = None,
        timeout: str | None = None,
        extra: dict[str, str] | None = None,
        schedule: str = 'schedule = "hourly"\n',
    ) -> Path:
        """A job directory: ``job.toml`` always, a ``check.sh`` script when ``body`` is given."""
        job_dir = self.ws / ".backseat" / "jobs" / slug
        job_dir.mkdir(parents=True)
        spec = schedule
        if body is not None:
            spec += 'script = "check.sh"\n'
        if timeout is not None:
            spec += f'timeout = "{timeout}"\n'
        (job_dir / "job.toml").write_text(spec, encoding="utf-8")
        if body is not None:
            script = job_dir / "check.sh"
            script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            script.chmod(0o755)
        if goal is not None:
            (job_dir / "goal.md").write_text(goal, encoding="utf-8")
        for name, text in (extra or {}).items():
            (job_dir / name).write_text(text, encoding="utf-8")
        return job_dir

    # --- running the real command ------------------------------------------------

    def start(self, slug: str) -> subprocess.Popen:
        """``python -m backseat_harness.cli -C <ws> run-job <slug>``, from another directory."""
        proc = subprocess.Popen(
            [sys.executable, "-m", "backseat_harness.cli", "-C", str(self.ws), "run-job", slug],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.elsewhere,
            env=self.env,
            start_new_session=True,
            preexec_fn=_default_sigint,
        )
        self.procs.append(proc)
        return proc

    def run(self, slug: str, timeout: float = 60.0) -> Done:
        proc = self.start(slug)
        out, err = proc.communicate(timeout=timeout)
        return Done(proc.returncode, out.decode(), err.decode())

    # --- reading what it left behind -----------------------------------------------

    def runs_dir(self, slug: str) -> Path:
        return self.ws / ".backseat" / "job-runs" / slug

    def runs(self, slug: str) -> list[Path]:
        root = self.runs_dir(slug)
        return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []

    @staticmethod
    def record(path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def lanes(self, slug: str) -> list[Path]:
        return sorted((self.ws / ".backseat" / "tasks").glob(f"job-{slug}-*"))

    def wait_claim(self, slug: str) -> dict:
        """The live run's ``running.json``, once it names the script's pid."""
        path = self.runs_dir(slug) / "running.json"
        _wait_for(
            lambda: path.exists() and self.record(path)["script_pid"] is not None,
            f"the script's pid in {path.name}",
        )
        return self.record(path)

    def lines(self, name: str) -> int:
        path = self.ws / name
        return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0

    def pid(self, name: str) -> int:
        path = self.ws / name
        _wait_for(lambda: path.exists() and path.read_text(encoding="utf-8").strip(), f"{name}", 5)
        return int(path.read_text(encoding="utf-8"))

    @staticmethod
    def snapshot(directory: Path) -> dict[str, str]:
        files = sorted(p for p in directory.rglob("*") if p.is_file())
        return {
            str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files
        }

    def show(self, label: str, done: Done | None = None) -> None:
        """Print the evidence: the command's output, the lanes and every run directory."""
        base = self.ws / ".backseat"
        print(f"\n=== EVIDENCE {label} ===")
        if done is not None:
            print(f"rc={done.rc} stdout={done.out!r} stderr={done.err!r}")
        for path in sorted(base.rglob("*")):
            rel = path.relative_to(base)
            if rel.parts[0] == "jobs" or not path.is_file():
                continue
            print(f"  .backseat/{rel}")
            if path.name in ("run.json", "running.json"):
                print(f"    {json.dumps(self.record(path), sort_keys=True)}")
            elif path.name in ("stdout.log", "stderr.log", "job-script-stdout.txt"):
                print(f"    {path.read_text(encoding='utf-8', errors='replace')!r}")

    # --- teardown ----------------------------------------------------------------

    def _in_workspace(self) -> list[int]:
        """Live processes whose cwd is the workspace: a script or a child of one."""
        found = []
        for proc in psutil.process_iter():
            try:
                if proc.pid == os.getpid() or proc.status() == psutil.STATUS_ZOMBIE:
                    continue
                if Path(proc.cwd()).resolve() == self.ws:
                    found.append(proc.pid)
            except (psutil.Error, OSError):
                continue
        return found

    def check_and_clean(self) -> list[int]:
        """Tree-kill whatever the test left; the pids that were still live are returned."""
        leaked = [p.pid for p in self.procs if p.poll() is None]
        leaked += [pid for pid in self._in_workspace() if pid not in leaked]
        for pid in leaked:
            _tree_kill(pid)
        for proc in self.procs:
            try:
                proc.communicate(timeout=10)
            except (subprocess.TimeoutExpired, ValueError):
                proc.kill()
        return leaked


@pytest.fixture
def scene(tmp_path: Path, fake_home: Path):
    ws = (tmp_path / "ws").resolve()
    (ws / ".backseat" / "tasks").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    stub_bin = fake_home / "stub_bin"
    _write_provider_stub(stub_bin)
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "CLAUDE_HOME": str(fake_home / ".claude"),
        "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "E2E_STUB_MARKER": str(tmp_path / "provider_calls.log"),
        "E2E_STUB_SLEEP": "5",
    }
    registry = Scene(ws, elsewhere, env)
    yield registry
    leaked = registry.check_and_clean()
    assert not leaked, f"test left processes running: {leaked}"
    assert not (tmp_path / "provider_calls.log").exists(), "a provider was called"


# --- A1 to A5: what a finished run leaves behind -------------------------------------


def test_a1_script_only_ok(scene: Scene):
    """A1: rc 0; stdout echoed; run.json ok; no lane."""
    scene.job("a1", "echo hello a1\n")

    done = scene.run("a1")
    scene.show("A1 script-only, ok", done)

    assert done.rc == 0
    assert done.out == "hello a1\n"  # stdout is the script's stdout and nothing else
    assert done.err.strip() == "ok: a1 (exit 0)"
    (run,) = scene.runs("a1")
    record = scene.record(run / "run.json")
    assert (record["outcome"], record["exit_code"]) == ("ok", 0)
    assert (run / "stdout.log").read_bytes() == b"hello a1\n"
    assert scene.lanes("a1") == []  # a script-only job has no agent part
    assert not (scene.runs_dir("a1") / "running.json").exists()


def test_a2_script_only_fails(scene: Scene):
    """A2: rc 1; run.json failed with exit 7; no lane."""
    scene.job("a2", "echo boom >&2\nexit 7\n")

    done = scene.run("a2")
    scene.show("A2 script-only, fails", done)

    assert done.rc == 1
    assert done.out == ""
    assert done.err.splitlines() == ["boom", "failed: a2 (exit 7)"]
    (run,) = scene.runs("a2")
    record = scene.record(run / "run.json")
    assert (record["outcome"], record["exit_code"]) == ("failed", 7)
    assert (run / "stderr.log").read_bytes() == b"boom\n"
    assert scene.lanes("a2") == []


def test_a3_goal_only_fires_as_before(scene: Scene):
    """A3: rc 0; a lane with the pinned file set; no job-runs/."""
    job_dir = scene.job(
        "a3",
        goal="Review the report.\n",
        extra={
            "config.toml": '[models]\nprimary = "opus"\n',
            "checklist.json": '{"steps": {}, "remarks": []}',
        },
    )
    template = {p.name for p in job_dir.iterdir()}
    assert template == {"job.toml", "goal.md", "config.toml", "checklist.json"}

    done = scene.run("a3")
    scene.show("A3 goal-only", done)

    assert done.rc == 0 and done.out == ""
    (lane,) = scene.lanes("a3")
    assert lane.name in done.err and done.err.startswith("ok: a3")
    # The lane is a copy of the template and nothing more: no script output file.
    assert {p.name for p in lane.iterdir()} == template
    assert not (lane / "job-script-stdout.txt").exists()
    assert not (scene.ws / ".backseat" / "job-runs").exists()


def test_a4_script_and_goal_ok_creates_the_lane(scene: Scene):
    """A4: rc 0; the lane holds goal.md and the script's stdout; the template is untouched."""
    marker = "A4 MARKER 7f3a91"
    job_dir = scene.job("a4", f"echo '{marker}'\n", goal="Look at the checks.\n")
    before = scene.snapshot(job_dir)

    done = scene.run("a4")
    scene.show("A4 script + goal, ok", done)

    assert done.rc == 0
    assert done.out == marker + "\n"
    (lane,) = scene.lanes("a4")
    assert done.err.strip() == f"ok: a4 (exit 0, lane {lane.name})"
    assert (lane / "job-script-stdout.txt").read_bytes() == (marker + "\n").encode()
    # job.toml and the script travel alongside; goal.md, the validity signal, lands last.
    assert {p.name for p in lane.iterdir()} == {
        "goal.md", "job.toml", "check.sh", "job-script-stdout.txt",
    }
    mtimes = {p.name: p.stat().st_mtime for p in lane.iterdir()}
    assert mtimes["goal.md"] == max(mtimes.values())
    record = scene.record(scene.runs("a4")[0] / "run.json")
    assert (record["outcome"], record["exit_code"]) == ("ok", 0)
    assert scene.snapshot(job_dir) == before  # the run wrote nothing into the template
    assert not (lane / "job-runs").exists()


def test_a5_script_and_goal_fails_creates_no_lane(scene: Scene):
    """A5: rc 1; no lane; the agent part is skipped."""
    scene.job("a5", "echo before\nexit 1\n", goal="Look at the checks.\n")

    done = scene.run("a5")
    scene.show("A5 script + goal, fails", done)

    assert done.rc == 1
    assert done.out == "before\n"
    assert done.err.strip() == "failed: a5 (exit 1)"
    assert scene.lanes("a5") == []
    assert not any((scene.ws / ".backseat" / "tasks").iterdir())
    record = scene.record(scene.runs("a5")[0] / "run.json")
    assert (record["outcome"], record["exit_code"]) == ("failed", 1)


# --- A6: the real timeout --------------------------------------------------------------


@pytest.mark.slow
def test_a6_a_one_minute_timeout_from_job_toml_kills_the_script_tree(scene: Scene):
    """A6: ``timeout = "1m"`` in job.toml, through the real parser, into a real run.

    No ``timeout_s=`` override and no wrapper: the command waits out the full minute, then
    kills the script's whole tree. The script and its background child are alive before
    the timeout and gone after it.
    """
    job_dir = scene.job(
        "a6",
        "echo $$ > script.pid\nsleep 300 &\necho $! > child.pid\nwait\n",
        goal="Look at the checks.\n",
        timeout="1m",
    )
    assert 'timeout = "1m"' in (job_dir / "job.toml").read_text(encoding="utf-8")

    started = time.monotonic()
    proc = scene.start("a6")
    _wait_for(lambda: (scene.ws / "child.pid").exists(), "the script to start its child")
    script_pid, child_pid = scene.pid("script.pid"), scene.pid("child.pid")
    claim = scene.wait_claim("a6")
    assert _alive(script_pid) and _alive(child_pid)  # the premise: both are running now
    assert claim["timeout_s"] == 60.0  # job.toml's "1m", parsed, not an override
    assert claim["script_pid"] == script_pid

    out, err = proc.communicate(timeout=120)
    elapsed = time.monotonic() - started
    done = Done(proc.returncode, out.decode(), err.decode())
    scene.show(f"A6 timeout (command took {elapsed:.1f}s)", done)
    print(f"A6 elapsed={elapsed:.1f}s script_pid={script_pid} child_pid={child_pid}")

    assert 60.0 <= elapsed < 100.0  # the real minute elapsed; the kill was not slow
    assert done.rc == 1 and done.out == ""
    assert done.err.strip() == "timeout: a6 (killed after 60s)"
    _wait_gone(script_pid, "the script", timeout=5)
    _wait_gone(child_pid, "the script's child", timeout=5)
    assert gone(script_pid) and gone(child_pid)  # the tree was killed, not just the direct child
    (run,) = scene.runs("a6")
    record = scene.record(run / "run.json")
    assert (record["outcome"], record["exit_code"], record["timeout_s"]) == ("timeout", None, 60.0)
    assert not (scene.runs_dir("a6") / "running.json").exists()
    assert scene.lanes("a6") == []  # a timed-out script gates the agent off


# --- A7 to A9: guards, a dead runner, Ctrl-C ----------------------------------------------


def test_a7_a_live_run_and_an_unfinished_lane_each_skip_the_fire(scene: Scene):
    """A7: the second call is rc 0 with a ``skipped:`` line; the script ran once."""
    # (1) A second run-job while the first holds its script open.
    scene.job("a7", HOLD)
    first = scene.start("a7")
    _wait_for(lambda: (scene.ws / "child.pid").exists(), "the held script to start")
    script_pid, child_pid = scene.pid("script.pid"), scene.pid("child.pid")
    (first_run,) = [p.name for p in scene.runs("a7")]

    second = scene.run("a7", timeout=30)
    scene.show("A7 second run-job while the first is live", second)

    assert second.rc == 0 and second.out == ""
    assert second.err == "skipped: still running\n"
    assert scene.lines("counter") == 1  # the script's own counter: it was started once
    assert [p.name for p in scene.runs("a7")] == [first_run]  # the loser made no directory
    claim = scene.record(scene.runs_dir("a7") / "running.json")
    assert claim["run"] == first_run and claim["runner_pid"] == first.pid
    assert _alive(script_pid)

    (scene.ws / "release").write_text("", encoding="utf-8")
    out, err = first.communicate(timeout=30)
    assert first.returncode == 0 and err.decode().strip() == "ok: a7 (exit 0)"
    _wait_gone(script_pid, "the released script")
    _wait_gone(child_pid, "the released script's child")
    assert scene.lines("counter") == 1
    record = scene.record(scene.runs_dir("a7") / first_run / "run.json")
    assert (record["outcome"], record["exit_code"]) == ("ok", 0)

    # (2) A pre-made agent lane that has not finished: the fire is skipped before the script.
    scene.job("lane7", "touch lane-marker\n", goal="Look at the checks.\n")
    lane = scene.ws / ".backseat" / "tasks" / "job-lane7-20260101-060000"
    lane.mkdir()
    (lane / "goal.md").write_text("Do the thing.\n", encoding="utf-8")  # no state.json yet

    skipped = scene.run("lane7", timeout=30)
    scene.show("A7 unfinished lane", skipped)

    assert skipped.rc == 0 and skipped.out == ""
    assert skipped.err == f"skipped: unfinished lane {lane.name}\n"
    assert not (scene.ws / "lane-marker").exists()  # the script never started
    assert not scene.runs_dir("lane7").exists()  # and no claim or run directory was made
    assert scene.lanes("lane7") == [lane]


def test_a8_a_killed_runner_leaves_its_script_alive_until_the_next_run_reconciles(scene: Scene):
    """A8: SIGKILL the runner; the script lives on, is not restarted, and is later orphaned."""
    scene.job("a8", HOLD)
    runner = scene.start("a8")
    _wait_for(lambda: (scene.ws / "child.pid").exists(), "the held script to start")
    script_pid, child_pid = scene.pid("script.pid"), scene.pid("child.pid")
    running = scene.runs_dir("a8") / "running.json"
    claim = scene.wait_claim("a8")
    assert claim["runner_pid"] == runner.pid and claim["script_pid"] == script_pid
    orphan_run = claim["run"]

    os.kill(claim["runner_pid"], signal.SIGKILL)  # the runner pid, read from running.json
    runner.wait(timeout=10)
    # The script outlives its runner: still running (not a zombie), claim still on disk.
    assert gone(runner.pid)
    assert _alive(script_pid) and _alive(child_pid)
    assert running.is_file()

    second = scene.run("a8", timeout=30)
    scene.show("A8 second run-job after the runner was killed", second)

    assert second.rc == 0 and second.out == ""
    assert second.err == "skipped: still running\n"
    assert scene.lines("counter") == 1  # no second script start
    assert _alive(script_pid) and _alive(child_pid)  # nothing was killed early
    assert [p.name for p in scene.runs("a8")] == [orphan_run] and running.is_file()

    _tree_kill(script_pid)  # the script is killed by hand, as the owner would
    _wait_gone(script_pid, "the orphaned script")
    _wait_gone(child_pid, "the orphaned script's child")
    assert gone(script_pid) and gone(child_pid)
    (scene.ws / "fast").write_text("", encoding="utf-8")  # the next script returns at once

    third = scene.run("a8", timeout=30)
    scene.show("A8 third run-job reconciles the orphan", third)

    assert third.rc == 0 and third.out == ""
    assert "orphaned" in third.err and third.err.strip().endswith("ok: a8 (exit 0)")
    orphan = scene.record(scene.runs_dir("a8") / orphan_run / "run.json")
    assert orphan["outcome"] == "orphaned" and orphan["exit_code"] is None
    assert not running.exists()
    (new_run,) = [p for p in scene.runs("a8") if p.name != orphan_run]
    new = scene.record(new_run / "run.json")
    assert (new["outcome"], new["exit_code"]) == ("ok", 0)
    assert scene.lines("counter") == 2  # the script ran again, once, in the new run
    assert scene.lanes("a8") == []  # the orphan's agent part was skipped


def test_a9_ctrl_c_is_rc_130_with_no_traceback_and_kills_the_script(scene: Scene):
    """A9: SIGINT during a script; rc 130; run.json failed with Ctrl-C; the script is gone."""
    scene.job("a9", HOLD, goal="Look at the checks.\n")
    proc = scene.start("a9")
    _wait_for(lambda: (scene.ws / "child.pid").exists(), "the held script to start")
    script_pid, child_pid = scene.pid("script.pid"), scene.pid("child.pid")
    running = scene.runs_dir("a9") / "running.json"
    scene.wait_claim("a9")
    assert _alive(script_pid) and _alive(child_pid)

    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=30)
    done = Done(proc.returncode, out.decode(), err.decode())
    scene.show("A9 Ctrl-C", done)

    assert done.rc == 130
    assert "Traceback" not in done.err and "KeyboardInterrupt" not in done.err
    assert done.err.strip() == "interrupted: a9 (recorded as failed)"
    _wait_gone(script_pid, "the script")
    _wait_gone(child_pid, "the script's child")
    assert gone(script_pid) and gone(child_pid)
    (run,) = scene.runs("a9")
    record = scene.record(run / "run.json")
    assert (record["outcome"], record["exit_code"], record["detail"]) == ("failed", None, "Ctrl-C")
    assert not running.exists()
    assert scene.lanes("a9") == []  # the agent part was skipped


# --- Part B: a real daemon and a real scheduled fire (slow) --------------------------------
#
# A daemon runs over the scratch workspace with three ``interval = "1m"`` jobs, all due on
# the same epoch-minute boundary. ``s-only`` and ``s-goal`` have a 15 s script; ``z-goal`` has
# only a goal and fires inline. The pump serves due jobs in ``(deadline, job_id)`` order, so
# ``trigger:<ws>:z-goal`` is served after both script jobs: a script run inline on the pump
# would delay z-goal's fire by 15 s or more.

_LOG_LINE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) \[(\w+)\] (.*)")


class Fleet:
    """A scratch workspace with a real daemon over it and the daemon's log."""

    def __init__(self, scene: Scene, home: Path) -> None:
        self.scene = scene
        self.ws = scene.ws
        self.log = home / ".backseat" / "daemon.log"
        self.out = home / ".backseat" / "daemon_stdout.log"
        self.daemon: subprocess.Popen | None = None

    def register(self) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "backseat_harness.cli", "-C", str(self.ws),
             "register-workspace", str(self.ws)],
            env=self.scene.env, capture_output=True, text=True, cwd=self.scene.elsewhere,
        )
        assert done.returncode == 0, done.stdout + done.stderr

    def start_daemon(self) -> subprocess.Popen:
        self.out.parent.mkdir(parents=True, exist_ok=True)
        with self.out.open("wb") as out:
            self.daemon = subprocess.Popen(
                [sys.executable, "-m", "backseat_harness.cli", "-C", str(self.ws), "daemon", "run"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, env=self.scene.env,
                cwd=self.ws, start_new_session=True,
            )
        return self.daemon

    def events(self) -> list[tuple[float, str, str]]:
        """Every daemon.log line as (epoch seconds, level, message)."""
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        found = []
        for line in text.splitlines():
            match = _LOG_LINE.match(line)
            if match:
                stamp = time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"))
                found.append((stamp + int(match.group(2)) / 1000, match.group(3), match.group(4)))
        return found

    def find(self, pattern: str) -> tuple[float, re.Match] | None:
        """The first log line whose message matches ``pattern``, with its epoch."""
        regex = re.compile(pattern)
        for stamp, _, message in self.events():
            match = regex.search(message)
            if match:
                return stamp, match
        return None

    def wait_log(self, pattern: str, what: str, timeout: float) -> tuple[float, re.Match]:
        _wait_for(lambda: self.find(pattern), what, timeout)
        found = self.find(pattern)
        assert found is not None
        return found

    def show_log(self) -> None:
        keep = ("arm workspace", "fire workspace", "spawned", "check-in", "held_off", "ERROR")
        print("--- daemon.log (job and run lines) ---")
        for stamp, level, message in self.events():
            if level == "ERROR" or any(k in message for k in keep):
                clock = time.strftime("%H:%M:%S", time.localtime(stamp))
                print(f"{clock}.{int(stamp % 1 * 1000):03d} [{level}] {message}")

    def stop(self) -> list[int]:
        """Stop the daemon, then kill everything of the workspace; return pids that were live."""
        if self.daemon is not None and self.daemon.poll() is None:
            self.daemon.terminate()
            try:
                self.daemon.wait(timeout=20)
            except subprocess.TimeoutExpired:
                _tree_kill(self.daemon.pid)
                self.daemon.wait(timeout=10)
        logged = {int(m.group(1)) for _, _, msg in self.events()
                  for m in [re.search(r"child_pid=(\d+)", msg)] if m}
        victims = list(self.scene._in_workspace())
        for pid in logged:
            try:
                if str(self.ws) in " ".join(psutil.Process(pid).cmdline()) and _alive(pid):
                    victims.append(pid)
            except psutil.Error:
                continue
        for pid in dict.fromkeys(victims):
            _kill_tree(pid)
        return victims


def _kill_tree(pid: int) -> None:
    """SIGKILL ``pid`` and every descendant, whatever session each one is in."""
    try:
        victims = [*psutil.Process(pid).children(recursive=True), psutil.Process(pid)]
    except psutil.Error:
        return
    for proc in victims:
        try:
            proc.kill()
        except psutil.Error:
            pass


@pytest.fixture
def fleet(tmp_path: Path, fake_home: Path):
    ws = (tmp_path / "ws").resolve()
    (ws / ".backseat" / "tasks").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    stub_bin = fake_home / "stub_bin"
    _write_provider_stub(stub_bin)
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "CLAUDE_HOME": str(fake_home / ".claude"),
        "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "E2E_STUB_MARKER": str(tmp_path / "provider_calls.log"),
        "E2E_STUB_SLEEP": "120",
    }
    registry = Fleet(Scene(ws, elsewhere, env), fake_home)
    yield registry
    live = registry.stop()
    leftover: list[int] = []
    for pid in dict.fromkeys(live):
        try:
            _wait_gone(pid, "a process the test started", timeout=10)
        except AssertionError:
            leftover.append(pid)
    for proc in registry.scene.procs:
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired, ValueError):
            proc.kill()
    assert not leftover, f"live after the teardown kill: {leftover}"
    assert not registry.scene._in_workspace(), "a process still has the workspace as its cwd"
    if registry.daemon is not None:
        assert gone(registry.daemon.pid), "the daemon is still running"


_MARKER = "S-GOAL-MARKER-4c2e7b"
_EVERY_MINUTE = 'interval = "1m"\n'  # epoch-anchored: every job is due on the same boundary


@pytest.mark.slow
def test_b_a_scheduled_script_fire_leaves_the_pump_free_and_hands_its_lane_to_the_daemon(
    fleet: Fleet,
):
    """Part B: the pump is not blocked by script jobs, the runners are detached and not the
    daemon, and the daemon picks up the runner-created lane."""
    scene = fleet.scene
    scene.job("s-only", "sleep 15\n", schedule=_EVERY_MINUTE)
    scene.job("s-goal", f"echo {_MARKER}\nsleep 15\n", goal="Look at the checks.\n",
              schedule=_EVERY_MINUTE)
    # z-goal's lane is made not runnable (a complete state.json rides along in the copy). The
    # daemon runs one lane per workspace, oldest first, and z-goal's lane is older than s-goal's:
    # left runnable it is picked first and keeps the workspace busy, so the s-goal lane could not
    # be picked up within the window (observed).
    scene.job(
        "z-goal", goal="Review the report.\n", schedule=_EVERY_MINUTE,
        extra={"state.json": json.dumps({"slug": "z-goal", "status": "complete"})},
    )
    fleet.register()
    daemon = fleet.start_daemon()
    try:
        fleet.wait_log(r"discovery adopted workspace=", "the daemon to adopt the workspace", 40)
        for slug in ("s-only", "s-goal", "z-goal"):
            fleet.wait_log(rf"arm workspace=.* job={slug}$", f"{slug} to be armed", 40)

        # --- step 1: the runners are spawned and z-goal still fires on time ---------------
        runners: dict[str, int] = {}
        for slug in ("s-only", "s-goal"):
            _, match = fleet.wait_log(
                rf"spawned job runner workspace=.* slug={slug} child_pid=(\d+)",
                f"the {slug} runner to be spawned", 120,
            )
            runners[slug] = int(match.group(1))
        claims = {slug: scene.runs_dir(slug) / "running.json" for slug in runners}
        _wait_for(
            lambda: all(p.is_file() for p in claims.values()), "both runs to hold a claim", 30
        )
        found = fleet.find(r"fire workspace=.* slug=z-goal result=")  # read with both claims held
        seen_at = time.time()
        assert found is not None, "z-goal had not fired while both script runs were in flight"
        z_at = found[0]
        sessions = {slug: os.getsid(pid) for slug, pid in runners.items() if _alive(pid)}
        cmdlines = {slug: psutil.Process(pid).cmdline() for slug, pid in runners.items()}
        parents = {slug: psutil.Process(pid).ppid() for slug, pid in runners.items()}
        fleet.show_log()

        spawn_at = {}
        for slug in runners:
            spawn_at[slug] = fleet.find(rf"spawned job runner workspace=.* slug={slug} ")[0]
        boundary = z_at - (z_at % 60)
        print(f"z-goal fire={z_at - boundary:.3f}s past the boundary; "
              f"runner spawns={ {s: round(t - boundary, 3) for s, t in spawn_at.items()} }; "
              f"seen {seen_at - z_at:.2f}s after the fire; sessions={sessions}; "
              f"daemon={daemon.pid}")
        assert 0 <= z_at - boundary <= 5  # the inline fire was served within 5 s of the boundary
        assert all(0 <= t - boundary <= 5 for t in spawn_at.values())  # as were both spawns
        # Both claims were held when the z-goal fire line was read, and the scripts sleep 15 s,
        # so they were still mid-run: the inline fire did not wait for either of them.
        assert all(p.is_file() for p in claims.values()) and seen_at - boundary < 15
        assert set(sessions) == set(runners)  # both runners were alive to be inspected
        assert all(sid != os.getsid(daemon.pid) for sid in sessions.values())  # detached
        for slug, argv in cmdlines.items():  # the scheduled run is the real command
            assert "run-job" in argv and slug in argv and "backseat_harness.cli" in argv, argv
            assert runners[slug] != daemon.pid and parents[slug] == daemon.pid

        # --- step 2: both runs finish; what each left behind ---------------------------
        for slug in runners:
            _wait_for(
                lambda s=slug: scene.runs(s) and (scene.runs(s)[0] / "run.json").is_file()
                and not (scene.runs_dir(s) / "running.json").exists(),
                f"{slug} to finish", 45,
            )
        (only_run,), (goal_run,) = scene.runs("s-only"), scene.runs("s-goal")
        only, goal = scene.record(only_run / "run.json"), scene.record(goal_run / "run.json")
        assert (only["outcome"], only["exit_code"]) == ("ok", 0)
        assert (goal["outcome"], goal["exit_code"]) == ("ok", 0)
        assert scene.lanes("s-only") == []  # script-only: no agent part
        (lane,) = scene.lanes("s-goal")
        assert (lane / "goal.md").is_file()
        assert (lane / "job-script-stdout.txt").read_text(encoding="utf-8") == _MARKER + "\n"
        (z_lane,) = scene.lanes("z-goal")  # the goal-only fire, inline in the pump
        assert (z_lane / "goal.md").is_file() and not (z_lane / "job-script-stdout.txt").exists()
        assert not scene.runs_dir("z-goal").exists()
        assert fleet.find(r"spawned job runner workspace=.* slug=z-goal") is None

        # --- step 3: each scheduled run was made by a runner that is not the daemon -----
        for slug, record in (("s-only", only), ("s-goal", goal)):
            assert record["runner_pid"] == runners[slug] != daemon.pid
        fleet.show_log()

        # --- step 4: the live daemon picks up the runner-created lane ------------------------
        lane_name = lane.name
        picked_at, picked = fleet.wait_log(
            rf"spawned run workspace=.* slug=({re.escape(lane_name)}) child_pid=(\d+)",
            f"the daemon to run the {lane_name} lane", 75,
        )
        print(f"pickup: {lane_name} spawned at {picked_at - boundary:.1f}s past the boundary")
        assert picked.group(1) == lane_name
        # The lane is run by the daemon itself, as the real `run` command, and reaches the provider.
        run_pid = int(picked.group(2))
        run_argv = psutil.Process(run_pid).cmdline()
        assert "run" in run_argv and lane_name in run_argv and str(fleet.ws) in run_argv, run_argv
        assert psutil.Process(run_pid).ppid() == daemon.pid
        calls = scene.ws.parent / "provider_calls.log"
        _wait_for(calls.exists, "the picked-up run to call the stub provider", 60)
        assert calls.read_text(encoding="utf-8").startswith("call pid=")
    finally:
        fleet.show_log()


@pytest.mark.slow
def test_b_q16_a_killed_daemon_does_not_lose_a_scheduled_run(fleet: Fleet):
    """SIGKILL the daemon while the runner's script is mid-run.

    The runner and its script live in their own session, so they finish on their own: the
    claim becomes ``run.json`` (``ok``) and the lane appears after the daemon is dead.
    """
    scene = fleet.scene
    scene.job("s-goal", f"echo {_MARKER}\nsleep 15\n", goal="Look at the checks.\n",
              schedule=_EVERY_MINUTE)
    fleet.register()
    daemon = fleet.start_daemon()
    fleet.wait_log(r"discovery adopted workspace=", "the daemon to adopt the workspace", 40)
    _, match = fleet.wait_log(
        r"spawned job runner workspace=.* slug=s-goal child_pid=(\d+)", "the runner to spawn", 120
    )
    runner_pid = int(match.group(1))
    script_pid = scene.wait_claim("s-goal")["script_pid"]
    assert scene.lanes("s-goal") == []  # the script has not finished: no lane yet

    os.kill(daemon.pid, signal.SIGKILL)
    daemon.wait(timeout=10)
    killed_at = time.time()
    assert gone(daemon.pid)
    assert _alive(runner_pid) and _alive(script_pid)  # both outlive the daemon

    run_json = scene.runs_dir("s-goal")
    _wait_for(lambda: scene.runs("s-goal") and (scene.runs("s-goal")[0] / "run.json").is_file(),
              "the run to be published with the daemon dead", 45)
    fleet.show_log()
    (run,) = scene.runs("s-goal")
    record = scene.record(run / "run.json")
    assert (record["outcome"], record["exit_code"], record["runner_pid"]) == ("ok", 0, runner_pid)
    assert not (run_json / "running.json").exists()
    (lane,) = scene.lanes("s-goal")
    assert (lane / "job-script-stdout.txt").read_text(encoding="utf-8") == _MARKER + "\n"
    assert (lane / "goal.md").stat().st_mtime > killed_at  # created after the daemon died
    assert gone(daemon.pid)
    _wait_gone(runner_pid, "the finished runner")
    _wait_gone(script_pid, "the finished script")
