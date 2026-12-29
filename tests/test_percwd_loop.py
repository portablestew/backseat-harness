"""The loop re-asks on a bad ``next.cwd`` like on any other unusable verdict,
and each managed turn runs in the session of the cwd the operator chose (see the
"turns follow the selected session" section below).

In the first section, every turn still runs at the workspace root; the tests assert on what the
operator is shown, what is persisted between and after the calls, and that a bad
directory is never spawned in.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace

import pytest
from conftest import FakeProvider

from backseat_harness import history, storage
from backseat_harness import logs as logs_mod
from backseat_harness import marker as marker_mod
from backseat_harness.cwd import CwdError
from backseat_harness.history import SessionInfo
from backseat_harness.loop import _session_key, _spawn_target, run_task
from backseat_harness.models import Binding, Generation, Session, TaskStatus, VerdictKind
from backseat_harness.providers.base import TurnResult

RESEND = " Re-send the complete JSON response. Output the JSON object only, no prose."


@pytest.fixture(autouse=True)
def _history(stub_history):
    """Every loop test runs against stubbed chat history, never a live CLI."""
    return stub_history


def _verdict(kind="continue", *, prompt="step 2", cwd=None, reset=False, steps=None) -> str:
    next_obj: dict = {"prompt": prompt}
    if cwd is not None:
        next_obj["cwd"] = cwd
    if reset:
        next_obj["reset_context"] = True
    body: dict = {"verdict": kind, "next": next_obj}
    if steps is not None:
        body["checklist_update"] = {"steps": steps}
    return json.dumps(body)


class Operator:
    """Answers from a list and records each prompt and the checklist bytes it saw."""

    def __init__(self, paths, replies):
        self.paths = paths
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.checklists: list[bytes] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        self.checklists.append(self.paths.checklist.read_bytes())
        return self.replies.pop(0)


class Runner:
    """A managed runner that records every spec it was asked to spawn."""

    def __init__(self):
        self.specs = []

    def __call__(self, provider, spec):
        self.specs.append(spec)
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id="sess-1", stdout="", stderr="",
        )


def _run(config, slug, runner, operator, **kwargs):
    return run_task(slug, config, FakeProvider(), runner, operator, **kwargs)


def _saved_steps(paths) -> dict:
    return json.loads(paths.checklist.read_text(encoding="utf-8"))["steps"]


def test_a_bad_cwd_is_re_asked_like_any_bad_verdict(config, task, capsys):
    slug, paths = task
    runner = Runner()
    operator = Operator(paths, [
        _verdict(cwd="../x", steps={"s1": {"title": "T", "status": "active"}}),
        _verdict("done", steps={"s1": {"title": "T", "status": "done"}}),
    ])

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    # One review, two calls: the re-ask is the same prompt plus the complaint.
    assert len(operator.prompts) == 2
    first, second = operator.prompts
    assert second.startswith(first + "\n\n")
    assert second.endswith(RESEND)
    complaint = second[len(first) + 2 : -len(RESEND)]
    assert complaint.startswith('Your response set "next.cwd" to "../x", which cannot be used')
    assert "it resolves outside the workspace root" in complaint
    assert 'written relative to it ("." is the root)' in complaint
    # Nothing was persisted between the calls: the bad verdict's step never landed.
    assert operator.checklists[0] == operator.checklists[1]
    assert "s1" not in json.loads(operator.checklists[1])["steps"]
    assert _saved_steps(paths)["s1"]["status"] == "done"
    assert "operator attempt 1/3 was a bad cwd; retrying" in capsys.readouterr().err
    # The one turn ran at the root, and nothing was spawned in the bad directory.
    assert [spec.cwd for spec in runner.specs] == [config.workspace_root]


def test_an_exhausted_budget_on_a_bad_cwd_is_the_loops_own_problem(config, task):
    slug, paths = task
    config = replace(config, operator_retry_budget=2)
    runner = Runner()
    bad = _verdict(cwd="../x", steps={"s1": {"title": "T", "status": "active"}})
    operator = Operator(paths, [bad, bad, _verdict("done")])

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    assert len(operator.prompts) == 3
    [review1, review2] = [e for e in storage.read_ledger(paths) if e.phase != "plan"]
    assert review1.verdict is VerdictKind.PROBLEM
    assert review1.next is None
    assert (
        "operator produced no usable verdict on 2 attempt(s) (a bad cwd, a bad cwd)"
        in review1.notes
    )
    assert review2.verdict is VerdictKind.DONE
    # The bad verdict's checklist update was never merged.
    assert _saved_steps(paths) == {}
    # The problem re-sent the prompt, still at the root; the bad directory was never used.
    assert [spec.cwd for spec in runner.specs] == [config.workspace_root] * 2
    assert [spec.prompt.split("\n\n")[0] for spec in runner.specs] == ["go"] * 2


def test_the_cwd_complaint_shares_the_budget_and_accumulates(config, task, capsys):
    slug, paths = task
    config = replace(config, models={"fast": "fast-model"})
    operator = Operator(paths, [
        "prose with no json",
        _verdict(cwd="/abs", steps={"s1": {"title": "T", "status": "active", "model": "ghost"}}),
        _verdict("done"),
    ])

    result = _run(config, slug, Runner(), operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    assert len(operator.prompts) == 3
    last = operator.prompts[2]
    # The third ask carries all three corrections: the retried operator has no memory.
    assert "no parsable verdict JSON" in last
    assert "'ghost' on step 's1'" in last
    assert 'set "next.cwd" to "/abs"' in last
    assert "it is an absolute path" in last
    assert last.endswith(RESEND)
    assert "'ghost'" not in operator.prompts[1]
    assert "operator attempt 2/3 was a bad cwd; retrying" in capsys.readouterr().err


def test_a_bad_cwd_wins_over_a_bad_slot_on_the_last_attempt(config, task):
    """A bad slot is stripped and the verdict kept; a bad cwd has no safe value."""
    slug, paths = task
    config = replace(config, models={"fast": "fast-model"}, operator_retry_budget=1)
    runner = Runner()
    operator = Operator(paths, [
        _verdict(cwd="../x", steps={"s1": {"title": "T", "status": "active", "model": "ghost"}}),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    review1 = [e for e in storage.read_ledger(paths) if e.phase != "plan"][0]
    assert review1.verdict is VerdictKind.PROBLEM
    assert "no usable verdict on 1 attempt(s) (a bad model slot, a bad cwd)" in review1.notes
    assert _saved_steps(paths) == {}
    # No slot residue rode the next prompt: the whole verdict was dropped, not stripped.
    assert "ghost" not in operator.prompts[1]


@pytest.mark.parametrize(
    ("kind", "status"),
    [("done", TaskStatus.COMPLETE), ("ask_human", TaskStatus.BLOCKED)],
)
@pytest.mark.parametrize("phase", ["review", "plan"])
def test_done_and_ask_human_ignore_a_cwd_in_next(config, task, kind, status, phase):
    slug, paths = task
    operator = Operator(paths, [_verdict(kind, prompt=None, cwd="../x")])
    first = "go" if phase == "review" else None

    result = _run(config, slug, Runner(), operator, first_prompt=first)

    assert result.status is status
    assert len(operator.prompts) == 1


def test_an_omitted_cwd_with_a_missing_current_cwd_is_re_asked(config, task):
    slug, paths = task
    storage.save_binding(
        paths,
        Binding(
            sessions={"src/PkgA": Session(root_uuid=UA, provider="fake", cwd="src/PkgA")},
            current_cwd="src/PkgA",
        ),
    )
    runner = Runner()
    operator = Operator(paths, [_verdict(), _verdict("ask_human", prompt=None)])

    result = _run(config, slug, runner, operator)

    assert result.status is TaskStatus.BLOCKED
    assert len(operator.prompts) == 2
    first, second = operator.prompts
    assert second.startswith(first + "\n\n")
    assert second.endswith(RESEND)
    assert 'left "next.cwd" unset' in second
    assert 'the current cwd "src/PkgA", which cannot be used: it does not exist' in second
    assert runner.specs == []


def test_a_valid_cwd_is_accepted_on_the_first_call(config, task):
    slug, paths = task
    (config.workspace_root / "src" / "PkgA").mkdir(parents=True)
    (config.workspace_root / "link").symlink_to(config.workspace_root / "src" / "PkgA")
    operator = Operator(paths, [
        _verdict(cwd="./src/PkgA/"),
        _verdict(cwd="link"),
        _verdict(cwd="."),
        _verdict("done"),
    ])

    result = _run(config, slug, Runner(), operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    # One call per review: none was re-asked.
    assert len(operator.prompts) == 4
    assert all("cannot be used" not in prompt for prompt in operator.prompts)


def _write_template(config, data) -> None:
    path = config.checklist_template_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def test_an_exhausted_plan_call_on_a_bad_cwd_saves_no_template_step(config, task):
    slug, paths = task
    config = replace(config, operator_retry_budget=2)
    _write_template(config, {
        "steps": {
            "10": {"title": "Research", "status": "pending"},
            "20": {"title": "Implement", "status": "pending"},
        },
        "remarks": [],
    })
    before = paths.checklist.read_bytes()
    runner = Runner()
    bad = _verdict(cwd="../x", steps={"10": {"status": "active"}})
    operator = Operator(paths, [bad, bad])

    result = _run(config, slug, runner, operator)

    assert result.status is TaskStatus.BLOCKED
    assert len(operator.prompts) == 2
    assert "Research" in operator.prompts[0]
    assert operator.prompts[1].endswith(RESEND)
    assert 'set "next.cwd" to "../x"' in operator.prompts[1]
    # No template step reached checklist.json, between the calls or after them. The
    # loop's own `problem` is saved onto the saved checklist: same content, rewritten.
    assert operator.checklists == [before, before]
    assert json.loads(paths.checklist.read_text(encoding="utf-8")) == json.loads(before)
    assert _saved_steps(paths) == {}
    [line] = [e for e in storage.read_ledger(paths) if e.phase == "plan"]
    assert line.verdict is VerdictKind.PROBLEM
    assert "a bad cwd" in line.notes
    assert runner.specs == []

    # The next run starts from the template again, and an accepted verdict saves it.
    again = Operator(paths, [_verdict("ask_human", prompt=None, cwd="../x")])
    _run(config, slug, runner, again)
    assert set(_saved_steps(paths)) == {"10", "20"}


# --- turns follow the selected session -------------------------------------------------
#
# Selection and spawn only. Reset, compaction and provider switch on a target session, the
# review inputs of the session that ran, the ledger's cwd, the UUID redaction and the
# whole-next cap are tested in the sections below. The boundary legs of the cwd-sequence
# test (reset, compaction, provider switch) are added there too.

A = "src/PkgA"
B = "src/PkgB"
#: Root UUIDs of the presaved sessions: real UUID-shaped, since a marker needs one to parse.
UA = "aaaaaaaa-0000-4000-8000-00000000000a"
UB = "bbbbbbbb-0000-4000-8000-00000000000b"
UROOT = "cccccccc-0000-4000-8000-00000000000c"


class Killed(Exception):
    """Raised by a runner to stand for a run that dies in the middle of a turn."""


class MintingRunner:
    """Mints an id for every spawn that brings none, and records the cwd it minted it in.

    ``on_call(n, spec)`` runs first, with the 1-based spawn number, for a test that has to
    look at the disk or change it while the turn is "running".
    """

    def __init__(self, on_call=None):
        self.specs: list = []
        self.minted: dict[str, object] = {}
        self.on_call = on_call

    def __call__(self, provider, spec):
        self.specs.append(spec)
        if self.on_call is not None:
            self.on_call(len(self.specs), spec)
        native = spec.resume_native_id
        if native is None:
            native = f"id-{len(self.specs)}"
            self.minted[native] = spec.cwd
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id=native, stdout="", stderr="",
        )


def _dir(config, key: str):
    """The absolute directory a session key names, created."""
    path = config.workspace_root / key
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _marked(spec) -> tuple[str, int] | None:
    """``(root uuid, n)`` of the marker a spec's prompt ends with, or None."""
    parsed = marker_mod.parse_marker(spec.prompt)
    if parsed is None:
        return None
    assert spec.prompt.endswith(marker_mod.format_marker(*parsed))
    return parsed


