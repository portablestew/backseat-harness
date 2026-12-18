"""End-to-end handoff validation (2-plan §e, DoD 1-3): the session dies, the work does not.

Each test starts a real daemon subprocess over a hermetic temp HOME, enqueues a
handoff from a *child session process* (``steer`` or ``generate-task --plan
--detach``), tree-kills that session's whole process tree, and then asserts the
work the daemon owns is still running. A stub provider CLI on PATH keeps the
daemon's spawned children alive without calling a real model.

These are ``slow`` (pass ``--run-slow``): real subprocesses, real registry, real
process-tree kills.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from backseat_harness import db, manager, marker, spawn
from backseat_harness.cli import main
from backseat_harness.operator import load_persona

PLAN_UUID = "12345678-1234-1234-1234-123456789abc"
TASK_RELPATH = ".backseat/tasks/demo"

#: A child session process: run the CLI, record its rc, then linger like an
#: open Ask/Plan session so its tree can be killed mid-session.
_SESSION_SCRIPT = r"""
import sys, time
from pathlib import Path
from backseat_harness.cli import main

marker = Path(sys.argv[1])
rc = main(sys.argv[2:])
marker.write_text(str(rc), encoding="utf-8")
time.sleep(120)
"""

#: A session that detaches a generation from a goals file, then changes the
#: file under it: once ``main`` has returned, the original is overwritten and
#: then deleted, and only after that is the rc recorded. ``argv[2]`` is the file.
_GOALS_SESSION_SCRIPT = r"""
import sys, time
from pathlib import Path
from backseat_harness.cli import main

marker = Path(sys.argv[1])
original = Path(sys.argv[2])
rc = main(sys.argv[3:])
original.write_text("EDITED_AFTER_DETACH_9137\n", encoding="utf-8")
original.unlink()
marker.write_text(str(rc), encoding="utf-8")
time.sleep(120)
"""

#: A stub provider: record the call, drain the prompt, hold the turn open, then
#: emit one opencode-shaped event. ``E2E_STUB_SLEEP`` controls how long the
#: spawned harness/generation stays alive; ``E2E_STUB_MARKER`` proves it ran.
#: ``E2E_STUB_PROMPT_FILE``, when set, receives the prompt bytes the stub read
#: from stdin; unset, the stub behaves exactly as without it.
_PROVIDER_STUB = r"""
import os, sys, time
from pathlib import Path

marker = Path(os.environ["E2E_STUB_MARKER"])
with marker.open("a", encoding="utf-8") as fh:
    fh.write(f"call pid={os.getpid()} argv={sys.argv[1:]}\n")
prompt = sys.stdin.buffer.read()
if os.environ.get("E2E_STUB_PROMPT_FILE"):
    Path(os.environ["E2E_STUB_PROMPT_FILE"]).write_bytes(prompt)
time.sleep(float(os.environ.get("E2E_STUB_SLEEP", "5")))
print('{"sessionID":"stub-ses-e2e","type":"text","part":{"id":"1","text":"STUB_PROVIDER_RAN"}}')
"""


def _group_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _tree_kill(pid: int) -> None:
    """Kill ``pid`` and its whole tree, as a provider shell's teardown would."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _tail(path: Path, size: int = 4000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[-size:]
    except OSError:
        return "(unreadable)"


def _wait(fn, *, timeout: float, what: str, interval: float = 0.1):
    """Poll ``fn`` until it returns a truthy value; else fail with ``what``."""
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 - a race while probing is not a verdict
            last_error = exc
            value = None
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(
        f"timed out after {timeout}s waiting for {what} (last error: {last_error!r})"
    )


def _write_lane(ws: Path, slug: str, *, status: str) -> Path:
    lane = ws / ".backseat" / "tasks" / slug
    lane.mkdir(parents=True)
    (lane / "goal.md").write_text("Build the demo.\n", encoding="utf-8")
    (lane / "checklist.json").write_text('{"steps": {}, "remarks": []}\n', encoding="utf-8")
    (lane / "state.json").write_text(
        json.dumps(
            {
                "slug": slug,
                "status": status,
                "reason": "waiting for the owner's answer",
            }
        ),
        encoding="utf-8",
    )
    return lane


def _write_provider_stub(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "provider_stub.py"
    stub.write_text(_PROVIDER_STUB, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "opencode.bat").write_text(
            f'@echo off\r\n"{sys.executable}" "{stub}" %*\r\n', encoding="utf-8"
        )
    else:
        exe = bin_dir / "opencode"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)


