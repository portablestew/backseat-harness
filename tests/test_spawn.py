"""Subprocess lifecycle: the deadline must mean something.

The failure these cover is not hypothetical. An npm-installed CLI reaches the
harness through a ``.cmd`` shim, so the direct child is ``cmd.exe`` and the real
process is its child. ``Popen.kill`` ends ``cmd.exe`` and leaves that grandchild
running, still holding the inherited stdout pipe -- and CPython's Windows timeout
path re-reads that pipe to EOF after killing, so the caller blocks for as long as
the orphan lives and never sees ``TimeoutExpired``. That is a one-hour ceiling
that cost 78 minutes of a run before anyone noticed.
"""

import os
import signal
import subprocess
import sys
import time

import pytest

from backseat_harness import db, spawn
from backseat_harness.providers.base import ProviderError, SpawnSpec, TurnResult


def _sleeper(seconds: float) -> list[str]:
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def test_resolve_argv_rejects_a_missing_cli():
    try:
        spawn.resolve_argv(["definitely-not-a-real-cli-xyzzy"])
    except ProviderError as exc:
        assert "not found on PATH" in str(exc)
    else:  # pragma: no cover - the point is that it raises
        raise AssertionError("expected ProviderError")


def test_a_command_that_finishes_is_not_timed_out(tmp_path):
    call = spawn.run_with_timeout(
        [sys.executable, "-c", "print('hello')"],
        cwd=tmp_path,
        input="",
        timeout_s=60,
    )
    assert call.timed_out is False
    assert call.returncode == 0
    assert "hello" in call.stdout


def test_kill_pid_tree_refuses_to_target_this_process(monkeypatch):
    """The pid-level twin of POSIX's own-group guard.

    Callers pull pids out of task rows, a recycled pid can resolve to the
    caller itself, and a self-kill lands where no finally runs -- the daemon
    guard and the task row both stay behind, undeleted.
    """

    def _boom(*args, **kwargs):
        raise AssertionError("kill_pid_tree targeted its own process")

    monkeypatch.setattr(spawn.subprocess, "run", _boom)
    monkeypatch.setattr(spawn.os, "kill", _boom)
    if hasattr(spawn.os, "killpg"):
        monkeypatch.setattr(spawn.os, "killpg", _boom)
    spawn.kill_pid_tree(os.getpid())


def _fake_posix(monkeypatch, groups: dict[int, int]) -> list[tuple[str, int]]:
    """Pretend to be POSIX so the killpg branch runs on Windows.

    ``groups`` maps pid -> pgid; key ``0`` is the caller's own group. Every
    signal is recorded as ``(name, target)`` instead of sent.
    """
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(spawn.os, "name", "posix")
    monkeypatch.setattr(spawn.os, "getpgid", lambda pid: groups[pid], raising=False)
    monkeypatch.setattr(
        spawn.os, "killpg", lambda pgid, sig: calls.append(("killpg", pgid)), raising=False
    )
    monkeypatch.setattr(spawn.os, "kill", lambda pid, sig: calls.append(("kill", pid)))
    monkeypatch.setattr(spawn.signal, "SIGKILL", 9, raising=False)
    return calls


def test_kill_pid_tree_never_killpgs_a_group_a_protected_pid_shares(monkeypatch):
    """Q2: a harness spawned without its own session inherits the daemon's group.
    Killing its group would signal the daemon, so only the harness pid dies."""
    calls = _fake_posix(monkeypatch, {0: 100, 4242: 200, 7000: 200})
    spawn.kill_pid_tree(4242, protect=frozenset({7000}))
    assert not any(name == "killpg" for name, _ in calls)
    assert calls == [("kill", 4242)]


def test_kill_pid_tree_still_killpgs_an_unrelated_group(monkeypatch):
    """Q2 control: with a different group, the existing group kill is unchanged."""
    calls = _fake_posix(monkeypatch, {0: 100, 4242: 300, 7000: 200})
    spawn.kill_pid_tree(4242, protect=frozenset({7000}))
    assert calls == [("killpg", 300)]


