import pytest

from backseat_harness.checklist import Checklist
from backseat_harness.models import TurnOutcome, VerdictKind
from backseat_harness.operator import (
    ReviewInputs,
    build_prompt,
    load_persona,
    parse_verdict,
)


def _outcome(exit_code=0, timed_out=False):
    return TurnOutcome(exit_code=exit_code, timed_out=timed_out, duration_s=1.0)


def _flat(text: str) -> str:
    """The text with all whitespace runs collapsed, so a phrase is findable
    across the template's source line breaks."""
    return " ".join(text.split())


@pytest.mark.parametrize(
    "text, kind, next_prompt",
    [
        ('{"v":1,"verdict":"continue","next_prompt":"go"}', VerdictKind.CONTINUE, "go"),
        (
            'Here is my assessment.\n{"verdict":"done","notes":"finished"}\nThanks!',
            VerdictKind.DONE,
            None,
        ),
        # A greedy {.*} match would swallow the trailing braces and fail to parse.
        (
            'Checked {the diff}.\n{"verdict":"continue","next_prompt":"x"}\nSee {notes}.',
            VerdictKind.CONTINUE,
            "x",
        ),
        ('{"verdict":"explode"}', None, None),  # unknown verdict
        ("no json at all", None, None),
    ],
)
def test_parse_verdict_reads_the_json_object_or_nothing(text, kind, next_prompt):
    v = parse_verdict(text)
    if kind is None:
        assert v is None
    else:
        assert v is not None and v.kind is kind and v.next_prompt == next_prompt


def test_prompt_opens_with_operator_meta_tag():
    """Every operator prompt starts with the UUID-free operator session tag."""
    plan = build_prompt(
        ReviewInputs(
            goal_prompt="Goal", checklist=Checklist(), managed_fork="",
            outcome=None, iteration=0, task_dir=".backseat/tasks/demo",
        )
    )
    assert plan.startswith("<meta>OPERATOR SESSION demo plan</meta>\n\n")

    review = build_prompt(
        ReviewInputs(
            goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
            outcome=_outcome(), iteration=1, task_dir=".backseat/tasks/demo",
        )
    )
    assert review.startswith("<meta>OPERATOR SESSION demo review</meta>\n\n")


def test_prompt_meta_tag_omits_unknown_slug():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    assert build_prompt(inputs).startswith("<meta>OPERATOR SESSION review</meta>\n\n")


def test_build_prompt_includes_problem_hint():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(exit_code=1), iteration=2,
    )
    prompt = build_prompt(inputs)
    assert "abnormally" in prompt
    assert "exit_code=1" in prompt


def test_build_prompt_no_hint_on_clean_exit():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    assert "abnormally" not in build_prompt(inputs)


def test_parse_takes_last_verdict_object():
    text = '{"verdict":"continue","next_prompt":"draft"}\n{"verdict":"done"}'
    assert parse_verdict(text).kind is VerdictKind.DONE


def test_plan_prompt_for_empty_checklist_asks_for_titled_steps():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=0, task_dir=".backseat/tasks/demo",
    )
    prompt = build_prompt(inputs)
    assert "Your task: plan" in prompt
    assert "new task" in prompt
    assert "`title`" in prompt
    assert ".backseat/tasks/demo" in prompt
    assert "(no managed session yet)" in prompt


def test_plan_prompt_with_existing_checklist_replans():
    cl = Checklist(steps={"a": {"title": "A", "status": "active"}})
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=cl, managed_fork="fork",
        outcome=None, iteration=3,
    )
    prompt = build_prompt(inputs)
    assert "Re-assess" in prompt
    assert "before managed turn 4" in prompt


#: The two plan situations that predate the template, verbatim. Everything
#: that is not "iteration 0 with steps" must keep rendering these exactly.
REPLAN_SITUATION = (
    "The loop is (re)starting with no prompt queued for the managed agent. "
    "Re-assess where things stand from the checklist and the session so far, "
    "correct the checklist if it has drifted from reality, and decide the next step."
)
EMPTY_NEW_TASK_SITUATION = (
    "This is a new task: no managed turn has run yet and the checklist is empty. "
    "Plan it. Break the goal into milestones and small, verifiable steps "
    "(research; plan, including a test and validation plan, not just an "
    "implementation plan; implement; test; verification and approval), scaled to "
    "the task, and add them to the checklist, each with a short `title`. Then "
    "write the first prompt, which should almost always be a research step, not "
    "an edit."
)


