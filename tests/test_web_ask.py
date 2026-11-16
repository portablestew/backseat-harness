"""Ask button (2-plan.md Steps 6-7): seeding, launch argv, route, button,
classification.

No live CLI: the launch argv is built and the PTY spawn is recorded, never run;
the live per-provider resume+prompt validation rows are recorded separately in
docs/4-validation.md.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from backseat_harness import db, marker, storage
from backseat_harness.config import TaskPaths
from backseat_harness.models import LedgerEntry, TaskState, VerdictKind
from backseat_harness.web.main import create_app
from backseat_harness.web.routes import ask as ask_routes
from backseat_harness.web.services import chat_search as chat_search_service
from backseat_harness.web.services.chat_search import SessionSearchResult
from backseat_harness.web.shell.manager import PTYSessionManager


def _lane(workspace: Path) -> TaskPaths:
    paths = TaskPaths(workspace / ".backseat" / "tasks" / "demo")
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text("Build a thing.\n", encoding="utf-8")
    paths.checklist.write_text(json.dumps({"steps": {}, "remarks": []}), encoding="utf-8")
    return paths


def _append_ledger(paths: TaskPaths, iteration: int) -> None:
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=iteration,
            generation=1,
            verdict=VerdictKind.CONTINUE,
            exit_code=0,
            timed_out=False,
            duration_s=1.0,
            notes=f"iter {iteration}",
        ),
    )


# --- seeding writes -------------------------------------------------------------

def test_seed_writes_context_file_and_ask_json_with_current_iteration(workspace):
    paths = _lane(workspace)
    storage.save_state(paths, TaskState(slug="demo", iteration=7))
    _append_ledger(paths, 6)
    _append_ledger(paths, 7)

    seed = ask_routes.seed_ask_session(workspace, "demo")

    assert seed.iteration == 7
    context = ask_routes.ask_context_path(workspace, "demo")
    assert context == workspace / ".backseat" / "tmp" / "ask-demo.json"
    data = json.loads(context.read_text(encoding="utf-8"))
    assert data["slug"] == "demo"
    assert data["goal"] == "Build a thing.\n"
    assert data["checklist"] == {"steps": {}, "remarks": []}
    assert data["state"]["iteration"] == 7
    assert [entry["iteration"] for entry in data["ledger_tail"]] == [6, 7]
    assert data["files"]["owner_remarks"].endswith("owner-remarks.jsonl")

    record = json.loads(paths.ask.read_text(encoding="utf-8"))
    assert record["slug"] == "demo"
    assert record["iteration"] == 7
    assert ask_routes.read_ask_iteration(paths) == 7


def test_seed_context_file_keeps_only_the_ledger_tail(workspace):
    paths = _lane(workspace)
    storage.save_state(paths, TaskState(slug="demo", iteration=20))
    for iteration in range(1, 21):
        _append_ledger(paths, iteration)

    ask_routes.seed_ask_session(workspace, "demo")

    data = json.loads(ask_routes.ask_context_path(workspace, "demo").read_text(encoding="utf-8"))
    assert len(data["ledger_tail"]) == ask_routes.LEDGER_TAIL
    assert [entry["iteration"] for entry in data["ledger_tail"]] == list(range(16, 21))


def test_seed_on_a_lane_without_goal_or_ledger_still_seeds(workspace):
    paths = TaskPaths(workspace / ".backseat" / "tasks" / "bare")
    paths.root.mkdir(parents=True)

    seed = ask_routes.seed_ask_session(workspace, "bare")

    assert seed.iteration == 0
    data = json.loads(ask_routes.ask_context_path(workspace, "bare").read_text(encoding="utf-8"))
    assert data["goal"] is None
    assert data["ledger_tail"] == []


def test_read_ask_iteration_counts_an_unreadable_record_as_never_seeded(workspace):
    paths = _lane(workspace)
    paths.ask.write_text("{not json", encoding="utf-8")
    assert ask_routes.read_ask_iteration(paths) is None


# --- seed prompt ----------------------------------------------------------------

def _first_line(prompt: str) -> str:
    return prompt.split("\n\n", 1)[0]


def test_seed_prompt_starts_with_the_ask_marker(workspace):
    paths = _lane(workspace)
    storage.save_state(paths, TaskState(slug="demo", iteration=3))

    seed = ask_routes.seed_ask_session(workspace, "demo")

    first = _first_line(seed.prompt)
    assert first == "<meta>ASK SESSION demo</meta>"
    assert marker.parse_ask_marker(first) == "demo"
    assert marker.ASK_SESSION_RE.search(first)
    # UUID-free by contract: never the task's root-UUID marker.
    assert marker.parse_marker(first) is None


def test_seed_prompt_names_the_context_file_and_the_steering_command(workspace):
    _lane(workspace)

    seed = ask_routes.seed_ask_session(workspace, "demo")

    context = ask_routes.ask_context_path(workspace, "demo")
    assert str(context) in seed.prompt
    # Self-invocation per spawn.cli_argv: the exact current interpreter and
    # package, never a bare backseat-harness name.
    assert sys.executable in seed.prompt
    assert "-m backseat_harness.cli" in seed.prompt
    assert "steer" in seed.prompt
    assert "--interrupt" in seed.prompt
    assert seed.prompt.rstrip().endswith("appends to daemon.log.")


def test_ask_seed_prompt_states_read_only(workspace):
    # Goal feature item 4: the Ask seed states read-only explicitly (it is
    # the stated premise for the shared auto/yolo grant on both launches).
    _lane(workspace)

    seed = ask_routes.seed_ask_session(workspace, "demo")

    assert "You are read-only and advisory" in seed.prompt
    assert "you do not edit task files" in seed.prompt


def test_change_line_emitted_only_when_the_stored_iteration_differs(workspace):
    paths = _lane(workspace)
    storage.save_state(paths, TaskState(slug="demo", iteration=3))

    first = ask_routes.seed_ask_session(workspace, "demo")
    # Never seeded before (and iteration equal after): no change line.
    assert "Something changed" not in first.prompt

    # The task advanced since the last Ask: the resumed session is told.
    storage.save_state(paths, TaskState(slug="demo", iteration=5))
    second = ask_routes.seed_ask_session(workspace, "demo")
    assert "Something changed" in second.prompt
    assert "iteration 5" in second.prompt
    assert "iteration 3" in second.prompt

    third = ask_routes.seed_ask_session(workspace, "demo")
    assert "Something changed" not in third.prompt


# --- launch argv ----------------------------------------------------------------

def test_argv_per_provider_carries_resume_flag_and_prompt():
    printed = []
    for provider, argv in (
        ("claude", ask_routes.build_ask_command("claude", "seed prompt", "sess-1")),
        ("kiro", ask_routes.build_ask_command("kiro", "seed prompt", "sess-1")),
        ("opencode", ask_routes.build_ask_command("opencode", "seed prompt", "sess-1")),
        ("commandcode", ask_routes.build_ask_command("commandcode", "seed prompt", "sess-1")),
    ):
        printed.append(f"{provider}: {argv}")
        assert argv[-1] == "seed prompt"
    print("\n".join(printed))
    assert ask_routes.build_ask_command("claude", "seed prompt", "sess-1") == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto", "seed prompt",
    ]
    assert ask_routes.build_ask_command("kiro", "seed prompt", "sess-1") == [
        "kiro-cli", "chat", "--resume-id", "sess-1", "--trust-all-tools", "seed prompt",
    ]
    assert ask_routes.build_ask_command("opencode", "seed prompt", "sess-1") == [
        "opencode", "--session", "sess-1", "--auto", "--prompt", "seed prompt",
    ]
    assert ask_routes.build_ask_command("commandcode", "seed prompt", "sess-1") == [
        "cmdc", "--session", "sess-1", "--yolo", "seed prompt",
    ]


def test_argv_flattens_the_seed_prompt_for_the_cmd_shim_providers():
    # opencode/cmdc resolve through npm .cmd shims: cmd.exe truncates the
    # quoted argument at its first newline and breaks on escaped inner quotes
    # once the seed is one line (recorded in docs/4-validation.md V5/V9). Their
    # prompt rides the launch as one quote-free line -- whitespace runs
    # collapsed, marker first -- so the whole seed survives; claude/kiro
    # resolve to real .exe files and keep the multi-line shape (recorded
    # delivering whole, V5/V9).
    multiline = (
        '<meta>ASK SESSION demo</meta>\n\nRead the context file first.\n\n'
        'Then steer with: myexe steer demo "<the owner\'s brief>".'
    )
    assert ask_routes.build_ask_command("opencode", multiline, "sess-1") == [
        "opencode", "--session", "sess-1", "--auto", "--prompt",
        "<meta>ASK SESSION demo</meta> Read the context file first. "
        "Then steer with: myexe steer demo <the owner's brief>.",
    ]
    assert ask_routes.build_ask_command("commandcode", multiline, "sess-1") == [
        "cmdc", "--session", "sess-1", "--yolo",
        "<meta>ASK SESSION demo</meta> Read the context file first. "
        "Then steer with: myexe steer demo <the owner's brief>.",
    ]
    assert ask_routes.build_ask_command("claude", multiline, "sess-1") == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto", multiline,
    ]


def test_argv_without_a_resume_id_is_a_fresh_seeded_session():
    # A never-started Ask degrades to a fresh seeded session: no resume flag,
    # and the auto-approve grant still rides (both modes are read-only).
    assert ask_routes.build_ask_command("claude", "p", None) == [
        "claude", "--permission-mode", "auto", "p",
    ]
    assert ask_routes.build_ask_command("kiro", "p", None) == [
        "kiro-cli", "chat", "--trust-all-tools", "p",
    ]
    assert ask_routes.build_ask_command("opencode", "p", None) == [
        "opencode", "--auto", "--prompt", "p",
    ]
    assert ask_routes.build_ask_command("commandcode", "p", None) == [
        "cmdc", "--yolo", "p",
    ]


def test_resume_only_providers_ship_empty_after_single_line_delivery():
    # No provider refuses resume + prompt: the step-4a drop was the shims'
    # multi-line truncation, and the flattened seed prompt removes it rather
    # than routing around it (V9). The mechanism stays for a provider that
    # records a genuine refusal (plan Q3).
    assert ask_routes.RESUME_ONLY_PROVIDERS == frozenset()


def test_resume_only_fallback_drops_the_prompt_for_a_flagged_provider(monkeypatch):
    # The mechanism is generic: any provider named here launches without the
    # argv prompt; unflagged ones keep it.
    monkeypatch.setattr(ask_routes, "RESUME_ONLY_PROVIDERS", frozenset({"kiro"}))

    assert ask_routes.build_ask_command("kiro", "seed prompt", "sess-1") == [
        "kiro-cli", "chat", "--resume-id", "sess-1", "--trust-all-tools",
    ]
    # Unflagged providers keep the prompt in argv.
    assert ask_routes.build_ask_command("claude", "seed prompt", "sess-1") == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto", "seed prompt",
    ]


def test_unknown_provider_raises():
    with pytest.raises(ValueError, match="Unknown ask provider: cursor"):
        ask_routes.build_ask_command("cursor", "p", "sess-1")


def test_argv_carries_ask_extra_args_before_the_prompt():
    # ``[ask].extra_args`` is the profile's own channel: flags ride before the
    # positional prompt, like every adapter's build_command.
    assert ask_routes.build_ask_command("claude", "p", "sess-1", ("--x", "--y")) == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto",
        "--x", "--y", "p",
    ]


def test_argv_carries_the_auto_approve_grant_for_every_provider():
    # Goal feature item 4: both the Ask and the Plan launches carry the
    # provider's interactive auto/yolo grant, from one shared --help-verified
    # mapping the Plan route imports rather than redefines.
    assert ask_routes._ASK_AUTO_APPROVE == {
        "claude": ("--permission-mode", "auto"),
        "kiro": ("--trust-all-tools",),
        "opencode": ("--auto",),
        "commandcode": ("--yolo",),
    }
    for provider, tokens in ask_routes._ASK_AUTO_APPROVE.items():
        argv = ask_routes.build_ask_command(provider, "p", "sess-1")
        start = argv.index(tokens[0])
        assert argv[start : start + len(tokens)] == list(tokens), provider


def test_argv_carries_the_ask_model_and_agent_per_provider():
    # ``[ask].model``/``[ask].agent`` ride the launch, composed the way the
    # one-shot invoker composes them: agent_args(provider, agent), then
    # --model, both before extra_args and the prompt (cli.py's invoke). The
    # auto-approve grant rides before all of them.
    assert ask_routes.build_ask_command(
        "claude", "p", "sess-1", model="m-1", agent="ag-1"
    ) == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto",
        "--agent", "ag-1", "--model", "m-1", "p",
    ]
    assert ask_routes.build_ask_command(
        "kiro", "p", "sess-1", model="m-1", agent="ag-1"
    ) == [
        "kiro-cli", "chat", "--resume-id", "sess-1", "--trust-all-tools",
        "--agent", "ag-1", "--model", "m-1", "p",
    ]
    # opencode's TUI rejects --model/--agent outright (recorded verbatim in
    # docs/4-validation.md V10): both are omitted so the session stays alive,
    # and the shape is exactly the banked V9 opencode argv that landed
    # same-session-appended (4a-evidence/v9-opencode-summary.json) plus the
    # grant.
    assert ask_routes.build_ask_command(
        "opencode", "p", "sess-1", model="m-1", agent="ag-1"
    ) == ["opencode", "--session", "sess-1", "--auto", "--prompt", "p"]
    # commandcode has no agent flag (its agents are subagents): the one-shot
    # recipe yields no agent argv for it -- the model flag still rides.
    assert ask_routes.build_ask_command(
        "commandcode", "p", "sess-1", model="m-1", agent="ag-1"
    ) == ["cmdc", "--session", "sess-1", "--yolo", "--model", "m-1", "p"]


def test_argv_applies_the_ask_model_and_agent_independently():
    assert ask_routes.build_ask_command("claude", "p", "sess-1", model="m-1") == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto",
        "--model", "m-1", "p",
    ]
    assert ask_routes.build_ask_command("claude", "p", "sess-1", agent="ag-1") == [
        "claude", "--resume", "sess-1", "--permission-mode", "auto",
        "--agent", "ag-1", "p",
    ]
    # A provider with no agent flag drops only the agent, never the session.
    assert ask_routes.build_ask_command(
        "commandcode", "p", "sess-1", agent="ag-1"
    ) == ["cmdc", "--session", "sess-1", "--yolo", "p"]
    # opencode drops both: neither flag can ride its TUI launch (V10).
    assert ask_routes.build_ask_command("opencode", "p", "sess-1", model="m-1") == [
        "opencode", "--session", "sess-1", "--auto", "--prompt", "p",
    ]
    assert ask_routes.build_ask_command("opencode", "p", "sess-1", agent="ag-1") == [
        "opencode", "--session", "sess-1", "--auto", "--prompt", "p",
    ]


def test_unsupported_model_agent_warns_once_and_drops_both(monkeypatch, capsys):
    # The agent_args precedent: say what could not be applied, once per
    # process, and launch anyway -- never fail the Ask for a config the
    # provider's TUI cannot carry (opencode, recorded V10).
    monkeypatch.setattr(ask_routes, "_MODEL_AGENT_WARNED", set())
    argv = ask_routes.build_ask_command(
        "opencode", "p", "sess-1", model="m-1", agent="ag-1"
    )
    assert argv == ["opencode", "--session", "sess-1", "--auto", "--prompt", "p"]
    err = capsys.readouterr().err
    assert 'ignoring model "m-1" and agent "ag-1"' in err
    assert "opencode" in err and "docs/4-validation.md V10" in err
    # Second call stays quiet: warned once per process.
    ask_routes.build_ask_command("opencode", "p", "sess-1", model="m-2", agent="ag-2")
    assert capsys.readouterr().err == ""
    # Nothing configured for the provider, nothing to warn about.
    monkeypatch.setattr(ask_routes, "_MODEL_AGENT_WARNED", set())
    ask_routes.build_ask_command("opencode", "p", "sess-1")
    assert capsys.readouterr().err == ""


# --- resume lookup against realistic provider stores -----------------------------
#
# The lookup reads the providers' real stores through chat-mother-forker; these
# tests build each store's real on-disk shape (the shapes the live probes in
# docs/4-validation.md V5/V9 recorded) under one fake home and run the real
# search and lookup against it. claude_code, kiro and opencode redirect via env
# (CLAUDE_HOME / KIRO_HOME / OPENCODE_DB); command_code has no override and
# reads Path.home() at construction, so the fixture fakes the home itself -- a
# store nobody wrote stays empty, and the real stores are never touched.

_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def provider_homes(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for var in ("CLAUDE_HOME", "KIRO_HOME", "OPENCODE_DB", "XDG_DATA_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    return home


def _ask_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / ".backseat" / "tasks" / "demo").mkdir(parents=True)
    return ws


def _claude_store(home: Path, ws: Path, slug: str, session_id: str) -> None:
    project_dir = home / ".claude" / "projects" / "C--Users-fake-ws"
    project_dir.mkdir(parents=True)
    events = [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": f"<meta>ASK SESSION {slug}</meta>\n\nadvise on the task",
            },
            "cwd": str(ws),
            "timestamp": "2026-11-15T00:00:00Z",
        },
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": "ok"},
            "cwd": str(ws),
            "timestamp": "2026-11-15T00:00:01Z",
        },
    ]
    (project_dir / f"{session_id}.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )


def _kiro_store(home: Path, ws: Path, slug: str, session_id: str) -> None:
    sess_dir = home / ".kiro" / "sessions" / "0f0f0f0f0f0f0f0f" / f"sess_{session_id}"
    sess_dir.mkdir(parents=True)
    (sess_dir / "session.json").write_text(
        json.dumps({"workspacePaths": [str(ws)]}), encoding="utf-8"
    )
    events = [
        {
            "payload": {
                "type": "user",
                "content": f"<meta>ASK SESSION {slug}</meta>\n\nadvise on the task",
            },
            "timestamp": "2026-11-15T00:00:00Z",
        },
        {
            "payload": {"type": "assistant", "content": "ok"},
            "timestamp": "2026-11-15T00:00:01Z",
        },
    ]
    (sess_dir / "messages.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )


def _opencode_store(home: Path, ws: Path, slug: str, session_id: str) -> Path:
    db = home / ".local" / "share" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT,"
            " title TEXT, time_created INTEGER, time_updated INTEGER)"
        )
        conn.execute(
            "CREATE TABLE session_message (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " session_id TEXT, type TEXT, data TEXT)"
        )
        now_ms = 1_700_000_000_000
        conn.execute(
            "INSERT INTO session_v2 VALUES (?,?,?,?,?)",
            (session_id, str(ws), f"ASK SESSION {slug}", now_ms, now_ms),
        )
        conn.execute(
            "INSERT INTO session_message (session_id, type, data) VALUES (?,?,?)",
            (
                session_id,
                "user",
                json.dumps(
                    {
                        "time": {"created": now_ms},
                        "text": f"<meta>ASK SESSION {slug}</meta>\n\nadvise on the task",
                        "files": [],
                        "agents": [],
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO session_message (session_id, type, data) VALUES (?,?,?)",
            (
                session_id,
                "assistant",
                json.dumps(
                    {
                        "time": {"created": now_ms, "completed": now_ms},
                        "content": [{"type": "text", "text": "ok"}],
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db


def _commandcode_store(home: Path, ws: Path, slug: str, session_id: str) -> None:
    project_dir = home / ".commandcode" / "projects" / "c-users-fake-ws"
    project_dir.mkdir(parents=True)
    lines = [
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": session_id,
                "timestamp": "2026-11-15T00:00:00Z",
                "cwd": str(ws),
            }
        ),
        json.dumps(
            {
                "type": "message",
                "id": "m1",
                "parentId": None,
                "timestamp": "2026-11-15T00:00:00Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"<meta>ASK SESSION {slug}</meta>\n\nadvise on the task",
                        }
                    ],
                    "meta": {"source": "user"},
                },
            }
        ),
        json.dumps(
            {
                "type": "message",
                "id": "m2",
                "parentId": "m1",
                "timestamp": "2026-11-15T00:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "ok"}],
                    "meta": {"source": "model"},
                },
            }
        ),
    ]
    (project_dir / f"{session_id}.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def test_lookup_finds_the_previous_ask_in_a_realistic_claude_store(
    provider_homes, tmp_path
):
    ws = _ask_workspace(tmp_path)
    _claude_store(provider_homes, ws, "demo", _UUID)

    assert ask_routes._find_ask_resume_id(ws, "demo", "claude") == _UUID


def test_lookup_finds_the_previous_ask_in_a_realistic_kiro_v2_store(
    provider_homes, tmp_path
):
    # kiro-cli 3.x writes the kiro_ide_v2 store; the adapter's history_provider
    # names it, so the lookup scans where the sessions actually are.
    ws = _ask_workspace(tmp_path)
    _kiro_store(provider_homes, ws, "demo", _UUID)

    assert ask_routes._find_ask_resume_id(ws, "demo", "kiro") == _UUID


def test_lookup_finds_the_previous_ask_in_a_realistic_opencode_store(
    provider_homes, tmp_path, monkeypatch
):
    # The directory recovery is the half that was broken: opencode 2.x keeps
    # sessions in `session_v2`, which _session_dirs never read, so every search
    # row carried project=None and the lookup skipped it.
    ws = _ask_workspace(tmp_path)
    db = _opencode_store(provider_homes, ws, "demo", "ses_" + _UUID)
    monkeypatch.setenv("OPENCODE_DB", str(db))

    from backseat_harness import history
    from backseat_harness.web.services import workspace as workspace_service

    refs = [r for r in history.list_session_refs() if r.key.startswith("opencode:")]
    assert refs, "the fixture store did not list"
    assert workspace_service._workspace_dir_for(refs[0]) == str(ws)
    assert ask_routes._find_ask_resume_id(ws, "demo", "opencode") == "ses_" + _UUID


def test_lookup_finds_the_previous_ask_in_a_realistic_commandcode_store(
    provider_homes, tmp_path
):
    ws = _ask_workspace(tmp_path)
    _commandcode_store(provider_homes, ws, "demo", _UUID)

    assert ask_routes._find_ask_resume_id(ws, "demo", "commandcode") == _UUID


def test_session_dirs_reads_both_opencode_schema_eras(tmp_path, monkeypatch):
    # One store per schema era, and one mid-migration store mirroring both:
    # every row's directory must survive the merge.
    from backseat_harness.web.services.workspace import _session_dirs

    db = tmp_path / "opencode.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
    conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT)")
    conn.execute("INSERT INTO session VALUES ('legacy-1', 'C:/one')")
    conn.execute("INSERT INTO session_v2 VALUES ('v2-1', 'C:/two')")
    conn.commit()
    conn.close()
    assert _session_dirs(str(db)) == {"legacy-1": "C:/one", "v2-1": "C:/two"}

    legacy_only = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_only)
    conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT)")
    conn.execute("INSERT INTO session VALUES ('legacy-2', 'C:/three')")
    conn.commit()
    conn.close()
    assert _session_dirs(str(legacy_only)) == {"legacy-2": "C:/three"}

    v2_only = tmp_path / "v2.db"
    conn = sqlite3.connect(v2_only)
    conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT)")
    conn.execute("INSERT INTO session_v2 VALUES ('v2-2', 'C:/four')")
    conn.commit()
    conn.close()
    assert _session_dirs(str(v2_only)) == {"v2-2": "C:/four"}


# --- web: the task page's one Ask button ----------------------------------------

_PORT = 8080


def _client() -> TestClient:
    return TestClient(create_app(port=_PORT), base_url=f"http://localhost:{_PORT}")


def _register_workspace(workspace: Path) -> int:
    with db.open_db() as conn:
        assert db.add_workspace(conn, workspace) is True
        ws_id = db._workspace_id(conn, workspace)
    assert ws_id is not None
    return ws_id


@pytest.fixture
def spawned(monkeypatch) -> list[dict]:
    """Record every PTY spawn the route asks for; spawn nothing."""
    calls: list[dict] = []

    def _fake_create_session(self, cmd, cwd, cols=None, rows=None):
        calls.append({"cmd": list(cmd), "cwd": cwd})
        return "ask123session"

    monkeypatch.setattr(PTYSessionManager, "create_session", _fake_create_session)
    return calls


def _ask_result(
    key: str, native_id: str, *, slug: str = "demo", project: str | None = None, mtime=1.0
) -> SessionSearchResult:
    return SessionSearchResult(
        key=key,
        native_id=native_id,
        project=project,
        mtime=mtime,
        preview="",
        classification="ask",
        ask_slug=slug,
    )


def test_task_page_has_exactly_one_ask_button_at_the_status_title(workspace):
    _lane(workspace)
    ws_id = _register_workspace(workspace)

    html = _client().get(f"/ws/{ws_id}/tasks/demo").text

    assert html.count('class="btn ask-btn"') == 1
    # Exactly one rendered Ask button (the label appears once as button text).
    assert html.count(">✨ Ask</button>") == 1
    status = re.search(r'<div class="status-heading">(.*?)</div>', html, re.S)
    assert status, "Status title row missing"
    row = status.group(1)
    assert "<h4>Status" in row
    assert row.count("<button") == 1
    assert f'action="/ws/{ws_id}/tasks/demo/ask"' in row
    # One action only: the form carries the one button and nothing else.
    form = re.search(r'<form[^>]*action="[^"]*/ask">(.*?)</form>', row, re.S)
    assert form and form.group(1).strip().startswith("<button")
    assert "<select" not in form.group(1) and "<input" not in form.group(1)
    # Right-aligned in a flex row, purple like the Generate Task button.
    assert "justify-content: space-between" in html
    ask_rule = re.search(r'\.ask-btn\[type="submit"\] \{(.*?)\}', html, re.S)
    assert ask_rule and "#6d28d9" in ask_rule.group(1)


def test_ask_route_resumes_the_previous_ask_session_in_the_task_workspace(
    workspace, spawned, monkeypatch
):
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    previous = [
        _ask_result(
            "claude_code:ses_wrong_provider", "ses_wrong_provider",
            project=str(workspace), mtime=3.0,
        ),
        _ask_result(
            "opencode:ses_other_lane", "ses_other_lane",
            slug="other", project=str(workspace), mtime=2.5,
        ),
        _ask_result(
            "opencode:ses_other_workspace", "ses_other_workspace",
            project=str(workspace / "elsewhere"), mtime=2.0,
        ),
        _ask_result("opencode:ses_prev", "ses_prev", project=str(workspace), mtime=1.0),
    ]
    monkeypatch.setattr(
        ask_routes.chat_search_service,
        "search_all_sessions",
        lambda query="", limit=200: previous,
    )

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False)

    assert resp.status_code == 303
    params = urlencode(
        {"from": f"/ws/{ws_id}/tasks/demo", "label": "demo", "title": "demo"}
    )
    assert resp.headers["location"] == f"/shell/ask123session?{params}"

    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    # Resolved executable, never a bare name (npm .cmd shims on Windows).
    assert cmd[0] == "/usr/bin/opencode"
    # The previous Ask's own id: not the other provider's, not the other lane's,
    # not a same-named lane in another workspace.
    assert cmd[1:3] == ["--session", "ses_prev"]
    # The auto-approve grant rides between the resume flag and the prompt.
    assert cmd[3] == "--auto"
    # opencode's shim flattens the seed prompt to one line (recorded V5/V9),
    # but both flags always ride the launch: the prompt is still seeded.
    assert cmd[4] == "--prompt"
    assert cmd[5].startswith("<meta>ASK SESSION demo</meta> ")
    assert "\n" not in cmd[5]
    assert "steer" in cmd[5]
    assert Path(spawn_call["cwd"]).resolve() == workspace.resolve()
    # The seeded files landed on disk before the launch.
    assert ask_routes.ask_context_path(workspace, "demo").exists()
    record = json.loads(
        (workspace / ".backseat" / "tasks" / "demo" / "ask.json").read_text(encoding="utf-8")
    )
    assert record["iteration"] == 0


def test_ask_route_carries_the_seed_prompt_for_a_prompt_delivering_provider(
    workspace, spawned, monkeypatch
):
    # claude resolves to a real .exe and delivers the multi-line argv prompt
    # whole: the route's launch carries resume flag and seeded prompt.
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    (workspace / ".backseat" / "config.toml").write_text(
        '[ask]\nprovider = "claude"\n', encoding="utf-8"
    )
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    monkeypatch.setattr(
        ask_routes.chat_search_service,
        "search_all_sessions",
        lambda query="", limit=200: [
            _ask_result(
                "claude_code:ses_prev", "ses_prev", project=str(workspace), mtime=1.0
            ),
        ],
    )

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False)

    assert resp.status_code == 303
    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    assert cmd[:3] == ["/usr/bin/claude", "--resume", "ses_prev"]
    # The auto-approve grant rides between the resume flag and the prompt.
    assert cmd[3:5] == ["--permission-mode", "auto"]
    assert len(cmd) == 6
    assert cmd[5].startswith("<meta>ASK SESSION demo</meta>\n\n")
    assert "steer" in cmd[5]


def test_ask_route_applies_the_ask_profile_model_and_agent_to_the_launch(
    workspace, spawned, monkeypatch
):
    # The resolved [ask] profile's model/agent reach the launched argv, not
    # just the builder's signature (review Finding 1): the route passes
    # profile.model/profile.agent and the one-shot composition lands between
    # the base command and the seeded prompt.
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    (workspace / ".backseat" / "config.toml").write_text(
        '[ask]\nprovider = "claude"\nmodel = "m-9"\nagent = "ag-9"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    monkeypatch.setattr(
        ask_routes.chat_search_service,
        "search_all_sessions",
        lambda query="", limit=200: [],
    )

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False)

    assert resp.status_code == 303
    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    # Fresh launch (no previous Ask): base, the grant, the agent pair, --model,
    # then the prompt.
    assert cmd[:7] == [
        "/usr/bin/claude", "--permission-mode", "auto",
        "--agent", "ag-9", "--model", "m-9",
    ]
    assert len(cmd) == 8
    assert cmd[7].startswith("<meta>ASK SESSION demo</meta>\n\n")
    assert "steer" in cmd[7]


def test_ask_route_without_a_previous_ask_starts_fresh_and_seeded(
    workspace, spawned, monkeypatch
):
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    monkeypatch.setattr(
        ask_routes.chat_search_service,
        "search_all_sessions",
        lambda query="", limit=200: [],
    )

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False)

    assert resp.status_code == 303
    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    # A never-started Ask degrades to a fresh seeded session: no resume flag,
    # but the grant rides (both modes are read-only) and the (flattened, for
    # the shim) seeded prompt still reaches the launch.
    assert "--session" not in cmd
    assert cmd[1] == "--auto"
    assert cmd[2] == "--prompt"
    assert cmd[3].startswith("<meta>ASK SESSION demo</meta> ")
    assert "\n" not in cmd[3]


def test_resume_lookup_failure_degrades_to_a_fresh_seeded_session(
    workspace, spawned, monkeypatch
):
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")

    def boom(query="", limit=200):
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(ask_routes.chat_search_service, "search_all_sessions", boom)

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False)

    assert resp.status_code == 303
    assert "--session" not in spawned[0]["cmd"]


def test_ask_route_unknown_task_is_404_and_spawns_nothing(workspace, spawned):
    ws_id = _register_workspace(workspace)

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/tasks/nope/ask", follow_redirects=False)

    assert resp.status_code == 404
    assert spawned == []


def test_ask_route_adds_no_transcript_link_to_the_task_page(
    workspace, spawned, monkeypatch
):
    _lane(workspace)
    ws_id = _register_workspace(workspace)
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")
    monkeypatch.setattr(
        ask_routes.chat_search_service,
        "search_all_sessions",
        lambda query="", limit=200: [],
    )

    with _client() as client:
        assert (
            client.post(f"/ws/{ws_id}/tasks/demo/ask", follow_redirects=False).status_code
            == 303
        )
        html = client.get(f"/ws/{ws_id}/tasks/demo").text

    # Goal hard: no transcript links for Ask sessions -- the lane records none,
    # and the page never invents one.
    assert "Transcripts" not in html
    assert "/shell/ask123session" not in html
    assert not re.search(r'<a [^>]*href="/chat/', html)


# --- web: classification + listing exclusion ------------------------------------


def test_classify_session_returns_ask_for_a_real_ask_marker():
    classify = chat_search_service.classify_session

    ask_text = (
        "## USER\nUSER\n> <meta>ASK SESSION demo</meta>\n>\n> advise on this task\n\n"
        "## ASSISTANT\nASSISTANT\n> the task stands at step one\n"
    )
    assert classify(ask_text) == "ask"
    assert chat_search_service._is_backseat_session(ask_text) is True

    # The other two families keep their own classifications.
    operator = "## USER\nUSER\n> <meta>OPERATOR SESSION demo review</meta>\n>\n> x\n"
    assert classify(operator) == "operator"
    managed = (
        "## USER\nUSER\n> "
        "<meta>START SESSION 12345678-1234-1234-1234-123456789abc #1</meta>\n>\n> go\n"
    )
    assert classify(managed) == "backseat task"


def test_ask_marker_prose_and_later_turns_do_not_classify():
    classify = chat_search_service.classify_session
    is_backseat = chat_search_service._is_backseat_session

    # A tag-shaped elision/quoted form is a description of the tag, and a later
    # turn quoting the real tag is prose about the harness.
    for quoted in (
        "<meta>ASK SESSION ...</meta>",
        "<meta>ASK SESSION <slug></meta>",
        "docs say <meta>ASK SESSION demo</meta> describes the tag",
    ):
        transcript = (
            "## USER\nUSER\n> how does ask work?\n\n"
            f"## ASSISTANT\nASSISTANT\n> {quoted}\n"
        )
        assert classify(transcript) == "other", quoted
        assert is_backseat(transcript) is False, quoted


class _Ref:
    """The chat-history ref shape the search seams hand back."""

    def __init__(self, key: str, mtime: float = 0.0, project: str | None = None):
        self.key = key
        self.mtime = mtime
        self.project = project
        self.locator = None
        self.database = None
        self.session = key.partition(":")[2]


def _stub_chat_history(monkeypatch, refs, transcripts) -> None:
    """Replace chat-mother-forker's loaders; search, classification and listing stay real."""
    from backseat_harness import history

    def _fake_load(attr: str):
        if attr == "find_chats":
            return lambda query="", providers=None, limit=None: list(refs)
        if attr == "default_providers":
            return lambda: []
        raise AssertionError(f"unexpected history seam requested: {attr}")

    monkeypatch.setattr(history, "_load", _fake_load)
    monkeypatch.setattr(history, "list_session_refs", lambda limit=None: list(refs))
    monkeypatch.setattr(
        history,
        "load_sessions",
        lambda keys, providers=None: {k: transcripts[k] for k in keys if k in transcripts},
    )


