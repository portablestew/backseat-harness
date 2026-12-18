"""The workspace checklist template drives the first plan call.

Every test drives the real ``run_task`` with a stubbed operator. They assert on the
operator prompt the stub captured and on ``checklist.json`` read back from disk,
never on loop internals. The home pin in conftest keeps the registry hermetic.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from conftest import FakeProvider

from backseat_harness import checklist as checklist_mod
from backseat_harness import storage
from backseat_harness.cli import main
from backseat_harness.loop import run_task
from backseat_harness.models import TaskState, TaskStatus, VerdictKind
from backseat_harness.providers.base import TurnResult


@pytest.fixture(autouse=True)
def _history(stub_history):
    """Every loop test runs against stubbed chat history, never a live CLI."""
    return stub_history


TEMPLATE = {
    "steps": {
        "10": {"title": "Research the budget guard", "status": "pending"},
        "20": {"title": "Implement the guard", "status": "pending"},
        "30": {"title": "Verify and approve", "status": "pending"},
    },
    "remarks": ["Template remark: keep the change small"],
}
TITLES = [step["title"] for step in TEMPLATE["steps"].values()]


def _ask(update=None, notes="which way?"):
    verdict = {"verdict": "ask_human", "notes": notes}
    if update is not None:
        verdict["checklist_update"] = update
    return json.dumps(verdict)


def _managed_ok(provider, spec):
    return TurnResult(
        exit_code=0, timed_out=False, duration_s=0.1,
        native_session_id="sess-1", stdout="", stderr="",
    )


class Operator:
    """A stub operator: records each prompt, answers from a list, can run a hook."""

    def __init__(self, replies, on_call=None):
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.on_call = on_call

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.on_call is not None:
            self.on_call(len(self.prompts))
        return self.replies.pop(0)


def _write_template(config, data) -> bytes:
    path = config.checklist_template_path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data, indent=2)
    path.write_text(text, encoding="utf-8")
    return path.read_bytes()


def _lane(config, slug="demo", *, checklist=True):
    paths = config.task_paths(slug)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text("Build a thing.\n", encoding="utf-8")
    if checklist:
        paths.checklist.write_text(json.dumps({"steps": {}, "remarks": []}), encoding="utf-8")
    return slug, paths


def _run(config, slug, operator, **kwargs):
    return run_task(slug, config, FakeProvider(), _managed_ok, operator, **kwargs)


def _saved(paths) -> dict:
    return json.loads(paths.checklist.read_text(encoding="utf-8"))


def _flat(text: str) -> str:
    return " ".join(text.split())


def _checklist_section(prompt: str) -> str:
    start = prompt.index("## Current checklist")
    return prompt[start : prompt.index("## Managed session so far")]


def _plan_lines(paths):
    return [e for e in storage.read_ledger(paths) if e.phase == "plan"]


NEW_TASK = "This is a new task: no managed turn has run yet"
FIRST_VERDICT = {
    "steps": {
        "15": {"title": "Spike the guard", "status": "pending"},
        "10": {"status": "active"},
    }
}


# --- 2.7, 2.8: the template is the first plan call's checklist -------------------


def _assert_template_applied(prompts, paths, template_bytes, config):
    prompt = prompts[0]
    assert "Your task: plan" in prompt
    assert NEW_TASK in _flat(prompt)
    shown = _checklist_section(prompt)
    for title in TITLES:
        assert title in shown
    assert "Template remark: keep the change small" in shown
    saved = _saved(paths)
    assert set(saved["steps"]) == {"10", "15", "20", "30"}
    assert saved["steps"]["10"]["status"] == "active"
    assert saved["steps"]["10"]["title"] == "Research the budget guard"
    assert saved["steps"]["15"]["title"] == "Spike the guard"
    assert saved["steps"]["20"]["status"] == "pending"
    assert all(isinstance(s["updated_at"], float) for s in saved["steps"].values())
    assert saved["remarks"] == ["Template remark: keep the change small"]
    assert config.checklist_template_path.read_bytes() == template_bytes


def test_template_is_the_first_plan_checklist_on_a_fresh_lane(config):
    slug, paths = _lane(config, checklist=False)
    assert not paths.checklist.exists()
    template_bytes = _write_template(config, TEMPLATE)
    operator = Operator([
        json.dumps({
            "verdict": "continue", "next": {"prompt": "research it"},
            "checklist_update": FIRST_VERDICT,
        }),
        _ask(),
    ])

    result = _run(config, slug, operator)

    assert result.status is TaskStatus.BLOCKED
    _assert_template_applied(operator.prompts, paths, template_bytes, config)
    # The review call reads the saved file, not the template: it sees the plan's step.
    assert "Spike the guard" in operator.prompts[1]


def test_template_applies_to_an_init_created_task(config, workspace):
    assert main(["-C", str(workspace), "init", "a", "Goal"]) == 0
    slug, paths = "a", config.task_paths("a")
    assert _saved(paths) == {"steps": {}, "remarks": []}
    template_bytes = _write_template(config, TEMPLATE)
    operator = Operator([_ask(FIRST_VERDICT)])

    _run(config, slug, operator)

    _assert_template_applied(operator.prompts, paths, template_bytes, config)


# --- 2.9: an unknown model slot is not malformed ----------------------------------


def test_an_unknown_model_slot_in_a_template_is_not_malformed(config, capsys):
    config = replace(config, models={"fast": "model-fast"})
    slug, paths = _lane(config)
    _write_template(config, {"steps": {"10": {"title": "Probe", "model": "ghost"}}})
    operator = Operator([_ask()])

    _run(config, slug, operator)

    assert "checklist-template.json" not in capsys.readouterr().err
    assert _saved(paths)["steps"]["10"]["model"] == "ghost"
    assert "Probe" in _checklist_section(operator.prompts[0])


def test_the_plan_slot_warning_sees_the_template(config):
    """The three reads agree: the slot resolution looks at the template too."""
    config = replace(config, models={"fast": "model-fast"})
    slug, paths = _lane(config)
    _write_template(
        config, {"steps": {"10": {"title": "Probe", "status": "active", "model": "ghost"}}}
    )
    operator = Operator([_ask()])

    _run(config, slug, operator)

    assert "Slot warning:" in operator.prompts[0]
    assert "ghost" in operator.prompts[0].split("Slot warning:")[1]
    assert _saved(paths)["steps"]["10"]["status"] == "active"


# --- 2.10, 2.11: when the template is ignored and when it is never read again ------


def test_template_is_ignored_when_the_saved_checklist_has_steps(config):
    slug, paths = _lane(config)
    paths.checklist.write_text(
        json.dumps({"steps": {"s1": {"title": "Saved step", "status": "active"}}, "remarks": []}),
        encoding="utf-8",
    )
    _write_template(config, TEMPLATE)
    operator = Operator([_ask()])

    _run(config, slug, operator)

    prompt = operator.prompts[0]
    assert "Saved step" in _checklist_section(prompt)
    assert not any(title in prompt for title in TITLES)
    # Iteration is 0, so the new-task wording still applies, now saying steps exist.
    assert NEW_TASK in _flat(prompt)
    assert "already holds steps" in _flat(prompt)
    assert set(_saved(paths)["steps"]) == {"s1"}


def test_template_is_ignored_after_the_first_managed_turn(config):
    slug, paths = _lane(config)
    storage.save_state(paths, TaskState(slug=slug, status=TaskStatus.BLOCKED, iteration=1))
    _write_template(config, TEMPLATE)
    operator = Operator([_ask()])

    _run(config, slug, operator)

    assert not any(title in operator.prompts[0] for title in TITLES)
    assert "before managed turn 2" in operator.prompts[0]
    assert _saved(paths) == {"steps": {}, "remarks": []}


@pytest.mark.parametrize("first", ["continue", "ask_human"])
def test_template_is_not_read_again_after_the_first_verdict(config, first):
    slug, paths = _lane(config)
    template_bytes = _write_template(config, TEMPLATE)
    if first == "continue":
        replies = [json.dumps({"verdict": "continue", "next": {"prompt": "go"}}), _ask()]
    else:
        replies = [_ask()]  # no checklist_update at all
    _run(config, slug, Operator(replies))
    # The accepted first verdict saved the merged template, update or not.
    assert set(_saved(paths)["steps"]) == {"10", "20", "30"}
    assert config.checklist_template_path.read_bytes() == template_bytes

    later = dict(TEMPLATE, steps={**TEMPLATE["steps"], "99": {"title": "Added later"}})
    _write_template(config, later)
    operator = Operator([_ask()])
    _run(config, slug, operator)

    assert "Added later" not in operator.prompts[0]
    assert "99" not in _saved(paths)["steps"]


def test_saved_remarks_survive_when_the_template_applies(config):
    """A checklist with remarks but no steps, at iteration 0, still gets the template.
    Its remarks are kept in front of the template's, never replaced by them."""
    slug, paths = _lane(config)
    paths.checklist.write_text(
        json.dumps({"steps": {}, "remarks": ["Owner: prefer SQLite"]}), encoding="utf-8"
    )
    _write_template(config, TEMPLATE)
    operator = Operator([_ask()])

    _run(config, slug, operator)

    saved = _saved(paths)
    assert set(saved["steps"]) == {"10", "20", "30"}
    assert saved["remarks"] == ["Owner: prefer SQLite", "Template remark: keep the change small"]
    assert "Owner: prefer SQLite" in _checklist_section(operator.prompts[0])


