"""End-to-end loop with fake managed + operator agents (no live CLI)."""

import json
import os
from pathlib import Path

import pytest
from conftest import FakeProvider

from backseat_harness import checklist as checklist_mod
from backseat_harness import jobs as jobs_mod
from backseat_harness import logs as logs_mod
from backseat_harness import marker as marker_mod
from backseat_harness import operator as op
from backseat_harness import spawn, storage
from backseat_harness.history import SessionInfo
from backseat_harness.loop import (
    _OPERATOR_PROMPT_BYTES_CAP,
    OperatorReply,
    _list_docs,
    run_task,
)
from backseat_harness.models import (
    Binding,
    Generation,
    TaskState,
    TaskStatus,
    VerdictKind,
)
from backseat_harness.providers.base import SpawnSpec, TurnResult
from backseat_harness.providers.commandcode import CommandCodeProvider
from backseat_harness.providers.kiro import KiroProvider

#: A kiro 2.26.1 refusal, verbatim: fresh and ``--resume-id`` turns both end
#: this way when the id is not in the catalog -- ``runError`` at stage
#: ``prompt`` naming the id, empty stderr, exit 1.
_KIRO_RUNERROR = (
    '{"type":"runStarted","data":{"payloadSchema":"acp","acpProtocolVersion":1,"engine":"v2"}}'
    '\n'
    '{"type":"metadata","data":{"sessionId":"15742df0-2fe0-4fbd-84c5-fdf924c42dbd","contextUsag'
    'ePercentage":7.193499565124512,"reasoning":{"support":"unavailable","effortLevels":[]}}}'
    '\n'
    '{"type":"runError","data":{"sessionId":"15742df0-2fe0-4fbd-84c5-fdf924c42dbd","stage":"prompt",'
    '"message":"Internal error (code -32603): Encountered an error in the response stream: '
    "The model 'no-such-model-xyz' is not available. Please use '/model' to select a different "
    'model and try again. (request_id: ed60301d-9126-4917-a764-5b1a7aaf72c2)"}}'
    '\n'
)

#: Phrases from the retired advisory. On 2.26.1 the CLI applies --model, so no
#: channel may still assert that it does not (docs 1, "Re-test on kiro-cli
#: 2.26.1"); these guard both channels against the claim coming back.
_RETIRED_KIRO_CLAIM = ("does not honor", "default routing", "never applies")


@pytest.fixture(autouse=True)
def _history(stub_history):
    """Every loop test runs against stubbed chat history, never a live CLI."""
    return stub_history


def _managed_runner_ok(provider, spec):
    return TurnResult(
        exit_code=0, timed_out=False, duration_s=0.1,
        native_session_id="sess-1", stdout="", stderr="",
    )


def _spec_logger(seen):
    """A runner that records each spawn's extra_args, then behaves normally."""

    def runner(prov, spec):
        seen.append(spec.extra_args)
        return _managed_runner_ok(prov, spec)

    return runner


def test_single_directory_task_has_one_root_session(config, task):
    slug, paths = task
    specs: list[SpawnSpec] = []

    def runner(provider, spec):
        specs.append(spec)
        return _managed_runner_ok(provider, spec)

    verdicts = iter([
        json.dumps({"verdict": "continue", "next": {"prompt": "step 2"}}),
        json.dumps({"verdict": "done"}),
    ])

    run_task(
        slug, config, FakeProvider(), runner, lambda prompt: next(verdicts),
        first_prompt="step 1",
    )

    assert len(specs) == 2
    binding = storage.load_binding(paths)
    assert list(binding.sessions) == ["."]
    assert binding.current_cwd == "."
    root = binding.sessions["."].root_uuid
    on_disk = json.loads(paths.binding.read_text(encoding="utf-8"))
    assert on_disk["current"] == "."
    assert list(on_disk["sessions"]) == ["."]
    assert all(spec.cwd == config.workspace_root for spec in specs)
    assert specs[0].resume_native_id is None
    assert specs[0].prompt == f"step 1\n\n{marker_mod.format_marker(root, 1)}"
    assert specs[1].resume_native_id == "sess-1"
    assert "START SESSION" not in specs[1].prompt


def test_last_iteration_is_the_lane_iteration_of_the_sessions_last_turn(config, task):
    slug, paths = task
    # A lane that already ran four turns: the session's mark is the lane's
    # iteration (5, 6), not the count of turns this run has taken (1, 2).
    storage.save_binding(
        paths,
        Binding.root_only("root-1", "fake", [Generation(n=1, native_id="ses_old")]),
    )
    storage.save_state(paths, TaskState(slug=slug, iteration=4))
    verdicts = iter([
        json.dumps({"verdict": "continue", "next": {"prompt": "step 2"}}),
        json.dumps({"verdict": "done"}),
    ])

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, lambda prompt: next(verdicts),
        first_prompt="step 1",
    )

    assert storage.load_state(paths, slug).iteration == 6
    session = storage.load_binding(paths).sessions["."]
    assert session.last_iteration == 6
    on_disk = json.loads(paths.binding.read_text(encoding="utf-8"))
    assert on_disk["sessions"]["."]["last_iteration"] == 6


def test_a_flat_verdict_is_re_asked_like_any_bad_verdict(config, task):
    slug, paths = task
    flat = json.dumps({
        "verdict": "continue",
        "next_prompt": "step 2",
        "checklist_update": {"steps": {"s1": {"title": "T", "status": "active"}}},
    })
    replies = iter([flat, json.dumps({"verdict": "done"})])
    prompts: list[str] = []
    seen: list[tuple[bytes, bool]] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        seen.append((paths.checklist.read_bytes(), paths.ledger.exists()))
        return next(replies)

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="step 1",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 2  # one review, asked twice
    # The re-ask is the same prompt plus the existing unreadable-reply complaint.
    assert prompts[1].startswith(prompts[0] + "\n\n")
    assert "contained no parsable verdict JSON" in prompts[1]
    assert prompts[1].endswith("Output the JSON object only, no prose.")
    # Nothing was persisted between the calls.
    assert seen[0] == seen[1]
    assert seen[1][1] is False

    # Every reply flat: the budget runs out and the loop's own problem is logged.
    from dataclasses import replace

    paths.ledger.unlink()
    prompts.clear()
    bounded = replace(config, max_iterations=1)
    run_task(
        slug, bounded, FakeProvider(), _managed_runner_ok,
        lambda prompt: prompts.append(prompt) or flat,
        first_prompt="step 1",
    )
    assert len(prompts) == bounded.operator_retry_budget
    (line,) = [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]
    assert line["verdict"] == "problem"
    assert "unparsable" in line["notes"]
    assert line["next"] is None


def test_loop_completes_on_done_verdict(config, task):
    slug, paths = task
    provider = FakeProvider()

    verdicts = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {"s1": {"status": "active"}}},
        }),
        json.dumps({
            "verdict": "done",
            "notes": "all set",
            "checklist_update": {"steps": {"s1": {"status": "done"}}},
        }),
    ])

    def operator_invoker(prompt: str) -> str:
        return next(verdicts)

    result = run_task(
        slug, config, provider, _managed_runner_ok, operator_invoker, first_prompt="step 1"
    )

    assert result.status is TaskStatus.COMPLETE
    assert result.iterations == 2
    assert result.final_verdict is VerdictKind.DONE

    # Checklist merged and persisted by the harness.
    data = json.loads(paths.checklist.read_text())
    assert data["steps"]["s1"]["status"] == "done"
    # Two ledger lines, one per iteration.
    entries = list(storage.read_ledger(paths))
    assert len(entries) == 2
    # The ledger records the exact prompt the operator queued next.
    assert entries[0].next.prompt == "step 2"
    assert entries[1].next is None  # terminal 'done' queues nothing
    # Binding captured the native id.
    assert storage.load_binding(paths).current_session.current.native_id == "sess-1"


# --- Persistence order: the ledger lands last (load-bearing invariant) ---


def test_ledger_is_persisted_last(config, task):
    """The ledger's file is updated with the verdict after checklist, binding,
    and state within the turn's persist cycle (load-bearing crash anchor)."""
    slug, paths = task

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"done"}'

    run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker, first_prompt="go")
    # The turn's verdict line lands in the ledger.
    import json
    lines = [line for line in paths.ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 1
    entry = json.loads(lines[-1])
    assert entry["verdict"] == "done"
    # The final lane state reflects the terminal result; it is durable.
    state = storage.load_state(paths, slug)
    assert state.status is TaskStatus.COMPLETE


def test_loop_pauses_on_ask_human(config, task):
    slug, paths = task
    provider = FakeProvider()

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"ask_human","notes":"which db?"}'

    result = run_task(
        slug, config, provider, _managed_runner_ok, operator_invoker, first_prompt="go"
    )
    assert result.status is TaskStatus.BLOCKED
    assert result.iterations == 1


def test_owner_brief_and_its_question_reach_the_plan_prompt(config, task):
    """A blocked lane's question, and the owner's answer, ride the same prompt.

    The question comes from state.reason, which run_task overwrites on entry, so
    this is the only place the capture can be wrong: lose it and the operator is
    handed an answer to a question it has no memory of asking.
    """
    slug, paths = task
    storage.save_state(
        paths,
        TaskState(
            slug=slug, status=TaskStatus.BLOCKED, iteration=45,
            reason="D1: split the retry budget, or keep it shared?",
        ),
    )
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        owner_brief="Keep it shared.",
    )
    plan = prompts[0]
    assert "D1: split the retry budget, or keep it shared?" in plan
    assert "Keep it shared." in plan
    assert plan.index("D1: split") < plan.index("Keep it shared.")
    # The run cleared the recorded question, so a lane left `continue` is honest.
    state = storage.load_state(paths, slug)
    assert state.reason == ""
    assert state.status is TaskStatus.COMPLETE


def test_owner_brief_rides_every_call_of_the_run(config, task):
    """Whole-run steering: a review call still reads the brief."""
    slug, paths = task
    prompts: list[str] = []
    calls = {"n": 0}

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"verdict":"continue","next":{"prompt":"go"}}'
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        owner_brief="Sweep the docs too.",
    )
    assert len(prompts) == 2
    assert "Sweep the docs too." in prompts[0]
    assert "Sweep the docs too." in prompts[1]


def test_the_question_rides_review_calls_beside_its_answer(config, task):
    """The pair travels together: an answer with no question is not answerable."""
    slug, paths = task
    storage.save_state(
        paths,
        TaskState(slug=slug, status=TaskStatus.BLOCKED, reason="which db?"),
    )
    prompts: list[str] = []
    calls = {"n": 0}

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"verdict":"continue","next":{"prompt":"go"}}'
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        owner_brief="Use sqlite.",
    )
    assert len(prompts) == 2
    for prompt in prompts:
        assert "which db?" in prompt
        assert "Use sqlite." in prompt


def test_owner_remarks_reach_every_operator_prompt(config, task):
    """steer's append-only channel is the report the operator receives: read
    fresh on every call, and never merged into checklist.json."""
    slug, paths = task
    storage.append_owner_remark(paths, "Keep the shared budget.")
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker, first_prompt="go")
    assert "## Owner remarks" in prompts[0]
    assert "Keep the shared budget." in prompts[0]
    # A remark is steering, not checklist content: the loop's file is untouched.
    assert storage.read_owner_remarks(paths) == ["Keep the shared budget."]
    assert "Keep the shared budget." not in json.loads(paths.checklist.read_text())[
        "remarks"
    ]


def test_no_owner_remarks_section_when_none_recorded(config, task):
    slug, paths = task
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker, first_prompt="go")
    assert "Owner remarks" not in prompts[0]


def test_plan_ledger_line_records_the_brief(config, task):
    """The owner's words enter the conversation at the plan line, recorded once."""
    slug, paths = task
    calls = {"n": 0}

    def operator_invoker(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"verdict":"continue","next":{"prompt":"go"}}'
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        owner_brief="Sweep the docs too.",
    )
    entries = list(storage.read_ledger(paths))
    assert entries[0].phase == "plan"
    assert entries[0].owner_brief == "Sweep the docs too."
    # The run's review lines never repeat it: one record per brief.
    assert entries[1].phase == "review"
    assert entries[1].owner_brief is None


def test_no_note_carries_no_question(config, task):
    """A bare resume of a blocked lane has no answer, so nothing is injected."""
    slug, paths = task
    storage.save_state(
        paths,
        TaskState(slug=slug, status=TaskStatus.BLOCKED, reason="which db?"),
    )
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)
    assert "which db?" not in prompts[0]
    assert "Brief from the task owner" not in prompts[0]


def test_note_is_not_captured_for_a_prompt_override(config, task):
    """--prompt skips the plan phase, so nothing could carry the brief to a review."""
    slug, paths = task
    storage.save_state(
        paths,
        TaskState(slug=slug, status=TaskStatus.BLOCKED, reason="which db?"),
    )
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="do the thing",
    )
    # The review after the turn still runs, and carries neither field.
    assert len(prompts) == 1
    assert "which db?" not in prompts[0]
    assert "Brief from the task owner" not in prompts[0]


def test_loop_stops_at_max_iterations(config, task):
    from dataclasses import replace

    slug, paths = task
    config = replace(config, max_iterations=3)
    provider = FakeProvider()

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"continue","next":{"prompt":"again"}}'

    result = run_task(
        slug, config, provider, _managed_runner_ok, operator_invoker, first_prompt="go"
    )
    assert result.status is TaskStatus.CONTINUE
    assert "max_iterations" in result.reason
    assert result.iterations == 3
    assert (
        storage.load_state(paths, slug).reason
        == "max_iterations reached after 3 turns this run (3 total)"
    )


def test_max_iterations_is_a_run_budget_not_a_lane_total(config, task):
    """A lane that already spent turns gets this run's whole budget.

    The regression this pins: budgeting off the durable counter handed a resumed
    lane only what was left of an earlier run's cap, so a lane sitting at 45 of
    the old 50-turn cap got five turns and then a permanent BLOCKED that no brief
    could argue its way past.
    """
    from dataclasses import replace

    slug, paths = task
    storage.save_state(paths, TaskState(slug=slug, iteration=45))
    config = replace(config, max_iterations=2)
    prompts: list[str] = []
    seen: list[object] = []

    def runner(prov, spec):
        seen.append(spec.log_path)
        return _managed_runner_ok(prov, spec)

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"continue","next":{"prompt":"again"}}'

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go"
    )

    assert result.status is TaskStatus.CONTINUE
    # Two turns spent this run, on top of the 45 the lane already had.
    assert result.iterations == 47
    assert result.reason == "max_iterations reached after 2 turns this run (47 total)"
    # The run-local count never reaches the log names: they come off the durable
    # counter, so this run's files land after the earlier lane's instead of
    # overwriting iter-0001 the way a reset counter would.
    assert [p.name for p in seen] == [
        "iter-0046.managed.log",
        "iter-0047.managed.log",
    ]


def test_first_turn_applies_marker(config, task):
    slug, paths = task
    provider = FakeProvider()
    seen = {}

    def runner(provider, spec):
        seen["prompt"] = spec.prompt
        return _managed_runner_ok(provider, spec)

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"done"}'

    run_task(slug, config, provider, runner, operator_invoker, first_prompt="hello")
    root = storage.load_binding(paths).sessions["."].root_uuid
    assert seen["prompt"] == marker_mod.append_marker(root, 1, "hello")


def test_first_turn_keeps_a_leading_slash_command_first(config, task):
    """The marker follows the prompt, so a CLI still sees the slash command first."""
    slug, paths = task
    seen = {}

    def runner(provider, spec):
        seen["prompt"] = spec.prompt
        return _managed_runner_ok(provider, spec)

    run_task(
        slug, config, FakeProvider(), runner, lambda prompt: '{"verdict":"done"}',
        first_prompt="/my-skill do it",
    )

    root = storage.load_binding(paths).sessions["."].root_uuid
    assert seen["prompt"] == "/my-skill do it\n\n" + marker_mod.format_marker(root, 1)


