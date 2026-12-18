"""Managed-turn subprocess lifecycle: launch, watchdog timeout, result assembly.

Turn end is process exit (the design's contract). Any nonzero exit or timeout is
recorded uniformly and surfaced to the operator only as an optional hint;
the harness does not branch its control flow on exit codes.

The prompt is written to the child's stdin rather than passed in argv, because a
compacted first turn carries a forked transcript that would exceed the platform
command-line limit (see providers.base).
"""

from __future__ import annotations

import contextvars
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from backseat_harness.providers.base import Provider, ProviderError, SpawnSpec, TurnResult


def cli_argv(*args: str) -> list[str]:
    """argv that runs this package's CLI with ``args`` through the current interpreter.

    Every place the harness launches itself goes through here, so the child is
    the same code under the same interpreter as the parent. Never launch the
    bare ``backseat-harness`` name: PATH lookup can find a different install,
    or none, and the child then runs code the parent did not.
    """
    return [sys.executable, "-m", "backseat_harness.cli", *args]


class DetachedRun(NamedTuple):
    """A background run's pid and the lane log it appends to."""

    pid: int
    log_path: Path


def run_detached(
    workspace: Path | str,
    slug: str,
    brief: str | None = None,
    *,
    interrupt: bool = False,
    hidden: bool = True,
    log_path: Path | None = None,
) -> DetachedRun:
    """Launch ``backseat-harness run <slug> [brief]`` detached from this process.

    The child reads no stdin and writes stdout/stderr to the lane's
    ``daemon.log``, the same shape the web Run button uses. The caller returns
    immediately; the registry and task page show the run. ``hidden`` adds
    ``CREATE_NO_WINDOW`` on Windows so a restart started from an interactive
    provider shell does not leave a console window behind.
    """
    ws_path = Path(workspace).expanduser().resolve()
    cmd = cli_argv("-C", str(ws_path), "run", slug)
    if interrupt:
        cmd.append("--interrupt")
    if brief:
        cmd.append(brief)

    target = log_path or ws_path / ".backseat" / "tasks" / slug / "daemon.log"
    target.parent.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        if hidden:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        detach: dict[str, object] = {"creationflags": flags}
    else:
        detach = {"start_new_session": True}

    log = target.open("ab")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ws_path),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **detach,
        )
    finally:
        log.close()
    return DetachedRun(pid=proc.pid, log_path=target)


#: One grace budget, started the moment the deadline fires, covering every
#: teardown step that follows -- the tree kill, the final drain, and the pipe
#: close. Short on purpose, and shared rather than per step: the deadline is
#: the point of the helper, so a survivor that still holds a pipe must not
#: turn a bounded wait back into an unbounded one.
DEFAULT_KILL_GRACE_S = 5

#: Callback fired the moment a provider CLI process starts:
#: ``[(pid, start_time_or_None), ...]`` covering the spawn's whole captured
#: tree. Set by the CLI around a claimed run (cli._cmd_run) so every
#: spawn -- managed turn and operator call alike -- updates the task's row.
#: A ContextVar like logs._current, never a module global, so a future
#: concurrent lane cannot record into another lane's row.
_provider_recorder: contextvars.ContextVar[
    Callable[[list[tuple[int, float | None]]], None] | None
] = contextvars.ContextVar("backseat_harness_provider_recorder", default=None)


def set_provider_recorder(
    fn: Callable[[list[tuple[int, float | None]]], None] | None,
) -> None:
    """Declare the callback :func:`run_with_timeout` fires on spawn (None clears)."""
    _provider_recorder.set(fn)


#: Callback fired when a one-shot call knows its stored session id: the
#: operator's verdict call and the generate-task manager's call both go through
#: ``cli._make_oneshot_invoker``, which reads the id off the provider's own
#: output and reports it here. The caller that owns the durable record -- the
#: loop's ledger, the manager's manifest -- installs the callback for the
#: duration of the call. A ContextVar for the same reason as the pid recorder:
#: a future concurrent lane cannot write another lane's record.
_session_recorder: contextvars.ContextVar[
    Callable[[str, str], None] | None
] = contextvars.ContextVar("backseat_harness_session_recorder", default=None)