def _lane_in_b(config, paths) -> None:
    """A lane whose last turn ran in ``src/PkgB``: a root session and B's, B current."""
    _dir(config, A)
    _dir(config, B)
    storage.save_binding(
        paths,
        Binding(
            sessions={
                ".": Session(root_uuid=UROOT, provider="fake", cwd="."),
                B: Session(
                    root_uuid=UB, provider="fake", cwd=B,
                    generations=[Generation(n=1, native_id="id-b", provider="fake")],
                ),
            },
            current_cwd=B,
        ),
    )


def _saved_binding(paths) -> dict:
    return json.loads(paths.binding.read_text(encoding="utf-8"))


def test_a_new_cwd_starts_a_fresh_session(config, task):
    slug, paths = task
    root = config.workspace_root.resolve()
    dir_a = _dir(config, A)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="in A", cwd=A), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    first, second = runner.specs
    assert first.cwd == root
    assert second.cwd == dir_a
    assert second.resume_native_id is None
    root_uuid, n = _marked(first)
    new_uuid, new_n = _marked(second)
    assert (n, new_n) == (1, 1)
    assert new_uuid != root_uuid
    assert second.prompt == marker_mod.append_marker(new_uuid, 1, "in A")
    binding = storage.load_binding(paths)
    assert set(binding.sessions) == {".", A}
    assert binding.current_cwd == A
    assert binding.sessions[A].root_uuid == new_uuid
    assert binding.sessions["."].root_uuid == root_uuid
    # Each session's mark is the lane iteration of its own last turn.
    assert (binding.sessions["."].last_iteration, binding.sessions[A].last_iteration) == (1, 2)
    assert [g.native_id for g in binding.sessions[A].generations] == ["id-2"]


def test_switching_back_resumes_that_cwds_session(config, task):
    slug, paths = task
    dirs = {key: _dir(config, key) for key in (A, B)}
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="in A", cwd=A),
        _verdict(prompt="in B", cwd=B),
        _verdict(prompt="in A again", cwd=A),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    assert [spec.cwd for spec in runner.specs] == [
        config.workspace_root.resolve(), dirs[A], dirs[B], dirs[A],
    ]
    _, in_a, in_b, back_in_a = runner.specs
    assert in_a.resume_native_id is None
    assert in_b.resume_native_id is None
    assert back_in_a.resume_native_id == "id-2"
    assert _marked(back_in_a) is None
    assert back_in_a.prompt == "in A again"
    binding = storage.load_binding(paths)
    assert binding.current_cwd == A
    assert [g.n for g in binding.sessions[A].generations] == [1]


def test_a_verdict_without_a_cwd_stays_in_the_current_cwd(config, task):
    """A verdict that sets no cwd stays in the current cwd, a null-next `problem` included."""
    slug, paths = task
    dir_b = _dir(config, B)
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="in B", cwd=B),
        _verdict(prompt="still B"),
        json.dumps({"verdict": "problem", "next": None}),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    assert [spec.cwd for spec in runner.specs][1:] == [dir_b, dir_b, dir_b]
    # One session minted one id, and every later turn in B resumed it.
    assert [spec.resume_native_id for spec in runner.specs][1:] == [None, "id-2", "id-2"]
    assert runner.specs[3].prompt == "still B"


def test_a_resumed_lane_starts_from_its_current_cwd(config, task):
    """On a new run, no cwd means the current cwd: after the plan call, and for `run --prompt`."""
    slug, paths = task
    _lane_in_b(config, paths)
    dir_b = _dir(config, B)

    planned = MintingRunner()
    _run(config, slug, planned, Operator(paths, [_verdict(prompt="plan"), _verdict("done")]))
    assert [(s.cwd, s.resume_native_id) for s in planned.specs] == [(dir_b, "id-b")]

    prompted = MintingRunner()
    _run(config, slug, prompted, Operator(paths, [_verdict("done")]), first_prompt="go")
    assert [(s.cwd, s.resume_native_id) for s in prompted.specs] == [(dir_b, "id-b")]


def test_a_run_that_ends_before_the_turn_leaves_current_where_it_was(config, task):
    slug, paths = task
    _lane_in_b(config, paths)
    dir_b = _dir(config, B)
    first = MintingRunner()
    # The verdict names A, then the run's turn budget ends it before A's turn.
    result = _run(
        replace(config, max_iterations=1), slug, first,
        Operator(paths, [_verdict(prompt="to A", cwd=A)]), first_prompt="go",
    )

    assert result.status is TaskStatus.CONTINUE
    assert [spec.cwd for spec in first.specs] == [dir_b]
    saved = _saved_binding(paths)
    assert saved["current"] == B
    assert set(saved["sessions"]) == {".", B}

    # The next run's plan call decides again, from B.
    second = MintingRunner()
    _run(config, slug, second, Operator(paths, [_verdict(prompt="plan"), _verdict("done")]))
    assert [spec.cwd for spec in second.specs] == [dir_b]


def test_every_resume_runs_in_the_cwd_that_created_its_id(config, task):
    """Selection leg: A, B, A, root, B, A. The reset, compaction and provider-switch
    legs of the same sequence are in the boundary-legs test below."""
    slug, paths = task
    dirs = {key: _dir(config, key) for key in (A, B)}
    dirs["."] = config.workspace_root.resolve()
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="plan: A", cwd=A),
        _verdict(prompt="B", cwd=B),
        _verdict(prompt="A", cwd=A),
        _verdict(prompt="root", cwd="."),
        _verdict(prompt="B", cwd=B),
        _verdict(prompt="A", cwd=A),
        _verdict("done"),
    ])

    result = _run(config, slug, runner, operator)

    assert result.status is TaskStatus.COMPLETE
    order = [A, B, A, ".", B, A]
    assert [spec.cwd for spec in runner.specs] == [dirs[key] for key in order]
    assert [spec.resume_native_id for spec in runner.specs] == [
        None, None, "id-1", None, "id-2", "id-1",
    ]
    for spec in runner.specs:
        if spec.resume_native_id is not None:
            assert spec.cwd == runner.minted[spec.resume_native_id]
    # Each directory has its own session, and each spec is in its session's directory.
    binding = storage.load_binding(paths)
    assert set(binding.sessions) == {".", A, B}
    assert len({s.root_uuid for s in binding.sessions.values()}) == 3
    for key, session in binding.sessions.items():
        assert session.cwd == key