# --- 2.12: retitle, fill in and cancel, but never remove ---------------------------


@pytest.mark.parametrize("omitted", ["absent", "null"])
def test_template_steps_can_be_cancelled_but_not_removed(config, omitted):
    slug, paths = _lane(config)
    _write_template(config, TEMPLATE)
    steps = {
        "10": {"title": "Probe the budget first", "evidence": "read the guard code"},
        "20": {"status": "cancelled", "notes": "owner dropped the quota system"},
    }
    if omitted == "null":
        steps["30"] = None
    operator = Operator([_ask({"steps": steps})])

    _run(config, slug, operator)

    saved = _saved(paths)["steps"]
    assert len(saved) == 3
    assert saved["10"]["title"] == "Probe the budget first"
    assert saved["10"]["evidence"] == "read the guard code"
    assert saved["20"]["status"] == "cancelled"
    assert saved["20"]["notes"] == "owner dropped the quota system"
    assert saved["30"]["title"] == "Verify and approve"
    assert saved["30"]["status"] == "pending"
    assert set(saved["30"]) == {"title", "status", "updated_at"}


# --- 2.13, 2.14: a failed or re-asked plan call writes nothing ----------------------


def _unusable(config, paths):
    return lambda prompt: "no verdict here"


def _writes_the_checklist(config, paths):
    def invoke(prompt):
        paths.checklist.write_text(
            json.dumps({"steps": {"sneak": {"title": "x"}}, "remarks": []}), encoding="utf-8"
        )
        return _ask()

    return invoke