def _plan_inputs(steps, iteration, **extra):
    return ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(steps=steps), managed_fork="",
        outcome=None, iteration=iteration, task_dir=".backseat/tasks/demo", **extra,
    )


TEMPLATE_STEPS = {
    "research": {"title": "Probe the token budget", "status": "pending"},
    "guard": {"title": "Write the guard", "status": "pending"},
}


def test_first_plan_call_with_template_steps_gets_the_new_task_wording():
    """Row 2.5: no managed turn has run (iteration 0), so it is a new task even
    though the checklist already holds steps, and the operator builds on them."""
    prompt = build_prompt(_plan_inputs(TEMPLATE_STEPS, 0))
    flat = _flat(prompt)

    assert "This is a new task: no managed turn has run yet" in flat
    assert "the checklist already holds steps" in flat
    assert "Probe the token budget" in prompt
    assert "Write the guard" in prompt
    for phrase in (
        "building on those steps instead of replacing them",
        "fill in or retitle a step",
        "change its status",
        "cancel one that does not fit this goal with the reason in its notes",
        "add steps around them",
        "A step cannot be removed.",
    ):
        assert phrase in flat, phrase
    assert "Re-assess" not in prompt
    assert "(re)starting" not in prompt
    assert "the checklist is empty" not in prompt
    assert "## Your task: plan (before managed turn 1)\n" in prompt


def test_the_owner_brief_still_rides_the_template_plan_call():
    prompt = build_prompt(_plan_inputs(TEMPLATE_STEPS, 0, owner_brief="Ship it by Friday"))

    assert "the checklist already holds steps" in _flat(prompt)
    assert "The task owner's brief above is new input from this run" in _flat(prompt)


def test_plan_prompt_with_no_steps_does_not_say_the_checklist_holds_steps():
    """Row 2.6: the empty-checklist text is today's, with nothing about steps to build on."""
    prompt = build_prompt(_plan_inputs({}, 0))

    assert EMPTY_NEW_TASK_SITUATION in prompt
    assert "already holds steps" not in prompt
    assert "building on those steps" not in prompt
    assert "A step cannot be removed." not in prompt
    assert "## Your task: plan (before managed turn 1)\n" in prompt


@pytest.mark.parametrize("iteration", [1, 3])
def test_replan_wording_is_unchanged_once_a_managed_turn_has_run(iteration):
    prompt = build_prompt(_plan_inputs(TEMPLATE_STEPS, iteration))

    assert REPLAN_SITUATION in prompt
    assert "already holds steps" not in prompt
    assert f"## Your task: plan (before managed turn {iteration + 1})\n" in prompt


def test_an_empty_checklist_past_iteration_zero_keeps_the_new_task_text():
    prompt = build_prompt(_plan_inputs({}, 3))

    assert EMPTY_NEW_TASK_SITUATION in prompt
    assert "already holds steps" not in prompt


def test_verify_commands_listed_when_configured():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1, verify_commands=["pytest -q"],
    )
    assert "`pytest -q`" in build_prompt(inputs)


# --- Model slots section + slot warning (docs 2-plan §4) ---


def test_model_slots_rendered_with_default_binding_bullet():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
        model_slots=("default", "thinker"),
    )
    prompt = build_prompt(inputs)
    assert "## Model slots" in prompt
    assert "- `default`" in prompt
    assert "- `thinker`" in prompt
    # 'default' renders once: the binding bullet, not duplicated from the keys.
    assert prompt.count("- `default`") == 1
    assert "name `default` only when" in prompt