def test_kill_pid_tree_keeps_the_own_group_guard(monkeypatch):
    """Q3: the caller's-own-group guard still takes the plain kill, not killpg."""
    calls = _fake_posix(monkeypatch, {0: 100, 4242: 100})
    spawn.kill_pid_tree(4242)
    assert calls == [("kill", 4242)]


def test_kill_pid_tree_refuses_a_protected_pid_before_taskkill(monkeypatch):
    """Q3: a protected pid gets no taskkill at all (the native branch)."""

    def _boom(*args, **kwargs):
        raise AssertionError("kill_pid_tree signalled a protected pid")

    monkeypatch.setattr(spawn.subprocess, "run", _boom)
    spawn.kill_pid_tree(7000, protect=frozenset({7000}))


def test_kill_pid_tree_refuses_a_protected_pid_on_posix(monkeypatch):
    """Q3: the same refusal on the POSIX branch: no kill, no killpg."""
    calls = _fake_posix(monkeypatch, {0: 100, 7000: 200})
    spawn.kill_pid_tree(7000, protect=frozenset({7000}))
    assert calls == []


def test_prompt_arrives_on_stdin_not_argv(tmp_path):
    """A compacted first prompt can exceed the platform command-line limit, so
    it goes in on stdin. A provider that lost that would break on long forks."""
    call = spawn.run_with_timeout(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
        cwd=tmp_path,
        input="x" * 100_000,
        timeout_s=60,
    )
    assert call.stdout == "x" * 100_000


def test_a_command_that_outruns_the_deadline_is_killed_and_reported(tmp_path):
    """The ceiling lands: the call returns at the deadline, not when the child
    happens to exit."""
    start = time.monotonic()
    call = spawn.run_with_timeout(
        _sleeper(30), cwd=tmp_path, input="", timeout_s=1, grace_s=2
    )
    elapsed = time.monotonic() - start

    assert call.timed_out is True
    assert call.returncode == -1
    assert elapsed < 20, f"waited {elapsed:.1f}s past a 1s deadline"


@pytest.mark.parametrize(
    "use_log, bound_s",
    [
        # A survivor holding the inherited stdout pipe must not hold the caller.
        (False, 20),
        # A log file leaves no pipe to block on, so the deadline holds tightly:
        # 1s deadline + 2s grace + 1s slack.
        (True, 4),
    ],
    ids=["pipe", "log-file"],
)
def test_an_orphaned_grandchild_cannot_outlive_the_deadline(tmp_path, use_log, bound_s):
    """The regression this helper exists for.

    The child spawns a grandchild and both sleep. If the grandchild inherits the
    stdout pipe, killing only the direct child leaves a writer on it and the
    caller waits for that writer instead of the deadline. The whole tree has to
    go, or the ceiling is decorative. Handing the child a log file as its
    descriptor removes the pipe from the picture: a survivor can keep appending
    to the file, but there is no handle for this process to block on. That is
    why the loop logs this way and not through a pipe.
    """
    program = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(45)'])\n"
        "time.sleep(45)\n"
    )
    log = tmp_path / "call.log" if use_log else None
    start = time.monotonic()
    call = spawn.run_with_timeout(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        input="",
        timeout_s=1,
        grace_s=2,
        log_path=log,
    )
    elapsed = time.monotonic() - start

    assert call.timed_out is True
    assert elapsed <= bound_s, f"blocked {elapsed:.1f}s against a {bound_s}s bound"
    if use_log:
        # And the partial output survived the kill rather than dying in a buffer.
        assert log.exists()