def _killed_then_resumed(
    config, slug, provider, reported="dead-1", *, exit_code=124, timed_out=True
):
    """Run two turns: a turn reporting ``reported``, then the next turn.

    Every turn ends with ``exit_code`` and ``timed_out`` (killed by default). History
    holds no session for the task, so ``reported`` names nothing that persisted.
    Returns the two spawn specs the runner saw.
    """
    seen: list[SpawnSpec] = []

    def runner(prov, spec):
        seen.append(spec)
        return TurnResult(
            exit_code=exit_code, timed_out=timed_out, duration_s=2.0,
            native_session_id=reported if len(seen) == 1 else None,
        )

    verdicts = iter([
        '{"verdict":"continue","next":{"prompt":"step 2"}}',
        '{"verdict":"done"}',
    ])
    run_task(slug, config, provider, runner, lambda p: next(verdicts), first_prompt="step 1")
    return seen


def test_dead_native_id_is_dropped_and_next_turn_is_marked(config, task):
    """L9: a run_start id that history lacks must not poison the next turn.

    The second turn gets no resume id, so cmdc gets no ``--session``, and its
    prompt carries the generation marker so the marker search can bind it.
    """
    slug, paths = task
    from dataclasses import replace

    config = replace(config, provider="commandcode")
    provider = CommandCodeProvider()

    first, second = _killed_then_resumed(config, slug, provider)

    assert first.resume_native_id is None
    assert second.resume_native_id is None
    assert "--session" not in provider.build_command(second)
    root = storage.load_binding(paths).sessions["."].root_uuid
    assert second.prompt == f"step 2\n\n{marker_mod.format_marker(root, 1)}"
    assert storage.load_binding(paths).current_session.current.native_id is None


def test_failed_turn_with_no_history_session_drops_its_id(config, task):
    """L9, the non-timeout case: a nonzero exit with no history session clears the id."""
    slug, paths = task
    from dataclasses import replace

    config = replace(config, provider="commandcode")
    provider = CommandCodeProvider()

    first, second = _killed_then_resumed(
        config, slug, provider, exit_code=1, timed_out=False
    )

    assert second.resume_native_id is None
    root = storage.load_binding(paths).sessions["."].root_uuid
    assert second.prompt == f"step 2\n\n{marker_mod.format_marker(root, 1)}"
    assert storage.load_binding(paths).current_session.current.native_id is None


def test_successful_turn_with_no_history_session_keeps_its_id(config, task):
    """A completed turn whose transcript has not reached history keeps its id.

    The CLI may simply not have flushed the session yet, so the next turn resumes
    the reported id and carries no marker.
    """
    slug, paths = task
    from dataclasses import replace

    config = replace(config, provider="commandcode")
    provider = CommandCodeProvider()

    first, second = _killed_then_resumed(
        config, slug, provider, exit_code=0, timed_out=False
    )

    assert second.resume_native_id == "dead-1"
    assert "START SESSION" not in second.prompt
    assert storage.load_binding(paths).current_session.current.native_id == "dead-1"


def test_provider_without_the_capability_keeps_the_dead_id(config, task):
    """Paired control: with the capability off, the same sequence resumes ``dead-1``.

    Claude, kiro and opencode keep today's behaviour: the reported id stands and
    the next turn resumes it, with no marker added.
    """
    slug, paths = task
    provider = FakeProvider()
    assert provider.drops_unpersisted_native_id is False

    first, second = _killed_then_resumed(config, slug, provider)

    assert first.resume_native_id is None
    assert second.resume_native_id == "dead-1"
    assert "START SESSION" not in second.prompt
    assert storage.load_binding(paths).current_session.current.native_id == "dead-1"


def test_provider_without_the_capability_keeps_the_id_after_a_success(config, task):
    """Paired control for the success case: without the capability the id stands."""
    slug, paths = task
    provider = FakeProvider()
    assert provider.drops_unpersisted_native_id is False

    first, second = _killed_then_resumed(
        config, slug, provider, exit_code=0, timed_out=False
    )

    assert second.resume_native_id == "dead-1"
    assert "START SESSION" not in second.prompt
    assert storage.load_binding(paths).current_session.current.native_id == "dead-1"


def test_provider_without_the_capability_gets_no_marker_on_an_id_less_turn(config, task):
    """Paired control for the marker gate (loop.py, the drops_unpersisted check).

    The first turn reports no session id and history holds none, so the next
    turn has no resume id and reaches the gate. With the capability off the
    gate must stay shut: the prompt is not marked. Removing the capability
    check from that gate makes this fail.
    """
    slug, paths = task
    provider = FakeProvider()
    assert provider.drops_unpersisted_native_id is False

    first, second = _killed_then_resumed(config, slug, provider, reported=None)

    assert first.resume_native_id is None
    assert second.resume_native_id is None
    assert second.prompt == "step 2"
    assert storage.load_binding(paths).current_session.current.native_id is None


def test_oversized_session_starts_a_new_generation(config, task, _history):
    """Size comes from history (opencode has no transcript file to stat).

    Over the threshold, the next turn must open a fresh session seeded with the
    forked preamble and an incremented ``#n``, not resume the bloated one.
    """
    from dataclasses import replace

    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    provider = FakeProvider()

    _history["fork"] = "PRIOR TRANSCRIPT"
    _history["session"] = SessionInfo(
        key="fake_history:ses_big",
        native_id="ses_big",
        size_bytes=5000,  # over the 1000-byte threshold
        mtime=0.0,
    )

    seen: list[tuple[str, str | None]] = []

    def runner(prov, spec):
        seen.append((spec.prompt, spec.resume_native_id))
        return _managed_runner_ok(prov, spec)

    verdicts = iter([
        '{"verdict":"continue","next":{"prompt":"step 2"}}',
        '{"verdict":"done"}',
    ])

    run_task(slug, config, provider, runner, lambda p: next(verdicts), first_prompt="step 1")

    assert len(seen) == 2
    # Turn 1 establishes generation 1.
    assert "#1" in seen[0][0]
    assert seen[0][1] is None
    # Turn 2 compacts: fresh session (no resume), generation 2, fork preamble,
    # and the real instruction still present.
    second_prompt, second_resume = seen[1]
    assert second_resume is None
    assert "#2" in second_prompt
    assert "PRIOR TRANSCRIPT" in second_prompt
    assert "step 2" in second_prompt
    assert storage.load_binding(paths).current_session.current.n == 2


def test_resume_compacts_on_a_session_the_human_advanced(config, task, _history):
    """The recorded size goes stale when no managed turn did the updating.

    Only ``_record_native`` refreshes ``transcript_bytes``, and it runs after a
    managed turn -- so a ``takeover`` the human drove by hand leaves the binding
    describing the session as it was *before* they touched it. The resumed run
    must re-read the size and compact, not resume the session it has now outgrown.
    """
    from dataclasses import replace

    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    provider = FakeProvider()

    # What the previous run recorded before the takeover: small, resumable.
    storage.save_binding(
        paths,
        Binding.root_only(
            root_uuid="root-1",
            provider="fake",
            generations=[Generation(n=1, native_id="ses_old", transcript_bytes=10)],
        ),
    )
    storage.save_state(paths, TaskState(slug=slug, iteration=1))

    # What history says now: the human's own turns pushed it over the threshold.
    _history["fork"] = "PRIOR TRANSCRIPT"
    _history["session"] = SessionInfo(
        key="fake_history:ses_old",
        native_id="ses_old",
        size_bytes=5000,
        mtime=0.0,
    )

    seen: list[tuple[str, str | None]] = []

    def runner(prov, spec):
        seen.append((spec.prompt, spec.resume_native_id))
        return _managed_runner_ok(prov, spec)

    verdicts = iter([
        '{"verdict":"continue","next":{"prompt":"keep going"}}',
        '{"verdict":"done"}',
    ])

    run_task(slug, config, provider, runner, lambda p: next(verdicts))

    # The very first resumed turn already compacts: a fresh session seeded with
    # the fork and marker #2, not a resume into the bloated ses_old.
    assert seen[0][1] is None
    assert "#2" in seen[0][0]
    assert "PRIOR TRANSCRIPT" in seen[0][0]
    assert storage.load_binding(paths).current_session.current.n == 2


@pytest.mark.parametrize(
    "overrides, expected",
    [
        # A dedicated [harness] model is forwarded to the managed turn as --model.
        ({"model": "anthropic/claude-opus-4"}, ("--model", "anthropic/claude-opus-4")),
        # A dedicated [harness] agent is forwarded to the managed turn as --agent.
        ({"agent": "my-builder"}, ("--agent", "my-builder")),
        # extra_args first, then --model, then --agent (last wins in the CLI).
        (
            {"extra_args": ("--flag", "x"), "model": "m", "agent": "a"},
            ("--flag", "x", "--model", "m", "--agent", "a"),
        ),
    ],
    ids=["model", "agent", "declared-order"],
)
def test_managed_flags_are_forwarded_in_declared_order(config, task, overrides, expected):
    from dataclasses import replace

    slug, _ = task
    config = replace(config, **overrides)
    seen = {}

    def runner(prov, spec):
        seen["extra_args"] = spec.extra_args
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner,
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen["extra_args"] == expected


class _NoAgentFlagProvider(FakeProvider):
    """A managed provider whose CLI has no main-session agent flag."""

    agent_flag = None


def test_managed_agent_dropped_for_provider_without_agent_flag(
    config, task, monkeypatch, capsys
):
    """An agent on a provider with no agent flag is dropped with one warning
    per run, across every turn, and never fails the lane."""
    from dataclasses import replace

    from backseat_harness.providers import base

    monkeypatch.setattr(base, "_AGENT_WARNED", set())
    slug, _ = task
    config = replace(config, agent="a", model="m", extra_args=("--flag", "x"))
    seen = []
    verdicts = iter([
        json.dumps({"verdict": "continue", "next": {"prompt": "step 2"}}),
        json.dumps({"verdict": "done"}),
    ])

    result = run_task(
        slug, config, _NoAgentFlagProvider(), _spec_logger(seen),
        lambda p: next(verdicts), first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert seen == [("--flag", "x", "--model", "m")] * 2
    assert capsys.readouterr().err.count("no agent flag") == 1


def test_managed_agent_warning_is_keyed_per_provider_and_agent(config, monkeypatch, capsys):
    """Warn-once is per (provider, agent) for the process: a repeat agent on a
    later lane stays silent, a different agent warns again."""
    from dataclasses import replace

    from backseat_harness.providers import base

    monkeypatch.setattr(base, "_AGENT_WARNED", set())
    seen = []
    done = json.dumps({"verdict": "done"})
    for slug, agent in [("lane-1", "a"), ("lane-2", "a"), ("lane-3", "b")]:
        paths = config.task_paths(slug)
        paths.root.mkdir(parents=True, exist_ok=True)
        paths.goal.write_text("Build a thing.\n", encoding="utf-8")
        paths.checklist.write_text(json.dumps({"steps": {}, "remarks": []}), encoding="utf-8")

        result = run_task(
            slug, replace(config, agent=agent), _NoAgentFlagProvider(), _spec_logger(seen),
            lambda p: done, first_prompt="go",
        )
        assert result.status is TaskStatus.COMPLETE

    err = capsys.readouterr().err
    assert err.count('ignoring agent "a"') == 1
    assert err.count('ignoring agent "b"') == 1
    assert all("--agent" not in extra for extra in seen)


# --- Per-turn model-slot resolution (docs 2-plan §3) ---


def test_active_step_slot_resolves_and_recomputes_each_turn(config, task):
    """An active step's slot drives the turn's --model, and the checklist is
    re-read every spawn: turn 1 (no steps) runs the default, turn 2 (s1 active
    with a slot) runs the slot's model."""
    from dataclasses import replace

    slug, paths = task
    config = replace(
        config,
        model="cfg-model",
        models={"default": "def-model", "thinker": "think-model"},
    )
    seen: list[tuple] = []

    verdicts = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "thinker"},
            }},
        }),
        '{"verdict":"done"}',
    ])

    def runner(prov, spec):
        seen.append(spec.extra_args)
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner, lambda p: next(verdicts),
        first_prompt="step 1",
    )

    assert seen == [
        ("--model", "def-model"),  # turn 1: no active step -> default binding
        ("--model", "think-model"),  # turn 2: s1 active with slot 'thinker'
    ]


def test_ledger_records_the_asked_for_model_despite_a_slot_rewrite(config, task):
    """The line records the id the harness composed into that turn's --model --
    what it asked for, not the slot as the verdict leaves it: turn 1 asks for
    `fast`, the verdict rewrites s1's slot to `thinker`, and line 1 still says
    `fast-model`."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, models={"fast": "fast-model", "thinker": "think-model"})
    paths.checklist.write_text(
        json.dumps({
            "steps": {"s1": {"status": "active", "model": "fast"}},
            "remarks": [],
        }),
        encoding="utf-8",
    )

    verdicts = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {"s1": {"model": "thinker"}}},
        }),
        '{"verdict":"done"}',
    ])
    seen: list[tuple] = []

    def runner(prov, spec):
        seen.append(spec.extra_args)
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner, lambda p: next(verdicts),
        first_prompt="go",
    )

    assert seen == [
        ("--model", "fast-model"),  # turn 1: s1 active with slot 'fast'
        ("--model", "think-model"),  # turn 2: the rewrite took effect
    ]
    lines = [
        json.loads(line)
        for line in paths.ledger.read_text(encoding="utf-8").splitlines()
    ]
    # The rewrite is on disk -- yet line 1 records the id turn 1 asked for,
    # because the value comes from that turn's composed flags, not a
    # re-resolution after this verdict's merge.
    assert json.loads(paths.checklist.read_text())["steps"]["s1"]["model"] == "thinker"
    assert lines[0]["model"] == "fast-model"
    assert lines[1]["model"] == "think-model"


def test_ledger_model_is_null_when_no_model_was_composed(config, task):
    """No slot, no [models] default, no [harness].model: nothing asked for a
    model, so the line claims none -- the provider's own default is not
    knowable from here."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model=None, models={}, extra_args=())
    specs: list[SpawnSpec] = []

    def runner(prov, spec):
        specs.append(spec)
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner,
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert "--model" not in specs[0].extra_args
    line = json.loads(paths.ledger.read_text(encoding="utf-8").splitlines()[0])
    assert line["model"] is None
    (entry,) = list(storage.read_ledger(paths))
    assert entry.model is None


def test_ledger_records_an_owner_passthrough_model(config, task):
    """Nothing resolves through slots or config, but the owner's extra_args
    compose a --model: the line records that id, because it is what the
    harness composed into the turn's flags -- the ask, not what served."""
    from dataclasses import replace

    slug, paths = task
    config = replace(
        config,
        model=None,
        models={},
        extra_args=("--skip-approvals", "--model", "owner-baseline"),
    )
    run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    line = json.loads(paths.ledger.read_text(encoding="utf-8").splitlines()[0])
    assert line["model"] == "owner-baseline"


def test_plan_line_records_null_model_and_the_review_line_the_turns(config, task):
    """A plan decision spawns no turn, so its line is null even with a model
    configured; the review line after the turn names the composed id. Raw JSON
    and LedgerEntry.from_dict agree on both."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model="cfg-model", models={})

    verdicts = iter([
        '{"verdict":"continue","next":{"prompt":"go"}}',
        '{"verdict":"done"}',
    ])
    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, lambda p: next(verdicts)
    )

    raw = [
        json.loads(line)
        for line in paths.ledger.read_text(encoding="utf-8").splitlines()
    ]
    entries = list(storage.read_ledger(paths))
    assert [e.phase for e in entries] == ["plan", "review"]
    assert raw[0]["model"] is None
    assert entries[0].model is None
    assert raw[1]["model"] == "cfg-model"
    assert entries[1].model == "cfg-model"


def test_cancelled_step_does_not_drive_the_model_slot(config, task):
    """A cancelled step is not active, so it cannot supply the turn's model."""
    import json as _json
    from dataclasses import replace as _replace

    slug, paths = task
    cfg = _replace(config, models={"code": "anthropic/claude-opus-4-1"})
    paths.checklist.write_text(
        _json.dumps(
            {
                "steps": {"1-old": {"status": "cancelled", "model": "code"}},
                "remarks": [],
            }
        ),
        encoding="utf-8",
    )
    specs = []

    def runner(provider, spec):
        specs.append(spec)
        return _managed_runner_ok(provider, spec)

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"done"}'

    run_task(slug, cfg, FakeProvider(), runner, operator_invoker, first_prompt="go")
    assert "--model" not in specs[0].extra_args