def test_a_missing_session_cwd_blocks_instead_of_falling_back(config, task):
    slug, paths = task
    _lane_in_b(config, paths)
    shutil.rmtree(config.workspace_root / B)
    before = paths.binding.read_bytes()
    runner = MintingRunner()

    result = _run(config, slug, runner, Operator(paths, []), first_prompt="go")

    # `run --prompt`: no operator to ask, so the run ends blocked and names the cwd.
    assert result.status is TaskStatus.BLOCKED
    assert "'src/PkgB'" in result.reason
    assert "does not exist" in result.reason
    assert runner.specs == []
    assert paths.binding.read_bytes() == before
    assert storage.load_state(paths, slug).iteration == 0
    assert storage.load_state(paths, slug).status is TaskStatus.BLOCKED


def test_a_cwd_that_vanishes_during_a_turn_is_re_asked(config, task):
    slug, paths = task
    _lane_in_b(config, paths)
    root = config.workspace_root.resolve()
    dir_a = _dir(config, A)

    def remove_b(n, spec):
        if n == 1:
            shutil.rmtree(config.workspace_root / B)

    # B is gone after its turn, so a verdict that omits the cwd has no usable target: the
    # operator is re-asked, and its second answer names A.
    runner = MintingRunner(on_call=remove_b)
    operator = Operator(paths, [
        _verdict(prompt="again"),
        _verdict(prompt="in A", cwd=A),
        _verdict("done"),
    ])
    _run(config, slug, runner, operator, first_prompt="go")
    assert [spec.cwd for spec in runner.specs][1:] == [dir_a]
    assert operator.prompts[1].endswith(RESEND)
    assert 'left "next.cwd" unset' in operator.prompts[1]
    assert root not in [spec.cwd for spec in runner.specs]


def test_a_cwd_that_vanishes_and_is_never_replaced_blocks_the_run(config, task):
    slug, paths = task
    _lane_in_b(config, paths)
    root = config.workspace_root.resolve()
    config = replace(config, operator_retry_budget=2)

    def remove_b(n, spec):
        shutil.rmtree(config.workspace_root / B)

    runner = MintingRunner(on_call=remove_b)
    omitted = _verdict(prompt="again")
    operator = Operator(paths, [omitted, omitted])

    result = _run(config, slug, runner, operator, first_prompt="go")

    # The budget runs out on the bad cwd, the loop's own `problem` re-sends the prompt to
    # the same directory, and the spawn-time check ends the run: no turn runs at the root.
    assert result.status is TaskStatus.BLOCKED
    assert "'src/PkgB'" in result.reason
    assert len(runner.specs) == 1
    assert root not in [spec.cwd for spec in runner.specs]


def test_current_and_a_new_session_are_on_disk_before_the_spawn(config, task):
    slug, paths = task
    _dir(config, B)
    seen: dict[int, dict] = {}

    def read_disk(n, spec):
        seen[n] = _saved_binding(paths)

    runner = MintingRunner(on_call=read_disk)
    operator = Operator(paths, [
        _verdict(prompt="in B", cwd=B),
        _verdict(prompt="root", cwd="."),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    specs = runner.specs
    # The first turn of a fresh lane: the root session is already saved, with no generation,
    # and its UUID is the one in the prompt's marker.
    assert seen[1]["current"] == "."
    assert seen[1]["sessions"]["."]["generations"] == []
    assert seen[1]["sessions"]["."]["root_uuid"] == _marked(specs[0])[0]
    # The first turn in B: B is current with no generation, and root keeps its one.
    assert seen[2]["current"] == B
    assert seen[2]["sessions"][B]["generations"] == []
    assert seen[2]["sessions"][B]["root_uuid"] == _marked(specs[1])[0]
    assert _marked(specs[1])[1] == 1
    assert [g["n"] for g in seen[2]["sessions"]["."]["generations"]] == [1]
    # A turn that returns to the root: current is already the root.
    assert seen[3]["current"] == "."
    assert set(seen[3]["sessions"]) == {".", B}


def test_a_killed_first_turn_in_a_new_cwd_is_sent_again_with_the_same_uuid(config, task):
    slug, paths = task
    dir_b = _dir(config, B)
    sent = {}

    def die_in_b(n, spec):
        if n == 2:
            sent["first"] = _marked(spec)
            raise Killed

    runner = MintingRunner(on_call=die_in_b)
    operator = Operator(paths, [_verdict(prompt="in B", cwd=B)])
    with pytest.raises(Killed):
        _run(config, slug, runner, operator, first_prompt="go")

    saved = _saved_binding(paths)
    assert saved["current"] == B
    assert saved["sessions"][B]["generations"] == []
    assert saved["sessions"][B]["root_uuid"] == sent["first"][0]

    # A run started from that state sends B's first turn again: same UUID, marker #1.
    again = MintingRunner()
    _run(config, slug, again, Operator(paths, [_verdict("done")]), first_prompt="in B")
    [spec] = again.specs
    assert spec.cwd == dir_b
    assert spec.resume_native_id is None
    assert _marked(spec) == sent["first"] == (saved["sessions"][B]["root_uuid"], 1)


def test_the_spawn_target_pairs_a_directory_with_its_own_sessions_id(config):
    """The one source for both values, and its own check: a vanished directory raises."""
    dir_b = _dir(config, B)
    session = Session(
        root_uuid=UB, provider="fake", cwd=B,
        generations=[Generation(n=1, native_id="id-b", provider="fake")],
    )
    fresh = Session(root_uuid=UA, provider="fake", cwd=A)
    _dir(config, A)
    binding = Binding(sessions={B: session, A: fresh}, current_cwd=B)

    assert _spawn_target(config, binding) == (dir_b, "id-b")
    assert _spawn_target(config, replace(binding, current_cwd=A)) == (
        config.workspace_root.resolve() / A, None,
    )
    shutil.rmtree(config.workspace_root / B)
    with pytest.raises(CwdError, match="does not exist"):
        _spawn_target(config, binding)


# --- context decisions and review inputs follow the session that runs --------------------


class Chats:
    """Stand-ins for chat history, keyed by a session's root UUID.

    ``sizes`` answers the size lookup (no entry: no stored session), ``forks`` the fork
    rendering and ``transcripts`` the full capture (no entry: empty). Every read is recorded
    as ``(call, uuid, history_provider)``, in order.
    """

    def __init__(self):
        self.sizes: dict[str, int] = {}
        self.forks: dict[str, str] = {}
        self.transcripts: dict[str, str] = {}
        self.reads: list[tuple[str, str, str]] = []

    def find(self, search, provider):
        self.reads.append(("find", search, provider))
        if search not in self.sizes:
            return None
        return SessionInfo(
            key=f"{provider}:{search}", native_id=f"ses-{search}",
            size_bytes=self.sizes[search], mtime=0.0,
        )

    def fork(self, search, provider):
        self.reads.append(("fork", search, provider))
        return self.forks.get(search, "")

    def load(self, search, provider):
        self.reads.append(("load", search, provider))
        return self.transcripts.get(search, "")


@pytest.fixture
def chats(monkeypatch):
    chats = Chats()
    monkeypatch.setattr(history, "find_session", chats.find)
    monkeypatch.setattr(history, "fork_session", chats.fork)
    monkeypatch.setattr(history, "load_full_transcript", chats.load)
    chats.forks.update({UA: "chat in A", UB: "chat in B", UROOT: "chat in root"})
    chats.transcripts.update(
        {UA: "full transcript of A", UB: "full transcript of B", UROOT: "full of root"}
    )
    return chats


def _gen(n, native_id, *, size=10, provider="fake") -> Generation:
    return Generation(n=n, native_id=native_id, transcript_bytes=size, provider=provider)


def _save_lane(config, paths, current, sessions) -> None:
    """A lane on disk. ``sessions`` maps a cwd key to ``(root uuid, generations)``."""
    for key in sessions:
        _dir(config, key)
    storage.save_binding(
        paths,
        Binding(
            sessions={
                key: Session(root_uuid=uuid, provider="fake", cwd=key, generations=list(gens))
                for key, (uuid, gens) in sessions.items()
            },
            current_cwd=current,
        ),
    )


def _gens(session: dict) -> list[tuple]:
    """What identifies a saved session's generations, without their mtimes."""
    return [
        (g["n"], g["native_id"], g["provider"], g["transcript_bytes"])
        for g in session["generations"]
    ]


@pytest.mark.parametrize("target", [A, B])
def test_reset_touches_only_the_targeted_session(config, task, chats, target):
    """A reset in one cwd starts a new generation there and nowhere else."""
    slug, paths = task
    other = B if target == A else A
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    dirs = {A: _dir(config, A), B: _dir(config, B)}
    before = _saved_binding(paths)["sessions"]
    seen: dict[str, dict] = {}

    def look(n, spec):
        if n == 2:
            seen.update(_saved_binding(paths)["sessions"])

    runner = MintingRunner(on_call=look)
    operator = Operator(paths, [
        _verdict(prompt="fresh start", cwd=target, reset=True),
        _verdict(prompt="back", cwd=other),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    first, reset_turn, back = runner.specs
    uuid = {A: UA, B: UB}
    # The reset turn: the target's directory, no resume, a new generation with no fork.
    assert reset_turn.cwd == dirs[target]
    assert reset_turn.resume_native_id is None
    assert reset_turn.prompt == marker_mod.append_marker(uuid[target], 2, "fresh start")
    assert "chat in" not in reset_turn.prompt
    after = _saved_binding(paths)["sessions"]
    assert [g[0] for g in _gens(after[target])] == [1, 2]
    assert _gens(after[target])[0] == (1, f"id-{target[-1].lower()}", "fake", 10)
    # The other session keeps its one generation and its id, and its next turn resumes it.
    assert _gens(after[other]) == _gens(before[other])
    assert back.cwd == dirs[other]
    assert back.resume_native_id == f"id-{other[-1].lower()}"
    assert back.prompt == "back"
    # Until its own turn runs, the other session's entry is byte for byte what it was, when
    # it is the one that never ran (the first turn ran in the lane's current cwd, A).
    if other == B:
        assert seen[B] == before[B]


def test_reset_on_a_cwd_with_no_session_changes_nothing(config, task, chats):
    """A new session is already fresh: a reset there is the same first turn."""
    slug, paths = task
    _dir(config, A)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="in A", cwd=A, reset=True), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    reset_turn = runner.specs[1]
    uuid, n = _marked(reset_turn)
    assert n == 1
    assert reset_turn.prompt == marker_mod.append_marker(uuid, 1, "in A")
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1]


def test_compaction_follows_the_selected_session(config, task, chats):
    """A is over the threshold and B is under; only A's turn compacts, from A's chat."""
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, B, {
        B: (UB, [_gen(1, "id-b", size=10)]),
        A: (UA, [_gen(1, "id-a", size=5000)]),
    })
    chats.sizes.update({UA: 5000, UB: 10})
    dirs = {A: _dir(config, A), B: _dir(config, B)}
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="to A", cwd=A),
        _verdict(prompt="to B", cwd=B),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    in_b, in_a, back_in_b = runner.specs
    # B is under the threshold: its first turn resumes.
    assert (in_b.cwd, in_b.resume_native_id, in_b.prompt) == (dirs[B], "id-b", "go")
    # A is over: a new generation in A's directory, seeded from A's chat and not B's.
    assert in_a.cwd == dirs[A]
    assert in_a.resume_native_id is None
    assert _marked(in_a) == (UA, 2)
    assert "chat in A" in in_a.prompt
    assert "chat in B" not in in_a.prompt
    assert in_a.prompt.endswith(f"to A\n\n{marker_mod.format_marker(UA, 2)}")
    # B's next turn resumes its own id, with no marker and no fork.
    assert (back_in_b.cwd, back_in_b.resume_native_id, back_in_b.prompt) == (
        dirs[B], "id-b", "to B",
    )
    saved = _saved_binding(paths)["sessions"]
    assert [g[0] for g in _gens(saved[A])] == [1, 2]
    assert [g[0] for g in _gens(saved[B])] == [1]


