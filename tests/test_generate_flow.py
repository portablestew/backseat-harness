"""The generate-task flow end to end, through the real CLI and loop.

These tests drive ``cli.main(["generate-task", ...])`` with a scripted manager
(files written and envelopes returned by phase, no provider call), then check the
promoted lane, what the workspace looks like afterwards, and what the first
operator prompt is allowed to contain.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeProvider

from backseat_harness import cli, db, logs, manager, spawn
from backseat_harness.config import load_config
from backseat_harness.loop import run_task
from backseat_harness.providers.base import TurnResult
from backseat_harness.web.services import task as task_service

SOURCE_KEY = "claude_code:abc"
PLAN_UUID = "12345678-1234-1234-1234-123456789abc"
#: One assistant-turn sentinel and the full-transcript marker. Neither may reach
#: the first operator prompt. The user line is quoted into goal.md, which is
#: intended (R5), so it is not used as a leak marker.
TRANSCRIPT = (
    "USER: keep it to the token budget guard, not a full quota system\n\n"
    "ASSISTANT: noted, a single guard per run. ZEBRA-SOURCE-7\n\n"
    "USER: yes, that is right\n"
)
GOOD_DRAFT = (
    "# Token guard\n\n"
    "Guard each run with one token budget.\n\n"
    "## Why\n\nKeep spend bounded.\n\n"
    "## User decisions (hard)\n\n"
    "> keep it to the token budget guard, not a full quota system\n\n"
    "Rationale: the user said so.\n\n"
    "## Requirements (high level)\n\n- one guard per run\n\n"
    "## Unresolved\n\n- none\n\n"
    "## Definition of done\n\n- the guard runs once per run\n\n"
    "## Out of scope\n\n- quota system\n"
)


def _reply(phase: str, **fields) -> str:
    return "Done.\n" + json.dumps({"v": 1, "phase": phase, **fields})


def _staging(workspace: Path) -> Path:
    """The one ``_gen-*`` dir the CLI created for this run."""
    [staging] = (workspace / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*")
    return staging


def _manager_call(workspace: Path, *, approved: bool = True, notes: str = ""):
    """The one manager call: write the draft and the manifest approval, then reply."""

    def step(prompt):
        staging = _staging(workspace)
        (staging / manager.GOAL_DRAFT).write_text(GOOD_DRAFT, encoding="utf-8")
        data = manager.read_manifest(staging)
        data.update(approved=approved, suggested_slug="token-guard")
        manager.write_manifest(staging, data)
        return _reply(
            "generate", approved=approved, suggested_slug="token-guard", reviews=1, notes=notes
        )

    return step


def _scripted(monkeypatch, workspace: Path, *steps) -> list[str]:
    """Route the CLI's manager through the scripted steps; returns the prompts seen."""
    queue = list(steps)
    prompts: list[str] = []

    def invoker(prompt: str) -> str:
        prompts.append(prompt)
        if not queue:
            raise AssertionError("manager was called more times than scripted")
        reply = queue.pop(0)(prompt)
        # The real one-shot invoker records each call's reply in the declared log.
        log = logs.current()
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(reply, encoding="utf-8")
        return reply

    def make_invoker(config, profile, persona, **kwargs):
        return invoker

    monkeypatch.setattr(cli, "_make_oneshot_invoker", make_invoker)
    real_run = manager.run_generation
    monkeypatch.setattr(
        manager,
        "run_generation",
        lambda config, staging, key, inv, **kw: real_run(
            config, staging, key, inv, load=lambda keys: {k: TRANSCRIPT for k in keys}
        ),
    )
    return prompts


def _register(workspace: Path) -> None:
    with db.open_db() as conn:
        db.add_workspace(conn, workspace)


def _generate(capsys, workspace: Path) -> tuple[int, dict]:
    rc = cli.main(["--format", "json", "-C", str(workspace), "generate-task", SOURCE_KEY])
    return rc, json.loads(capsys.readouterr().out)