@pytest.mark.parametrize(
    "make_invoker", [_unusable, _writes_the_checklist], ids=["unusable-text", "writes-the-file"]
)
def test_a_failed_plan_call_does_not_save_the_template(config, make_invoker):
    config = replace(config, operator_retry_budget=3)
    slug, paths = _lane(config)
    _write_template(config, TEMPLATE)
    before = paths.checklist.read_bytes()
    calls = []
    invoke = make_invoker(config, paths)

    def operator(prompt):
        calls.append(prompt)
        return invoke(prompt)

    result = _run(config, slug, operator)

    assert len(calls) == 3
    assert result.status is TaskStatus.BLOCKED
    assert storage.load_state(paths, slug).reason == "no prompt to send"
    # The synthesized `problem` verdict is saved onto the saved checklist: same content.
    assert _saved(paths) == json.loads(before)
    assert _saved(paths)["steps"] == {}
    [line] = _plan_lines(paths)
    assert line.verdict is VerdictKind.PROBLEM
    assert "operator produced no parsable verdict on 3 attempt(s)" in line.notes

    # The next attempt starts from the template again, and an accepted verdict saves it.
    second = Operator([_ask()])
    _run(config, slug, second)
    assert all(title in _checklist_section(second.prompts[0]) for title in TITLES)
    assert set(_saved(paths)["steps"]) == {"10", "20", "30"}


def test_a_reasked_plan_call_writes_nothing_between_attempts(config):
    slug, paths = _lane(config)
    _write_template(config, TEMPLATE)
    before = paths.checklist.read_bytes()
    on_disk: list[bytes] = []
    operator = Operator(
        ["no verdict here", _ask()],
        on_call=lambda n: on_disk.append(paths.checklist.read_bytes()),
    )

    _run(config, slug, operator)

    assert on_disk == [before, before]
    first, second = operator.prompts
    assert second.startswith(first)
    assert "Re-send the complete JSON response." in second[len(first) :]
    assert all(title in _checklist_section(p) for p in operator.prompts for title in TITLES)
    assert len(_plan_lines(paths)) == 1
    assert set(_saved(paths)["steps"]) == {"10", "20", "30"}