def _write_plan_session(fake_home: Path, ws: Path) -> Path:
    """A Claude Code session whose first user turn carries the PLAN SESSION tag."""
    project = fake_home / ".claude" / "projects" / "e2e-project"
    project.mkdir(parents=True, exist_ok=True)
    transcript = project / "ses_plan_e2e.jsonl"
    events = [
        {
            "type": "user",
            "sessionId": "ses_plan_e2e",
            "cwd": str(ws),
            "timestamp": "2026-01-01T00:00:00.000Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"{marker.format_plan_marker(PLAN_UUID)}\n\nPlan the demo task.",
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "sessionId": "ses_plan_e2e",
            "cwd": str(ws),
            "timestamp": "2026-01-01T00:00:01.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "What should the task do?"}],
            },
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    return transcript


def _env(fake_home: Path, bin_dir: Path, stub_marker: Path, sleep_s: int) -> dict:
    return {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "CLAUDE_HOME": str(fake_home / ".claude"),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "E2E_STUB_MARKER": str(stub_marker),
        "E2E_STUB_SLEEP": str(sleep_s),
    }


def _start_daemon(ws: Path, env: dict, log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = log_path.open("wb")
    try:
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "backseat_harness.cli",
                "-C",
                str(ws),
                "daemon",
                "run",
            ],
            stdout=out,
            stderr=out,
            stdin=subprocess.DEVNULL,
            env=env,
            cwd=str(ws),
            **_group_kwargs(),
        )
    finally:
        out.close()


def _start_session(
    ws: Path,
    argv: list[str],
    marker_path: Path,
    env: dict,
    log_path: Path,
    script_text: str = _SESSION_SCRIPT,
) -> subprocess.Popen:
    script = ws / ".backseat" / "session_child.py"
    script.write_text(script_text, encoding="utf-8")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    out = log_path.open("wb")
    try:
        return subprocess.Popen(
            [sys.executable, str(script), str(marker_path), *argv],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(ws),
            **_group_kwargs(),
        )
    finally:
        out.close()