def test_all_cancelled_checklist_completes_the_lane(config, task):
    """A lane whose every step was declined is finished, not left open."""
    import json as _json

    slug, paths = task
    paths.checklist.write_text(
        _json.dumps({"steps": {"1-x": {"status": "cancelled"}}}), encoding="utf-8"
    )

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"continue","next":{"prompt":"go"}}'

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )
    assert result.status is TaskStatus.COMPLETE
    assert result.iterations == 1


def test_active_step_slot_overrides_and_extra_args_keep_order(config, task):
    """Resolution recomputes the whole extra_args tuple: owner flags first, the
    turn's --model after (E8: the slot append wins over owner's --model), then
    the agent flag."""
    from dataclasses import replace

    slug, paths = task
    config = replace(
        config,
        extra_args=("--flag", "x", "--model", "owner-baseline"),
        agent="my-builder",
        model="cfg-model",
        models={"fast": "fast-model"},
    )
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}},
        "remarks": [],
    }), encoding="utf-8")

    seen = {}

    def runner(prov, spec):
        seen["extra_args"] = spec.extra_args
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner,
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen["extra_args"] == (
        "--flag", "x", "--model", "owner-baseline", "--model", "fast-model",
        "--agent", "my-builder",
    )


def test_model_fallback_chain_default_slot_then_config_model(config, task):
    """No active step: [models].default wins; without it config.model; with
    neither the flag is omitted entirely."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, model="cfg-model", models={"default": "def-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "def-model")]

    seen.clear()
    config = replace(config, models={})  # no default slot -> falls to config.model
    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "cfg-model")]

    seen.clear()
    config = replace(config, model=None)  # and without config.model -> no flag
    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [()]


def test_multi_active_disagreement_picks_newest_and_warns(config, task, capsys):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "first-slot", "updated_at": 100.0},
            "s2": {"status": "active", "model": "second-slot", "updated_at": 200.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(
        config,
        model="cfg-model",
        models={"first-slot": "first-model", "second-slot": "second-model"},
    )
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    # The newer s2 decides the turn, not the first step in insertion order.
    assert seen == [("--model", "second-model")]
    err = capsys.readouterr().err
    assert "s1: 'first-slot'" in err and "s2: 'second-slot'" in err
    assert "disagree" in err
    note = _disagreement(("s1", "first-slot"), ("s2", "second-slot"))
    assert f"[warn] task: {note}" in err


def test_multi_active_tie_picks_the_later_step(config, task, capsys):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "first-slot", "updated_at": 100.0},
            "s2": {"status": "active", "model": "second-slot", "updated_at": 100.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(
        config,
        model="cfg-model",
        models={"first-slot": "first-model", "second-slot": "second-model"},
    )
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    # Equal stamps: the step later in insertion order decides.
    assert seen == [("--model", "second-model")]
    note = _disagreement(("s1", "first-slot"), ("s2", "second-slot"))
    assert f"[warn] task: {note}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "stamp",
    [{}, {"updated_at": None}, {"updated_at": "oops"}, {"updated_at": "100.0"}],
    ids=["absent", "null", "string", "numeric-string"],
)
def test_missing_or_non_numeric_stamp_sorts_oldest(config, task, stamp):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast", "updated_at": 500.0},
            "s2": {"status": "active", "model": "slow", **stamp},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, models={"fast": "fast-model", "slow": "slow-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    # The stamped step is newer than the unstamped one, so it still decides.
    assert seen == [("--model", "fast-model")]


def test_stampless_actives_pick_the_last_in_insertion_order(config, task, capsys):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast"},
            "s2": {"status": "active", "model": "slow"},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, models={"fast": "fast-model", "slow": "slow-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    # Every stamp is oldest, so the tie goes to the later step.
    assert seen == [("--model", "slow-model")]


def test_active_steps_without_model_run_the_default_binding(config, task, capsys):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "updated_at": 100.0},
            "s2": {"status": "active", "updated_at": 200.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "cfg-model")]
    assert "disagree" not in capsys.readouterr().err


def test_newest_active_step_decides_outright_even_without_model(config, task, capsys):
    """Settled mixed case (docs/1-research.md §0): the newest active step names no
    slot, so the default model runs even though an older active step names one."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast", "updated_at": 100.0},
            "s2": {"status": "active", "updated_at": 200.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "cfg-model")]
    note = _disagreement(("s1", "fast"), ("s2", None))
    assert f"[warn] task: {note}" in capsys.readouterr().err


def test_agreeing_multi_active_runs_that_slot_without_warning(
    config, task, capsys
):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast"},
            "s2": {"status": "active", "model": "fast"},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, models={"fast": "fast-model"})
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "fast-model")]
    assert "disagree" not in capsys.readouterr().err


# --- Finding 5: the disagreement reaches the operator prompt too (plan §4) ---


def _disagreement(*pairs: tuple[str, str | None]) -> str:
    """The exact sentence the loop composes for these active-step pairs."""
    detail = ", ".join(f"{sid}: {model!r}" for sid, model in pairs)
    return (
        f"active steps disagree on a model slot ({detail}); using the most "
        "recently updated active step's slot for this turn"
    )


def test_disagreement_reaches_the_operator_prompt(config, task, capsys):
    """Two active steps naming different slots warn on stderr AND in the
    operator prompt. The newest active step decides the turn, and the operator
    is the only party who can resolve the ambiguity, which is what plan §4
    asked for."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast", "updated_at": 100.0},
            "s2": {"status": "active", "model": "slow", "updated_at": 200.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(
        config, model="cfg-model",
        models={"fast": "fast-model", "slow": "slow-model"},
    )
    seen: list[tuple] = []
    prompts: list[str] = []
    responses = iter([
        '{"verdict":"continue","next":{"prompt":"step 2"}}',
        '{"verdict":"done"}',
    ])

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: (prompts.append(p), next(responses))[1],
        first_prompt="go",
    )
    # The newer s2 decides both turns while the two steps still disagree.
    assert seen == [("--model", "slow-model"), ("--model", "slow-model")]
    note = _disagreement(("s1", "fast"), ("s2", "slow"))
    assert f"[warn] task: {note}" in capsys.readouterr().err
    # And every turn until the checklist agrees -- not one-shot.
    assert len(prompts) == 2
    assert all(f"Slot warning: {note}" in p for p in prompts)


def test_disagreement_reaches_the_plan_phase_prompt(config, task, capsys):
    """The default resume path is where an ambiguous checklist is most likely
    found: two steps left active, the run interrupted. The re-planning operator
    is the one who can fix it, so the same sentence belongs in its prompt."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "fast"},
            "s2": {"status": "active", "model": "slow"},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(
        config, model="cfg-model",
        models={"fast": "fast-model", "slow": "slow-model"},
    )
    prompts: list[str] = []

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
    )
    note = _disagreement(("s1", "fast"), ("s2", "slow"))
    assert "Your task: plan" in prompts[0]
    assert f"Slot warning: {note}" in prompts[0]
    assert f"[warn] task: {note}" in capsys.readouterr().err


def test_bad_slot_and_disagreement_both_reach_the_prompt(config, task, capsys):
    """Two causes on one turn must both survive. The disagreement is collected
    before the step's own slot is read, so without accumulation exactly one of
    the two would have been the only thing reported."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {
            "s1": {"status": "active", "model": "ghost", "updated_at": 200.0},
            "s2": {"status": "active", "model": "fast", "updated_at": 100.0},
        },
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )
    note = _disagreement(("s1", "ghost"), ("s2", "fast"))
    bad = (
        "step 's1' names model slot 'ghost', which no [models] config "
        "defines; running the default model instead"
    )
    prompt = prompts[-1]
    assert prompt.count("Slot warning:") == 1
    assert f"Slot warning: {note}; {bad}" in prompt
    assert seen == [("--model", "cfg-model")]
    err = capsys.readouterr().err
    assert f"[warn] task: {note}" in err
    assert f"[warn] task: {bad}" in err


# --- [models].default that binds no model id: never silent (both return sites)


@pytest.mark.parametrize(
    "steps",
    [{}, {"s1": {"status": "active"}}],
    ids=["no-active-step", "active-step-without-slot"],
)
def test_unusable_default_binding_composes_harness_model_at_both_return_sites(
    config, task, capsys, steps
):
    """An empty [models].default used to hand back '' and compose no --model at
    all, on a run whose [harness].model was set, with nothing on any channel.
    Now that model is composed and the deviation is named, at both places the
    default binding is read: with no active step, and with an active step naming
    no slot, which falls through to the default. load_config already drops such
    a pair, so this is a Config built directly -- the same door the empty named
    slot had."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({"steps": steps, "remarks": []}), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"default": ""})
    prompts: list[str] = []
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )
    assert seen == [("--model", "cfg-model")]
    warning = (
        "[models] default is '', not a model id; using [harness].model "
        "('cfg-model') instead"
    )
    assert f"[warn] config: {warning}" in capsys.readouterr().err
    assert f"Slot warning: {warning}" in prompts[-1]


def test_usable_default_binding_is_composed_and_quiet(config, task, capsys):
    """The bar for this fix: nothing that came through load_config changes. A
    real [models].default is composed and silent; a Config with no `default`
    key falls back to [harness].model and stays silent, exactly as before. A
    valid named slot on a live step is quiet too, and its Model slots section
    still renders."""
    from dataclasses import replace

    slug, paths = task
    seen: list[tuple] = []
    prompts: list[str] = []

    def one(config):
        run_task(
            slug, config, FakeProvider(), _spec_logger(seen),
            lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
            first_prompt="go",
        )

    one(replace(config, model="cfg-model", models={"default": "models-default"}))
    assert seen == [("--model", "models-default")]
    assert "Slot warning:" not in prompts[-1]
    assert "[warn]" not in capsys.readouterr().err

    one(replace(config, model="cfg-model", models={"fast": "fast-model"}))
    assert seen[-1] == ("--model", "cfg-model")
    assert "Slot warning:" not in prompts[-1]
    assert "[warn]" not in capsys.readouterr().err

    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}}, "remarks": [],
    }), encoding="utf-8")
    one(replace(config, model="cfg-model", models={"fast": "fast-model"}))
    assert seen[-1] == ("--model", "fast-model")
    assert "## Model slots" in prompts[-1]
    assert "Slot warning:" not in prompts[-1]
    assert "[warn]" not in capsys.readouterr().err


def test_non_string_model_treated_as_absent_with_warning(config, task, capsys):
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": 7}},
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model")
    seen: list[tuple] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )
    assert seen == [("--model", "cfg-model")]  # default binding, slot ignored
    assert "'s1'" in capsys.readouterr().err


def test_slot_with_empty_binding_warns_instead_of_silently_dropping_the_flag(
    config, task, capsys
):
    """A [models] value that is not a model id cannot compose a --model: "" is
    falsy at the spawn site, so the pair resolves to nothing and the step would
    silently run the CLI's own default. Naming such a slot falls back loudly on
    both channels instead. load_config drops these pairs at parse; this pins
    the resolution half for a Config that reached the loop some other way."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}},
        "remarks": [],
    }), encoding="utf-8")
    config = replace(
        config, model="cfg-model", models={"fast": "", "thinker": "t-model"},
    )
    seen: list[tuple] = []
    prompts: list[str] = []

    run_task(
        slug, config, FakeProvider(), _spec_logger(seen),
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )
    # The default binding is composed -- never an empty --model argument.
    assert seen == [("--model", "cfg-model")]
    warning = (
        "step 's1' names model slot 'fast', whose [models] value is '', "
        "not a model id; running the default model instead"
    )
    assert warning in capsys.readouterr().err
    assert f"Slot warning: {warning}" in prompts[-1]
    # A slot that does bind a model is unaffected by its neighbour's.
    assert "- `thinker`" in prompts[-1]


def test_empty_slot_binding_never_reaches_the_prompt_as_usable(config, task, capsys):
    """End to end through the loader: `fast = ""` is dropped at parse, so the
    name never becomes vocabulary -- the prompt neither lists it nor lets a
    verdict set it as a valid slot. A step that still names it is treated
    exactly like a typo'd slot: warned as unknown, on both channels."""
    from backseat_harness.config import load_config

    slug, paths = task
    (config.workspace_root / ".backseat" / "config.toml").write_text(
        '[harness]\nmodel = "cfg-model"\n[models]\nfast = ""\nkeep = "k-model"\n',
        encoding="utf-8",
    )
    loaded = load_config(config.workspace_root, slug)
    assert loaded.models == {"keep": "k-model"}
    capsys.readouterr()  # the parse warning, asserted in test_config

    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}},
        "remarks": [],
    }), encoding="utf-8")
    prompts: list[str] = []
    seen: list[tuple] = []
    responses = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "fast"},
            }},
        }),
        '{"verdict":"done"}',
    ])

    run_task(
        slug, loaded, FakeProvider(), _spec_logger(seen),
        lambda p: (prompts.append(p), next(responses))[1],
        first_prompt="go",
    )

    # Not advertised: the prompt cannot route to a name with no model behind it.
    assert "- `fast`" not in prompts[-1]
    assert "- `keep`" in prompts[-1]
    # And naming it is refused at the source, with the surviving slots listed.
    assert "'fast' on step 's1'" in prompts[1]
    assert "Valid slots: keep" in prompts[1]
    # Never silent, and the flag composed is the default binding.
    assert "which no [models] config defines" in capsys.readouterr().err
    assert seen == [("--model", "cfg-model")]


# --- kiro: never falsely accused, never silently refused ---------------------
# On kiro-cli 2.26.1 the CLI applies --model on fresh and resumed turns
# (docs 1, "Re-test on kiro-cli 2.26.1"), so the old "does not honor --model"
# advisory asserted something measured false. What survives is the refusal
# that is real -- an id the catalog does not have, which kiro quotes back and
# the harness has to name on both channels.