# --- 2.15: a malformed template warns once and falls back; a missing one is silent --

MALFORMED = [
    "{",
    "",
    "[]",
    '{"steps": []}',
    '{"steps": {"s1": "Write it"}}',
    '{"steps": {"": {"title": "x"}}}',
    '{"remarks": 3}',
    '{"steps": {"s1": {"status": ["done"]}}}',
]


@pytest.mark.parametrize("text", MALFORMED)
def test_a_malformed_template_warns_once_and_falls_back_to_empty(config, capsys, workspace, text):
    slug, paths = _lane(config)
    _write_template(config, text)
    # One re-ask, so the plan call reads the checklist several times in one run.
    operator = Operator(["no verdict here", _ask()])

    result = _run(config, slug, operator)
    err = capsys.readouterr().err

    lines = [line for line in err.splitlines() if "checklist-template.json" in line]
    assert len(lines) == 1, err
    assert lines[0].startswith("[warn] task: ignoring .backseat/checklist-template.json (")
    assert lines[0].endswith("); starting from an empty checklist")
    assert result.status is TaskStatus.BLOCKED
    assert len(operator.prompts) == 2
    assert "the checklist is empty" in _flat(operator.prompts[0])
    assert _saved(paths) == {"steps": {}, "remarks": []}


def test_a_malformed_template_gives_the_prompt_of_a_run_with_no_template(config, tmp_path):
    slug, _ = _lane(config)
    _write_template(config, '{"steps": []}')
    bad = Operator([_ask()])
    _run(config, slug, bad)

    other = replace(config, workspace_root=tmp_path / "other")
    other_slug, _ = _lane(other)
    plain = Operator([_ask()])
    _run(other, other_slug, plain)

    assert bad.prompts[0] == plain.prompts[0]


def test_a_missing_template_changes_nothing(config, capsys):
    slug, paths = _lane(config)
    assert not config.checklist_template_path.exists()
    operator = Operator([_ask()])

    _run(config, slug, operator)

    assert "checklist-template" not in capsys.readouterr().err
    assert "the checklist is empty" in _flat(operator.prompts[0])
    assert _saved(paths) == {"steps": {}, "remarks": []}


# --- 2.16: a --prompt run never reads the template ---------------------------------


def test_a_first_prompt_run_never_reads_the_template(config, monkeypatch):
    slug, paths = _lane(config)
    _write_template(config, TEMPLATE)

    def boom(*args, **kwargs):
        raise AssertionError("the template must not be read on a --prompt run")

    monkeypatch.setattr(checklist_mod, "load_template", boom)
    operator = Operator([_ask()])

    _run(config, slug, operator, first_prompt="go")

    assert not any(title in p for p in operator.prompts for title in TITLES)
    assert _saved(paths)["steps"] == {}


# --- the plan line's steps_changed on a fresh lane --------------------------------


def _plan_line_steps(paths) -> list:
    """The ``steps_changed`` of the one plan line, read from ``ledger.jsonl`` itself."""
    lines = [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]
    (line,) = lines
    assert line["phase"] == "plan"
    return line["steps_changed"]


_ECHO_10 = {"title": "Research the budget guard", "status": "pending"}


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ({"10": _ECHO_10}, []),
        ({"10": _ECHO_10, "20": {"status": "active"}}, ["20"]),
        ({"10": _ECHO_10, "20": {"title": "Implement the guard, reworded"}}, ["20"]),
        ({"10": _ECHO_10, "15": {"title": "Spike the guard", "status": "pending"}}, ["15"]),
        ({}, []),
    ],
    ids=["echo-only", "status-change", "title-change", "added-step", "no-steps"],
)
def test_a_template_step_the_plan_verdict_echoes_back_is_not_listed(config, update, expected):
    slug, paths = _lane(config)
    _write_template(config, TEMPLATE)
    operator = Operator([_ask({"steps": update})])

    _run(config, slug, operator)

    assert _plan_line_steps(paths) == expected
    # The template reached the file all the same: an unmentioned step is saved but
    # not a change this call made.
    assert {"10", "20", "30"} <= set(_saved(paths)["steps"])