def _stop_daemon(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            os.kill(-proc.pid, signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except OSError:
        _tree_kill(proc.pid)
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        _tree_kill(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def _wait_for_adoption(
    ws: Path, daemon_log: Path, daemon_out: Path
) -> int:
    """Wait for adoption; return the guard pid (the real daemon process).

    On Windows the venv's ``python.exe`` is a launcher: ``Popen.pid`` is the
    launcher, while ``os.getpid()`` inside the daemon (and so the guard row) is
    its child. Ownership below is asserted against this pid.
    """
    adopted = _wait(
        lambda: "discovery adopted workspace=" in _tail(daemon_log, 20000),
        timeout=40,
        what=f"daemon adoption in {daemon_log}",
    )
    assert adopted, _tail(daemon_out)
    with db.open_db() as conn:
        record = db._daemon_record(conn)
        registered = db.list_workspaces(conn)
    assert record is not None and db.pid_live(record["pid"], record["start"]), (
        f"daemon guard not live: {record}; stdout:\n{_tail(daemon_out)}"
    )
    assert str(ws.resolve()) in registered, f"workspace not registered: {registered}"
    return int(record["pid"])


def _parents(pid: int) -> list[int]:
    try:
        return [parent.pid for parent in psutil.Process(pid).parents()]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def _requests() -> list[dict]:
    with db.open_db() as conn:
        rows = conn.execute("SELECT * FROM requests").fetchall()
    return [dict(row) for row in rows]


@pytest.mark.slow
def test_steer_restart_survives_the_ask_session_tree(tmp_path: Path, fake_home: Path):
    """DoD 1/3: a steer restart enqueued from a session that is then tree-killed
    is spawned by the daemon and is still live afterwards.

    The lane is ``blocked`` on purpose, so ``_pick_lane`` never starts it on its
    own: any run that appears is the consumed request's (V8's boundary, end to
    end), never the background picker's.
    """
    ws = tmp_path / "ws_run"
    _write_lane(ws, "demo", status="blocked")
    stub_bin = fake_home / "stub_bin"
    stub_calls = tmp_path / "provider_calls.log"
    _write_provider_stub(stub_bin)
    env = _env(fake_home, stub_bin, stub_calls, sleep_s=120)

    assert main(["-C", str(ws), "register-workspace", str(ws)]) == 0

    daemon_log = fake_home / ".backseat" / "daemon.log"
    daemon_out = fake_home / ".backseat" / "daemon_stdout.log"
    daemon = _start_daemon(ws, env, daemon_out)
    row: dict | None = None
    session: subprocess.Popen | None = None
    try:
        daemon_pid = _wait_for_adoption(ws, daemon_log, daemon_out)

        # --- enqueue from a child "Ask session", then kill its whole tree ---
        rc_file = tmp_path / "steer.rc"
        session = _start_session(
            ws,
            ["-C", str(ws), "steer", "demo", "restart with the new answer"],
            rc_file,
            env,
            tmp_path / "session.out",
        )
        rc = _wait(
            lambda: rc_file.read_text(encoding="utf-8") if rc_file.exists() else None,
            timeout=40,
            what="the steer session's exit code",
        )
        assert rc == "0", (
            f"steer session failed rc={rc}\n--- session output ---\n"
            f"{_tail(tmp_path / 'session.out')}\n--- daemon stdout ---\n{_tail(daemon_out)}"
        )
        print(f"EVIDENCE steer enqueue: child rc={rc}, request rows={_requests()}")

        _tree_kill(session.pid)
        session.wait(timeout=15)
        assert session.poll() is not None
        assert not db.pid_live(session.pid)

        # --- after the kill: the daemon-owned run is live ---
        def live_run() -> dict | None:
            with db.open_db() as conn:
                found = db.get_task(conn, ws, TASK_RELPATH)
            if found and found["harness_pid"] and db.pid_live(
                found["harness_pid"], found["harness_start"]
            ):
                return found
            return None

        row = _wait(
            live_run,
            timeout=60,
            what="a live daemon-spawned run row",
        )
        assert row["workspace_path"] == str(ws.resolve())
        assert db.pid_live(row["harness_pid"], row["harness_start"])

        # Ownership: the harness descends from the daemon, not from the killed
        # session tree.
        assert daemon_pid in _parents(row["harness_pid"]), _parents(row["harness_pid"])
        assert session.pid not in _parents(row["harness_pid"])

        text = _tail(daemon_log, 20000)
        match = re.search(
            r"spawned run workspace=(?P<ws>.*?) slug=demo child_pid=(?P<pid>\d+)", text
        )
        assert match, f"no 'spawned run' line in daemon.log:\n{text}"
        # The logged pid is the process _spawn launched; on this venv that is a
        # python.exe launcher whose child is the harness that claims the row.
        logged_pid = int(match.group("pid"))
        assert logged_pid == row["harness_pid"] or logged_pid in _parents(
            row["harness_pid"]
        )
        assert db.pid_live(logged_pid)
        assert _requests() == [], f"request row not consumed: {_requests()}"

        print(
            "EVIDENCE run handoff: "
            f"session_pid={session.pid} killed; "
            f"harness_pid={row['harness_pid']} daemon_pid={daemon_pid} "
            f"ancestors={_parents(row['harness_pid'])} live=True; "
            f"daemon.log: {match.group(0)}"
        )
    finally:
        _stop_daemon(daemon)
        if row and row.get("harness_pid"):
            try:
                spawn.kill_pid_tree(row["harness_pid"])
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        if session is not None and session.poll() is None:
            _tree_kill(session.pid)
            session.wait(timeout=15)


@pytest.mark.slow
def test_generate_task_detach_survives_the_plan_session_tree(tmp_path: Path, fake_home: Path):
    """DoD 2/3: ``generate-task --plan <uuid> --detach`` enqueued from a Plan
    session that is then tree-killed is spawned by the daemon; the staging
    manifest leaves ``queued`` and ``generate.log`` grows after the kill.

    The stub provider parks the generation (no JSON envelope), which is a real
    completion: it proves the daemon-owned child ran the generation machinery
    after the session that asked for it was gone.
    """
    ws = tmp_path / "ws_gen"
    (ws / ".backseat" / "tasks").mkdir(parents=True)
    stub_bin = fake_home / "stub_bin"
    stub_calls = tmp_path / "provider_calls.log"
    _write_provider_stub(stub_bin)
    env = _env(fake_home, stub_bin, stub_calls, sleep_s=5)
    _write_plan_session(fake_home, ws)

    assert main(["-C", str(ws), "register-workspace", str(ws)]) == 0

    daemon_log = fake_home / ".backseat" / "daemon.log"
    daemon_out = fake_home / ".backseat" / "daemon_stdout.log"
    daemon = _start_daemon(ws, env, daemon_out)
    gen_pid: int | None = None
    session: subprocess.Popen | None = None
    try:
        daemon_pid = _wait_for_adoption(ws, daemon_log, daemon_out)

        # --- enqueue from a child "Plan session", then kill its whole tree ---
        rc_file = tmp_path / "generate.rc"
        session = _start_session(
            ws,
            ["-C", str(ws), "generate-task", "--plan", PLAN_UUID, "--detach"],
            rc_file,
            env,
            tmp_path / "session_gen.out",
        )
        rc = _wait(
            lambda: rc_file.read_text(encoding="utf-8") if rc_file.exists() else None,
            timeout=60,
            what="the generate session's exit code",
        )
        assert rc == "0", (
            f"generate session failed rc={rc}\n--- session output ---\n"
            f"{_tail(tmp_path / 'session_gen.out')}\n--- daemon stdout ---\n{_tail(daemon_out)}"
        )

        stagings = sorted((ws / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*"))
        assert len(stagings) == 1, f"expected one staging dir, got {stagings}"
        staging = stagings[0]

        _tree_kill(session.pid)
        session.wait(timeout=15)
        assert session.poll() is not None

        # --- after the kill: the generation left ``queued`` and is live ---
        def progressed() -> dict | None:
            data = manager.read_manifest(staging)
            if data is not None and data.get("status") != "queued":
                return data
            return None

        manifest = _wait(
            progressed,
            timeout=60,
            what="the staging manifest leaving 'queued'",
        )
        assert manifest["status"] == "running", (
            f"generation left queued as {manifest['status']!r}; "
            f"daemon.log:\n{_tail(daemon_log, 20000)}"
        )
        gen_pid = manifest.get("pid")
        assert gen_pid, f"generation manifest has no pid: {manifest}"
        assert db.pid_live(gen_pid, manifest.get("pid_start")), manifest
        gen_ancestors = _parents(gen_pid)
        assert daemon_pid in gen_ancestors, gen_ancestors
        assert session.pid not in gen_ancestors
        assert _requests() == [], f"request row not consumed: {_requests()}"

        # --- the generation then completes under the daemon (a park) ---
        log_path = staging / "generate.log"

        def log_grew() -> bool:
            return log_path.exists() and log_path.stat().st_size > 0

        _wait(log_grew, timeout=60, what="generate.log to grow after the kill")

        def parked() -> dict | None:
            data = manager.read_manifest(staging)
            if data is not None and data.get("status") == "failed":
                return data
            return None

        final = _wait(parked, timeout=60, what="the generation to park")
        assert "no parsable envelope" in final["reason"], final
        log_text = log_path.read_text(encoding="utf-8", errors="ignore")
        assert "Generation parked" in log_text, log_text[-2000:]

        print(
            "EVIDENCE generate handoff: "
            f"session_pid={session.pid} killed; "
            f"staging={staging.name} status queued->running->{final['status']}; "
            f"gen_pid={gen_pid} daemon_pid={daemon_pid} "
            f"ancestors={gen_ancestors}; "
            f"generate.log={len(log_text)} bytes"
        )
    finally:
        _stop_daemon(daemon)
        if gen_pid:
            try:
                spawn.kill_pid_tree(gen_pid)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        if session is not None and session.poll() is None:
            _tree_kill(session.pid)
            session.wait(timeout=15)


@pytest.mark.slow
def test_goals_file_detach_survives_the_session_tree_and_reads_its_snapshot(
    tmp_path: Path, fake_home: Path
):
    """1d: ``generate-task --goals-file PATH --detach`` from a session that then
    edits and deletes PATH and is tree-killed. The daemon-owned generation
    leaves ``queued`` and reads the staging snapshot, never the original: the
    prompt it sends names ``goals-source.md``, carries the document persona,
    and holds none of the later text; the run does not park as
    ``source document unavailable``.
    """
    ws = tmp_path / "ws_goals"
    (ws / ".backseat" / "tasks").mkdir(parents=True)
    original_bytes = b"# Goals\r\nSNAPSHOT_TEXT_4471: build the demo.\r\n"
    doc = tmp_path / "outside" / "requirements.md"
    doc.parent.mkdir()
    doc.write_bytes(original_bytes)
    stub_bin = fake_home / "stub_bin"
    stub_calls = tmp_path / "provider_calls.log"
    prompt_file = tmp_path / "provider_prompt.txt"
    _write_provider_stub(stub_bin)
    env = _env(fake_home, stub_bin, stub_calls, sleep_s=5)
    env["E2E_STUB_PROMPT_FILE"] = str(prompt_file)

    assert main(["-C", str(ws), "register-workspace", str(ws)]) == 0

    daemon_log = fake_home / ".backseat" / "daemon.log"
    daemon_out = fake_home / ".backseat" / "daemon_stdout.log"
    daemon = _start_daemon(ws, env, daemon_out)
    gen_pid: int | None = None
    session: subprocess.Popen | None = None
    try:
        daemon_pid = _wait_for_adoption(ws, daemon_log, daemon_out)

        # --- detach from a child session that then changes the file ---
        rc_file = tmp_path / "generate.rc"
        session = _start_session(
            ws,
            [
                str(doc),
                "-C",
                str(ws),
                "generate-task",
                "--goals-file",
                str(doc),
                "--detach",
            ],
            rc_file,
            env,
            tmp_path / "session_goals.out",
            script_text=_GOALS_SESSION_SCRIPT,
        )
        rc = _wait(
            lambda: rc_file.read_text(encoding="utf-8") if rc_file.exists() else None,
            timeout=60,
            what="the goals-file session's exit code",
        )
        assert rc == "0", (
            f"goals-file session failed rc={rc}\n--- session output ---\n"
            f"{_tail(tmp_path / 'session_goals.out')}\n--- daemon stdout ---\n"
            f"{_tail(daemon_out)}"
        )
        assert not doc.exists(), "the original should be gone before the child reads"

        stagings = sorted((ws / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*"))
        assert len(stagings) == 1, f"expected one staging dir, got {stagings}"
        staging = stagings[0]
        snapshot = staging / manager.GOALS_SNAPSHOT
        assert snapshot.read_bytes() == original_bytes

        _tree_kill(session.pid)
        session.wait(timeout=15)
        assert session.poll() is not None

        # --- the daemon-owned generation leaves ``queued`` and is live ---
        def progressed() -> dict | None:
            data = manager.read_manifest(staging)
            if data is not None and data.get("status") != "queued":
                return data
            return None

        manifest = _wait(
            progressed, timeout=60, what="the staging manifest leaving 'queued'"
        )
        assert manifest["source_key"] == "file:" + str(doc.resolve())
        assert manifest["status"] == "running", (
            f"generation left queued as {manifest['status']!r}; "
            f"daemon.log:\n{_tail(daemon_log, 20000)}"
        )
        gen_pid = manifest.get("pid")
        assert gen_pid, f"generation manifest has no pid: {manifest}"
        assert db.pid_live(gen_pid, manifest.get("pid_start")), manifest
        gen_ancestors = _parents(gen_pid)
        assert daemon_pid in gen_ancestors, gen_ancestors
        assert session.pid not in gen_ancestors
        assert _requests() == [], f"request row not consumed: {_requests()}"

        # --- the manager's prompt was built from the snapshot ---
        _wait(
            lambda: prompt_file.exists() and prompt_file.stat().st_size > 0,
            timeout=60,
            what="the stub provider to record the manager prompt",
        )
        prompt = prompt_file.read_text(encoding="utf-8")
        assert prompt_file.stat().st_mtime_ns >= rc_file.stat().st_mtime_ns, (
            "the prompt predates the edit and delete; the test proves nothing"
        )
        assert str(snapshot) in prompt, prompt[:3000]
        assert "EDITED_AFTER_DETACH_9137" not in prompt
        assert "SNAPSHOT_TEXT_4471" not in prompt  # handed over by path, never inlined
        assert str(doc) not in prompt  # the original is never named to the manager
        document_persona = load_persona(manager.persona_file(manifest["source_key"]))
        assert document_persona in prompt
        assert load_persona(manager.persona_file("opencode:ses")) not in prompt

        # --- the generation then completes under the daemon (a park) ---
        log_path = staging / "generate.log"
        _wait(
            lambda: log_path.exists() and log_path.stat().st_size > 0,
            timeout=60,
            what="generate.log to grow after the kill",
        )

        def parked() -> dict | None:
            data = manager.read_manifest(staging)
            if data is not None and data.get("status") == "failed":
                return data
            return None

        final = _wait(parked, timeout=60, what="the generation to park")
        assert "source document unavailable" not in final["reason"], final
        assert "no parsable envelope" in final["reason"], final
        assert snapshot.read_bytes() == original_bytes
        assert not doc.exists()
        log_text = log_path.read_text(encoding="utf-8", errors="ignore")
        assert "Generation parked" in log_text, log_text[-2000:]

        print(
            "EVIDENCE goals-file handoff: "
            f"session_pid={session.pid} killed; original deleted; "
            f"staging={staging.name} status queued->running->{final['status']}; "
            f"gen_pid={gen_pid} daemon_pid={daemon_pid}; "
            f"prompt={len(prompt)} chars names {snapshot.name}"
        )
    finally:
        _stop_daemon(daemon)
        if gen_pid:
            try:
                spawn.kill_pid_tree(gen_pid)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        if session is not None and session.poll() is None:
            _tree_kill(session.pid)
            session.wait(timeout=15)