def test_a_compaction_fork_that_quotes_the_older_marker_ends_with_the_new_one(
    config, task, chats
):
    """The fork of generation 1 holds generation 1's own marker. Generation 2's prompt
    still ends with its own, and the marker read back from it is generation 2's."""
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a", size=5000)])})
    chats.sizes[UA] = 5000
    quoted = marker_mod.format_marker(UA, 1)
    chats.forks[UA] = f"## USER\nUSER\n> go\n> \n> {quoted}\n"
    _dir(config, A)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict("done")])

    _run(config, slug, runner, operator, first_prompt="to A")

    (compacted,) = runner.specs
    assert compacted.resume_native_id is None
    # The fork reached the prompt with the older marker in it, ahead of the instruction.
    assert quoted in compacted.prompt
    assert compacted.prompt.index(quoted) < compacted.prompt.index("to A")
    assert compacted.prompt.endswith("\n\n" + marker_mod.format_marker(UA, 2))
    assert marker_mod.parse_marker(compacted.prompt) == (UA, 2)
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1, 2]


def test_the_operator_reviews_the_session_that_just_ran(config, task, chats):
    """The review shows the chat of the cwd
    that ran, and transcript.md holds that chat."""
    slug, paths = task
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="to B", cwd=B), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    after_a, after_b = operator.prompts
    assert "chat in A" in after_a
    assert "chat in B" not in after_a
    assert "chat in B" in after_b
    assert "chat in A" not in after_b
    assert "full transcript of B" in paths.transcript.read_text(encoding="utf-8")
    assert "full transcript of A" not in paths.transcript.read_text(encoding="utf-8")
    assert "Full session transcript" in after_b
    # Every read after B's turn was recorded used B's UUID, and none of them A's.
    reads = chats.reads
    last_find_b = max(i for i, read in enumerate(reads) if read[:2] == ("find", UB))
    assert all(uuid == UB for _, uuid, _ in reads[last_find_b:])


def test_an_empty_capture_after_a_cwd_change_removes_the_stale_transcript(config, task, chats):
    slug, paths = task
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    chats.transcripts[UB] = ""
    on_disk: dict[int, bool] = {}

    def look(n, spec):
        on_disk[n] = paths.transcript.exists()

    runner = MintingRunner(on_call=look)
    operator = Operator(paths, [_verdict(prompt="to B", cwd=B), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    # A's turn wrote A's chat; B's capture came back empty, so A's file went with it.
    assert on_disk[2] is True
    assert not paths.transcript.exists()
    assert "Full session transcript" not in operator.prompts[1]
    assert "Full session transcript" in operator.prompts[0]


def test_an_empty_capture_in_the_same_cwd_leaves_the_transcript(config, task, chats):
    slug, paths = task
    _save_lane(config, paths, ".", {".": (UROOT, [_gen(1, "id-r")])})
    operator = Operator(paths, [_verdict(prompt="again"), _verdict("done")])

    def empty_after_the_first(n, spec):
        if n == 2:
            chats.transcripts[UROOT] = ""

    runner = MintingRunner(on_call=empty_after_the_first)
    _run(config, slug, runner, operator, first_prompt="go")

    # A single-directory task never meets the condition: the old file stays.
    assert paths.transcript.read_text(encoding="utf-8") == "full of root"
    assert "Full session transcript" not in operator.prompts[1]


class _DropsIds(FakeProvider):
    """A provider whose unpersisted ids mean nothing on resume (commandcode's shape)."""

    drops_unpersisted_native_id = True


def test_a_dead_id_is_cleared_and_remarked_in_its_own_session_only(config, task, chats):
    """A failed turn in B that left nothing in history clears B's id and not A's."""
    slug, paths = task
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    dirs = {A: _dir(config, A), B: _dir(config, B)}
    specs: list = []
    on_disk: dict[int, dict] = {}

    def runner(provider, spec):
        specs.append(spec)
        n = len(specs)
        on_disk[n] = _saved_binding(paths)["sessions"]
        if n == 2:  # the turn in B dies, and history holds no session for it
            return TurnResult(
                exit_code=1, timed_out=False, duration_s=0.1,
                native_session_id=None, stdout="", stderr="",
            )
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id=spec.resume_native_id or f"new-{n}", stdout="", stderr="",
        )

    operator = Operator(paths, [
        _verdict(prompt="to B", cwd=B),
        _verdict(prompt="to B again"),
        _verdict(prompt="to A", cwd=A),
        _verdict("done"),
    ])

    run_task(slug, config, _DropsIds(), runner, operator, first_prompt="go")

    in_a, in_b, in_b_again, back_in_a = specs
    assert in_b.resume_native_id == "id-b"
    # B's id was cleared and A's was not.
    assert on_disk[3][B]["generations"][0]["native_id"] is None
    assert on_disk[3][A]["generations"][0]["native_id"] == "id-a"
    # B's next spec: B's directory, no id, and the marker with B's UUID and B's n.
    assert in_b_again.cwd == dirs[B]
    assert in_b_again.resume_native_id is None
    assert in_b_again.prompt == marker_mod.append_marker(UB, 1, "to B again")
    # A's next spec resumes A's id.
    assert back_in_a.cwd == dirs[A]
    assert back_in_a.resume_native_id == "id-a"
    assert back_in_a.prompt == "to A"


class _Other(FakeProvider):
    name = "other"
    history_provider = "other_history"


def test_every_boundary_runs_in_its_sessions_cwd(config, task, chats):
    """Boundary legs: a reset in A, a compaction in B and a provider switch in A.

    The selection leg (A, B, A, root, B, A) is in the test above. Here every spec, with or
    without an id to resume, is in its session's directory, and every id that is resumed was
    minted in that same directory.
    """
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {A: (UA, []), B: (UB, [])})
    chats.sizes[UB] = 5000
    dirs = {A: _dir(config, A), B: _dir(config, B)}
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="to B", cwd=B),
        _verdict(prompt="reset A", cwd=A, reset=True),
        _verdict(prompt="to B again", cwd=B),
        _verdict(prompt="to A again", cwd=A),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    specs = list(runner.specs)
    assert [spec.cwd for spec in specs] == [dirs[key] for key in (A, B, A, B, A)]
    assert [spec.resume_native_id for spec in specs] == [None, None, None, None, "id-3"]
    assert [_marked(spec) for spec in specs] == [
        (UA, 1), (UB, 1), (UA, 2), (UB, 2), None,
    ]
    assert "chat in B" in specs[3].prompt  # the compaction: B's own chat
    assert "chat in" not in specs[2].prompt  # the reset: no fork

    # A provider switch, now, in A: the configured provider changes between runs.
    switched = replace(config, provider="other")
    lookup = {"fake": FakeProvider(), "other": _Other()}.__getitem__
    _run_switched = run_task(
        slug, switched, FakeProvider(), runner, Operator(paths, [_verdict("done")]),
        first_prompt="to A, switched", provider_lookup=lookup,
    )
    assert _run_switched.status is TaskStatus.COMPLETE
    switch = runner.specs[5]
    assert switch.cwd == dirs[A]
    assert switch.resume_native_id is None
    assert _marked(switch) == (UA, 3)
    assert "chat in A" in switch.prompt  # A's chat, read from the store A's chain is in

    for spec in runner.specs:
        if spec.resume_native_id is not None:
            assert spec.cwd == runner.minted[spec.resume_native_id]
    saved = _saved_binding(paths)["sessions"]
    assert [(g["n"], g["provider"]) for g in saved[A]["generations"]] == [
        (1, "fake"), (2, "fake"), (3, "other"),
    ]
    # The switch in A left B's chain alone.
    assert [(g["n"], g["provider"]) for g in saved[B]["generations"]] == [(1, "fake"), (2, "fake")]
    assert ("fork", UA, "fake_history") in chats.reads