@pytest.mark.parametrize(
    "models, steps, source",
    [
        # A named slot: the complaint names the step and the slot it came from.
        (
            {"fast": "no-such-model-xyz"},
            {"s1": {"status": "active", "model": "fast"}},
            "(step 's1' slot 'fast')",
        ),
        # The default binding: no slot exists to blame, so the complaint names it.
        ({"default": "no-such-model-xyz"}, {}, "([models] default)"),
    ],
    ids=["named-slot", "default-binding"],
)
def test_kiro_rejected_id_is_loud_naming_its_binding(
    config, task, capsys, models, steps, source
):
    """Refused-id branch, fresh turn. A [models] binding naming an id kiro does
    not have must be unmistakable: kiro quotes the id back in its runError, and
    the harness names the binding on stderr and in the operator prompt rather
    than letting the turn end as an unnamed nonzero exit. The remedy ships with
    the complaint, and no retired claim survives on either channel."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, provider="kiro", model="cfg-model", models=models)
    paths.checklist.write_text(json.dumps({"steps": steps, "remarks": []}), encoding="utf-8")
    prompts: list[str] = []
    specs: list[SpawnSpec] = []

    def runner(prov, spec):
        specs.append(spec)
        return TurnResult(
            exit_code=1, timed_out=False, duration_s=0.2,
            native_session_id="sess-1", stdout=_KIRO_RUNERROR, stderr="",
        )

    run_task(
        slug, config, KiroProvider(), runner,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )
    # Fresh turn: the id was still composed onto the argv.
    assert specs[0].resume_native_id is None
    assert specs[0].extra_args[-2:] == ("--model", "no-such-model-xyz")
    loud = f"kiro rejected model id 'no-such-model-xyz' {source}; the turn produced no reply"
    err = capsys.readouterr().err
    assert f"[warn] {loud}" in err
    # The remedy ships with the complaint: where valid ids come from.
    assert "`kiro-cli chat --list-models` lists the ids kiro accepts" in err
    for retired in _RETIRED_KIRO_CLAIM:
        assert retired not in err
    review = prompts[-1]
    assert review.count("Slot warning:") == 1
    assert loud in review  # the complaint lands in the review prompt verbatim
    for retired in _RETIRED_KIRO_CLAIM:
        assert retired not in review


def test_kiro_rejected_id_is_loud_on_the_resumed_turn(config, task, capsys):
    """The same refusal on the resumed path. Turn 1 runs fine and hands the
    session back; turn 2 resumes it with the bad id, and the complaint lands in
    that turn's review prompt -- not the first one."""
    from dataclasses import replace

    slug, paths = task
    config = replace(
        config, provider="kiro", model="cfg-model",
        models={"fast": "no-such-model-xyz"},
    )
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}},
        "remarks": [],
    }), encoding="utf-8")
    prompts: list[str] = []
    specs: list[SpawnSpec] = []

    def runner(prov, spec):
        specs.append(spec)
        if spec.resume_native_id is None:
            return _managed_runner_ok(prov, spec)  # turn 1: fine, id sess-1
        return TurnResult(
            exit_code=1, timed_out=False, duration_s=0.2,
            native_session_id="sess-1", stdout=_KIRO_RUNERROR, stderr="",
        )

    verdicts = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "again"},
            "checklist_update": {"steps": {"s1": {"status": "active", "model": "fast"}}},
        }),
        json.dumps({"verdict": "done"}),
    ])
    run_task(
        slug, config, KiroProvider(), runner,
        lambda p: (prompts.append(p), next(verdicts))[1],
        first_prompt="go",
    )
    # Turn 2 resumed the session turn 1 created, still with the bad id.
    assert len(specs) == 2
    assert specs[1].resume_native_id == "sess-1"
    assert specs[1].extra_args[-2:] == ("--model", "no-such-model-xyz")
    loud = (
        "kiro rejected model id 'no-such-model-xyz' (step 's1' slot 'fast'); "
        "the turn produced no reply"
    )
    err = capsys.readouterr().err
    assert f"[warn] {loud}" in err
    assert len(prompts) == 2
    assert loud not in prompts[0]  # the clean turn's review says nothing
    assert loud in prompts[1]
    assert prompts[1].count("Slot warning:") == 1


def test_failed_turn_without_a_refusal_signal_prints_no_rejection(config, task, capsys):
    """Exit 1 alone names nothing. The loop asks the provider what the CLI's
    own words say; a provider with no refusal vocabulary (the base default)
    answers None and the operator sees the ordinary failure, not a complaint
    about a model."""
    slug, _ = task
    prompts: list[str] = []

    def runner(prov, spec):
        return TurnResult(
            exit_code=1, timed_out=False, duration_s=0.2,
            native_session_id="sess-1", stdout="", stderr="cli crashed",
        )

    run_task(
        slug, config, FakeProvider(), runner,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )
    err = capsys.readouterr().err
    assert "rejected model id" not in err
    assert "Slot warning" not in prompts[-1]


# --- Operator prompt carries slot vocabulary + warnings (docs 2-plan §4) ---


def test_operator_prompt_lists_configured_slots(config, task):
    from dataclasses import replace

    slug, _ = task
    config = replace(config, model="m", models={"fast": "f-model", "thinker": "t-model"})
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )
    assert "## Model slots" in prompts[-1]
    assert "- `fast`" in prompts[-1]
    assert "- `thinker`" in prompts[-1]
    # The default binding bullet renders even though no 'default' key was set.
    assert "- `default`" in prompts[-1]


# --- Bad slot in the verdict: reject / re-ask once / strip (docs 2-plan §5a) ---


def test_bad_slot_in_verdict_rejected_and_reasked_once(config, task):
    """A verdict naming an unknown slot is rejected wholesale; the operator is
    re-invoked exactly once with a postscript on the SAME assembled prompt
    naming the field and the valid slots."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    responses = iter([
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {
                "s1": {"status": "done", "model": "ghost"},
            }},
        }),
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {
                "s1": {"status": "done", "model": "fast"},
            }},
        }),
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    # Reject + one re-ask, no more: the clean retry lands inside the budget.
    assert len(prompts) == 2
    assert prompts[1].startswith(prompts[0] + "\n\nYour checklist_update set")
    assert "'ghost' on step 's1'" in prompts[1]
    assert 'Valid slots: fast (or "default"; omit for the default model).' in prompts[1]
    assert "Output the JSON object only, no prose." in prompts[1]
    # The clean retry was persisted verbatim, slot intact.
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    step = data["steps"]["s1"]
    assert {k: v for k, v in step.items() if k != "updated_at"} == {
        "status": "done",
        "model": "fast",
    }
    assert isinstance(step["updated_at"], float)


def test_clean_verdict_is_not_reinvoked(config, task):
    """No slot in the delta, no re-ask: exactly one operator call per turn."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, models={"fast": "fast-model"})
    prompts: list[str] = []

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 1
    assert "Your checklist_update set" not in prompts[0]


def test_reask_still_bad_accepts_strips_and_warns(config, task, capsys):
    """A re-ask that still names a bad slot is accepted with the model key
    stripped before merge: the bad key never reaches disk, stderr names the
    step ids and values dropped. The budget, not the fault, is what ends it."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    bad_slot = {
        "verdict": "done",
        "checklist_update": {"steps": {"s1": {"status": "done", "model": "phantom"}}},
    }
    responses = iter([
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {
                "s1": {"status": "done", "model": "ghost"},
            }},
        }),
        json.dumps(bad_slot),
        json.dumps(bad_slot),  # budget spent: this one is accepted and stripped
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    # Strike three: accepted anyway (slot hygiene must not couple to turn flow).
    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 3  # reject + re-ask + the attempt the budget allows
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    step = data["steps"]["s1"]
    # model key stripped
    assert {k: v for k, v in step.items() if k != "updated_at"} == {"status": "done"}
    assert "model" not in step
    err = capsys.readouterr().err
    assert "still named unknown model slot(s)" in err
    assert "after 3 attempt(s)" in err
    # 'ghost' was rejected outright; only the accepted retry's 'phantom' was dropped.
    assert "'phantom' on step 's1'" in err
    assert "model" not in data["steps"]["s1"]


def test_stripped_slot_residue_rides_the_next_prompt(config, task, capsys):
    """The residue warning is carried across turns inside run_task and surfaces
    once, via the slot_warning channel, in the next operator prompt."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    seen: list[tuple] = []
    responses = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "ghost"},
            }},
        }),
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "ghost"},
            }},
        }),
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "ghost"},
            }},
        }),
        '{"verdict":"done"}',
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    def runner(prov, spec):
        seen.append(spec.extra_args)
        return _managed_runner_ok(prov, spec)

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 4  # review 1 spent all 3 attempts, then review 2
    # The first prompt was clean; the residue lands on the next one only.
    assert "Slot warning:" not in prompts[0]
    assert (
        "Slot warning: operator verdict still named unknown model slot(s) "
        "after 3 attempt(s), dropping: 'ghost' on step 's1'" in prompts[3]
    )
    # Turn 2 ran the stripped step on the default binding (no slot left).
    assert seen[1] == ("--model", "cfg-model")
    assert "still named unknown model slot(s)" in capsys.readouterr().err


def test_a_budget_of_one_means_no_reask_at_all(config, task, capsys):
    """The budget counts invocations, so 1 is a single call. An owner who does
    not want the harness talking to the operator twice says 1, and gets one.

    The synthesized PROBLEM queues no prompt, so the loop re-sends the same one
    and the turn-level repeat cap is what finally stops it -- the two guards are
    separate, and only the inner one is switched off here.
    """
    from dataclasses import replace

    slug, _ = task
    config = replace(config, operator_retry_budget=1)
    prompts: list[str] = []

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: (prompts.append(p), "no json here")[1],
        first_prompt="go",
    )

    # One operator call per iteration; no re-ask inside any of them.
    assert len(prompts) == config.problem_repeat_cap
    assert result.status is TaskStatus.BLOCKED
    assert "problem stuck" in result.reason
    err = capsys.readouterr().err
    assert "operator produced no parsable verdict on 1 attempt(s)" in err
    assert "retrying" not in err


def test_a_nonsense_budget_still_makes_one_attempt(config, task):
    """A budget below 1 is a typo, not a request to skip the operator. Clamping
    to one attempt is the only reading that keeps the loop honest."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, operator_retry_budget=0)
    prompts: list[str] = []

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
        first_prompt="go",
    )

    assert len(prompts) == 1


@pytest.mark.parametrize(
    "first_reply, must_say, must_not_say",
    [
        # An empty reply from a call that was killed: the timeout story is the
        # correction, and the ceiling it blew is named so the fix is actionable.
        (
            OperatorReply("", timed_out=True),
            ["was empty", "TIMEOUTs timeout", "process tree was terminated"],
            ["no parsable verdict JSON"],
        ),
        # An empty reply from a call that ran to its end: no kill claim, no
        # timeout advice; the real fault (no text came back) is named instead.
        (
            "",
            ["was empty", "so nothing was killed, but no text came back"],
            [
                "TIMEOUTs timeout",
                "process tree was terminated",
                "validation tool calls",
                "no parsable verdict JSON",
            ],
        ),
        # Text that is not JSON: the re-ask names the JSON problem only.
        (
            "I could not decide.",
            ["contained no parsable verdict JSON"],
            ["was empty"],
        ),
    ],
    ids=["timed-out-empty", "completed-empty", "unreadable"],
)
def test_a_bad_operator_reply_is_re_asked_with_the_fault_it_actually_had(
    config, task, first_reply, must_say, must_not_say
):
    """An empty reply and an unreadable one are different faults. The operator
    that gets re-asked is a fresh invocation with no memory of the last, so the
    re-ask has to say which fault it was, and only the true one."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, models={"fast": "fast-model"})
    timeout = str(config.operator.timeout_s)
    prompts: list[str] = []
    responses = iter([first_reply, '{"verdict":"done"}'])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert len(prompts) == 2
    retried = prompts[1]
    for text in must_say:
        assert text.replace("TIMEOUT", timeout) in retried
    for text in must_not_say:
        assert text.replace("TIMEOUT", timeout) not in retried


def test_retry_budget_is_shared_and_accumulates_complaints(config, task, capsys):
    """One budget for both faults, and each re-ask names every complaint so far.

    The operator first answers with no JSON, then with a bad slot. The third
    prompt must carry both corrections, because the retried operator has no
    memory of the calls before it.
    """
    from dataclasses import replace

    slug, _ = task
    config = replace(config, models={"fast": "fast-model"})
    prompts: list[str] = []
    responses = iter([
        "this is prose with no json",  # unparsable
        json.dumps({                    # parses, but names a bad slot
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "ghost"},
            }},
        }),
        json.dumps({                    # clean slot retry -> accepted
            "verdict": "done",
            "checklist_update": {"steps": {"s1": {"status": "done"}}},
        }),
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 3
    # Every re-ask is the same base prompt plus its accumulated complaints.
    for reask in prompts[1:]:
        assert reask.startswith(prompts[0] + "\n\n")
        assert reask.endswith("Output the JSON object only, no prose.")
    assert "no parsable verdict JSON" in prompts[1]
    assert "ghost" not in prompts[1]
    assert "'ghost' on step 's1'" in prompts[2]
    assert "no parsable verdict JSON" in prompts[2]  # the first fault still stands
    # One line per retry, naming which fault it was.
    err = capsys.readouterr().err
    assert "operator attempt 1/3 was unparsable; retrying" in err
    assert "operator attempt 2/3 was a bad model slot; retrying" in err


def test_plan_phase_bad_slot_is_rejected_too(config, task):
    """§5a wraps both call sites: the plan phase is where the operator first
    writes steps, so a bad slot there is rejected before any persist."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, models={"fast": "fast-model"})
    prompts: list[str] = []
    responses = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "research the router"},
            "checklist_update": {"steps": {
                "research": {"title": "Find it", "status": "active", "model": "ghost"},
            }},
        }),
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "research the router"},
            "checklist_update": {"steps": {
                "research": {"title": "Find it", "status": "active", "model": "fast"},
            }},
        }),
        '{"verdict":"done"}',
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert result.status is TaskStatus.COMPLETE
    assert "Your task: plan" in prompts[0]
    assert prompts[1].startswith(prompts[0] + "\n\nYour checklist_update set")
    assert "'ghost' on step 'research'" in prompts[1]
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    assert data["steps"]["research"]["model"] == "fast"


def test_plan_phase_warns_on_both_channels_for_an_on_disk_bad_slot(
    config, task, capsys
):
    """§5b in the plan phase: this is the default resume path (first_prompt
    defaults to None) and its operator is the one whose job is to correct the
    checklist, so an on-disk bad slot has to reach *this* prompt -- the review
    phase meeting all three requirements is no help to a run that never gets
    there. Both channels: a stderr [warn] and a Slot warning line. The turn
    still runs on the default model, and the Model slots section renders."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "ghost"}},
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    seen: list[tuple] = []
    responses = iter([
        json.dumps({"verdict": "continue", "next": {"prompt": "go"}}),
        '{"verdict":"done"}',
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(slug, config, FakeProvider(), _spec_logger(seen), operator_invoker)

    assert result.status is TaskStatus.COMPLETE
    plan_prompt = prompts[0]
    assert "Your task: plan" in plan_prompt  # this really is the plan phase
    assert "## Model slots" in plan_prompt
    assert (
        "Slot warning: step 's1' names model slot 'ghost', which no [models] "
        "config defines; running the default model instead"
    ) in plan_prompt
    assert seen == [("--model", "cfg-model")]
    assert "which no [models] config defines" in capsys.readouterr().err
    # One-shot, not carried: the review phase re-resolves from disk instead of
    # stacking a second copy of the same sentence onto its prompt.
    assert plan_prompt.count("Slot warning:") == 1
    assert prompts[1].count("Slot warning:") == 1


def test_clean_plan_phase_carries_no_slot_warning(config, task, capsys):
    """Negative control for the above: a plan phase with a good slot on disk
    resolves cleanly and must stay quiet on both channels."""
    from dataclasses import replace

    slug, paths = task
    paths.checklist.write_text(json.dumps({
        "steps": {"s1": {"status": "active", "model": "fast"}},
        "remarks": [],
    }), encoding="utf-8")
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok,
        lambda p: (prompts.append(p), '{"verdict":"done"}')[1],
    )

    assert "Your task: plan" in prompts[0]
    assert "Slot warning:" not in prompts[0]
    assert "names model slot" not in capsys.readouterr().err


def test_verdict_naming_default_is_valid_without_a_default_key(config, task, capsys):
    """Plan §1: naming "default" is the same as omitting the field, so it is
    accepted even when [models] defines no default key — no re-ask, no strip,
    and the on-disk step resolves silently to the default binding."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, model="cfg-model", models={"fast": "fast-model"})
    prompts: list[str] = []
    seen: list[tuple] = []
    responses = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {
                "s1": {"status": "active", "model": "default"},
            }},
        }),
        '{"verdict":"done"}',
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    def runner(prov, spec):
        seen.append(spec.extra_args)
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner, operator_invoker,
        first_prompt="go",
    )

    # No reject/re-ask was fired for the literal default name.
    assert len(prompts) == 2
    assert all("Your checklist_update set" not in p for p in prompts)
    # Merged verbatim, not stripped.
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    assert data["steps"]["s1"]["model"] == "default"
    # Turn 2 resolved through the default binding silently.
    assert seen[1] == ("--model", "cfg-model")
    err = capsys.readouterr().err
    assert "names model slot" not in err
    assert "not a configured slot" not in err


def test_unparseable_reask_synthesizes_problem_without_persisting(config, task):
    """Spending the budget without a usable verdict follows the loop's standing
    unparseable convention: PROBLEM is synthesized, nothing is persisted, and
    the notes name how many attempts were spent and on what — otherwise the next
    operator call sees a bare 'problem' with no cause."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, models={"fast": "fast-model"}, max_iterations=1)
    prompts: list[str] = []
    responses = iter([
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {"s1": {"status": "done", "model": "ghost"}}},
        }),
        "still no json here",
        "and still none here",
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert len(prompts) == 3  # the whole budget, on the original prompt
    assert result.status is TaskStatus.CONTINUE
    assert "max_iterations" in result.reason
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    assert data["steps"] == {}  # no verdict was ever accepted
    # The cause reaches the ledger, naming both faults the budget was spent on.
    ledger = paths.ledger.read_text(encoding="utf-8")
    assert "operator produced no parsable verdict on 3 attempt(s)" in ledger
    assert "unparsable" in ledger
    # The third prompt still carries attempt 1's complaint: the retried operator
    # has no memory of the calls before it, so a stale fault is not withdrawn.
    assert "no parsable verdict JSON" in prompts[2]
    assert "'ghost' on step 's1'" in prompts[2]