def test_a_killed_call_keeps_the_output_it_managed_to_flush(tmp_path):
    """Partial output is the whole reason a timed-out turn still resumes.

    Whatever the child wrote to the descriptor before it was killed is on disk,
    so the session id can still be read out of it -- the same property that made
    ``run_turn`` keep parsing the id from a timed-out call.
    """
    log = tmp_path / "call.log"
    call = spawn.run_with_timeout(
        [
            sys.executable,
            "-c",
            "import sys, time; print('ses_from_partial'); sys.stdout.flush();"
            " time.sleep(30)",
        ],
        cwd=tmp_path,
        input="",
        timeout_s=1,
        grace_s=2,
        log_path=log,
    )

    assert call.timed_out is True
    assert "ses_from_partial" in log.read_text(encoding="utf-8", errors="replace")


def test_a_pipe_holder_outside_the_tree_cannot_outlive_the_grace_budget(tmp_path):
    """Scenario B: the direct child exits *before* the deadline, so the tree
    kill walks a dead target and never reaches the grandchild it orphaned --
    which still holds the inherited stdout pipe. Waiting for that pipe's EOF
    means waiting for the survivor (measured 45.12s against a claimed 6s
    ceiling), so the teardown must burn at most the one shared grace budget
    and abandon the close to its background thread instead.

    This is the pipe path specifically. The loop no longer takes it -- see
    ``test_a_log_file_leaves_the_deadline_nothing_to_wait_on`` -- but the
    no-``log_path`` form stays available to any caller without a task lane, so
    the bound it buys still has to hold.
    """
    program = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(45)'])\n"
        "open('survivor.pid', 'w').write(str(g.pid))\n"
    )
    pid_file = tmp_path / "survivor.pid"
    start = time.monotonic()
    try:
        call = spawn.run_with_timeout(
            [sys.executable, "-c", program], cwd=tmp_path, input="", timeout_s=1, grace_s=2
        )
        elapsed = time.monotonic() - start

        assert call.timed_out is True
        assert call.returncode == -1
        # 1s deadline + 2s shared teardown budget + 1s slack for scheduling
        # and thread start. Pre-fix this path returned at 45s, when the
        # survivor exited and finally released the pipe.
        assert elapsed <= 1 + 2 + 1, f"waited {elapsed:.1f}s against a 3s bound"
    finally:
        if pid_file.exists():
            pid = pid_file.read_text().strip()
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/PID", pid], capture_output=True, check=False
                )
            else:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass


def test_run_turn_reports_a_timeout_with_the_session_id_it_can_still_read(tmp_path):
    """A timed-out turn did real work, and the next turn resumes that session,
    so the id is still read out of the partial output rather than discarded."""

    class _Provider:
        name = "fake"

        def build_command(self, spec):
            # Prints a session id, then overruns the deadline.
            return [
                sys.executable,
                "-c",
                "import sys, time; print('ses_from_partial'); sys.stdout.flush();"
                " time.sleep(30)",
            ]

        def parse_result(self, exit_code, stdout, stderr):
            for line in stdout.splitlines():
                if line.startswith("ses_"):
                    return line
            return None

    result = spawn.run_turn(
        _Provider(),
        SpawnSpec(prompt="p", cwd=tmp_path, timeout_s=1),
    )

    assert isinstance(result, TurnResult)
    assert result.timed_out is True
    assert result.exit_code == -1
    assert result.native_session_id == "ses_from_partial"
    assert result.duration_s < 20


def test_run_turn_passes_a_clean_result_through_untouched(tmp_path):
    class _Provider:
        name = "fake"

        def build_command(self, spec):
            return [sys.executable, "-c", "print('ses_ok')"]

        def parse_result(self, exit_code, stdout, stderr):
            return stdout.strip() or None

    result = spawn.run_turn(_Provider(), SpawnSpec(prompt="p", cwd=tmp_path, timeout_s=60))

    assert result.timed_out is False
    assert result.exit_code == 0
    assert result.native_session_id == "ses_ok"