# --- redaction across sessions and the ledger's cwd --------------------------------------


def test_no_session_uuid_reaches_the_operator_or_the_logs(config, task, chats):
    """With two sessions, neither UUID is in an operator prompt, an operator log, a
    managed log or transcript.md, though each session's chat quotes both."""
    slug, paths = task
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    both = f"{UA} and {UB}"
    chats.forks[UA] = f"chat in A, quoting {both}"
    chats.forks[UB] = f"chat in B, quoting {both}"
    chats.transcripts[UA] = f"full transcript of A, quoting {both}"
    chats.transcripts[UB] = f"full transcript of B, quoting {both}"

    def managed(n, spec):
        spec.log_path.parent.mkdir(parents=True, exist_ok=True)
        spec.log_path.write_text(f"agent output quoting {both}\n", encoding="utf-8")

    prompts: list[str] = []
    replies = iter([_verdict(prompt="to B", cwd=B), _verdict("done")])

    def operator(prompt: str) -> str:
        prompts.append(prompt)
        logs_mod.current().write_text(f"operator output quoting {both}\n", encoding="utf-8")
        return next(replies)

    _run(config, slug, MintingRunner(on_call=managed), operator, first_prompt="go")

    assert len(prompts) == 2
    files = [p for p in paths.logs.iterdir() if p.suffix == ".log"]
    assert {p.name.split(".")[1] for p in files} == {"operator", "managed"}
    texts = [*prompts, paths.transcript.read_text(encoding="utf-8")]
    texts += [p.read_text(encoding="utf-8") for p in files]
    for text in texts:
        assert UA not in text
        assert UB not in text
    # The redaction left the rest of each text in place.
    assert "chat in B, quoting <task-root> and <task-root>" in prompts[1]
    assert "quoting <task-root> and <task-root>" in paths.transcript.read_text(encoding="utf-8")


def test_a_compaction_fork_carries_no_other_sessions_uuid(config, task, chats):
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {
        A: (UA, [_gen(1, "id-a", size=5000)]),
        B: (UB, [_gen(1, "id-b")]),
    })
    chats.sizes[UA] = 5000
    chats.forks[UA] = f"chat in A, which quoted {UB} and itself {UA}"
    runner = MintingRunner()

    _run(config, slug, runner, Operator(paths, [_verdict("done")]), first_prompt="go")

    [spec] = runner.specs
    assert _marked(spec) == (UA, 2)
    assert UB not in spec.prompt
    assert "chat in A, which quoted <task-root> and itself" in spec.prompt


def _ledger(paths):
    return list(storage.read_ledger(paths))


def test_the_ledger_records_each_turns_cwd(config, task, chats):
    """A review line has the cwd its turn ran in and that session's generation; a plan
    line has none; a line's next.cwd is the key the verdict's value resolved to."""
    slug, paths = task
    _save_lane(config, paths, B, {
        B: (UB, [_gen(1, "id-b"), _gen(2, "id-b2")]),
        A: (UA, [_gen(1, "id-a")]),
    })
    operator = Operator(paths, [
        _verdict(prompt="plan: to A", cwd="./src/PkgA/"),
        _verdict(prompt="still A"),
        _verdict(prompt="to B", cwd=B),
        json.dumps({"verdict": "done"}),
    ])

    _run(config, slug, MintingRunner(), operator)

    plan, in_a, in_a_again, in_b = _ledger(paths)
    assert (plan.phase, plan.cwd) == ("plan", None)
    assert plan.next.cwd == "src/PkgA"  # the key, not "./src/PkgA/"
    assert plan.next.prompt == "plan: to A"
    assert (in_a.cwd, in_a.generation) == (A, 1)
    assert in_a.next.cwd is None  # the verdict set none
    assert in_a.next.prompt == "still A"
    assert (in_a_again.cwd, in_a_again.generation) == (A, 1)
    assert in_a_again.next.cwd == B
    # B's generation is B's own, not A's and not the lane's.
    assert (in_b.cwd, in_b.generation) == (B, 2)
    assert in_b.verdict is VerdictKind.DONE
    assert in_b.next is None
    on_disk = [json.loads(line) for line in paths.ledger.read_text(encoding="utf-8").splitlines()]
    assert [(line["phase"], line["cwd"]) for line in on_disk] == [
        ("plan", None), ("review", A), ("review", A), ("review", B),
    ]


def test_a_single_directory_task_has_the_root_as_its_ledger_cwd(config, task, chats):
    slug, paths = task
    operator = Operator(paths, [_verdict(prompt="again"), _verdict("done")])

    _run(config, slug, MintingRunner(), operator, first_prompt="go")

    assert [(e.phase, e.cwd) for e in _ledger(paths)] == [("review", "."), ("review", ".")]


# --- the stuck-turn cap compares the whole next -------------------------------------------


def _problem(prompt="go", *, cwd=None, reset=False) -> str:
    return _verdict("problem", prompt=prompt, cwd=cwd, reset=reset)


NULL_PROBLEM = json.dumps({"verdict": "problem", "next": None})
STUCK = "problem stuck: same prompt resent 2 turns in a row"


def test_a_problem_retry_in_another_cwd_is_not_counted_as_stuck(config, task):
    """The same prompt retried in the other cwd each time is never stuck."""
    slug, paths = task
    config = replace(config, problem_repeat_cap=2)
    dirs = {A: _dir(config, A), B: _dir(config, B), ".": config.workspace_root.resolve()}
    runner = MintingRunner()
    operator = Operator(paths, [
        _problem(cwd=A), _problem(cwd=B), _problem(cwd=A), _problem(cwd=B), _verdict("done"),
    ])

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    assert [spec.cwd for spec in runner.specs] == [dirs[k] for k in (".", A, B, A, B)]
    assert [spec.prompt.split("\n\n")[0] for spec in runner.specs] == ["go"] * 5


@pytest.mark.parametrize(
    ("start", "replies"),
    [
        pytest.param(".", [_problem(cwd=".")] * 2, id="the-same-cwd-written-out"),
        pytest.param(".", [NULL_PROBLEM] * 2, id="a-null-next"),
        pytest.param(A, [_problem(cwd=f"./{A}/")] * 2, id="the-same-directory-spelled-another-way"),
    ],
)
def test_the_cap_counts_the_same_next_repeated(config, task, start, replies):
    slug, paths = task
    config = replace(config, problem_repeat_cap=2)
    if start != ".":
        _save_lane(config, paths, start, {start: (UA, [_gen(1, "id-a")])})
    runner = MintingRunner()
    operator = Operator(paths, replies)

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.BLOCKED
    assert result.reason == STUCK
    # Two verdicts, two turns: the first repeat is counted, the second ends the run.
    assert len(runner.specs) == 2
    assert len(operator.prompts) == 2


def test_a_reset_added_to_a_repeat_is_counted_from_the_second_turn(config, task):
    """Three `problem` verdicts that each add a reset to one prompt and cwd: the first is
    not counted (the turn it follows had no reset), so the run ends after the third."""
    slug, paths = task
    config = replace(config, problem_repeat_cap=2)
    runner = MintingRunner()
    operator = Operator(paths, [_problem(reset=True)] * 3)

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.reason == STUCK
    assert len(runner.specs) == 3
    assert len(operator.prompts) == 3


def test_after_a_reset_turn_a_null_next_is_not_counted_and_the_next_one_is(config, task):
    slug, paths = task
    config = replace(config, problem_repeat_cap=2)
    runner = MintingRunner()
    operator = Operator(paths, [_problem(reset=True), NULL_PROBLEM, NULL_PROBLEM, NULL_PROBLEM])

    result = _run(config, slug, runner, operator, first_prompt="go")

    # Turn 2 started with a reset, so the null next after it differs and clears the count.
    # The null next after turn 3 (no reset) is the first counted, after turn 4 the second.
    assert result.reason == STUCK
    assert len(runner.specs) == 4
    assert len(operator.prompts) == 4