def test_non_string_slot_in_verdict_is_bad_and_strips(config, task):
    """§5a literal rule: any present value that is not an existing slot name is
    bad — a JSON number where a slot belongs is rejected, then stripped."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, models={"fast": "fast-model"})
    prompts: list[str] = []
    responses = iter([
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {"s1": {"status": "done", "model": 7}}},
        }),
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {"s1": {"status": "done", "model": 7}}},
        }),
        json.dumps({
            "verdict": "done",
            "checklist_update": {"steps": {"s1": {"status": "done", "model": 7}}},
        }),
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert len(prompts) == 3
    assert "7 on step 's1'" in prompts[1]  # a JSON number, rendered as sent
    data = json.loads(paths.checklist.read_text(encoding="utf-8"))
    step = data["steps"]["s1"]
    # the 7 never hit disk
    assert {k: v for k, v in step.items() if k != "updated_at"} == {"status": "done"}


# --- Operator boundary guard: harness-owned task files (docs/2-plan.md §4) ---

#: Invalid JSON with the incident's shape: an unescaped quote inside a string.
_CORRUPT_CHECKLIST = '{"steps": {"s1": {"evidence": "the "fix" landed"}}}'
#: Valid JSON that differs from any state the harness writes: the D1 discriminator.
_VALID_STATE_REWRITE = json.dumps({
    "v": 2, "slug": "demo", "status": "continue", "iteration": 99,
    "generation": 1, "updated_at": 0.0, "reason": "",
})
#: A checklist the operator may try to plant; it must never reach disk.
_GHOST_CHECKLIST = json.dumps({
    "steps": {"ghost": {"title": "GHOST-V5", "status": "done"}}, "remarks": [],
})


def _done() -> str:
    return '{"verdict":"done"}'


def test_corrupt_checklist_write_is_restored_struck_and_reasked(config, task, capsys):
    """V1: an invalid write to checklist.json is undone before the parse, the
    verdict it came with is not accepted, and the re-ask sees the prior bytes."""
    slug, paths = task
    before = paths.checklist.read_bytes()
    with pytest.raises(json.JSONDecodeError):
        json.loads(_CORRUPT_CHECKLIST)
    prompts: list[str] = []
    retry_bytes: list[bytes] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            paths.checklist.write_text(_CORRUPT_CHECKLIST, encoding="utf-8")
            return '{"verdict":"continue","next":{"prompt":"STRIKE-V1"},"notes":"STRIKE-V1"}'
        retry_bytes.append(paths.checklist.read_bytes())
        return _done()

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 2
    assert retry_bytes[0] == before  # restored byte-exact before the re-ask
    assert prompts[1].startswith(prompts[0] + "\n\n")
    assert "Harness-owned files cannot be modified. Use checklist_update instead." in prompts[1]
    err = capsys.readouterr().err
    assert "[warn] task: operator modified checklist.json; prior state restored" in err
    assert "operator attempt 1/3 was a write to harness-owned files; retrying" in err
    # The struck verdict never reached the ledger; only the accepted retry did.
    assert "STRIKE-V1" not in paths.ledger.read_text(encoding="utf-8")
    assert json.loads(paths.checklist.read_text(encoding="utf-8"))["steps"] == {}


def test_valid_but_different_state_write_is_struck_too(config, task):
    """V2 (D1): a write that parses as valid JSON is still a strike. The trigger
    is the content change, not the parse, so enforcement does not depend on it."""
    slug, paths = task
    prompts: list[str] = []
    before: dict[str, bytes] = {}
    retry_bytes: list[bytes] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"verdict":"continue","next":{"prompt":"step 2"}}'
        if len(prompts) == 2:
            before["state"] = paths.state.read_bytes()
            paths.state.write_text(_VALID_STATE_REWRITE, encoding="utf-8")
            return '{"verdict":"continue","next":{"prompt":"STRIKE-V2"}}'
        retry_bytes.append(paths.state.read_bytes())
        return _done()

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert json.loads(_VALID_STATE_REWRITE)["iteration"] == 99  # valid, different
    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 3
    assert retry_bytes[0] == before["state"]
    assert "Harness-owned files cannot be modified. Use checklist_update instead." in prompts[2]
    assert prompts[2].startswith(prompts[1] + "\n\n")
    assert "STRIKE-V2" not in paths.ledger.read_text(encoding="utf-8")


def test_untouched_files_leave_the_operator_flow_unchanged(config, task, capsys):
    """V3 (Requirement 4): a call that touches no guarded file is made once, its
    prompt carries no guard text, and the verdict flow is what it was before."""
    slug, paths = task
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return _done()

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 1
    assert "Harness-owned files cannot be modified" not in prompts[0]
    err = capsys.readouterr().err
    assert "operator modified" not in err
    assert "operator attempt" not in err
    assert len(paths.ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_a_fresh_lane_file_the_call_created_is_removed_before_the_reask(config, task):
    """V4 (§5.3): on a fresh lane state.json does not exist. A call that creates it
    is undone by removing it, so the re-ask runs with it absent."""
    slug, paths = task
    assert not paths.state.exists()
    assert not paths.binding.exists()
    prompts: list[str] = []
    absent_on_retry: list[bool] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            paths.state.write_text(_VALID_STATE_REWRITE, encoding="utf-8")
            return '{"verdict":"continue","next":{"prompt":"STRIKE-V4"}}'
        absent_on_retry.append(paths.state.exists())
        return _done()

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert result.status is TaskStatus.COMPLETE
    assert absent_on_retry == [False]  # removed, not left for the retry to see
    assert len(prompts) == 2
    assert "Harness-owned files cannot be modified. Use checklist_update instead." in prompts[1]
    # Recreated only by the harness's own _persist of the accepted verdict, which
    # leaves the plan-phase iteration at 0 where the plant says 99.
    assert json.loads(paths.state.read_text(encoding="utf-8"))["iteration"] == 0


def test_a_guarded_file_the_call_deleted_is_restored(config, task):
    """Present -> absent: a call that deletes binding.json is undone with its
    prior bytes, the same comparison as a rewrite."""
    slug, paths = task
    prompts: list[str] = []
    before: dict[str, bytes] = {}
    retry_bytes: list[bytes] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"verdict":"continue","next":{"prompt":"step 2"}}'
        if len(prompts) == 2:
            before["binding"] = paths.binding.read_bytes()
            paths.binding.unlink()
            return '{"verdict":"continue","next":{"prompt":"STRIKE-V4B"}}'
        retry_bytes.append(paths.binding.read_bytes())
        return _done()

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert result.status is TaskStatus.COMPLETE
    assert len(prompts) == 3
    assert retry_bytes[0] == before["binding"]
    assert "Harness-owned files cannot be modified. Use checklist_update instead." in prompts[2]


def test_strikes_spend_the_budget_and_land_on_the_problem_path(config, task, capsys):
    """V5: every attempt writes a guarded file, so the whole budget is spent on
    strikes. The run takes the existing synthesized-PROBLEM path, and no attempt's
    verdict or planted content reaches disk."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, max_iterations=1)
    before = paths.checklist.read_bytes()
    prompts: list[str] = []
    restored: list[bool] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        restored.append(paths.checklist.read_bytes() == before)
        paths.checklist.write_text(_GHOST_CHECKLIST, encoding="utf-8")
        return _done()

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.CONTINUE
    assert "max_iterations" in result.reason
    assert len(prompts) == 3  # the whole default budget
    assert restored == [True, True, True]  # each strike restored before the next attempt
    assert prompts[2].count(
        "Harness-owned files cannot be modified. Use checklist_update instead."
    ) == 2  # complaints accumulate, as with every other fault
    ledger = paths.ledger.read_text(encoding="utf-8")
    assert "operator produced no parsable verdict on 3 attempt(s)" in ledger
    assert "a write to harness-owned files" in ledger
    # The last strike's write was restored too, so no planted step is merged in.
    assert "GHOST-V5" not in paths.checklist.read_text(encoding="utf-8")
    assert json.loads(paths.checklist.read_text(encoding="utf-8"))["steps"] == {}
    assert "operator attempt 3/3" not in capsys.readouterr().err


def test_a_failed_log_redaction_cannot_leave_an_operator_write_on_disk(
    config, task, monkeypatch
):
    """F1: the restore runs before the log rewrite, so a log that cannot be
    rewritten ends the run with the prior bytes back on disk, not the write."""
    slug, paths = task
    before = paths.checklist.read_bytes()
    wrote: list[bool] = []

    def operator_invoker(prompt: str) -> str:
        paths.checklist.write_text(_CORRUPT_CHECKLIST, encoding="utf-8")
        wrote.append(True)
        return _done()

    real_redact = logs_mod.redact_file

    def locked_operator_log(path, root_uuid):
        if "operator" in path.name:
            raise OSError("log is held open by another process")
        real_redact(path, root_uuid)

    monkeypatch.setattr(logs_mod, "redact_file", locked_operator_log)

    with pytest.raises(OSError, match="held open"):
        run_task(
            slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
            first_prompt="go",
        )

    assert wrote == [True]  # the illicit write really happened
    assert paths.checklist.read_bytes() == before


def _models(config, models):
    from dataclasses import replace

    return replace(config, models=models)


def _kiro(config):
    from dataclasses import replace

    return replace(config, provider="kiro")


# --- PROBLEM re-send bounding (docs 2-plan §6) ---


def test_problem_repeat_cap_blocks_before_max_iterations(config, task):
    """A PROBLEM with a null next re-sends the same prompt; the cap ends the
    run at the Nth, long before max_iterations could."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, max_iterations=50, problem_repeat_cap=3)
    prompts: list[str] = []

    def runner(prov, spec):
        prompts.append(spec.prompt)
        return _managed_runner_ok(prov, spec)

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"problem","next":null,"notes":"that broke it"}'

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go"
    )

    assert result.status is TaskStatus.BLOCKED
    assert result.reason == "problem stuck: same prompt resent 3 turns in a row"
    # Three turns ran, not 50: the cap fired first.
    assert result.iterations == 3
    assert "max_iterations" not in result.reason
    # Every turn re-sent the same prompt, which is what was counted. The cap
    # keys on the *effective* next prompt, so it is unaffected by the marker the
    # first turn appends -- hence startswith rather than equality for turn 1.
    assert len(prompts) == 3
    assert prompts[0].startswith("go\n\n<meta>START SESSION")
    assert prompts[1] == prompts[2] == "go"
    # The blocking verdict is still on disk and ledgered: the cap is a loop
    # bound, not a refusal to record what the operator said.
    assert storage.load_state(paths, slug).reason == result.reason
    assert len(list(storage.read_ledger(paths))) == 3


def test_problem_repeat_cap_resets_on_continue(config, task):
    """Two stuck PROBLEMs, then a continue: the count starts over, so the run
    survives well past what an unbroken run of PROBLEMs would allow."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, max_iterations=50, problem_repeat_cap=3)
    prompts: list[str] = []

    def runner(prov, spec):
        prompts.append(spec.prompt)
        return _managed_runner_ok(prov, spec)

    responses = iter([
        '{"verdict":"problem","next":null}',   # repeat 1
        '{"verdict":"problem","next":null}',   # repeat 2
        '{"verdict":"continue","next":{"prompt":"new plan"}}',  # resets
        '{"verdict":"problem","next":null}',   # repeat 1 again
        '{"verdict":"problem","next":null}',   # repeat 2 again
        '{"verdict":"problem","next":null}',   # repeat 3 -> blocked
        '{"verdict":"done"}',                          # must never be reached
    ])

    def operator_invoker(prompt: str) -> str:
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go"
    )

    assert result.status is TaskStatus.BLOCKED
    assert result.reason == "problem stuck: same prompt resent 3 turns in a row"
    # Six turns: 2 blocked, the continue reset, 3 more. Had the counter not
    # reset, the run would have ended at turn 3.
    assert result.iterations == 6
    # The continue really did change what was sent, so the later PROBLEMs were
    # repeats of "new plan", not of the original prompt. Turn 1's spawned text
    # carries the marker (the cap counts the effective prompt, not that).
    assert prompts[0].startswith("go\n\n<meta>START SESSION")
    assert prompts[1] == prompts[2] == "go"
    assert prompts[3] == prompts[4] == prompts[5] == "new plan"


def test_problem_repeat_cap_resets_on_a_differing_prompt(config, task):
    """A PROBLEM that names a *new* prompt is recovery, not repetition: it
    breaks the chain even though the verdict kind is unchanged."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, max_iterations=50, problem_repeat_cap=3)
    prompts: list[str] = []

    def runner(prov, spec):
        prompts.append(spec.prompt)
        return _managed_runner_ok(prov, spec)

    responses = iter([
        '{"verdict":"problem","next":null}',                # repeat 1
        '{"verdict":"problem","next":{"prompt":"try this instead"}}',  # differs -> reset
        '{"verdict":"problem","next":null}',                # repeat 1 again
        '{"verdict":"problem","next":null}',                # repeat 2 again
        '{"verdict":"problem","next":null}',                # repeat 3
        '{"verdict":"done"}',                                      # unreachable
    ])

    def operator_invoker(prompt: str) -> str:
        return next(responses)

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go"
    )

    assert result.status is TaskStatus.BLOCKED
    assert result.reason == "problem stuck: same prompt resent 3 turns in a row"
    # Five turns: one repeat, then the differing PROBLEM reset the count, then
    # three more. The differing PROBLEM has to come *after* a repeat, or the
    # counter is already 0 and this proves nothing about resetting.
    assert result.iterations == 5
    assert prompts[0].startswith("go\n\n<meta>START SESSION")
    assert prompts[1] == "go"
    assert prompts[2] == prompts[3] == prompts[4] == "try this instead"


@pytest.mark.parametrize("cap", [0, -2], ids=["zero", "negative"])
def test_problem_repeat_cap_zero_disables_and_max_iterations_governs(
    config, task, fake_home, capsys, cap
):
    """A disabled cap (0, or a typo'd negative that warns) is today's behavior: an
    unbounded run of identical-prompt PROBLEMs is governed by max_iterations.

    Loaded from real TOML rather than a ``replace``, so the warning and the run
    behavior are pinned on the same path a typo actually takes.
    """
    from dataclasses import replace

    from backseat_harness.config import load_config

    slug, _ = task
    ws = config.workspace_root
    (ws / ".backseat" / "config.toml").write_text(
        f"[harness]\nproblem_repeat_cap = {cap}\nmax_iterations = 4\n", encoding="utf-8"
    )
    resolved = replace(load_config(ws, slug, home=fake_home), provider="fake")

    assert resolved.problem_repeat_cap == cap
    if cap < 0:
        err = capsys.readouterr().err
        assert f"[warn] config: [harness] problem_repeat_cap = {cap} is negative" in err

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"problem","next":null}'

    result = run_task(
        slug, resolved, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.CONTINUE
    assert result.reason == "max_iterations reached after 4 turns this run (4 total)"
    assert result.iterations == 4


def test_unparseable_verdicts_are_bounded_by_the_repeat_cap(config, task):
    """The synthesized PROBLEM for an unparseable verdict re-sends the identical
    prompt by definition -- exactly the shape the cap names, so the operator
    answering with prose forever ends the run instead of the max_iterations."""
    from dataclasses import replace

    slug, _ = task
    config = replace(config, max_iterations=50, problem_repeat_cap=3)

    def operator_invoker(prompt: str) -> str:
        return "I would rather not answer in JSON today."

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.status is TaskStatus.BLOCKED
    assert result.reason == "problem stuck: same prompt resent 3 turns in a row"
    assert result.iterations == 3


def test_default_problem_repeat_cap_is_three(config, task):
    """The cap is on by default -- a task that never configures it still gets
    the bound rather than today's unbounded re-send."""
    slug, _ = task

    assert config.problem_repeat_cap == 3

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"problem","next":null}'

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert result.reason == "problem stuck: same prompt resent 3 turns in a row"
    assert result.iterations == 3


