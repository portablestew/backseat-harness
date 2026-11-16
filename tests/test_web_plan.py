"""✨ Plan button (the plan-button task, 2-plan.md Steps 4-5): seed prompt,
launch argv, route, button.

No live CLI: the launch argv is built and the PTY spawn is recorded, never
run. The confirmation gate is prompt-enforced (owner decision on the 2a
blocker), so the gate tests pin the seed text itself -- the seed is the
enforcement layer.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from backseat_harness import db, marker
from backseat_harness.web.main import create_app
from backseat_harness.web.routes import ask as ask_routes
from backseat_harness.web.routes import plan as plan_routes
from backseat_harness.web.shell.manager import PTYSessionManager

_UUID = "12345678-1234-1234-1234-123456789abc"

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
        return "plan123session"

    monkeypatch.setattr(PTYSessionManager, "create_session", _fake_create_session)
    return calls


# --- seed prompt -----------------------------------------------------------------


def test_seed_prompt_starts_with_the_plan_marker(workspace):
    prompt = plan_routes.seed_plan_session(workspace, _UUID)

    first = prompt.split("\n\n", 1)[0]
    assert first == f"<meta>PLAN SESSION {_UUID}</meta>"
    assert marker.parse_plan_marker(first) == _UUID
    assert marker.PLAN_SESSION_RE.search(first)
    # Its own family: never the task's root-UUID marker, never an ask tag.
    assert marker.parse_marker(first) is None
    assert marker.parse_ask_marker(first) is None


def test_seed_prompt_asks_what_to_plan_and_sweeps_the_requirements(workspace):
    prompt = plan_routes.seed_plan_session(workspace, _UUID)

    assert "Ask the owner what task they want to plan." in prompt
    # The requirements sweep: what must be nailed down before generation.
    assert "goal, scope, behavior, acceptance criteria" in prompt
    # Implementation-detail questions stay open, by design.
    assert "library choice, file layout, naming, and test mechanics may stay" in prompt
    assert "do not block generation on them" in prompt


def test_seed_prompt_states_read_only(workspace):
    prompt = plan_routes.seed_plan_session(workspace, _UUID)

    assert (
        "You are read-only. Do not create or edit workspace files, and do not "
        "run the task." in prompt
    )


def test_seed_prompt_carries_the_confirmation_gate(workspace):
    prompt = plan_routes.seed_plan_session(workspace, _UUID)

    # The prompt-enforced gate (owner decision, 2a BLOCKER-1): recommend only
    # when every requirements question is answered, confirm first, never run
    # unprompted. These are the exact strings 2-plan.md V3 asserts.
    assert "When, and only when, every requirements question is answered" in prompt
    assert "ask for explicit confirmation" in prompt
    assert (
        "Do not run the command unprompted, and do not run it until the owner "
        "clearly says yes." in prompt
    )


def test_seed_prompt_names_the_plan_invocation_with_the_marker_uuid(workspace):
    prompt = plan_routes.seed_plan_session(workspace, _UUID)

    # The exact invocation the generation step consumes (2-plan.md Part B):
    # self-invoked, --plan carrying this session's uuid, --detach for the
    # async run.
    assert "-m backseat_harness.cli" in prompt
    assert f"generate-task --plan {_UUID} --detach" in prompt
    # One uuid, exactly twice: the marker and the invocation share it, which
    # is what makes the step-6 --plan lookup resolvable from the transcript.
    assert prompt.count(_UUID) == 2
    # The rendered invocation is the shell-ready cli_argv line.
    assert plan_routes.plan_invocation(workspace, _UUID) in prompt


# --- launch argv -----------------------------------------------------------------


def test_argv_is_the_ask_shape_without_a_resume_and_with_the_grant():
    # The shared mapping is imported, not redefined (hard decision 4).
    assert plan_routes._ASK_AUTO_APPROVE is ask_routes._ASK_AUTO_APPROVE
    assert plan_routes.build_plan_command("claude", "p") == [
        "claude", "--permission-mode", "auto", "p",
    ]
    assert plan_routes.build_plan_command("kiro", "p") == [
        "kiro-cli", "chat", "--trust-all-tools", "p",
    ]
    assert plan_routes.build_plan_command("opencode", "p") == [
        "opencode", "--auto", "--prompt", "p",
    ]
    assert plan_routes.build_plan_command("commandcode", "p") == [
        "cmdc", "--yolo", "p",
    ]


def test_argv_flattens_the_seed_for_the_cmd_shim_providers():
    multiline = "<meta>PLAN SESSION x</meta>\n\nline one\nline two"
    # The shims truncate a quoted argv argument at its first newline: one
    # line, no double quotes.
    for provider in ("opencode", "commandcode"):
        argv = plan_routes.build_plan_command(provider, multiline)
        assert "\n" not in argv[-1], provider
        assert '"' not in argv[-1], provider
        assert argv[-1].startswith("<meta>PLAN SESSION x</meta> line one")
    # claude resolves to a real .exe and delivers the multi-line shape whole.
    argv = plan_routes.build_plan_command("claude", multiline)
    assert argv[-1] == multiline


def test_argv_applies_the_ask_profile_model_and_agent(monkeypatch, capsys):
    argv = plan_routes.build_plan_command("claude", "p", model="m-1", agent="ag-1")
    assert argv == [
        "claude", "--permission-mode", "auto", "--agent", "ag-1", "--model", "m-1", "p",
    ]
    # opencode's TUI rejects both flags outright (docs/4-validation.md V10):
    # dropped with the one-time warning (fresh set on the owning ask module,
    # which the shared warning closes over: the ask suite may already have
    # consumed the once-per-process warning), session stays alive.
    monkeypatch.setattr(ask_routes, "_MODEL_AGENT_WARNED", set())
    argv = plan_routes.build_plan_command("opencode", "p", model="m-1", agent="ag-1")
    assert argv == ["opencode", "--auto", "--prompt", "p"]
    err = capsys.readouterr().err
    assert 'ignoring model "m-1" and agent "ag-1"' in err


def test_argv_unknown_provider_is_a_value_error():
    with pytest.raises(ValueError, match="Unknown ask provider"):
        plan_routes.build_plan_command("nope", "p")


# --- button ----------------------------------------------------------------------


def test_workspace_page_has_exactly_one_plan_button_beside_the_collapse_control(
    workspace,
):
    ws_id = _register_workspace(workspace)

    html = _client().get(f"/ws/{ws_id}").text

    assert html.count('class="btn plan-btn"') == 1
    assert html.count(">✨ Plan</button>") == 1
    assert f'action="/ws/{ws_id}/plan"' in html
    # The button lives inside the add-task expander: a <details> body renders
    # only while the panel is open, so a collapsed panel carries no Plan
    # button.
    panel = re.search(r'<details id="add-task".*?</details>', html, re.S)
    assert panel and f'action="/ws/{ws_id}/plan"' in panel.group(0)
    # Right-aligned beside the `-` control: the open panel is the positioned
    # ancestor and the launch form pins to its top-right padding corner (the
    # same corner metrics as .expander[open]'s padding).
    open_rule = re.search(r"#add-task\[open\] \{(.*?)\}", html, re.S)
    assert open_rule and "position: relative" in open_rule.group(1)
    launch = re.search(r"#add-task form\.plan-launch \{(.*?)\}", html, re.S)
    assert launch and "position: absolute" in launch.group(1)
    assert "top: 0.7rem" in launch.group(1) and "right: 0.9rem" in launch.group(1)
    # Purple like the Generate Task and Ask buttons (shared AI-button purple).
    rule = re.search(r'#add-task \.plan-btn\[type="submit"\] \{(.*?)\}', html, re.S)
    assert rule and "#6d28d9" in rule.group(1)
    hover = re.search(
        r'#add-task \.plan-btn\[type="submit"\]:hover \{(.*?)\}', html, re.S
    )
    assert hover and "#7c3aed" in hover.group(1)


# --- route -----------------------------------------------------------------------


def test_plan_route_launches_a_fresh_seeded_session_and_redirects(
    workspace, spawned, monkeypatch
):
    ws_id = _register_workspace(workspace)
    (workspace / ".backseat" / "config.toml").write_text(
        '[ask]\nprovider = "claude"\n', encoding="utf-8"
    )
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/plan", follow_redirects=False)

    assert resp.status_code == 303
    params = urlencode(
        {"from": f"/ws/{ws_id}", "label": workspace.name, "title": "Plan"}
    )
    assert resp.headers["location"] == f"/shell/plan123session?{params}"

    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    # Resolved executable, never a bare name (npm .cmd shims on Windows).
    assert cmd[0] == "/usr/bin/claude"
    # A fresh session per click: no resume flag from the ask flow ever rides.
    assert not {"--resume", "--resume-id", "--session"} & set(cmd)
    # The grant rides between the base command and the seed prompt.
    assert cmd[1:3] == ["--permission-mode", "auto"]
    prompt = cmd[3]
    assert prompt.startswith("<meta>PLAN SESSION ")
    plan_uuid = marker.parse_plan_marker(prompt.split("\n\n", 1)[0])
    assert plan_uuid
    # The gate and the invocation ride the launch; the invocation shares the
    # marker's uuid.
    assert "Do not run the command unprompted" in prompt
    assert f"generate-task --plan {plan_uuid} --detach" in prompt
    assert prompt.count(plan_uuid) == 2
    assert Path(spawn_call["cwd"]).resolve() == workspace.resolve()


def test_plan_route_flattens_the_seed_for_the_cmd_shim_provider(
    workspace, spawned, monkeypatch
):
    ws_id = _register_workspace(workspace)
    (workspace / ".backseat" / "config.toml").write_text(
        '[ask]\nprovider = "opencode"\n', encoding="utf-8"
    )
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/plan", follow_redirects=False)

    assert resp.status_code == 303
    [spawn_call] = spawned
    cmd = spawn_call["cmd"]
    assert cmd[0] == "/usr/bin/opencode"
    assert cmd[1] == "--auto"
    assert cmd[2] == "--prompt"
    # The shim flattens the seed to one line, but the marker and the
    # invocation still ride: the prompt is seeded either way.
    assert cmd[3].startswith("<meta>PLAN SESSION ")
    assert "\n" not in cmd[3]
    assert "generate-task --plan " in cmd[3] and "--detach" in cmd[3]


def test_plan_route_without_a_provider_cli_gives_the_readable_400(
    workspace, monkeypatch
):
    ws_id = _register_workspace(workspace)
    monkeypatch.setattr("shutil.which", lambda exe: None)

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/plan")

    assert resp.status_code == 400
    assert "<strong>error:</strong>" in resp.text
    assert "not found on PATH" in resp.text
    # The button stays visible on the workspace page: the 400 is a message,
    # not a missing feature.
    html = _client().get(f"/ws/{ws_id}").text
    assert html.count(">✨ Plan</button>") == 1


def test_plan_route_unknown_workspace_is_404():
    with _client() as client:
        resp = client.post("/ws/999999/plan")

    assert resp.status_code == 404
    assert resp.text == "Workspace not found"


def test_plan_seed_prompt_flattens_without_losing_the_gate(workspace):
    # The shim flattening collapses whitespace runs: the gate sentences must
    # survive as substrings of the flattened prompt (they are what the tests
    # above assert on the multi-line shape).
    prompt = plan_routes.seed_plan_session(workspace, _UUID)
    flat = " ".join(prompt.split()).replace('"', "")
    assert "Do not run the command unprompted," in flat
    assert f"generate-task --plan {_UUID} --detach" in flat


def test_plan_launch_resolves_the_ask_profile_and_ignores_a_plan_table(
    workspace, spawned, monkeypatch
):
    """[ask] wins on every launch dimension; a [plan] table is never read.

    The coverage the independent review found missing (8-verification-review.md
    Finding 5, 2-plan.md V8): [manager], [operator], and [ask] each set
    distinct values, and the plan command must carry the [ask]-resolved ones
    only -- the route consumes load_config(ws).ask_profile() (plan.py), not
    [manager] or [operator]. [manager] has no extra_args field to set
    (config.py: ManagerConfig), so its provider/model/agent are the precedence
    proof on those dimensions. A contradictory [plan] table must leave the
    launch unchanged: Config has no plan field, so the loader cannot read one.
    """
    ws_id = _register_workspace(workspace)
    tables = (
        "[manager]\n"
        'provider = "kiro"\n'
        'model = "manager-model"\n'
        'agent = "manager-agent"\n'
        "\n"
        "[operator]\n"
        'provider = "opencode"\n'
        'model = "operator-model"\n'
        'agent = "operator-agent"\n'
        'extra_args = ["--operator-flag"]\n'
        "\n"
        "[ask]\n"
        'provider = "claude"\n'
        'model = "ask-model"\n'
        'agent = "ask-agent"\n'
        'extra_args = ["--ask-flag"]\n'
    )
    (workspace / ".backseat" / "config.toml").write_text(
        tables
        # The contradictory [plan] table: every value differs from [ask]'s.
        + "\n[plan]\n"
        'provider = "commandcode"\n'
        'model = "plan-model"\n'
        'agent = "plan-agent"\n'
        'extra_args = ["--plan-flag"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("shutil.which", lambda exe: f"/usr/bin/{exe}")

    # The identical workspace without the [plan] table, for the unchanged check.
    bare = workspace / "bare"
    (bare / ".backseat").mkdir(parents=True)
    (bare / ".backseat" / "config.toml").write_text(tables, encoding="utf-8")
    bare_id = _register_workspace(bare)

    with _client() as client:
        resp = client.post(f"/ws/{ws_id}/plan", follow_redirects=False)
        resp_bare = client.post(f"/ws/{bare_id}/plan", follow_redirects=False)

    assert resp.status_code == 303
    assert resp_bare.status_code == 303
    with_plan, without_plan = spawned
    cmd = with_plan["cmd"]
    # [ask] wins on every dimension, over [manager] and [operator] alike: the
    # resolved provider, then the profile's agent, model, and extra_args.
    assert cmd[0] == "/usr/bin/claude"
    assert cmd[cmd.index("--agent") + 1] == "ask-agent"
    assert cmd[cmd.index("--model") + 1] == "ask-model"
    assert "--ask-flag" in cmd
    # No other table's value rides -- not [manager]'s, [operator]'s, or the
    # contradictory [plan] table's.
    for absent in (
        "manager-model",
        "operator-model",
        "plan-model",
        "manager-agent",
        "operator-agent",
        "plan-agent",
        "--operator-flag",
        "--plan-flag",
    ):
        assert absent not in cmd
    # And the [plan] table leaves the launch unchanged: the argv without it is
    # identical (the seeds differ only in their freshly minted uuids and their
    # own workspace paths, both inside the final prompt element).
    assert without_plan["cmd"][:-1] == with_plan["cmd"][:-1]