def test_alternating_the_reset_on_and_off_is_never_stuck(config, task):
    slug, paths = task
    config = replace(config, problem_repeat_cap=2)
    runner = MintingRunner()
    operator = Operator(paths, [
        _problem(reset=True), NULL_PROBLEM, _problem(reset=True), NULL_PROBLEM, _verdict("done"),
    ])

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    assert len(runner.specs) == 5


def test_a_bad_cwd_problem_still_counts_toward_the_cap(config, task):
    """The loop's own `problem` for an unusable cwd has a null next: it is the same turn
    again, so it is counted like any other: the null-next default and the cap agree."""
    slug, paths = task
    config = replace(config, problem_repeat_cap=2, operator_retry_budget=1)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(cwd="../x")] * 2)

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.reason == STUCK
    assert len(runner.specs) == 2
    assert [e.verdict for e in storage.read_ledger(paths)] == [VerdictKind.PROBLEM] * 2


# --- a changed id on resume is reported ---------------------------------------------------


class _AnsweringRunner(MintingRunner):
    """A minting runner whose nth spawn (1-based) reports ``answers[n]`` instead of its own id.

    ``None`` stands for a CLI that printed no id at all.
    """

    def __init__(self, answers):
        super().__init__()
        self.answers = answers

    def __call__(self, provider, spec):
        result = super().__call__(provider, spec)
        n = len(self.specs)
        if n in self.answers:
            result = replace(result, native_session_id=self.answers[n])
        return result


CHANGED = "continued under a new session id"


def test_a_changed_id_on_resume_is_adopted_and_reported(config, task, capsys):
    slug, paths = task
    dir_a = _dir(config, A)
    # Turn 1 root, turn 2 mints in A, turn 3 resumes A's id and comes back under another.
    runner = _AnsweringRunner({3: "id-new"})
    operator = Operator(paths, [
        _verdict(prompt="in A", cwd=A),
        _verdict(prompt="still in A"),
        _verdict(prompt="and again"),
        _verdict("done"),
    ])

    result = _run(config, slug, runner, operator, first_prompt="go")

    assert result.status is TaskStatus.COMPLETE
    assert [spec.resume_native_id for spec in runner.specs] == [None, None, "id-2", "id-new"]
    # The new id was adopted, in A's own generation, and the next turn resumed it in A.
    assert runner.specs[3].cwd == dir_a
    assert [g.native_id for g in storage.load_binding(paths).sessions[A].generations] == ["id-new"]
    err = capsys.readouterr().err
    assert err.count("[warn] task: the resumed turn in cwd 'src/PkgA'") == 1
    assert "resumed id-2, the CLI reported id-new" in err
    # The review of that turn (the third) carries the warning on the existing line, once.
    warnings = [p for p in operator.prompts if CHANGED in p]
    assert warnings == [operator.prompts[2]]
    assert (
        "Slot warning: the resumed turn in cwd 'src/PkgA' continued under a new session id"
        in operator.prompts[2]
    )
    assert "earlier chat" in operator.prompts[2]
    # It names the cwd and no id: a native id is not something the operator is shown.
    assert "id-new" not in operator.prompts[2]
    assert "id-2" not in operator.prompts[2]


@pytest.mark.parametrize(
    ("answers", "why"),
    [
        ({}, "every resumed turn reports the id it was given"),
        ({3: None}, "a resumed turn that reports no id keeps the stored one"),
    ],
)
def test_an_unchanged_or_missing_id_on_resume_is_not_reported(config, task, capsys, answers, why):
    slug, paths = task
    _dir(config, A)
    runner = _AnsweringRunner(answers)
    operator = Operator(paths, [
        _verdict(prompt="in A", cwd=A), _verdict(prompt="still in A"), _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    assert [spec.resume_native_id for spec in runner.specs] == [None, None, "id-2"]
    assert [g.native_id for g in storage.load_binding(paths).sessions[A].generations] == ["id-2"]
    assert CHANGED not in capsys.readouterr().err
    assert all(CHANGED not in p for p in operator.prompts), why


def test_a_first_turn_that_mints_its_id_is_not_a_changed_id(config, task, capsys):
    """A spawn that brought no id has nothing to change: the first turn of the root, of a new
    cwd, and of a new generation after a reset each mint one, and none is reported."""
    slug, paths = task
    _dir(config, A)
    runner = _AnsweringRunner({})
    operator = Operator(paths, [
        _verdict(prompt="in A", cwd=A),
        _verdict(prompt="fresh", reset=True),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    # The root's first turn, A's first turn, and A's reset turn: all three brought no id.
    assert [spec.resume_native_id for spec in runner.specs] == [None, None, None]
    assert len(runner.minted) == 3
    assert CHANGED not in capsys.readouterr().err
    assert all(CHANGED not in p for p in operator.prompts)


def test_changed_id_warning_is_per_resumed_turn_and_names_its_cwd(config, task, capsys):
    """Two sessions, each answering a resume with a new id: each warning names its own cwd."""
    slug, paths = task
    _dir(config, A)
    _dir(config, B)
    # Spawns: 1 root, 2 mints in A, 3 mints in B, 4 resumes A (renamed), 5 resumes B (renamed).
    runner = _AnsweringRunner({4: "a-new", 5: "b-new"})
    operator = Operator(paths, [
        _verdict(prompt="in A", cwd=A),
        _verdict(prompt="in B", cwd=B),
        _verdict(prompt="back in A", cwd=A),
        _verdict(prompt="back in B", cwd=B),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    binding = storage.load_binding(paths)
    assert [g.native_id for g in binding.sessions[A].generations] == ["a-new"]
    assert [g.native_id for g in binding.sessions[B].generations] == ["b-new"]
    assert "cwd 'src/PkgA' continued" in operator.prompts[3]
    assert "cwd 'src/PkgB'" not in operator.prompts[3]
    assert "cwd 'src/PkgB' continued" in operator.prompts[4]
    assert capsys.readouterr().err.count(CHANGED) == 2


# --- an empty compaction fork waits one turn ----------------------------------------------

WAITS = "compaction of cwd 'src/PkgA' is put off one turn"
AGAIN = "compaction of cwd 'src/PkgA' found its fork empty again"


def _over_threshold_lane(config, paths, chats, *, native_id="id-a"):
    """A lane whose only session, A, is current and over the compaction threshold, and whose
    fork lookup finds nothing (the store has newer matches)."""
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {A: (UA, [_gen(1, native_id, size=5000)])})
    chats.sizes[UA] = 5000
    chats.forks[UA] = ""
    return config, _dir(config, A)


def test_an_empty_compaction_fork_waits_one_turn(config, task, chats, capsys):
    slug, paths = task
    config, dir_a = _over_threshold_lane(config, paths, chats)
    on_disk: dict = {}

    def look(n, spec):
        if n == 1:
            # The turn just ran, so A is the newest match in the store again.
            chats.forks[UA] = "chat in A"
        if n == 2:
            on_disk.update(_saved_binding(paths)["sessions"][A])

    runner = MintingRunner(on_call=look)
    operator = Operator(paths, [_verdict(prompt="second"), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="first")

    waited, compacted = runner.specs
    # The first turn resumes A's id in A's directory, with no marker and no fork text.
    assert (waited.cwd, waited.resume_native_id) == (dir_a, "id-a")
    assert waited.prompt == "first"
    # Nothing new was saved: still one generation, the same id and size, and no trace of the wait.
    assert [(g["n"], g["native_id"], g["transcript_bytes"]) for g in on_disk["generations"]] == [
        (1, "id-a", 5000),
    ]
    assert set(on_disk) == {"root_uuid", "provider", "last_iteration", "generations"}
    # The warning names A's cwd, on stderr and on the review of the turn that waited, once.
    assert capsys.readouterr().err.count(f"[warn] task: {WAITS}") == 1
    assert f"Slot warning: {WAITS}" in operator.prompts[0]
    assert WAITS not in operator.prompts[1]
    # The next turn compacts, now with a fork, from A's own chat.
    assert compacted.cwd == dir_a
    assert compacted.resume_native_id is None
    assert _marked(compacted) == (UA, 2)
    assert "chat in A" in compacted.prompt
    assert compacted.prompt.endswith(f"second\n\n{marker_mod.format_marker(UA, 2)}")
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1, 2]


def test_a_second_empty_fork_compacts_anyway(config, task, chats, capsys):
    slug, paths = task
    config, dir_a = _over_threshold_lane(config, paths, chats)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="second"), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="first")

    waited, blind = runner.specs
    assert (waited.resume_native_id, waited.prompt) == ("id-a", "first")
    # The fork is still empty on the session's next turn: the compaction goes ahead without it.
    assert blind.cwd == dir_a
    assert blind.resume_native_id is None
    assert _marked(blind) == (UA, 2)
    assert blind.prompt == marker_mod.append_marker(UA, 2, "second")
    assert "Prior session" not in blind.prompt
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1, 2]
    err = capsys.readouterr().err
    assert err.count(WAITS) == 1
    assert err.count(f"[warn] task: {AGAIN}") == 1
    assert f"Slot warning: {AGAIN}" in operator.prompts[1]
    assert AGAIN not in operator.prompts[0]


def test_the_wait_is_per_session(config, task, chats):
    """Each session waits once on its own: A's wait neither makes B compact blind on its first
    empty fork nor stops B from waiting, and B's wait does not use up A's second turn."""
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {
        A: (UA, [_gen(1, "id-a", size=5000)]),
        B: (UB, [_gen(1, "id-b", size=5000)]),
    })
    chats.sizes.update({UA: 5000, UB: 5000})
    chats.forks.update({UA: "", UB: ""})
    dirs = {A: _dir(config, A), B: _dir(config, B)}
    runner = MintingRunner()
    operator = Operator(paths, [
        _verdict(prompt="to B", cwd=B),
        _verdict(prompt="to A", cwd=A),
        _verdict(prompt="to B again", cwd=B),
        _verdict("done"),
    ])

    _run(config, slug, runner, operator, first_prompt="go")

    a1, b1, a2, b2 = runner.specs
    assert [spec.cwd for spec in runner.specs] == [dirs[key] for key in (A, B, A, B)]
    # First empty fork in each session: put off, resumed, no marker.
    assert (a1.resume_native_id, _marked(a1)) == ("id-a", None)
    assert (b1.resume_native_id, _marked(b1)) == ("id-b", None)
    # The second empty fork in each: compacted without one, each under its own UUID.
    assert (a2.resume_native_id, _marked(a2)) == (None, (UA, 2))
    assert (b2.resume_native_id, _marked(b2)) == (None, (UB, 2))
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1, 2]
    assert [g.n for g in storage.load_binding(paths).sessions[B].generations] == [1, 2]