def test_reset_context_abandons_session(config, task):
    """reset_context starts a fresh session: new generation, no fork, no resume."""
    slug, paths = task
    provider = FakeProvider()

    seen: list[tuple[str, str | None]] = []

    def runner(prov, spec):
        seen.append((spec.prompt, spec.resume_native_id))
        return _managed_runner_ok(prov, spec)

    verdicts = iter([
        json.dumps({"verdict": "continue", "next": {"prompt": "step 2", "reset_context": True}}),
        '{"verdict":"done"}',
    ])

    run_task(slug, config, provider, runner, lambda p: next(verdicts), first_prompt="step 1")

    assert len(seen) == 2
    # Turn 1 establishes generation 1 (no prior session to resume).
    assert "#1" in seen[0][0]
    assert seen[0][1] is None
    # Turn 2 resets: fresh session, generation 2, no carried fork or resume.
    second_prompt, second_resume = seen[1]
    assert second_resume is None
    assert "#2" in second_prompt
    assert "step 2" in second_prompt
    assert storage.load_binding(paths).current_session.current.n == 2


def test_new_task_plans_before_first_turn(config, task):
    """No first_prompt: the operator plans the checklist and writes turn 1."""
    slug, paths = task
    provider = FakeProvider()
    prompts: list[str] = []
    seen_managed: list[str] = []

    verdicts = iter([
        json.dumps({
            "verdict": "continue",
            "next": {"prompt": "research the router"},
            "checklist_update": {"steps": {
                "research": {"title": "Find the router", "status": "active"},
                "route": {"title": "Add the route"},
            }},
            "notes": "planned",
        }),
        '{"verdict":"ask_human","notes":"which framework?"}',
    ])

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return next(verdicts)

    def runner(prov, spec):
        seen_managed.append(spec.prompt)
        return _managed_runner_ok(prov, spec)

    result = run_task(slug, config, provider, runner, operator_invoker)

    assert result.status is TaskStatus.BLOCKED
    assert result.iterations == 1
    # First operator call is the plan phase, second reviews turn 1.
    assert "Your task: plan" in prompts[0]
    assert "Your task: review managed turn 1" in prompts[1]
    # The planned prompt drove the first managed turn and leads it; the marker follows.
    assert seen_managed[0].startswith("research the router\n\n<meta>START SESSION")
    # The planned checklist was persisted with titles.
    data = json.loads(paths.checklist.read_text())
    step = data["steps"]["route"]
    assert {k: v for k, v in step.items() if k != "updated_at"} == {
        "title": "Add the route",
        "status": "pending",
    }
    phases = [e.phase for e in storage.read_ledger(paths)]
    assert phases == ["plan", "review"]


def test_plan_phase_can_pause_without_spawning(config, task):
    slug, paths = task

    def runner(prov, spec):  # pragma: no cover - must not be called
        raise AssertionError("managed agent must not run")

    result = run_task(
        slug, config, FakeProvider(), runner,
        lambda p: '{"verdict":"ask_human","notes":"goal is ambiguous"}',
    )
    assert result.status is TaskStatus.BLOCKED
    assert result.iterations == 0
    assert result.reason == "goal is ambiguous"


def test_operator_fork_has_marker_redacted(config, task, _history):
    """The operator must never see the root UUID, or its own stored session
    would match the task's marker search."""
    slug, paths = task
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    def runner(prov, spec):
        from backseat_harness.marker import parse_marker

        # The binding isn't saved until after the turn; read the uuid off the
        # marker and make the stubbed fork carry it, as a real transcript would.
        uuid, _ = parse_marker(spec.prompt)
        _history["fork"] = f"<meta>START SESSION {uuid} #1</meta>\nwork done"
        _history["uuid"] = uuid
        return _managed_runner_ok(prov, spec)

    run_task(slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go")

    review_prompt = prompts[-1]
    assert "work done" in review_prompt
    assert _history["uuid"] not in review_prompt
    assert "<task-root>" in review_prompt


def test_loop_creates_docs_dir_and_lists_docs(config, task):
    slug, paths = task
    prompts: list[str] = []

    def runner(prov, spec):
        # The managed agent writes a handoff doc during its turn.
        (paths.docs / "1-research.md").write_text("findings", encoding="utf-8")
        return _managed_runner_ok(prov, spec)

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go")
    assert paths.docs.is_dir()
    assert "docs/1-research.md`" in prompts[-1]


# --- Provider call logs -------------------------------------------------


def test_each_managed_turn_gets_its_own_log_named_for_the_iteration(
    config, task, stub_history
):
    """One file per call, named before the call so a hung turn is tailable."""
    slug, paths = task
    seen: list[object] = []

    def runner(prov, spec):
        seen.append(spec.log_path)
        return _managed_runner_ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner,
        lambda p: '{"verdict":"done"}', first_prompt="go",
    )

    assert len(seen) == 1
    log = seen[0]
    assert log.name == "iter-0001.managed.log"
    assert log.parent == paths.logs


def test_a_turn_log_is_written_by_the_runner_and_redacted_afterwards(
    config, task, stub_history
):
    """The log is written by the provider call and redacted once it is done.

    The UUID must never reach disk, but the session id has to be parsed out of
    the raw text first -- so redaction runs after the turn, not before it.
    """
    slug, paths = task
    root_uuid = None

    def runner(prov, spec):
        # Stand in for the CLI writing its event stream to the descriptor.
        spec.log_path.write_text(
            '{"sessionID":"ses_from_log"}\n' f"text {root_uuid}\n", encoding="utf-8"
        )
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id="ses_from_log", stdout="", stderr="",
        )

    def operator_invoker(prompt: str) -> str:
        return '{"verdict":"done"}'

    # Learn the lane's root uuid from the marker the loop puts on the prompt.
    def capture_prompt(prov, spec):
        nonlocal root_uuid
        root_uuid = marker_mod.parse_marker(spec.prompt)[0]
        return runner(prov, spec)

    run_task(slug, config, FakeProvider(), capture_prompt, operator_invoker, first_prompt="go")

    text = (paths.logs / "iter-0001.managed.log").read_text(encoding="utf-8")
    assert root_uuid not in text
    assert marker_mod.REDACTED_ROOT in text
    assert "ses_from_log" in text  # the id parsed fine; only the UUID went away


def test_every_operator_attempt_keeps_its_own_log(config, task, stub_history):
    """A re-asked verdict must leave the unusable answer on disk.

    Overwriting would destroy the one artifact that explains *why* the harness
    re-asked, which is the whole reason the operator's output is kept at all.
    """
    slug, paths = task
    # One iteration only: the operator here never produces a verdict, so the
    # loop would otherwise keep re-asking across iterations and this test would
    # be asserting on a second iteration's files too.
    from dataclasses import replace as dataclass_replace

    config = dataclass_replace(config, max_iterations=1)
    attempted: list[object] = []

    def operator_invoker(prompt: str) -> str:
        path = logs_mod.current()
        attempted.append(path)
        path.write_text("no verdict here", encoding="utf-8")
        return "still no verdict here"

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert [p.name for p in attempted] == [
        "iter-0001.operator.1.log",
        "iter-0001.operator.2.log",
        "iter-0001.operator.3.log",
    ]
    # Default budget is three invocations, so three files, none clobbered.
    for path in attempted:
        assert path.read_text(encoding="utf-8") == "no verdict here"


def test_the_loop_releases_the_declared_log_after_each_operator_call(
    config, task, stub_history
):
    """A stale declaration would send an unrelated call's output to a log that
    is already finished -- and, worse, name an iteration that never ran."""
    slug, _ = task
    held: list[object] = []

    def operator_invoker(prompt: str) -> str:
        held.append(logs_mod.current())
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )
    assert held[0] is not None
    assert logs_mod.current() is None


# --- the ledger line records the steps its call changed ------------------------------


def _seed_checklist(paths, steps):
    """Save a checklist the way the loop would: every step stamped by a merge."""
    saved = checklist_mod.merge_update(checklist_mod.Checklist(), {"steps": steps}, now=1.0)
    checklist_mod.save_checklist(paths.checklist, saved)


def _raw_lines(paths):
    """The ledger as written to disk, one dict per line."""
    return [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]


_BASE_STEPS = {
    "a": {"title": "Alpha", "status": "pending"},
    "b": {"title": "Bravo", "status": "pending"},
    "c": {"title": "Charlie", "status": "pending"},
    "d": {
        "title": "Delta", "status": "pending", "notes": "n", "evidence": "e",
        "artifacts": ["x.txt"], "model": "fast",
    },
}


def _review_once(config, task, update):
    """One review whose ``done`` verdict carries ``update``; return the line it wrote."""
    from dataclasses import replace

    slug, paths = task
    config = replace(config, models={"fast": "fast-model", "slow": "slow-model"})
    _seed_checklist(paths, _BASE_STEPS)
    verdict = json.dumps({"verdict": "done", "checklist_update": {"steps": update}})

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, lambda prompt: verdict,
        first_prompt="go",
    )

    (entry,) = storage.read_ledger(paths)
    (raw,) = _raw_lines(paths)
    assert entry.phase == "review"
    assert raw["steps_changed"] == list(entry.steps_changed)
    return entry


def test_the_review_line_lists_only_the_steps_the_call_changed(config, task):
    entry = _review_once(config, task, {
        "a": {"title": "Alpha", "status": "pending"},  # echoed back unchanged
        "b": {"title": "Bravo, revised"},  # title change
        "c": {"status": "active"},  # status change
        "new": {"title": "New", "status": "pending"},  # added
    })

    assert entry.steps_changed == ("b", "c", "new")
    saved = json.loads(task[1].checklist.read_text(encoding="utf-8"))["steps"]
    assert saved["b"]["title"] == "Bravo, revised"
    assert saved["c"]["status"] == "active"
    assert set(saved) == {"a", "b", "c", "d", "new"}


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Delta, revised"},
        {"status": "cancelled"},
        {"notes": "n2"},
        {"evidence": "e2"},
        {"artifacts": ["y.txt"]},
        {"model": "slow"},
    ],
    ids=["title", "status-cancelled", "notes", "evidence", "artifacts", "model"],
)
def test_a_change_to_any_one_step_field_lists_that_step(config, task, change):
    entry = _review_once(config, task, {"d": change})

    assert entry.steps_changed == ("d",)


@pytest.mark.parametrize(
    "echo",
    [
        dict(_BASE_STEPS["d"]),  # every field, unchanged
        {"artifacts": ["x.txt"]},  # artifacts union with itself
        {"title": "Delta"},
        {},
    ],
    ids=["every-field", "artifacts-resent", "title-only", "empty-entry"],
)
def test_a_step_echoed_back_unchanged_is_not_listed(config, task, echo):
    entry = _review_once(config, task, {"a": _BASE_STEPS["a"], "d": echo})

    assert entry.steps_changed == ()


@pytest.mark.parametrize("template", [False, True], ids=["saved-checklist", "fresh-lane-template"])
def test_an_exhausted_plan_call_records_no_step_changes(config, task, template):
    slug, paths = task
    if template:
        # A fresh lane: the plan call is shown the template, which is not on disk.
        path = config.checklist_template_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"steps": {"t1": {"title": "T1", "status": "pending"}}}),
            encoding="utf-8",
        )
    else:
        _seed_checklist(paths, _BASE_STEPS)
    before = json.loads(paths.checklist.read_text(encoding="utf-8"))
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return "no json at all"

    run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert len(prompts) == config.operator_retry_budget
    (raw,) = _raw_lines(paths)
    assert (raw["phase"], raw["verdict"]) == ("plan", "problem")
    assert raw["steps_changed"] == []
    assert json.loads(paths.checklist.read_text(encoding="utf-8")) == before


def test_an_exhausted_review_call_records_no_step_changes(config, task):
    from dataclasses import replace

    slug, paths = task
    config = replace(config, max_iterations=1)
    _seed_checklist(paths, _BASE_STEPS)

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, lambda prompt: "no json at all",
        first_prompt="go",
    )

    (raw,) = _raw_lines(paths)
    assert (raw["phase"], raw["verdict"]) == ("review", "problem")
    assert raw["steps_changed"] == []
    # The turn ran, so the line still names its chat.
    assert raw["managed_session"] == "fake_history:sess-1"


def test_a_plan_call_on_a_resumed_lane_diffs_against_the_saved_checklist(config, task):
    slug, paths = task
    _seed_checklist(paths, _BASE_STEPS)
    storage.save_state(paths, TaskState(slug=slug, iteration=2))
    update = {"steps": {
        "a": {"status": "active"},
        "b": {"title": "Bravo", "status": "pending"},  # echoed back unchanged
        "n": {"title": "N", "status": "pending"},
    }}
    verdict = json.dumps({"verdict": "ask_human", "notes": "q", "checklist_update": update})

    run_task(slug, config, FakeProvider(), _managed_runner_ok, lambda prompt: verdict)

    (raw,) = _raw_lines(paths)
    assert raw["phase"] == "plan"
    assert raw["steps_changed"] == ["a", "n"]


def test_every_ledger_line_gains_exactly_the_three_new_keys(config, task):
    slug, paths = task
    verdicts = iter([
        json.dumps({
            "verdict": "continue", "next": {"prompt": "step 2"},
            "checklist_update": {"steps": {"s1": {"title": "S", "status": "active"}}},
        }),
        json.dumps({"verdict": "done"}),
    ])

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, lambda prompt: next(verdicts),
        first_prompt="step 1",
    )

    previous = {
        "at", "at_local", "phase", "model", "iteration", "generation", "cwd", "verdict",
        "exit_code", "timed_out", "duration_s", "notes", "next", "owner_brief",
    }
    lines = _raw_lines(paths)
    assert len(lines) == 2
    for raw in lines:
        assert set(raw) == previous | {"steps_changed", "operator_session", "managed_session"}
    assert lines[0]["steps_changed"] == ["s1"]
    assert lines[1]["steps_changed"] == []
    # An invoker that reports no chat leaves the operator's session null.
    assert [raw["operator_session"] for raw in lines] == [None, None]


# --- the ledger line records the operator's chat ----------------------------------------