def test_model_slots_note_names_the_deciding_step():
    from backseat_harness.checklist import Checklist

    checklist = Checklist(
        steps={"1": {
            "title": "T", "status": "active", "model": "thinker",
            "updated_at": 1_700_000_000.0,
        }},
        remarks=[],
    )
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=checklist, managed_fork="fork",
        outcome=_outcome(), iteration=1,
        model_slots=("default", "thinker"),
    )
    prompt = build_prompt(inputs)
    assert "the most recently updated one's `model` drives the turn" in prompt
    assert "updated_at" not in prompt
    assert "1700000000" not in prompt

    bare = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    assert "most recently updated one" not in build_prompt(bare)


def test_model_slots_configured_key_skips_default_duplicate():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
        model_slots=("default", "fast", "thinker"),
    )
    prompt = build_prompt(inputs)
    assert "- `fast`" in prompt and "- `thinker`" in prompt


def test_model_slots_empty_renders_single_line():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    prompt = build_prompt(inputs)
    assert "## Model slots" in prompt  # the section itself always renders
    assert 'No model slots are configured; steps must not set "model".' in prompt
    assert "- `default`" not in prompt


def test_slot_warning_reaches_the_prompt_verbatim():
    warning = (
        "step 's1' names model slot 'ghost', which no [models] config "
        "defines; running the default model instead"
    )
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
        model_slots=("fast",), slot_warning=warning,
    )
    prompt = build_prompt(inputs)
    assert "Slot warning:" in prompt
    assert warning in prompt


def test_response_format_documents_the_model_field():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    prompt = build_prompt(inputs)
    assert '"model": "slot name from the Model slots section' in prompt


# --- artifacts on the operator surface (docs 2-plan §A 3b) ----------------------


def test_response_format_carries_artifacts_on_a_step():
    """D15: the verdict format shows an empty artifacts array on the example
    step, inside checklist_update and before remarks."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    prompt = build_prompt(inputs)
    assert '"artifacts": []' in prompt
    assert (
        prompt.index('"step-id"')
        < prompt.index('"artifacts": []')
        < prompt.rindex('"remarks"')
    )


def test_format_guidance_recommends_on_disk_artifacts():
    """D2 (format half): the response-format guidance names the artifact kinds
    and the at-least-one-per-completed-step recommendation."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    prompt = build_prompt(inputs)
    flat = _flat(prompt)
    assert "reports, screenshots, source files" in flat
    assert "at least one per completed step" in flat


def test_persona_recommends_on_disk_artifacts():
    """D2 (persona half): the standing guidance carries the same shape."""
    flat = _flat(load_persona())
    assert "reports, screenshots, source files" in flat
    assert "at least one per completed step" in flat


def test_render_checklist_omits_artifacts_entirely():
    """D8: no step's artifacts reach the rendered checklist, whatever the
    status (done steps collapse via DONE_STEP_FIELDS; the rest are filtered)."""
    from backseat_harness.operator import render_checklist

    cl = Checklist(
        steps={
            "1-active": {"title": "A", "status": "active", "artifacts": ["active.md"]},
            "2-done": {"title": "D", "status": "done", "artifacts": ["done.md"]},
            "3-cancel": {"title": "C", "status": "cancelled", "artifacts": ["gone.md"]},
        },
        remarks=[],
    )
    out = render_checklist(cl, ".backseat/tasks/t")
    assert "artifacts" not in out
    for value in ("active.md", "done.md", "gone.md"):
        assert value not in out


def test_prompt_carries_no_stored_artifact_strings():
    """D8 end to end: the built prompt still shows the format field (D15) but
    never a stored artifact string."""
    cl = Checklist(
        steps={
            "1": {"title": "T", "status": "blocked", "artifacts": ["x.md", "shot.png"]}
        },
        remarks=[],
    )
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=cl, managed_fork="fork",
        outcome=_outcome(), iteration=1, task_dir=".backseat/tasks/t",
    )
    prompt = build_prompt(inputs)
    assert "x.md" not in prompt
    assert "shot.png" not in prompt
    assert '"artifacts": []' in prompt