def test_a_nonzero_exit_is_carried_not_raised(tmp_path):
    """Exit codes are a hint to the operator, never a branch in the harness."""

    class _Provider:
        name = "fake"

        def build_command(self, spec):
            return [sys.executable, "-c", "import sys; sys.exit(3)"]

        def parse_result(self, exit_code, stdout, stderr):
            return None

    result = spawn.run_turn(_Provider(), SpawnSpec(prompt="p", cwd=tmp_path, timeout_s=60))

    assert result.exit_code == 3
    assert result.timed_out is False


def test_run_interactive_still_defers_to_the_human(monkeypatch):
    """The takeover path hands over the terminal and has no deadline: the human
    quits when the conversation is unambiguous. It must not acquire one by
    accident when the managed and operator paths gain theirs."""

    class _Provider:
        name = "fake"

        def interactive_command(self, native_session_id):
            return ["fake-cli", "session", native_session_id or "fresh"]

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        seen["timeout"] = kwargs.get("timeout")

        class _Proc:
            returncode = 0

        return _Proc()

    monkeypatch.setattr(spawn, "resolve_argv", lambda cmd: cmd)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert spawn.run_interactive(_Provider(), "ses_1", ".") == 0
    assert seen["cmd"] == ["fake-cli", "session", "ses_1"]
    assert seen["timeout"] is None  # no deadline is imposed on the human


# --- survivor cleanup (spawn._kill_survivors) ---------------------------------
#
# Pid+start on the survivor side: the same rule as db.kill_lane_entry. The
# helper has no connection, so it asks db.pid_live directly.


def _survivor_fakes(monkeypatch, live: dict[int, float]) -> list[int]:
    class _Proc:
        def __init__(self, create_time: float):
            self._create_time = create_time

        def is_running(self) -> bool:
            return True

        def create_time(self) -> float:
            return self._create_time

    def _process(pid):
        if pid not in live:
            raise db.psutil.NoSuchProcess(pid)
        return _Proc(live[pid])

    killed: list[int] = []
    monkeypatch.setattr(db, "_process", _process)
    monkeypatch.setattr(spawn, "kill_pid_tree", lambda pid: killed.append(pid))
    return killed


def test_survivor_cleanup_skips_a_none_start_even_when_the_pid_is_live(monkeypatch):
    killed = _survivor_fakes(monkeypatch, live={4242: 1000.0})
    spawn._kill_survivors([(4242, None)])
    assert killed == []


def test_survivor_cleanup_skips_a_recycled_pid(monkeypatch):
    killed = _survivor_fakes(monkeypatch, live={4242: 9999.0})
    spawn._kill_survivors([(4242, 1000.0)])
    assert killed == []


def test_survivor_cleanup_kills_a_pid_confirmed_at_its_start(monkeypatch):
    killed = _survivor_fakes(monkeypatch, live={4242: 1000.0})
    spawn._kill_survivors([(4242, 1000.0)])
    assert killed == [4242]


# --- the CLI --detach launcher (spawn.generate_task_detached_cli) ----------------