def _reporting_operator(*calls):
    """An operator invoker that reports its chat the way the real one does.

    Each call is ``(native_id, reply)``; a ``None`` id reports nothing.
    """
    queue = iter(calls)

    def invoke(prompt: str) -> str:
        native_id, reply = next(queue)
        if native_id is not None:
            spawn.record_session("fake_history", native_id)
        return reply

    return invoke


def test_each_ledger_line_names_the_operator_chat_of_its_own_call(config, task):
    slug, paths = task
    invoke = _reporting_operator(
        ("op-plan", json.dumps({"verdict": "continue", "next": {"prompt": "go"}})),
        ("op-1", json.dumps({"verdict": "done"})),
    )

    run_task(slug, config, FakeProvider(), _managed_runner_ok, invoke)

    plan, review = _raw_lines(paths)
    assert (plan["phase"], plan["operator_session"]) == ("plan", "fake_history:op-plan")
    assert (review["phase"], review["operator_session"]) == ("review", "fake_history:op-1")


@pytest.mark.parametrize(
    ("second_id", "expected"),
    [("a2", "fake_history:a2"), (None, None)],
    ids=["second-attempt-records", "second-attempt-records-nothing"],
)
def test_a_re_asked_call_records_the_last_attempts_chat(config, task, second_id, expected):
    slug, paths = task
    _seed_checklist(paths, _BASE_STEPS)
    accepted = json.dumps({
        "verdict": "done",
        "checklist_update": {"steps": {"b": {"title": "Bravo, revised"}}},
    })
    invoke = _reporting_operator(("a1", "no json at all"), (second_id, accepted))

    run_task(slug, config, FakeProvider(), _managed_runner_ok, invoke, first_prompt="go")

    (raw,) = _raw_lines(paths)
    assert raw["verdict"] == "done"
    assert raw["steps_changed"] == ["b"]
    # Attempt 2 reporting nothing must not inherit attempt 1's chat.
    assert raw["operator_session"] == expected


def test_an_operator_that_reports_no_chat_leaves_the_key_null(config, task):
    slug, paths = task
    invoke = _reporting_operator(
        (None, json.dumps({"verdict": "continue", "next": {"prompt": "step 2"}})),
        (None, json.dumps({"verdict": "done"})),
    )

    result = run_task(
        slug, config, FakeProvider(), _managed_runner_ok, invoke, first_prompt="step 1"
    )

    assert result.status is TaskStatus.COMPLETE
    assert storage.load_state(paths, slug).iteration == 2
    lines = _raw_lines(paths)
    assert [raw["verdict"] for raw in lines] == ["continue", "done"]
    assert [raw["operator_session"] for raw in lines] == [None, None]


@pytest.mark.parametrize("phase", ["plan", "review"])
def test_an_exhausted_timed_out_call_keeps_the_last_attempts_chat(config, task, phase):
    from dataclasses import replace

    slug, paths = task
    calls: list[str] = []

    def invoke(prompt: str) -> str:
        calls.append(prompt)
        spawn.record_session("fake_history", "t1")
        return OperatorReply("", timed_out=True)

    if phase == "plan":
        run_task(slug, config, FakeProvider(), _managed_runner_ok, invoke)
    else:
        run_task(
            slug, replace(config, max_iterations=1), FakeProvider(), _managed_runner_ok,
            invoke, first_prompt="go",
        )

    assert len(calls) == config.operator_retry_budget
    (raw,) = _raw_lines(paths)
    assert (raw["phase"], raw["verdict"]) == (phase, "problem")
    assert raw["operator_session"] == "fake_history:t1"


def test_the_session_recorder_is_cleared_when_the_run_returns(config, task):
    slug, _ = task
    seen: list[object] = []

    def invoke(prompt: str) -> str:
        seen.append(spawn._session_recorder.get())
        return json.dumps({"verdict": "done"})

    run_task(slug, config, FakeProvider(), _managed_runner_ok, invoke, first_prompt="go")

    assert seen
    assert all(recorder is not None for recorder in seen)  # live during the call
    assert spawn._session_recorder.get() is None


def test_the_session_recorder_is_cleared_when_the_invoker_raises(config, task):
    slug, _ = task

    def invoke(prompt: str) -> str:
        assert spawn._session_recorder.get() is not None
        raise RuntimeError("operator invoker blew up")

    with pytest.raises(RuntimeError, match="operator invoker blew up"):
        run_task(slug, config, FakeProvider(), _managed_runner_ok, invoke, first_prompt="go")

    assert spawn._session_recorder.get() is None


# --- the job block in a job lane's first managed prompt ------------------------

JOB_LANE = "job-nightly-20260101-060000"
JOB_NOTE = (
    'This session was triggered by an automated job ("nightly"), '
    "not by a person typing a request now."
)
JOB_SCRIPT_STATE = "Job script state:\n---\n"


def _job_lane(config, name: str = JOB_LANE, *, stdout: bytes | None = None):
    """A lane named like a fired one, with ``job-script-stdout.txt`` when given."""
    paths = config.task_paths(name)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text("Build a thing.\n", encoding="utf-8")
    paths.checklist.write_text(json.dumps({"steps": {}, "remarks": []}), encoding="utf-8")
    if stdout is not None:
        (paths.root / jobs_mod.JOB_STDOUT_NAME).write_bytes(stdout)
    return name, paths


def _job_runs(config, slug, verdicts, *, first_prompt="step 1", runner=None):
    """Run the lane against a recording managed runner; returns the spawn specs."""
    specs: list[SpawnSpec] = []

    def record(provider, spec):
        specs.append(spec)
        return (runner or _managed_runner_ok)(provider, spec)

    replies = iter(verdicts)
    run_task(
        slug, config, FakeProvider(), record, lambda prompt: next(replies),
        first_prompt=first_prompt,
    )
    return specs


def _root_uuid(paths, cwd="."):
    return storage.load_binding(paths).sessions[cwd].root_uuid


def _embedded(prompt: str) -> str:
    """The script output between the rules, exactly as the prompt carries it."""
    _, found, rest = prompt.partition(JOB_SCRIPT_STATE)
    assert found, "no 'Job script state:' section"
    # A marked prompt (a first turn) ends with the marker after the block; a retry does not.
    parsed = marker_mod.parse_marker(rest)
    if parsed is not None:
        tail = "\n\n" + marker_mod.format_marker(*parsed)
        assert rest.endswith(tail)
        rest = rest[: -len(tail)]
    assert rest.endswith("\n---")
    return rest[: -len("\n---")]


_CONTINUE = json.dumps({"verdict": "continue", "next": {"prompt": "step 2"}})
_DONE = json.dumps({"verdict": "done"})


def test_a_job_lane_with_script_output_gets_the_block_once(config):
    slug, paths = _job_lane(config, stdout=b"3 files changed\nall green\n")

    specs = _job_runs(config, slug, [_CONTINUE, _DONE])

    assert len(specs) == 2
    expected = (
        f"step 1\n\n{JOB_NOTE}\n\nJob script state:\n---\n3 files changed\nall green\n\n---"
    )
    assert specs[0].prompt == marker_mod.append_marker(_root_uuid(paths), 1, expected)
    # The resumed turn is the operator's text alone: no marker, no block.
    assert specs[1].prompt == "step 2"


def test_a_job_lane_without_a_script_gets_the_note_alone(config):
    slug, paths = _job_lane(config)

    specs = _job_runs(config, slug, [_DONE])

    assert specs[0].prompt == marker_mod.append_marker(
        _root_uuid(paths), 1, f"step 1\n\n{JOB_NOTE}"
    )
    assert "Job script state:" not in specs[0].prompt


def test_a_script_that_printed_nothing_says_so(config):
    slug, _ = _job_lane(config, stdout=b"")

    specs = _job_runs(config, slug, [_DONE])

    assert _embedded(specs[0].prompt) == "(the script printed nothing)"


def test_an_ordinary_lanes_first_prompt_is_the_operators_text_and_the_marker(config, task):
    slug, paths = task

    specs = _job_runs(config, slug, [_DONE])

    assert specs[0].prompt == marker_mod.append_marker(_root_uuid(paths), 1, "step 1")


def test_a_crashed_first_turn_still_gets_the_block_on_the_retry(config):
    slug, paths = _job_lane(config, stdout=b"state\n")
    seen: list[SpawnSpec] = []

    def crash(provider, spec):
        seen.append(spec)
        raise RuntimeError("the run died mid-turn")

    with pytest.raises(RuntimeError):
        _job_runs(config, slug, [_DONE], runner=crash)
    # The first turn never wrote a generation: the binding names a session with none.
    assert not any(s.generations for s in storage.load_binding(paths).sessions.values())

    retried = _job_runs(config, slug, [_DONE], first_prompt="again")

    for spec in (seen[0], retried[0]):
        assert JOB_NOTE in spec.prompt
        assert _embedded(spec.prompt) == "state\n"


def _fail_first_turn(session_id):
    """A managed runner whose first turn exits 1 (with ``session_id``, or none)."""
    calls = []

    def runner(provider, spec):
        calls.append(spec)
        if len(calls) == 1:
            return TurnResult(
                exit_code=1, timed_out=False, duration_s=0.1,
                native_session_id=session_id, stdout="", stderr="boom",
            )
        return _managed_runner_ok(provider, spec)

    return runner


def test_a_failed_first_turn_that_made_no_chat_gets_the_block_on_the_retry(config):
    slug, _ = _job_lane(config, stdout=b"state\n")

    specs = _job_runs(
        config, slug, [_CONTINUE, _CONTINUE, _DONE], runner=_fail_first_turn(None)
    )

    assert len(specs) == 3
    # Nothing was created to resume, so turn 2 is the agent's first prompt.
    assert specs[1].resume_native_id is None
    assert specs[1].prompt.startswith("step 2")
    assert JOB_NOTE in specs[1].prompt
    assert _embedded(specs[1].prompt) == "state\n"
    # Turn 2 made a chat, so turn 3 resumes it and does not repeat the block.
    assert specs[2].resume_native_id == "sess-1"
    assert JOB_NOTE not in specs[2].prompt
    assert "Job script state:" not in specs[2].prompt


def test_a_failed_first_turn_that_made_a_chat_resumes_it_without_repeating_the_block(config):
    slug, _ = _job_lane(config, stdout=b"state\n")

    specs = _job_runs(config, slug, [_CONTINUE, _DONE], runner=_fail_first_turn("sess-1"))

    assert len(specs) == 2
    assert JOB_NOTE in specs[0].prompt
    assert specs[1].resume_native_id == "sess-1"
    assert specs[1].prompt == "step 2"
    assert JOB_NOTE not in specs[1].prompt
    assert "Job script state:" not in specs[1].prompt


def test_a_second_cwds_first_prompt_gets_no_block(config):
    slug, paths = _job_lane(config, stdout=b"state\n")
    (config.workspace_root / "pkg").mkdir()
    to_pkg = json.dumps({"verdict": "continue", "next": {"prompt": "in pkg", "cwd": "pkg"}})

    specs = _job_runs(config, slug, [to_pkg, _DONE])

    assert len(specs) == 2
    assert JOB_NOTE in specs[0].prompt
    pkg_uuid = _root_uuid(paths, "pkg")
    assert pkg_uuid != _root_uuid(paths)
    # A new session, so its first turn is marked, but the lane's first turn is past.
    assert specs[1].prompt == marker_mod.append_marker(pkg_uuid, 1, "in pkg")


def test_a_later_reset_gets_no_block(config):
    slug, paths = _job_lane(config, stdout=b"state\n")
    reset = json.dumps(
        {"verdict": "continue", "next": {"prompt": "step 2", "reset_context": True}}
    )

    specs = _job_runs(config, slug, [reset, _DONE])

    assert JOB_NOTE in specs[0].prompt
    # Generation 2 is marked and fresh, but it is not the lane's first turn.
    assert specs[1].prompt == marker_mod.append_marker(_root_uuid(paths), 2, "step 2")


def test_a_queued_reset_on_the_first_turn_still_gets_the_block(config):
    """The plan verdict queues reset_context: the first turn takes the reset branch."""
    slug, paths = _job_lane(config, stdout=b"state\n")
    plan = json.dumps({"verdict": "continue", "next": {"prompt": "go", "reset_context": True}})

    specs = _job_runs(config, slug, [plan, _DONE], first_prompt=None)

    assert specs[0].prompt == marker_mod.append_marker(
        _root_uuid(paths), 1, f"go\n\n{JOB_NOTE}\n\nJob script state:\n---\nstate\n\n---"
    )


def test_a_70000_byte_file_embeds_only_its_last_65536_bytes(config):
    # Offsets 5, 7, ... start each two-byte character, so the cut at byte 4464
    # lands inside one.
    content = b"HEAD" + b"x" + "\u00e9".encode() * 34995 + b"xTAIL"
    assert len(content) == 70000
    slug, _ = _job_lane(config, stdout=content)

    specs = _job_runs(config, slug, [_DONE])

    embedded = _embedded(specs[0].prompt)
    assert 60000 < len(embedded.encode("utf-8")) <= 65536
    assert embedded.endswith("TAIL")
    assert "HEAD" not in specs[0].prompt
    assert "\ufffd" not in embedded


def test_invalid_utf8_is_dropped_not_replaced(config):
    content = (b"ok\xff\xfe\n" * 13108)[:65536]
    slug, _ = _job_lane(config, stdout=content)

    specs = _job_runs(config, slug, [_DONE])

    embedded = _embedded(specs[0].prompt)
    assert "\ufffd" not in embedded
    assert "ok" in embedded
    assert len(embedded.encode("utf-8")) <= len(content)


# --- Bounded docs/ listing (_list_docs) -----------------------------------


def _assert_full_coverage(config, paths, entries):
    """Every file under docs/ is covered exactly once: by its own direct
    entry or by exactly one collapsed ancestor."""
    files = {
        p.relative_to(config.workspace_root).as_posix()
        for p in paths.docs.rglob("*")
        if p.is_file()
    }
    counts = dict.fromkeys(files, 0)
    for e in entries:
        if e.children is None:
            assert e.path in counts, f"listed file not on disk: {e.path}"
            counts[e.path] += 1
        else:
            prefix = e.path + "/"
            for f in files:
                if f.startswith(prefix):
                    counts[f] += 1
    uncovered = sorted(f for f, n in counts.items() if n == 0)
    over = sorted(f for f, n in counts.items() if n > 1)
    assert not uncovered, f"{len(uncovered)} uncovered files, e.g. {uncovered[:3]}"
    assert not over, f"{len(over)} files covered more than once, e.g. {over[:3]}"


def test_list_docs_lists_files_in_mtime_order(config, task):
    slug, paths = task
    paths.docs.mkdir(parents=True)
    (paths.docs / "b-old.md").write_text("x", encoding="utf-8")
    (paths.docs / "a-new.md").write_text("x", encoding="utf-8")
    os.utime(paths.docs / "b-old.md", (1_000_000, 1_000_000))
    os.utime(paths.docs / "a-new.md", (2_000_000, 2_000_000))

    result = _list_docs(paths, config.workspace_root)

    assert [(e.path, e.children) for e in result] == [
        (".backseat/tasks/demo/docs/b-old.md", None),
        (".backseat/tasks/demo/docs/a-new.md", None),
    ]


def test_list_docs_empty_and_missing_docs_are_empty(config, task):
    slug, paths = task
    assert _list_docs(paths, config.workspace_root) == []
    paths.docs.mkdir(parents=True)
    assert _list_docs(paths, config.workspace_root) == []


def test_list_docs_empty_subdirectory_emits_nothing(config, task):
    slug, paths = task
    paths.docs.mkdir(parents=True)
    (paths.docs / "empty").mkdir()
    (paths.docs / "a.md").write_text("x", encoding="utf-8")

    result = _list_docs(paths, config.workspace_root)

    assert [(e.path, e.children) for e in result] == [
        (".backseat/tasks/demo/docs/a.md", None)
    ]
    assert "[0 children]" not in " ".join(e.render() for e in result)