def test_no_artifact_text_declares_optional_or_reports_validity():
    """D10/D14/D15: no line mentioning artifacts says they are optional, and
    nothing checks or warns about their existence or validity."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1,
    )
    for text in (build_prompt(inputs), load_persona()):
        artifact_lines = [ln for ln in text.splitlines() if "artifact" in ln.lower()]
        assert artifact_lines  # the guidance is present on both surfaces
        for line in artifact_lines:
            low = line.lower()
            for banned in ("optional", "missing", "invalid", "valid", "exist", "warn"):
                assert banned not in low, (banned, line)


def test_persona_ships_with_package():
    from backseat_harness.operator import load_persona

    persona = load_persona()
    assert "vibecoding" in persona
    assert "One small step per turn" in persona
    assert "Name the class, not the instances" in persona


def test_prompt_lists_handoff_docs():
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import ReviewInputs, build_prompt

    base = dict(
        goal_prompt="goal", checklist=Checklist(), managed_fork="", outcome=None,
        iteration=0, task_dir=".backseat/tasks/t",
    )
    empty = build_prompt(ReviewInputs(**base))
    assert "`.backseat/tasks/t/docs`" in empty
    assert "(none yet)" in empty
    listed = build_prompt(ReviewInputs(**base, docs=[".backseat/tasks/t/docs/1-research.md"]))
    assert "- `.backseat/tasks/t/docs/1-research.md`" in listed


def test_checklist_fields_are_clipped_with_a_marker():
    """Long evidence is cut, and the prompt says how much and where to look."""
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import CHECKLIST_FIELD_LIMIT, render_checklist

    limit = CHECKLIST_FIELD_LIMIT
    cl = Checklist(
        steps={"1-research": {"status": "active", "evidence": "E" * (limit + 500)}},
        remarks=[],
    )
    out = render_checklist(cl, ".backseat/tasks/t")
    assert "E" * limit in out
    assert "..[+500 chars]" in out
    assert "E" * (limit + 1) not in out


def test_done_steps_inline_as_a_map_entry_and_drop_their_evidence():
    """Closed work stays visible as a plan entry without its verified bytes."""
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import render_checklist

    cl = Checklist(
        steps={
            "1-research": {
                "title": "Research the flag",
                "status": "done",
                "evidence": "verified at 48a0da1, 134 passed",
                "notes": "close-out detail nobody needs again",
            }
        },
        remarks=[],
    )
    out = render_checklist(cl, ".backseat/tasks/t")
    assert "Research the flag" in out
    assert '"status": "done"' in out
    assert "134 passed" not in out
    assert "close-out detail" not in out


def test_non_done_steps_keep_every_field():
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import render_checklist

    cl = Checklist(
        steps={"11": {"title": "T", "status": "blocked", "notes": "n", "evidence": "e"}},
        remarks=[],
    )
    out = render_checklist(cl, ".backseat/tasks/t")
    assert all(v in out for v in ("T", "blocked", "n", "e"))


def test_short_checklist_fields_are_left_alone():
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import render_checklist

    cl = Checklist(steps={"1": {"evidence": "verified at 48a0da1, 134 passed"}}, remarks=[])
    out = render_checklist(cl, ".backseat/tasks/t")
    assert "..[" not in out
    assert "verified at 48a0da1, 134 passed" in out


def test_updated_at_never_reaches_the_operator_prompt():
    """The harness stamps it; the operator neither reads nor writes it."""
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import render_checklist

    cl = Checklist(
        steps={"1": {"title": "T", "status": "active", "updated_at": 1_700_000_000.0}},
        remarks=[],
    )
    out = render_checklist(cl, ".backseat/tasks/t")
    assert "updated_at" not in out
    assert "1700000000" not in out


def test_only_recent_remarks_are_inlined_and_older_ones_point_at_the_file():
    from backseat_harness.checklist import Checklist
    from backseat_harness.operator import CHECKLIST_RECENT_REMARKS, render_checklist

    total = CHECKLIST_RECENT_REMARKS + 10
    remarks = [f"remark-{i}" for i in range(total)]
    out = render_checklist(Checklist(steps={}, remarks=remarks), ".backseat/tasks/t")
    # The most recent CHECKLIST_RECENT_REMARKS survive; the rest are counted off.
    assert f"remark-{total - 1}" in out
    assert f"remark-{total - CHECKLIST_RECENT_REMARKS}" in out
    assert "remark-9" not in out
    assert "..[10 earlier remarks omitted" in out
    assert "checklist.json" in out


def test_prompt_renders_the_owner_brief_with_precedence():
    """A brief is the human speaking now, and the prompt says so out loud."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=0, task_dir=".backseat/tasks/t",
        owner_brief="Keep the shared budget.",
    )
    out = build_prompt(inputs)
    assert "## Brief from the task owner" in out
    assert "Keep the shared budget." in out
    assert "it wins" in out
    # The plan instruction tells the operator to act on it, not just read it.
    assert "brief above is new input from this run" in out