def test_generate_task_detached_cli_spawns_the_generation_with_log_stdio(
    monkeypatch, tmp_path
):
    seen: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        seen["kwargs"] = kwargs

        class _Proc:
            pid = 4242

        return _Proc()

    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # The CLI parent always passes an existing _gen-* staging dir; the helper
    # is deliberately strict about that.
    log_path = tmp_path / "_gen-x" / "generate.log"
    log_path.parent.mkdir()

    pid = spawn.generate_task_detached_cli(
        workspace, "claude_code:abc", "_gen-x", log_path
    )

    assert pid == 4242
    # Self-invocation: the exact current interpreter and package, the same
    # argv shape the web launcher's generate_task_detached builds.
    assert seen["cmd"] == [
        sys.executable,
        "-m",
        "backseat_harness.cli",
        "-C",
        str(workspace.resolve()),
        "generate-task",
        "claude_code:abc",
        "--staging",
        "_gen-x",
    ]
    kwargs = seen["kwargs"]
    assert kwargs["cwd"] == str(workspace.resolve())
    assert kwargs["stdin"] == subprocess.DEVNULL
    # The child's output lands in the per-staging log, not DEVNULL.
    assert kwargs["stderr"] == subprocess.STDOUT
    log = kwargs["stdout"]
    assert getattr(log, "mode", "") == "ab"
    assert log.closed is True
    assert log_path.exists()
    if sys.platform == "win32":
        # Both flags: no console window may be left behind by a generation
        # started from an interactive provider shell.
        assert kwargs["creationflags"] == (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
    else:
        assert kwargs["start_new_session"] is True


@pytest.mark.parametrize(
    "key",
    ["file:/abs/dir/x.md", "file:C:\\x\\y.md", "file:/abs/my dir/needs doc.md"],
    ids=["posix", "windows", "space"],
)
def test_generate_task_detached_cli_passes_a_file_key_through_untouched(
    monkeypatch, tmp_path, key
):
    """The launcher never opens, resolves or rewrites a ``file:`` key.

    None of these paths exists, so a launcher that resolved or opened the key
    would change it or fail.
    """
    seen: dict[str, object] = {}

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = list(cmd)
        return type("_Proc", (), {"pid": 4242})()

    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    log_path = tmp_path / "_gen-x" / "generate.log"
    log_path.parent.mkdir()

    spawn.generate_task_detached_cli(workspace, key, "_gen-x", log_path)

    assert seen["cmd"] == [
        sys.executable,
        "-m",
        "backseat_harness.cli",
        "-C",
        str(workspace.resolve()),
        "generate-task",
        key,
        "--staging",
        "_gen-x",
    ]
    assert seen["cmd"][-3:] == [key, "--staging", "_gen-x"]


def test_generate_task_detached_cli_appends_to_an_existing_log(monkeypatch, tmp_path):
    def fake_popen(cmd, **kwargs):
        kwargs["stdout"].write(b"child output\n")
        return type("_Proc", (), {"pid": 7})()

    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    log_path = tmp_path / "generate.log"
    log_path.write_bytes(b"earlier attempt\n")

    spawn.generate_task_detached_cli(tmp_path, "cmdc:ses", "_gen-y", log_path)

    # Append mode: the log holds every attempt, never just the last one.
    assert log_path.read_bytes() == b"earlier attempt\nchild output\n"


def test_the_child_sees_pwd_equal_to_its_cwd(tmp_path, monkeypatch):
    """Popen's cwd leaves PWD as inherited; the child must see its own cwd."""
    monkeypatch.setenv("PWD", "/somewhere/else")
    (tmp_path / "pkg").mkdir()
    where = (tmp_path / "pkg").resolve()

    call = spawn.run_with_timeout(
        [sys.executable, "-c", "import os; print(os.environ['PWD']); print(os.getcwd())"],
        cwd=where,
        input="",
        timeout_s=60,
    )

    assert call.returncode == 0
    assert call.stdout.split() == [str(where), str(where)]


def test_an_interactive_child_sees_pwd_equal_to_its_cwd(tmp_path, monkeypatch):
    """subprocess's cwd leaves PWD as inherited; the human's CLI must see its own."""
    monkeypatch.setenv("PWD", "/somewhere/else")
    (tmp_path / "pkg").mkdir()
    where = (tmp_path / "pkg").resolve()
    out = tmp_path / "seen.txt"

    class _Provider:
        name = "fake"

        def interactive_command(self, native_session_id):
            code = (
                "import os, sys; "
                "open(sys.argv[1], 'w').write(os.environ['PWD'] + '\\n' + os.getcwd())"
            )
            return [sys.executable, "-c", code, str(out)]

    assert spawn.run_interactive(_Provider(), None, where) == 0

    assert out.read_text(encoding="utf-8").split("\n") == [str(where), str(where)]