def test_list_docs_collapses_root_over_the_entry_cap(config, task):
    """>1,000 flat files directly in docs/: one collapsed root entry."""
    slug, paths = task
    paths.docs.mkdir(parents=True)
    for i in range(1_005):
        (paths.docs / f"f{i:04}.md").write_text("x", encoding="utf-8")
    # An empty sibling behind the already-exhausted budget: it adds to the
    # collapsed count but never becomes a [0 children] entry of its own.
    (paths.docs / "empty-sibling").mkdir()

    result = _list_docs(paths, config.workspace_root)

    assert len(result) == 1
    (entry,) = result
    assert entry.path == ".backseat/tasks/demo/docs"
    assert entry.children == 1_006
    assert entry.render() == "- `.backseat/tasks/demo/docs/` [1006 children]"
    assert "[0 children]" not in entry.render()


def test_list_docs_nested_wide_tree_stays_under_the_cap_and_fully_covers(
    config, task
):
    """50 dirs x 100 files: the queued-list bound holds and nothing is dropped."""
    slug, paths = task
    for d in range(50):
        sub = paths.docs / f"d{d:02}"
        sub.mkdir(parents=True)
        for f in range(100):
            (sub / f"f{f:03}.md").write_text("x", encoding="utf-8")

    result = _list_docs(paths, config.workspace_root)

    assert len(result) <= 1_000
    _assert_full_coverage(config, paths, result)


def test_list_docs_sibling_overflow_entry_cap(config, task):
    """100 sibling dirs x 15 files: 996 entries, every file covered exactly
    once (entry-cap-driven: short paths keep the bytes well under 100 KB)."""
    slug, paths = task
    for d in range(100):
        sub = paths.docs / f"d{d:03}"
        sub.mkdir(parents=True)
        for f in range(15):
            (sub / f"f{f:02}.md").write_text("x", encoding="utf-8")

    result = _list_docs(paths, config.workspace_root)

    assert len(result) == 996
    _assert_full_coverage(config, paths, result)


def test_list_docs_sibling_overflow_byte_cap(config, task):
    """Long paths push the first sibling's bullets past 100 KB: later
    siblings collapse, but coverage stays 100%, the entry cap holds, and the
    rendered listing stays bounded (well under 1 MB)."""
    slug, paths = task
    long_dir = "y" * 50
    for d in range(3):
        sub = paths.docs / f"{d}-{long_dir}"
        sub.mkdir(parents=True)
        suffix = "z" * 90
        for f in range(300):
            (sub / f"{f:03}-{suffix}.md").write_text("x", encoding="utf-8")

    result = _list_docs(paths, config.workspace_root)

    assert len(result) == 302
    assert all(e.children is None for e in result[:300])
    assert [(e.path, e.children) for e in result[300:]] == [
        (f".backseat/tasks/demo/docs/{d}-{long_dir}", 300) for d in (1, 2)
    ]
    _assert_full_coverage(config, paths, result)
    assert sum(len(e.render()) for e in result) < 1_000_000


def test_list_docs_large_sibling_collapse_does_not_stop_smaller_siblings(
    config, task
):
    """A big sibling collapses past the byte budget; the smaller sibling
    behind it is still listed, proving traversal continues past a collapse."""
    slug, paths = task
    big = paths.docs / "a-large"
    big.mkdir(parents=True)
    long_name = "z" * 90
    for i in range(800):
        (big / f"{i:03}-{long_name}.md").write_text("x", encoding="utf-8")
    small = paths.docs / "b-small"
    small.mkdir(parents=True)
    (small / "one.md").write_text("x", encoding="utf-8")
    (small / "two.md").write_text("x", encoding="utf-8")
    os.utime(big, (1_000_000, 1_000_000))
    os.utime(small, (2_000_000, 2_000_000))

    result = _list_docs(paths, config.workspace_root)

    assert [(e.path, e.children) for e in result] == [
        (".backseat/tasks/demo/docs/a-large", 800),
        (".backseat/tasks/demo/docs/b-small/one.md", None),
        (".backseat/tasks/demo/docs/b-small/two.md", None),
    ]
    _assert_full_coverage(config, paths, result)


def test_list_docs_processes_sibling_dirs_in_mtime_order(config, task):
    slug, paths = task
    old_dir = paths.docs / "a-old"
    new_dir = paths.docs / "z-new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    (old_dir / "f.md").write_text("x", encoding="utf-8")
    (new_dir / "f.md").write_text("x", encoding="utf-8")
    os.utime(old_dir, (1_000_000, 1_000_000))
    os.utime(new_dir, (2_000_000, 2_000_000))

    result = _list_docs(paths, config.workspace_root)

    assert [e.path for e in result] == [
        ".backseat/tasks/demo/docs/a-old/f.md",
        ".backseat/tasks/demo/docs/z-new/f.md",
    ]


def test_run_task_lists_a_pre_seeded_doc_without_touching_it(config, task):
    """N5: the listing is read-only -- a seeded doc reaches the prompt and
    survives the run byte-identical, never modified or deleted."""
    slug, paths = task
    paths.docs.mkdir(parents=True)
    seeded = paths.docs / "1-research.md"
    before = b"findings\n" * 500
    seeded.write_bytes(before)

    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert seeded.read_bytes() == before
    assert "- `.backseat/tasks/demo/docs/1-research.md`" in prompts[-1]


def test_run_task_renders_none_yet_for_an_empty_docs_dir(config, task):
    slug, paths = task
    prompts: list[str] = []

    def operator_invoker(prompt: str) -> str:
        prompts.append(prompt)
        return '{"verdict":"done"}'

    run_task(
        slug, config, FakeProvider(), _managed_runner_ok, operator_invoker,
        first_prompt="go",
    )

    assert paths.docs.is_dir()
    assert "(none yet)" in prompts[-1]


def test_list_docs_deep_three_level_tree_stays_under_the_cap_and_fully_covers(
    config, task
):
    """root -> 50 dirs -> 100 subdirs each -> 2 files each: the queued-list
    bound holds at 1,000 entries (41 + 118 + 841, per the 2-plan trace) and
    every one of the 10,000 files is still covered exactly once."""
    slug, paths = task
    for d in range(50):
        sub = paths.docs / f"d{d:02}"
        sub.mkdir(parents=True)
        for s in range(100):
            deep = sub / f"s{s:03}"
            deep.mkdir()
            for f in range(2):
                (deep / f"f{f}.md").write_text("x", encoding="utf-8")

    result = _list_docs(paths, config.workspace_root)

    assert len(result) == 1_000
    _assert_full_coverage(config, paths, result)


def test_list_docs_empty_sibling_after_byte_exhaustion_emits_nothing(config, task):
    """A byte-budget spent on a large sibling does not make a trailing empty
    sibling a [0 children] entry: it still contributes nothing at all."""
    slug, paths = task
    long_dir = "y" * 50
    paths.docs.mkdir(parents=True)
    big = paths.docs / f"0-{long_dir}"
    big.mkdir()
    for f in range(300):
        (big / f"{f:03}-{'z' * 90}.md").write_text("x", encoding="utf-8")
    # The second large sibling pushes the rendered total past 100 KB and
    # collapses, spending the budget on a coverage-floor entry; the empty
    # sibling behind it must still emit nothing.
    second = paths.docs / f"1-{long_dir}"
    second.mkdir()
    for f in range(300):
        (second / f"{f:03}-{'z' * 90}.md").write_text("x", encoding="utf-8")
    (paths.docs / "2-empty-sibling").mkdir()

    result = _list_docs(paths, config.workspace_root)

    assert all("[0 children]" not in e.render() for e in result)
    assert not any(e.path.endswith("2-empty-sibling") for e in result)
    _assert_full_coverage(config, paths, result)


def test_build_prompt_renders_a_single_collapsed_root_for_1000_flat_docs(config, task):
    """>1,000 flat files directly in docs/: through the real render seam the
    prompt shows one collapsed root line and nothing underneath it."""
    slug, paths = task
    paths.docs.mkdir(parents=True)
    for i in range(1_005):
        (paths.docs / f"f{i:04}.md").write_text("x", encoding="utf-8")

    docs = _list_docs(paths, config.workspace_root)
    prompt = op.build_prompt(
        op.ReviewInputs(
            goal_prompt="Goal", checklist=checklist_mod.Checklist(), managed_fork="",
            outcome=None, iteration=0, task_dir=".backseat/tasks/demo", docs=docs,
        )
    )

    assert prompt.count("- `.backseat/tasks/demo/docs/` [1005 children]") == 1
    # Nothing underneath: no per-file bullet for anything inside docs/.
    assert "`.backseat/tasks/demo/docs/f" not in prompt


def test_list_docs_tolerates_a_child_vanishing_mid_walk(config, task, monkeypatch):
    """A docs/ entry that existed when its directory was enumerated but is
    gone by the mtime sort costs that entry, not the listing (the old rglob
    walk degraded the same way)."""
    slug, paths = task
    paths.docs.mkdir(parents=True)
    (paths.docs / "1-real.md").write_text("x", encoding="utf-8")

    real_iterdir = Path.iterdir

    def flaky(self):
        result = real_iterdir(self)
        if self == paths.docs:
            # A phantom the sort cannot stat: gone between list and sort.
            return list(result) + [paths.docs / "phantom.md"]
        return result

    monkeypatch.setattr(Path, "iterdir", flaky)

    assert [e.path for e in _list_docs(paths, config.workspace_root)] == [
        ".backseat/tasks/demo/docs/1-real.md"
    ]


def test_list_docs_skips_an_unreadable_subdirectory(config, task, monkeypatch):
    """A subdirectory that cannot be enumerated costs its subtree, not the
    walk (the daemon's scans degrade the same way)."""
    slug, paths = task
    paths.docs.mkdir(parents=True)
    (paths.docs / "1-real.md").write_text("x", encoding="utf-8")
    locked = paths.docs / "locked"
    locked.mkdir()

    real_iterdir = Path.iterdir

    def flaky(self):
        if self == locked:
            raise PermissionError("locked")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", flaky)

    assert [e.path for e in _list_docs(paths, config.workspace_root)] == [
        ".backseat/tasks/demo/docs/1-real.md"
    ]


# --- Up-front 1 MB cap on the composed operator prompt (2-plan §2, Req 2) ---


def _sized_lane(config, slug: str, goal_bytes: int):
    """A fresh lane shaped like the ``task`` fixture, with a sized goal."""
    paths = config.task_paths(slug)
    paths.root.mkdir(parents=True)
    paths.goal.write_text("Goal\n" + "G" * goal_bytes, encoding="utf-8")
    paths.checklist.write_text(json.dumps({"steps": {}, "remarks": []}), encoding="utf-8")
    return paths


def test_an_oversized_prompt_blocks_the_plan_phase(config, task):
    slug, paths = task
    paths.goal.write_text("G" * 1_100_000, encoding="utf-8")
    calls: list[str] = []

    def operator_invoker(prompt: str) -> str:
        calls.append(prompt)
        return '{"verdict":"done"}'

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert result.status is TaskStatus.BLOCKED
    reason = result.reason
    # The reason names the actual composed byte size, the 1 MB cap, and the
    # largest sections with the goal section first.
    size = int(reason.removeprefix("operator prompt ").split(" bytes", 1)[0])
    assert size > 1_100_000
    assert f"exceeds {_OPERATOR_PROMPT_BYTES_CAP} byte cap" in reason
    assert "largest: goal" in reason
    assert calls == []  # zero operator spawns
    assert not paths.ledger.exists()  # no verdict written to ledger.jsonl
    # No operator call log either: the check fires before the log is created,
    # and no managed turn has run, so the logs dir itself never appears.
    assert not paths.logs.exists()
    state = storage.load_state(paths, slug)
    assert state.status is TaskStatus.BLOCKED
    assert state.reason == reason


def test_an_oversized_prompt_blocks_the_review_phase(config, task, _history):
    slug, paths = task
    _history["fork"] = "F" * 1_100_000
    calls: list[str] = []
    turns: list[SpawnSpec] = []

    def runner(provider, spec):
        turns.append(spec)
        return _managed_runner_ok(provider, spec)

    def operator_invoker(prompt: str) -> str:
        calls.append(prompt)
        return '{"verdict":"done"}'

    result = run_task(
        slug, config, FakeProvider(), runner, operator_invoker, first_prompt="go",
    )

    assert result.status is TaskStatus.BLOCKED
    reason = result.reason
    assert "exceeds 1000000 byte cap" in reason
    assert "largest: managed_fork" in reason
    assert calls == []  # the review never runs the operator
    assert len(turns) == 1  # the turn under review; no further managed turn
    assert not paths.ledger.exists()
    # The managed turn's own log exists, but no operator call log: the check
    # fires before logs.call_log creates one.
    assert list(paths.logs.glob("*.operator.*.log")) == []


def test_a_prompt_just_under_the_cap_runs_normally(config, task):
    # A lane whose body lands just under the cap: composed with the shipped
    # persona it stays under too, so the run proceeds with no spurious block.
    persona = len(op.load_persona().encode("utf-8"))
    filler = _OPERATOR_PROMPT_BYTES_CAP - persona - 5000
    under_paths = _sized_lane(config, "under", filler)
    under_calls: list[str] = []

    result = run_task(
        "under", config, FakeProvider(), _managed_runner_ok,
        lambda p: under_calls.append(p) or '{"verdict":"done"}',
    )

    body = len(under_calls[0].encode("utf-8"))
    assert body + persona + 2 < _OPERATOR_PROMPT_BYTES_CAP  # composed under the cap
    assert body > _OPERATOR_PROMPT_BYTES_CAP - persona - 10_000  # and close to it
    assert result.status is TaskStatus.COMPLETE  # the operator was called, no block
    assert len(list(storage.read_ledger(under_paths))) == 1


def test_the_persona_counts_toward_the_prompt_cap(config, task, monkeypatch):
    # A body under the cap alone, over once a huge persona is prepended: the
    # composed prompt is what is measured, not the body.
    filler = _OPERATOR_PROMPT_BYTES_CAP - 100_000
    big_paths = _sized_lane(config, "big-persona", filler)
    monkeypatch.setattr(op, "load_persona", lambda name="operator_persona.md": "P" * 200_000)
    big_calls: list[str] = []

    result = run_task(
        "big-persona", config, FakeProvider(), _managed_runner_ok,
        lambda p: big_calls.append(p) or '{"verdict":"done"}',
    )

    reason = result.reason
    size = int(reason.removeprefix("operator prompt ").split(" bytes", 1)[0])
    assert result.status is TaskStatus.BLOCKED
    assert f"exceeds {_OPERATOR_PROMPT_BYTES_CAP} byte cap" in reason
    # composed = persona (200,000) + separator (2) + body, so the body the
    # invoker would have been sent alone was under the cap: the persona tipped it.
    assert size - 200_002 < _OPERATOR_PROMPT_BYTES_CAP
    assert "persona 200000 bytes" in reason
    assert big_calls == []
    assert not big_paths.ledger.exists()


def test_the_cap_counts_utf8_bytes_not_characters(config, task):
    """600,000 two-byte characters: len(str) is under the cap, the UTF-8 byte
    size is over it, and the lane still blocks (the measurement is bytes)."""
    slug, paths = task
    paths.goal.write_text("é" * 600_000, encoding="utf-8")
    calls: list[str] = []

    def operator_invoker(prompt: str) -> str:
        calls.append(prompt)
        return '{"verdict":"done"}'

    result = run_task(slug, config, FakeProvider(), _managed_runner_ok, operator_invoker)

    assert len(paths.goal.read_text(encoding="utf-8")) < _OPERATOR_PROMPT_BYTES_CAP
    assert result.status is TaskStatus.BLOCKED
    assert f"exceeds {_OPERATOR_PROMPT_BYTES_CAP} byte cap" in result.reason
    assert calls == []
    assert not paths.ledger.exists()