def test_review_prompt_renders_the_brief_still_in_force():
    """Whole-run steering: a review call reads the brief too."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=_outcome(), iteration=1, task_dir=".backseat/tasks/t",
        owner_brief="Keep the shared budget.",
    )
    out = build_prompt(inputs)
    assert "## Brief from the task owner" in out
    assert "Keep the shared budget." in out


def test_prompt_pairs_the_question_with_the_answer():
    """The operator has no memory of asking, so the question rides the prompt."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=45, task_dir=".backseat/tasks/t",
        owner_brief="Keep the shared budget.",
        pending_question="D1: split the retry budget, or keep it shared?",
    )
    out = build_prompt(inputs)
    assert "## Your question, and the owner's answer" in out
    assert "### Your question" in out
    assert "D1: split the retry budget, or keep it shared?" in out
    assert "### Their answer" in out
    assert "Keep the shared budget." in out
    assert "close the step you left blocked" in out
    # The question precedes the answer, so the answer is legible as an answer.
    assert out.index("D1: split") < out.index("Keep the shared budget.")


def test_prompt_omits_the_note_section_when_there_is_no_note():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=0, task_dir=".backseat/tasks/t",
    )
    out = build_prompt(inputs)
    assert "Brief from the task owner" not in out
    assert "the owner's answer" not in out


def test_prompt_renders_owner_remarks_with_precedence():
    """steer's remarks are the owner's standing words, riding every call."""
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="fork",
        outcome=None, iteration=1, task_dir=".backseat/tasks/t",
        owner_remarks=["Keep the shared budget.", "Now split it."],
    )
    out = build_prompt(inputs)
    assert "## Owner remarks" in out
    assert "Keep the shared budget." in out
    assert "Now split it." in out
    assert "the most recent remark wins" in out
    # Oldest first, so the most recent word reads last.
    assert out.index("Keep the shared budget.") < out.index("Now split it.")
    # The section follows the owner-brief slot, after the goal-prompt.
    assert out.index("## Goal-prompt") < out.index("## Owner remarks")


def test_prompt_omits_the_owner_remarks_section_when_none_exist():
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=0, task_dir=".backseat/tasks/t",
    )
    assert "Owner remarks" not in build_prompt(inputs)


def test_prompt_inlines_only_recent_owner_remarks_and_points_at_the_file():
    """Older remarks stay in owner-remarks.jsonl; the section says where."""
    remarks = [f"remark-{i:02d}" for i in range(12)]
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=0, task_dir=".backseat/tasks/t",
        owner_remarks=remarks,
    )
    out = build_prompt(inputs)
    assert "remark-11" in out
    assert "remark-02" in out
    assert "remark-00" not in out
    assert "remark-01" not in out
    assert "..[2 earlier remarks omitted" in out
    assert "owner-remarks.jsonl" in out


def test_prompt_never_clips_the_question_or_the_note():
    """The question is 1,129 chars in practice; clipping it defeats the point."""
    long_question = "Which model id? " * 200
    long_brief = "Use anthropic. " * 200
    inputs = ReviewInputs(
        goal_prompt="Goal", checklist=Checklist(), managed_fork="",
        outcome=None, iteration=45, task_dir=".backseat/tasks/t",
        owner_brief=long_brief, pending_question=long_question,
    )
    out = build_prompt(inputs)
    assert long_question.strip() in out
    assert long_brief.strip() in out