def set_session_recorder(fn: Callable[[str, str], None] | None) -> None:
    """Declare the callback the next one-shot invoker fires (None clears)."""
    _session_recorder.set(fn)


def record_session(history_provider: str, native_id: str) -> None:
    """Report a one-shot call's stored session, when a recorder is installed.

    ``history_provider`` is the chat-mother-forker provider name, so the key is
    exactly what the web viewer needs (``provider:conversation_id``). Recording
    is best-effort: a lost link is diagnosable, a killed operator call is not,
    so a failing callback warns and the call proceeds -- the same rule as the
    pid recorder.
    """
    recorder = _session_recorder.get()
    if recorder is None:
        return
    try:
        recorder(history_provider, native_id)
    except Exception as exc:  # noqa: BLE001 - recording is best-effort
        print(
            f"[warn] task: could not record session id {native_id!r} from "
            f"{history_provider!r} ({exc}); continuing",
            file=sys.stderr,
        )


class CompletedCall(NamedTuple):
    """Result of one bounded subprocess call."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool


def resolve_argv(cmd: list[str]) -> list[str]:
    """Resolve the executable in ``cmd`` against PATH (honoring PATHEXT).

    Needed on Windows: CLIs installed through npm are ``.cmd`` shims, and
    ``subprocess`` without a shell only finds ``.exe`` files. One-shot prompts
    still ride stdin, never argv (see providers.base); the interactive Ask and
    Plan seed prompts are the deliberate argv exception, flattened to one line
    for the ``.cmd``-shim providers whose ``cmd.exe`` re-expansion truncates a
    quoted argument at its first newline (see web/routes/ask.py).
    """
    found = shutil.which(cmd[0])
    if found is None:
        raise ProviderError(f"{cmd[0]!r} not found on PATH; is the CLI installed?")
    return [found, *cmd[1:]]


def generate_task_detached_cli(
    workspace: Path | str,
    source_key: str,
    staging_name: str,
    log_path: Path | str,
) -> int:
    """Spawn ``generate-task <source_key> --staging <staging_name>`` detached.

    The CLI ``--detach`` parent's launcher (goal.md DoD 5): the child
    outlives this process and the plan session that started it. Stdin is
    closed and the child's stdout and stderr are appended to ``log_path``
    (the staging dir's ``generate.log``), so a refusal or a crash stays
    readable afterwards -- unlike the web launcher's DEVNULL stdio
    (``task_service.generate_task_detached``, unchanged). On Windows both
    ``CREATE_NEW_PROCESS_GROUP`` and ``CREATE_NO_WINDOW`` ride the spawn: a
    generation started from an interactive provider shell must not leave a
    console window behind. Returns the child's pid.
    """
    ws_path = Path(workspace).expanduser().resolve()
    cmd = cli_argv("-C", str(ws_path), "generate-task", source_key, "--staging", staging_name)

    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        detach: dict[str, object] = {"creationflags": flags}
    else:
        detach = {"start_new_session": True}

    log = Path(log_path).open("ab")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ws_path),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **detach,
        )
    finally:
        log.close()
    return proc.pid


def _group_of(pid: int) -> int | None:
    """POSIX process group of ``pid``, or None when it cannot be read (dead, or Windows)."""
    try:
        return os.getpgid(pid)
    except (OSError, AttributeError):
        return None


def kill_pid_tree(
    pid: int,
    *,
    budget_s: float = DEFAULT_KILL_GRACE_S,
    protect: frozenset[int] = frozenset(),
) -> None:
    """Terminate ``pid`` and everything it spawned, inside the grace budget.

    The pid-level half of the teardown, shared by its callers: the timeout path
    (``_kill_tree``, which adds a direct-child ``kill()`` race fallback on top),
    survivor cleanup (``_kill_survivors``), the lane kills and the orphan sweep
    (``db.kill_lane_entry``, ``db.sweep_orphans``), and the caddy stop
    (``web/caddy.py``).

    ``Popen.kill`` is ``TerminateProcess`` on the direct child alone, and npm
    CLIs reach us through a ``.cmd`` shim -- so the direct child is ``cmd.exe``
    and the real process survives it. That survivor is what makes a plain
    timeout unenforceable: it keeps the inherited stdout pipe open, and
    CPython's Windows timeout path re-reads that pipe to EOF after killing, so
    the caller blocks for as long as the orphan lives and never sees
    ``TimeoutExpired``. Killing the tree is what makes the deadline mean
    anything; on POSIX ``os.killpg`` is the tree walk -- the harness spawns
    every provider in its own session (``start_new_session`` /
    ``CREATE_NEW_PROCESS_GROUP``), so that pgid is the provider's tree, and
    the own-group guard refuses to signal this process's own group even if a
    provider somehow shares it (a missed tree is recoverable, a self-kill is
    not). ``taskkill`` itself draws on the remaining budget: a helper that
    hangs must not be the thing that blows the ceiling, so it is skipped
    outright when the budget is already spent. And this process's own pid is
    never a target: the callers read pids out of task rows, a recycled pid
    can resolve to the caller itself, and a sweep that kills the daemon or
    harness mid-check-in leaves no finally behind -- the pid-level twin of
    the own-group guard below, refused on both platforms.

    ``protect`` holds pids that must never be signalled (the daemon, for lane
    kills). A protected pid is refused outright. On POSIX, a target whose
    process group is also a protected pid's group is killed alone rather than
    as a group, so the daemon's group never receives the signal. Callers that
    stop a daemon on purpose (``daemon stop``/``restart``) pass no ``protect``.
    """
    if pid == os.getpid() or pid in protect:
        return
    if os.name == "nt":
        if budget_s > 0:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    check=False,
                    timeout=budget_s,
                )
            except (subprocess.TimeoutExpired, OSError):
                pass
    else:
        try:
            pgid = os.getpgid(pid)
            protected_groups = {_group_of(p) for p in protect}
            if pgid != os.getpgid(0) and pgid not in protected_groups:
                os.killpg(pgid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _kill_tree(proc: subprocess.Popen, budget_s: float) -> None:
    """Terminate the child and everything it spawned, inside the grace budget.

    ``kill_pid_tree`` does the walking; the bare ``kill()`` afterwards is
    only a race fallback for when the tree walk finds nothing left to kill.
    """
    kill_pid_tree(proc.pid, budget_s=budget_s)
    try:
        proc.kill()
    except OSError:
        pass


def _close_pipes(proc: subprocess.Popen, budget_s: float) -> None:
    """Close the child's pipes without letting a survivor own the return.

    In text mode CPython reads each output pipe on a daemon thread that closes
    the stream at EOF (``subprocess._readerthread``), so a foreground
    ``pipe.close()`` waits on that reader -- and the reader waits for EOF,
    which a survivor holding the inherited write end postpones until *it*
    exits (measured: 45s blocked against a claimed 6s ceiling). The closes
    therefore run on their own daemon thread, joined only for the budget that
    remains; at the budget's end the pipes are abandoned to that thread, which
    still closes them at EOF. Handles live exactly as long as the survivor
    either way -- the reader frees them at EOF regardless of who asked first
    -- so this buys back the ceiling without extending handle lifetime, and
    nothing in this process waits on the survivor.
    """
    pipes = [p for p in (proc.stdin, proc.stdout, proc.stderr) if p is not None]
    if not pipes:
        return

    def close_all() -> None:
        for pipe in pipes:
            try:
                pipe.close()
            except OSError:
                pass

    worker = threading.Thread(target=close_all, daemon=True)
    worker.start()
    worker.join(timeout=max(budget_s, 0.0))


def _kill_survivors(entries: list[tuple[int, float | None]]) -> None:
    """Tree-kill each recorded ``(pid, start)`` that is still the same process.

    A ``None`` start was never recorded, so the pid cannot be told from a
    recycled stranger and is skipped; a recorded start that no longer matches
    is a recycled pid and is skipped too. This is the same rule as
    :func:`db.kill_lane_entry`, which this path cannot call: it has no
    connection, and ``db`` imports this module.
    """
    from backseat_harness.db import pid_live  # local: db imports spawn at top

    for pid, start in entries:
        if start is None or not pid_live(pid, start):
            continue
        try:
            kill_pid_tree(pid)
        except Exception:  # noqa: BLE001 - cleanup must not break the return
            pass


def run_with_timeout(
    cmd: list[str],
    *,
    cwd,
    input: str,
    timeout_s: int,
    grace_s: int = DEFAULT_KILL_GRACE_S,
    log_path: Path | None = None,
) -> CompletedCall:
    """Run a command to completion, to a deadline, or to neither.

    The one place the harness launches a provider CLI, so the deadline is
    enforced the same way for a managed turn and an operator call. It never
    blocks past ``timeout_s`` by more than ``grace_s``: the deadline starts
    one grace budget that covers the whole teardown -- killing the tree, the
    final drain, closing the pipes, waiting for the child -- and a pipe a
    survivor still holds (one the tree walk missed) is abandoned at the
    budget's end rather than waited on to EOF. Text mode throughout, so
    prompts and transcripts containing non-ASCII do not fall back to the ANSI
    code page.

    ``log_path`` hands the child's stdout and stderr to that file as a
    descriptor instead of draining them, and ``stdout``/``stderr`` then come
    back empty for the caller to read off disk. Beyond keeping the stream on
    disk while the call runs -- a hung turn is tailable rather than lost --
    this is a *better* teardown than the pipe: a survivor of the tree kill has
    no pipe to hold open, so nothing in this process can ever wait on it, which
    is the entire reason for the two-phase teardown above. stderr goes to the
    same file so one call's two streams stay in the order produced. Read the
    file back with ``errors="replace"``; see logs.py.
    """
    # Platform by platform: on Windows `taskkill /T` walks parentage, so the
    # tree is reachable with or without a new process group -- the flag buys
    # isolation only. On POSIX `start_new_session` is load-bearing:
    # `_kill_tree`'s `os.killpg` would otherwise signal this process's own
    # group and take the harness down with the child. What holds on both: a
    # console Ctrl-C lands in the new group/session, not on a child whose
    # lifetime this call owns.
    group_kwargs = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    log_file = None
    if log_path is None:
        out_kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    else:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Binary: the child writes bytes straight to the descriptor. Reading it
        # back as text is the caller's job, which is where errors="replace" is
        # applied -- see logs.py.
        log_file = log_path.open("wb")
        out_kwargs = {"stdout": log_file, "stderr": subprocess.STDOUT}
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            # Popen's cwd does not touch the child's PWD, which would be whatever the
            # harness inherited. A session is bound to the directory it was created in, and a CLI
            # that reads PWD must see the directory it was started in.
            env={**os.environ, "PWD": str(cwd)},
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **out_kwargs,
            **group_kwargs,
        )
        # Capture the full process tree: on Windows, npm CLIs are launched
        # through .cmd shims whose direct child exits immediately, leaving
        # the real provider (and its descendants) running. Record every pid
        # with its start time where it can still be read, so cleanup can kill
        # the whole tree and a later liveliness check can tell the recorded
        # provider from whatever recycles the pid.
        entries: list[tuple[int, float | None]] = [(proc.pid, None)]
        try:
            import psutil

            parent = psutil.Process(proc.pid)
            entries[0] = (proc.pid, parent.create_time())
            for child in parent.children(recursive=True):
                try:
                    entries.append((child.pid, child.create_time()))
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    entries.append((child.pid, None))
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass

        # The one moment the provider's pids exist: tell the claim row (when
        # a run declared a recorder). Recording must never break the spawn --
        # a lost row update is diagnosable later, a killed turn is not, so a
        # failing callback warns and the call proceeds.
        recorder = _provider_recorder.get()
        if recorder is not None:
            try:
                recorder(entries)
            except Exception as exc:  # noqa: BLE001 - recording is best-effort
                print(
                    f"[warn] task: could not record provider pids "
                    f"{[p for p, _ in entries]} ({exc}); continuing",
                    file=sys.stderr,
                )
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            partial_out, partial_err = _as_text(exc.stdout), _as_text(exc.stderr)
            # One budget for everything below: kill, drain, close, wait. Giving
            # each step its own grace would let the chain reach timeout_s +
            # 2 * grace_s before _close_pipes is even reached, and the close used
            # to be unbounded on top of that; a shared deadline keeps the entire
            # teardown inside timeout_s + grace_s.
            deadline = time.monotonic() + grace_s

            def budget() -> float:
                return deadline - time.monotonic()

            _kill_tree(proc, budget())
            try:
                stdout, stderr = proc.communicate(timeout=max(budget(), 0.0))
            except subprocess.TimeoutExpired:
                _close_pipes(proc, budget())
                try:
                    proc.wait(timeout=max(budget(), 0.0))
                except subprocess.TimeoutExpired:
                    pass
                stdout, stderr = partial_out, partial_err
            return CompletedCall(-1, _as_text(stdout), _as_text(stderr), True)
        # Kill any survivors of the process tree (Windows shim case).
        _kill_survivors(entries)
        # Normalized: with a log file there are no pipes, so communicate returns
        # None, and CompletedCall promises str. One shape for every consumer --
        # a caller must not have to know whether this call was logged.
        return CompletedCall(
            proc.returncode, _as_text(stdout), _as_text(stderr), False
        )
    finally:
        # Released only after the child is reaped: a survivor of the tree kill
        # holds its own descriptor, and this one is ours to close. Any error
        # here (a full disk, a read-only mount) propagates -- the task dir is
        # already load-bearing for _persist, so a run cannot get far without it,
        # and dying at the provider call names the real cause.
        if log_file is not None:
            log_file.close()


def run_turn(provider: Provider, spec: SpawnSpec) -> TurnResult:
    """Run one managed-agent turn to completion or timeout.

    On timeout the tree is terminated and ``timed_out`` is set. The
    non-interactive auto-approve grant in the adapter's ``build_command`` (plus
    any ``spec.extra_args``) is what lets a turn actually finish instead of
    blocking on an approval prompt; the watchdog is the backstop.

    With ``spec.log_path`` the CLI's output goes straight to that file and is
    read back here, so the turn's event stream is on disk for as long as the
    turn runs and the session id is parsed from the same text either way.
    """
    cmd = resolve_argv(provider.build_command(spec))
    start = time.monotonic()
    call = run_with_timeout(
        cmd,
        cwd=spec.cwd,
        input=spec.prompt,
        timeout_s=spec.timeout_s,
        log_path=spec.log_path,
    )
    duration = time.monotonic() - start
    stdout, stderr = _read_log(spec.log_path, call)
    # Still try for the session id even after a timeout: a timed-out turn did
    # real work, and the next turn needs to resume the same session.
    exit_code = -1 if call.timed_out else call.returncode
    native = provider.parse_result(exit_code, stdout, stderr)
    return TurnResult(
        exit_code=exit_code,
        timed_out=call.timed_out,
        duration_s=duration,
        native_session_id=native,
        stdout=stdout,
        stderr=stderr,
    )


def _read_log(log_path: Path | None, call: CompletedCall) -> tuple[str, str]:
    """The call's output as text: off the log file, or whatever was captured.

    ``errors="replace"`` matches the encoding the stream was launched with, so a
    multibyte character cut at a write boundary degrades here exactly as it
    would have on the pipe -- and a call killed mid-write keeps everything it
    managed to flush, which is the whole reason the partial output matters.
    A log that cannot be read yields empty text rather than raising: the
    session-id fallback is a marker search through history, and the loop must
    survive a diagnostic artifact it cannot produce.
    """
    if log_path is None:
        return call.stdout, call.stderr
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", ""
    # stderr was merged into the same file (stderr=subprocess.STDOUT), so both
    # halves report the whole stream; that is what the adapters' parsers expect
    # to scan, and it is the stream that actually carries the events.
    return text, text


def run_interactive(provider: Provider, native_session_id: str | None, cwd) -> int:
    """Hand the terminal to the CLI's interactive UI and block until it exits.

    Unlike ``run_turn``, this inherits the parent's stdin/stdout/stderr so the
    human drives a real TUI, and there is no timeout: the human quits when the
    conversation is unambiguous, and the harness resumes on exit. Returns the
    process exit code.
    """
    cmd = resolve_argv(provider.interactive_command(native_session_id))
    # Same PWD rule as run_with_timeout: subprocess's cwd leaves the child's PWD as
    # inherited, and a session is opened in its own directory.
    return subprocess.run(cmd, cwd=str(cwd), env={**os.environ, "PWD": str(cwd)}).returncode


def _as_text(data: object) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)