def _snapshot(workspace: Path) -> dict[Path, tuple[int, int]]:
    return {
        p: (p.stat().st_size, p.stat().st_mtime_ns)
        for p in workspace.rglob("*")
        if p.is_file()
    }


# --- confirm → generate → a lane with the goal, nothing left behind --------


def test_full_generation_promotes_a_lane_listed_as_pending(workspace, monkeypatch, capsys):
    _register(workspace)
    _scripted(
        monkeypatch, workspace,
        _manager_call(workspace),
    )

    rc, payload = _generate(capsys, workspace)

    assert rc == 0
    assert payload == {
        "status": "promoted",
        "final_slug": "token-guard",
        "reason": "",
        "staging": None,
    }
    lane = workspace / ".backseat" / "tasks" / "token-guard"
    assert (lane / "goal.md").read_text(encoding="utf-8") == GOOD_DRAFT
    assert not list((workspace / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*"))
    listed = {info.slug: info.status for info in task_service.list_tasks(workspace)}
    assert listed == {"token-guard": "pending"}
    # End to end: the lane keeps the history-qualified session key and nothing else.
    provenance = json.loads((lane / "manager.json").read_text(encoding="utf-8"))
    assert provenance["source_key"] == SOURCE_KEY
    assert provenance["approved"] is True and provenance["status"] == "promoted"
    assert provenance["final_slug"] == "token-guard"
    assert set(provenance) <= set(manager.PROVENANCE_KEYS)


# --- the first operator plans from goal.md alone --------------------------


def test_first_operator_prompt_has_no_source_conversation(
    workspace, monkeypatch, capsys, stub_history
):
    _register(workspace)
    _scripted(
        monkeypatch, workspace,
        _manager_call(workspace),
    )
    rc, payload = _generate(capsys, workspace)
    assert rc == 0
    lane = workspace / ".backseat" / "tasks" / payload["final_slug"]
    assert not (lane / "source.md").exists(), "the large-source file must not be promoted"

    operator_prompts: list[str] = []

    def operator(prompt: str) -> str:
        operator_prompts.append(prompt)
        return '{"verdict":"done"}'

    def runner(provider, spec):
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id="sess-1", stdout="", stderr="",
        )

    run_task(payload["final_slug"], load_config(workspace), FakeProvider(), runner, operator)

    plan = operator_prompts[0]
    assert "(no managed session yet)" in plan
    assert "ZEBRA-SOURCE-7" not in plan
    assert SOURCE_KEY not in plan


# --- nothing is written outside the lane or the staging dir ---------------


def test_full_generation_writes_only_inside_its_lane_or_staging(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    before = _snapshot(workspace)
    _scripted(
        monkeypatch, workspace,
        _manager_call(workspace),
    )

    rc, _ = _generate(capsys, workspace)

    assert rc == 0
    after = _snapshot(workspace)
    changed = {p for p in after if before.get(p) != after[p]} | (set(before) - set(after))
    assert changed, "the generation should have written something"
    tasks = workspace / ".backseat" / "tasks"
    allowed_roots = (tasks / "token-guard", *tasks.glob(f"{manager.STAGING_PREFIX}*"))
    outside = sorted(p for p in changed if not any(root in p.parents for root in allowed_roots))
    assert outside == [], f"written outside the lane and staging: {outside}"


# --- park path: manager does not approve, end to end ------------------------------------------


def test_unapproved_draft_parks_through_the_cli_and_keeps_the_staging_dir(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    _scripted(
        monkeypatch, workspace,
        _manager_call(workspace, approved=False, notes="still has minutiae"),
    )

    rc, payload = _generate(capsys, workspace)

    assert rc == 1
    assert payload["status"] == "failed"
    assert payload["reason"] == "manager did not approve the draft: still has minutiae"
    tasks = workspace / ".backseat" / "tasks"
    assert not (tasks / "token-guard").exists()
    assert not list(workspace.rglob("goal.md"))
    staging = _staging(workspace)
    assert manager.read_manifest(staging)["status"] == "failed"
    assert list((staging / "logs").glob("manager.*.log")), "the park keeps its manager logs"
    [row] = task_service.list_generating(workspace)
    assert (row["status"], row["reason"]) == ("failed", payload["reason"])


# --- --plan: the seed invocation's uuid resolves through the session history ----


def _patch_plan_source(monkeypatch, mapping: dict[str, str | None]) -> list[str]:
    """Pin the plan-uuid resolver; records every uuid the CLI asked about."""
    asked: list[str] = []

    def fake_resolve(uuid, limit=200):
        asked.append(uuid)
        return mapping.get(uuid)

    monkeypatch.setattr(cli, "resolve_plan_source_key", fake_resolve)
    return asked


def test_generate_task_plan_resolves_to_the_session_key_and_promotes(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    asked = _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})
    _scripted(
        monkeypatch, workspace,
        _manager_call(workspace),
    )

    rc = cli.main(
        ["--format", "json", "-C", str(workspace), "generate-task", "--plan", PLAN_UUID]
    )

    assert rc == 0
    assert asked == [PLAN_UUID]
    # The resolved key drives the whole unchanged path: the promoted lane's
    # provenance records it, exactly like a SOURCE_KEY run.
    lane = workspace / ".backseat" / "tasks" / "token-guard"
    provenance = json.loads((lane / "manager.json").read_text(encoding="utf-8"))
    assert provenance["source_key"] == SOURCE_KEY


def test_generate_task_plan_without_a_matching_session_is_refused(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: None})

    rc = cli.main(
        ["--format", "json", "-C", str(workspace), "generate-task", "--plan", PLAN_UUID]
    )

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "error",
        "error": f"no session for plan UUID {PLAN_UUID}",
    }
    # No staging dir for a source that never resolved.
    assert not list(
        (workspace / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*")
    )


def test_generate_task_source_is_exactly_one_of_source_key_or_plan(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", SOURCE_KEY, "--plan", PLAN_UUID,
        ]
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "give SOURCE_KEY or --plan, not both"

    rc = cli.main(["--format", "json", "-C", str(workspace), "generate-task"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "give SOURCE_KEY or --plan UUID"

    # Neither refusal got as far as creating a staging dir.
    assert not list(
        (workspace / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*")
    )


# --- --detach: the CLI-side detached parent -------------------------------------


def test_generate_task_detach_refuses_an_unregistered_workspace(workspace, capsys):
    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", SOURCE_KEY, "--detach",
        ]
    )

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert "not a registered workspace" in payload["error"]
    assert not list(
        (workspace / ".backseat" / "tasks").glob(f"{manager.STAGING_PREFIX}*")
    )


def test_generate_task_detach_refuses_an_already_active_generation(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    config = load_config(workspace)
    # A queued staging with no pid is live within the queued grace window:
    # exactly what a second submit must not double-run.
    manager.new_staging(config.tasks_dir, SOURCE_KEY, str(workspace))

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", SOURCE_KEY, "--detach",
        ]
    )

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == f"a generation for {SOURCE_KEY} is already running"
    # The refusal creates nothing: the live staging is still the only one.
    assert len(list(config.tasks_dir.glob(f"{manager.STAGING_PREFIX}*"))) == 1


def test_generate_task_detach_spawns_the_child_and_prints_started(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})
    spawns: list[dict] = []

    def fake_detached(ws, source_key, staging_name, log_path):
        spawns.append(
            {
                "workspace": Path(ws),
                "source_key": source_key,
                "staging_name": staging_name,
                "log_path": Path(log_path),
            }
        )
        return 4242

    monkeypatch.setattr(spawn, "generate_task_detached_cli", fake_detached)

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", "--plan", PLAN_UUID, "--detach",
        ]
    )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "started"
    assert payload["pid"] == 4242
    staging = Path(payload["staging"])
    assert staging.parent == (workspace / ".backseat" / "tasks")
    assert staging.name.startswith(manager.STAGING_PREFIX)
    # The parent leaves a queued manifest the child picks up and rewrites
    # with its own pid.
    manifest = manager.read_manifest(staging)
    assert manifest["status"] == "queued"
    assert manifest["source_key"] == SOURCE_KEY
    # The child runs the plain generation onto that staging, stdio to the
    # staging's own generate.log.
    [call] = spawns
    assert call["source_key"] == SOURCE_KEY
    assert call["staging_name"] == staging.name
    assert call["log_path"] == staging / "generate.log"
    assert call["workspace"].resolve() == workspace.resolve()