def test_ask_sessions_are_kept_out_of_listings_and_task_history(monkeypatch, workspace):
    _lane(workspace)
    refs = [
        _Ref("opencode:ses_ask", mtime=3.0, project=str(workspace)),
        _Ref("opencode:ses_chat", mtime=2.0, project=str(workspace)),
    ]
    transcripts = {
        "opencode:ses_ask": (
            "## USER\nUSER\n> <meta>ASK SESSION demo</meta>\n>\n"
            "> advise on this task\n\n"
            "## ASSISTANT\nASSISTANT\n> the task stands at step one\n"
        ),
        "opencode:ses_chat": (
            "## USER\nUSER\n> hello there\n\n## ASSISTANT\nASSISTANT\n> hi\n"
        ),
    }
    _stub_chat_history(monkeypatch, refs, transcripts)

    # Ordinary workspace listing: the Ask session is not a chat.
    assert [chat.key for chat in chat_search_service.list_recent_chats(workspace)] == [
        "opencode:ses_chat"
    ]

    # Task history (homepage rows): the Ask hit is dropped -- never a task row,
    # never an ordinary chat.
    rows = chat_search_service.homepage_search("")
    assert [row.href for row in rows] == ["/chat/opencode/ses_chat"]
    assert not any("ses_ask" in row.href for row in rows)
    assert "advise on this task" not in " ".join(row.prompt for row in rows)