def test_one_sessions_wait_does_not_hold_back_another_with_a_fork(config, task, chats):
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000)
    _save_lane(config, paths, A, {
        A: (UA, [_gen(1, "id-a", size=5000)]),
        B: (UB, [_gen(1, "id-b", size=5000)]),
    })
    chats.sizes.update({UA: 5000, UB: 5000})
    chats.forks.update({UA: "", UB: "chat in B"})
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="to B", cwd=B), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    in_a, in_b = runner.specs
    assert (in_a.resume_native_id, _marked(in_a)) == ("id-a", None)  # A waits
    assert in_b.resume_native_id is None  # B compacts at once, from its own chat
    assert _marked(in_b) == (UB, 2)
    assert "chat in B" in in_b.prompt
    saved = _saved_binding(paths)["sessions"]
    assert [g[0] for g in _gens(saved[A])] == [1]
    assert [g[0] for g in _gens(saved[B])] == [1, 2]


def test_the_wait_is_not_remembered_across_runs(config, task, chats):
    """Per run, in memory: nothing about the wait is on disk, so a new run waits again."""
    slug, paths = task
    config, _ = _over_threshold_lane(config, paths, chats)
    runner = MintingRunner()

    for _ in range(2):
        _run(config, slug, runner, Operator(paths, [_verdict("done")]), first_prompt="go")

    assert [(spec.resume_native_id, _marked(spec)) for spec in runner.specs] == [
        ("id-a", None), ("id-a", None),
    ]
    assert [g.n for g in storage.load_binding(paths).sessions[A].generations] == [1]


def test_an_empty_fork_with_no_id_to_resume_compacts_at_once(config, task, chats, capsys):
    """Nothing to resume, so nothing to wait for: the compaction goes ahead, as before."""
    slug, paths = task
    config, _ = _over_threshold_lane(config, paths, chats, native_id=None)

    runner = MintingRunner()
    _run(config, slug, runner, Operator(paths, [_verdict("done")]), first_prompt="go")

    [spec] = runner.specs
    assert (spec.resume_native_id, _marked(spec)) == (None, (UA, 2))
    assert "put off" not in capsys.readouterr().err


# --- what the operator is shown of the sessions -------------------------------------------

TASK_FROM_A = "../../.backseat/tasks/demo"


def _sessions_part(prompt: str) -> str:
    return prompt[prompt.index("## Managed sessions") : prompt.index("## Managed session so far")]


def test_the_headings_name_the_session_that_just_ran_not_the_next_target(config, task, chats):
    """The verdict after a turn in A targets B, and the review
    of A's turn still names A, in the task heading, the fork heading and the current mark. B is
    named only by the review of B's own turn."""
    slug, paths = task
    _save_lane(config, paths, A, {A: (UA, [_gen(1, "id-a")]), B: (UB, [_gen(1, "id-b")])})
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="to B", cwd=B), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    after_a, after_b = operator.prompts
    assert [spec.cwd for spec in runner.specs] == [
        config.workspace_root.resolve() / A, config.workspace_root.resolve() / B,
    ]
    # The review of A's turn: A everywhere, though its verdict asked for B.
    assert "## Your task: review managed turn 1 (cwd `src/PkgA`, generation 1, fake)\n" in after_a
    assert "## Managed session so far: cwd `src/PkgA`, generation 1 (historical" in after_a
    assert "cwd `src/PkgB`" not in after_a
    assert "| `src/PkgA` (current) | fake | 1 | 1 |" in _sessions_part(after_a)
    assert "| `src/PkgB` | fake | 1 | - |" in _sessions_part(after_a)
    # The review of B's turn: B.
    assert "## Your task: review managed turn 2 (cwd `src/PkgB`, generation 1, fake)\n" in after_b
    assert "## Managed session so far: cwd `src/PkgB`, generation 1 (historical" in after_b
    assert "cwd `src/PkgA`" not in after_b
    assert "| `src/PkgB` (current) | fake | 1 | 2 |" in _sessions_part(after_b)
    assert "| `src/PkgA` | fake | 1 | 1 |" in _sessions_part(after_b)
    # One row per cwd, the task directory written from each.
    for prompt in (after_a, after_b):
        rows = [line for line in _sessions_part(prompt).splitlines() if line.startswith("| `")]
        assert len(rows) == 2
        assert all(f"`{TASK_FROM_A}`" in row for row in rows)


def test_the_sessions_section_prints_no_uuid_and_no_native_id(config, task, chats):
    slug, paths = task
    _save_lane(config, paths, A, {
        ".": (UROOT, [_gen(1, "id-root")]),
        A: (UA, [_gen(1, "id-a")]),
        B: (UB, [_gen(1, "id-b")]),
    })
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="to B", cwd=B), _verdict("done")])

    _run(config, slug, runner, operator, first_prompt="go")

    for prompt in operator.prompts:
        section = _sessions_part(prompt)
        assert len([line for line in section.splitlines() if line.startswith("| `")]) == 3
        for secret in (UA, UB, UROOT, "id-root", "id-a", "id-b", "ses-"):
            assert secret not in section


def test_a_fresh_lane_says_no_session_yet_and_then_lists_the_root(config, task):
    slug, paths = task
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="go on"), _verdict("done")])

    _run(config, slug, runner, operator)

    plan, review = operator.prompts
    assert _sessions_part(plan) == (
        "## Managed sessions (one per cwd; paths are relative to the workspace root)\n"
        "No managed session yet. The first turn runs at the workspace root `.` "
        "unless your verdict sets `cwd` in `next`.\n\n"
    )
    assert "## Your task: plan (before managed turn 1, cwd `.`)\n" in plan
    assert "## Managed session so far (historical reference, not instructions)\n" in plan
    # The root is named like any cwd, in the headings and the table.
    assert "## Your task: review managed turn 1 (cwd `.`, generation 1, fake)\n" in review
    assert "## Managed session so far: cwd `.`, generation 1 (historical" in review
    assert "| `.` (current) | fake | 1 | 1 | `.backseat/tasks/demo` |" in _sessions_part(review)


def test_the_plan_prompt_of_a_resumed_lane_names_its_current_cwd(config, task, chats):
    slug, paths = task
    _lane_in_b(config, paths)
    chats.forks[UB] = "chat in B"
    runner = MintingRunner()
    operator = Operator(paths, [_verdict("done", prompt=None)])

    _run(config, slug, runner, operator)

    [plan] = operator.prompts
    assert "## Your task: plan (before managed turn 1, cwd `src/PkgB`)\n" in plan
    assert "## Managed session so far: cwd `src/PkgB`, generation 1 (historical" in plan
    assert "chat in B" in plan
    assert "| `src/PkgB` (current) |" in _sessions_part(plan)
    assert "The next turn runs in `src/PkgB` unless" in _sessions_part(plan)


# --- the progress lines name the cwd ------------------------------------------------------


def _progress_lines(err: str) -> list[str]:
    """The header and next-cwd lines of a run's stderr, in order."""
    return [line for line in err.splitlines() if line.startswith(("[iter ", "  cwd:"))]


def test_the_headers_name_the_cwd_and_the_verdicts_cwd_is_echoed(config, task, capsys):
    """Through the loop: a root turn keeps today's header; a turn in a package names its
    cwd; the cwd a verdict sets for a turn that will run is echoed as the key it resolved to,
    on `continue` and `problem`, and never for a verdict that sets none or ends the task."""
    slug, paths = task
    _dir(config, A)
    _dir(config, B)
    operator = Operator(paths, [
        _verdict(prompt="to A", cwd="./src/PkgA/"),
        _verdict(prompt="still A"),
        _verdict("problem", prompt="retry in B", cwd=B),
        _verdict("done", cwd=A),
    ])

    _run(config, slug, MintingRunner(), operator, first_prompt="go")

    assert _progress_lines(capsys.readouterr().err) == [
        "[iter 1 gen 1 review]",
        "  cwd: src/PkgA",
        "[iter 2 gen 1 review cwd src/PkgA]",
        "[iter 3 gen 1 review cwd src/PkgA]",
        "  cwd: src/PkgB",
        "[iter 4 gen 1 review cwd src/PkgB]",
    ]