def test_generate_task_detach_text_output_says_started_with_the_staging_name(
    workspace, monkeypatch, capsys
):
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})
    monkeypatch.setattr(spawn, "generate_task_detached_cli", lambda *args: 4242)

    rc = cli.main(
        ["-C", str(workspace), "generate-task", "--plan", PLAN_UUID, "--detach"]
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert out.startswith("started\n")
    assert "Staging:" in out


def test_generate_task_detach_refuses_an_explicit_staging_dir(
    workspace, monkeypatch, capsys
):
    # --detach creates its own staging: an explicit --staging is the web
    # launcher's shape (which never passes --detach) and the combination is
    # refused rather than silently ignored.
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", "--plan", PLAN_UUID, "--staging", "_gen-x", "--detach",
        ]
    )

    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "--detach creates its own staging dir; drop --staging"


# --- --detach with the daemon: enqueue vs fallback (2-plan §b/§d; V2, V3) --------


class _GuardProc:
    """psutil.Process stand-in: live at the recorded start (the daemon guard)."""

    def is_running(self) -> bool:
        return True

    def create_time(self) -> float:
        return 9000.0


def test_generate_task_detach_enqueues_with_a_live_daemon_and_never_spawns(
    workspace, monkeypatch, capsys
):
    """V2/V9: with a live daemon the ``--detach`` parent keeps its gates and
    staging-first order, then enqueues a durable generate request — the spawn
    never happens, the manifest stays ``queued``, and the row is read back
    through a fresh connection after main() reported success (DoD 3)."""
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})
    with db.open_db() as conn:
        db.claim_daemon(conn, 900, 9000.0)
    monkeypatch.setattr(db, "_process", lambda pid: _GuardProc())

    def _boom(*args, **kwargs):
        raise AssertionError("a daemon-owned detach must not spawn locally")

    monkeypatch.setattr(spawn, "generate_task_detached_cli", _boom)

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", "--plan", PLAN_UUID, "--detach",
        ]
    )

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "started"
    assert payload["daemon_owned"] is True
    staging = Path(payload["staging"])
    assert staging.parent == (workspace / ".backseat" / "tasks")
    manifest = manager.read_manifest(staging)
    assert manifest["status"] == "queued"
    assert manifest["source_key"] == SOURCE_KEY

    with db.open_db() as conn:  # fresh connection: the row outlived the CLI
        (row,) = [
            dict(r) for r in conn.execute("SELECT kind, workspace, staging_name FROM requests")
        ]
    assert row == {
        "kind": "generate",
        "workspace": str(workspace.resolve()),
        "staging_name": staging.name,
    }


def test_generate_task_detach_without_a_daemon_spawns_with_a_warning(
    workspace, monkeypatch, capsys
):
    """V3: no live daemon keeps today's detached spawn — same payload fields
    the old tests pin — with a not-daemon-owned warning on stderr and no
    request row left behind."""
    _register(workspace)
    _patch_plan_source(monkeypatch, {PLAN_UUID: SOURCE_KEY})
    monkeypatch.setattr(spawn, "generate_task_detached_cli", lambda *args: 4242)

    rc = cli.main(
        [
            "--format", "json", "-C", str(workspace),
            "generate-task", "--plan", PLAN_UUID, "--detach",
        ]
    )

    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "started"
    assert payload["pid"] == 4242
    assert payload["daemon_owned"] is False
    assert "not daemon-owned" in captured.err
    with db.open_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 0