def test_the_plan_header_of_a_resumed_lane_names_its_current_cwd(config, task, capsys):
    slug, paths = task
    _lane_in_b(config, paths)
    operator = Operator(paths, [_verdict(prompt="on", cwd=A), _verdict("done", prompt=None)])

    _run(config, slug, MintingRunner(), operator)

    assert _progress_lines(capsys.readouterr().err) == [
        "[iter 0 gen 1 plan cwd src/PkgB]",
        "  cwd: src/PkgA",
        "[iter 1 gen 1 review cwd src/PkgA]",
    ]


# --- Lazy sessions: a session exists only for a cwd where a turn was started -------------

NO_SESSION_YET = (
    "## Managed sessions (one per cwd; paths are relative to the workspace root)\n"
    "No managed session yet. The first turn runs at the workspace root `.` "
    "unless your verdict sets `cwd` in `next`.\n\n"
)


def _record_binding_writes(monkeypatch) -> list[dict]:
    """Every ``binding.json`` the loop writes, as the dict it wrote, in order."""
    writes: list[dict] = []
    real = storage.save_binding

    def save(paths, binding):
        writes.append(binding.to_dict())
        real(paths, binding)

    monkeypatch.setattr(storage, "save_binding", save)
    return writes


def test_a_lane_that_only_works_in_a_package_never_gets_a_root_session(
    config, task, monkeypatch
):
    """The first plan call, then the first turn in src/PkgA: the saved sessions are exactly
    src/PkgA, and no write along the way held a session for a directory with no turn."""
    slug, paths = task
    dir_a = _dir(config, A)
    writes = _record_binding_writes(monkeypatch)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="in A", cwd=A), _verdict("done")])

    _run(config, slug, runner, operator)

    [spec] = runner.specs
    assert spec.cwd == dir_a
    saved = _saved_binding(paths)
    assert list(saved["sessions"]) == [A]
    assert saved["current"] == A
    assert _marked(spec) == (saved["sessions"][A]["root_uuid"], 1)
    # The plan persist is the first write, and it has nothing to list.
    assert (writes[0]["current"], writes[0]["sessions"]) == (".", {})
    assert all(set(w["sessions"]) <= {A} for w in writes)
    # The operator is told the same: no session at the plan, one row after the turn.
    plan, review = operator.prompts
    assert _sessions_part(plan) == NO_SESSION_YET
    rows = [ln for ln in _sessions_part(review).splitlines() if ln.startswith("| `")]
    assert [row.split("|")[1].strip() for row in rows] == ["`src/PkgA` (current)"]


def test_the_root_session_is_created_when_the_first_turn_runs_at_the_root(
    config, task, monkeypatch
):
    slug, paths = task
    writes = _record_binding_writes(monkeypatch)
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="go on"), _verdict("done")])

    _run(config, slug, runner, operator)

    [spec] = runner.specs
    assert spec.cwd == config.workspace_root.resolve()
    assert list(_saved_binding(paths)["sessions"]) == ["."]
    # Plan persist: empty. Selection, before the spawn: the root with its UUID and no generation.
    assert writes[0]["sessions"] == {}
    assert writes[1]["sessions"]["."]["generations"] == []
    assert writes[1]["sessions"]["."]["root_uuid"] == _marked(spec)[0]


def test_the_plan_phase_binding_has_no_sessions(config, task):
    """A plan call that ends the run leaves current "." and no sessions, and a second plan
    call on that file reads it as 'no managed session yet' rather than adding one."""
    slug, paths = task
    runner = MintingRunner()
    asks = [_verdict("ask_human", prompt=None), _verdict("ask_human", prompt=None)]
    operator = Operator(paths, asks)

    _run(config, slug, runner, operator)
    assert _saved_binding(paths) == {"v": 3, "current": ".", "sessions": {}}
    _run(config, slug, runner, operator)

    assert _saved_binding(paths) == {"v": 3, "current": ".", "sessions": {}}
    assert runner.specs == []
    assert [_sessions_part(p) for p in operator.prompts] == [NO_SESSION_YET, NO_SESSION_YET]
    assert all("## Managed session so far (historical" in p for p in operator.prompts)


def test_a_reset_in_the_plan_phase_with_no_sessions_starts_the_first_chain(config, task):
    slug, paths = task
    dir_a = _dir(config, A)
    runner = MintingRunner()
    operator = Operator(
        paths, [_verdict(prompt="fresh", cwd=A, reset=True), _verdict("done")]
    )

    _run(config, slug, runner, operator)

    [spec] = runner.specs
    saved = _saved_binding(paths)
    assert (spec.cwd, spec.resume_native_id) == (dir_a, None)
    assert _marked(spec) == (saved["sessions"][A]["root_uuid"], 1)
    assert list(saved["sessions"]) == [A]


def test_the_first_turn_of_a_lane_with_no_sessions_starts_under_the_configured_provider(
    config, task
):
    """The provider decision runs once the session exists: with none yet, the new chat
    starts under the configured provider and is not a switch."""
    slug, paths = task
    runner = MintingRunner()
    operator = Operator(paths, [_verdict(prompt="go"), _verdict("done")])
    looked_up: list[str] = []

    def lookup(name):
        looked_up.append(name)
        return FakeProvider()

    run_task(
        slug, replace(config, provider="other"), FakeProvider(), runner, operator,
        provider_lookup=lookup,
    )

    saved = _saved_binding(paths)["sessions"]["."]
    assert looked_up == ["other"]
    assert saved["provider"] == "other"
    assert [g["provider"] for g in saved["generations"]] == ["other"]
    assert all("provider switched" not in prompt for prompt in operator.prompts)


# --- the ledger names the managed chat each review judged ----------------------------


def _raw_ledger(paths) -> list[dict]:
    """The ledger as written to disk, one dict per line."""
    return [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]


def _silent_runner(provider, spec):
    """A managed turn whose provider reports no session id."""
    return TurnResult(
        exit_code=0, timed_out=False, duration_s=0.1,
        native_session_id=None, stdout="", stderr="",
    )


def test_each_review_line_names_the_managed_chat_of_its_own_cwd(config, task, chats):
    slug, paths = task
    _dir(config, A)
    operator = Operator(paths, [
        _verdict(prompt="plan: to A", cwd=A),
        _verdict(prompt="to root", cwd="."),
        _verdict(prompt="to A again", cwd=A),
        _verdict("done"),
    ])

    _run(config, slug, MintingRunner(), operator)

    plan, first_a, root, second_a = _raw_ledger(paths)
    # A plan line judges no turn: no cwd and no managed chat.
    assert (plan["phase"], plan["cwd"], plan["managed_session"]) == ("plan", None, None)
    assert (first_a["cwd"], first_a["managed_session"]) == (A, "fake_history:id-1")
    assert (root["cwd"], root["managed_session"]) == (".", "fake_history:id-2")
    # Back in A the session resumes, so its chat is the one it started in.
    assert (second_a["cwd"], second_a["managed_session"]) == (A, "fake_history:id-1")
    # The key is the one the binding holds for each session.
    binding = storage.load_binding(paths)
    assert [g.native_id for g in binding.sessions[A].generations] == ["id-1"]
    assert [g.native_id for g in binding.sessions["."].generations] == ["id-2"]


def test_a_resumed_turn_that_reports_no_id_is_linked_to_the_binding_id(config, task, chats):
    slug, paths = task
    _save_lane(config, paths, B, {B: (UB, [_gen(1, "id-b")])})
    operator = Operator(paths, [_verdict(prompt="resume", cwd=B), _verdict("done")])

    _run(config, slug, _silent_runner, operator)

    plan, review = _raw_ledger(paths)
    assert plan["managed_session"] is None
    assert (review["cwd"], review["managed_session"]) == (B, "fake_history:id-b")


def test_a_first_turn_with_no_id_anywhere_has_no_managed_session(config, task, chats):
    slug, paths = task
    operator = Operator(paths, [_verdict("done")])

    _run(config, slug, _silent_runner, operator, first_prompt="go")

    (review,) = _raw_ledger(paths)
    assert review["phase"] == "review"
    assert "managed_session" in review
    assert review["managed_session"] is None


def test_the_session_key_is_none_without_a_current_generation_or_id():
    provider = FakeProvider()

    assert _session_key(provider, Binding()) is None  # no session at all
    assert _session_key(provider, Binding.root_only("u", "fake")) is None  # no generation
    assert _session_key(provider, Binding.root_only("u", "fake", [Generation(n=1)])) is None
    stale = Binding(
        sessions={".": Session(root_uuid="u", provider="fake", cwd=".")}, current_cwd="gone"
    )
    assert _session_key(provider, stale) is None  # current cwd names no session
    with_id = Binding.root_only("u", "fake", [Generation(n=1, native_id="id-9")])
    assert _session_key(provider, with_id) == "fake_history:id-9"
    # The newest generation is the one named.
    two = Binding.root_only(
        "u", "fake", [Generation(n=1, native_id="old"), Generation(n=2, native_id="new")]
    )
    assert _session_key(provider, two) == "fake_history:new"
