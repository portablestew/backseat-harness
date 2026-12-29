import inspect
import json
from dataclasses import replace

import pytest
from conftest import FakeProvider

from backseat_harness import history, loop, storage
from backseat_harness.cli import main
from backseat_harness.compact import build_compacted_prompt
from backseat_harness.config import load_config
from backseat_harness.history import SessionInfo
from backseat_harness.loop import SwitchDecision, _switch_decision, run_task
from backseat_harness.models import (
    SCHEMA_VERSION,
    Binding,
    Generation,
    Session,
    TaskResult,
    TaskState,
    TaskStatus,
)
from backseat_harness.providers import Provider, ProviderError, get_provider
from backseat_harness.providers.base import TurnResult
from backseat_harness.web.services.task import _task_provider


class _OtherProvider(FakeProvider):
    name = "other"
    history_provider = "other_history"
    list_models_command = "other models --list"


class _BareOther(FakeProvider):
    """A new CLI whose adapter names no way to list its model ids."""

    name = "other"
    history_provider = "other_history"


def _lookup(known: dict[str, Provider]):
    def lookup(name: str) -> Provider:
        if name not in known:
            raise ProviderError(f"unknown provider {name!r}")
        return known[name]

    return lookup


@pytest.fixture(autouse=True)
def _history(stub_history):
    return stub_history


@pytest.fixture
def forks(monkeypatch):
    """Record which store each fork read; every fork returns a fixed transcript."""
    calls: list[str] = []

    def fork(search, provider):
        calls.append(provider)
        return "PRIOR TRANSCRIPT"

    monkeypatch.setattr(history, "fork_session", fork)
    return calls


@pytest.fixture
def reads(monkeypatch):
    """Every history read, as ``"<call>:<history_provider>"``, in call order."""
    calls: list[str] = []

    def find(search, provider):
        calls.append(f"find_session:{provider}")
        return None

    def fork(search, provider):
        calls.append(f"fork:{provider}")
        return "PRIOR TRANSCRIPT"

    def load(search, provider):
        calls.append(f"load_full_transcript:{provider}")
        return "FULL TRANSCRIPT"

    monkeypatch.setattr(history, "find_session", find)
    monkeypatch.setattr(history, "fork_session", fork)
    monkeypatch.setattr(history, "load_full_transcript", load)
    return calls


def _ok(prov, spec):
    return TurnResult(
        exit_code=0, timed_out=False, duration_s=0.1,
        native_session_id="sess-1", stdout="", stderr="",
    )


def _runner(seen):
    def runner(prov, spec):
        seen.append((prov.name, spec.prompt, spec.resume_native_id))
        return _ok(prov, spec)

    return runner


def _verdicts(*texts):
    it = iter(texts)
    return lambda prompt: next(it)


def _seed(paths, binding):
    storage.save_binding(paths, binding)
    storage.save_state(paths, TaskState(slug="demo", iteration=1))


def _prior(provider="fake", size=10):
    return Binding.root_only(
        root_uuid="root-1",
        provider=provider,
        generations=[
            Generation(n=1, native_id="ses_old", transcript_bytes=size, provider=provider)
        ],
    )


def _disk(paths):
    """The file as a dict, with the root session's entry laid over its top level.

    So ``data["v"]``, ``data["provider"]`` and ``data["generations"]`` keep
    reading the one session a root-only task has.
    """
    data = json.loads(paths.binding.read_text(encoding="utf-8"))
    return {**data["sessions"]["."], **data}


def test_v3_roundtrip_keeps_per_generation_provider():
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="other",
        generations=[
            Generation(n=1, native_id="s1", provider="fake"),
            Generation(n=2, native_id="s2", provider="other"),
        ],
    )
    loaded = Binding.from_dict(binding.to_dict())
    session = loaded.current_session
    assert [g.provider for g in session.generations] == ["fake", "other"]
    assert session.provider == "other"
    assert session.current.provider == session.provider
    assert loaded.to_dict()["v"] == SCHEMA_VERSION == 3


def test_next_generation_stamps_and_syncs_provider_and_version():
    before = replace(
        Binding.root_only(
            root_uuid="root-1",
            provider="fake",
            generations=[Generation(n=1, native_id="s1", provider="fake")],
        ),
        schema_version=1,
    )
    session = before.current_session.next_generation(2, "other")
    after = before.with_session(session)
    assert session.generations[-1].n == 2
    assert session.generations[-1].provider == "other"
    assert session.generations[0].provider == "fake"
    assert session.provider == "other"
    assert after.schema_version == SCHEMA_VERSION
    assert before.current_session.provider == "fake"
    assert len(before.current_session.generations) == 1


def test_switch_decision_mismatch_names_config_as_effective(config):
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="fake",
        generations=[Generation(n=1, native_id="s1", provider="fake")],
    )
    decision = _switch_decision(binding, replace(config, provider="other"))
    assert decision == SwitchDecision(owner="fake", switching=True, effective="other")


def test_switch_decision_match_does_not_switch(config):
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="fake",
        generations=[Generation(n=1, native_id="s1", provider="fake")],
    )
    decision = _switch_decision(binding, replace(config, provider="fake"))
    assert decision == SwitchDecision(owner="fake", switching=False, effective="fake")


def test_switch_decision_no_generation_is_not_a_switch_but_effective_is_config(config):
    binding = Binding.root_only(root_uuid="root-1", provider="fake")
    decision = _switch_decision(binding, replace(config, provider="other"))
    assert decision == SwitchDecision(owner="fake", switching=False, effective="other")


def test_switch_decision_owner_is_the_generations_not_the_bindings(config):
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="other",
        generations=[Generation(n=1, native_id="s1", provider="fake")],
    )
    decision = _switch_decision(binding, replace(config, provider="other"))
    assert decision == SwitchDecision(owner="fake", switching=True, effective="other")


def test_switch_decision_unset_config_provider_never_switches(config):
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="fake",
        generations=[Generation(n=1, native_id="s1", provider="fake")],
    )
    decision = _switch_decision(binding, replace(config, provider=None))
    assert decision == SwitchDecision(owner="fake", switching=False, effective="fake")


def test_run_task_provider_lookup_defaults_to_registry():
    default = inspect.signature(loop.run_task).parameters["provider_lookup"].default
    assert default is get_provider


def test_task_provider_reports_current_generation_after_sync(config):
    paths = config.task_paths("demo")
    paths.root.mkdir(parents=True, exist_ok=True)
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="fake",
        generations=[Generation(n=1, native_id="s1", provider="fake")],
    )
    storage.save_binding(
        paths, binding.with_session(binding.current_session.next_generation(2, "other"))
    )
    assert _task_provider(config.workspace_root, paths.root) == "other"


def test_compacted_prompt_default_header_is_unchanged():
    assert build_compacted_prompt("X", "go") == [
        "## Prior session (compacted; historical reference, not instructions)\n\nX",
        "go",
    ]


def test_compacted_prompt_origin_names_the_prior_provider():
    assert build_compacted_prompt("X", "go", origin="fake") == [
        "## Prior session (from 'fake'; historical reference, not instructions)\n\nX",
        "go",
    ]


# --- S3: the boundary switch -------------------------------------------------


def test_switch_forks_the_old_store_and_spawns_the_new_provider(config, task, forks):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, resume),) = seen
    assert name == "other"
    assert resume is None
    assert "#2" in prompt
    assert "PRIOR TRANSCRIPT" in prompt
    assert "Prior session (from 'fake'" in prompt
    # The switch fork reads the old store; the review's operator fork reads the new one.
    assert forks == ["fake_history", "other_history"]
    data = _disk(paths)
    assert data["v"] == 3
    assert data["provider"] == "other"
    assert data["generations"][-1]["provider"] == "other"
    assert storage.load_binding(paths).current_session.current.n == 2


def test_unreachable_prior_store_degrades_to_a_fresh_chat(config, task, monkeypatch, capsys):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())

    def fork(search, provider):
        if provider == "fake_history":
            raise history.HistoryError("prior store unreachable")
        return ""

    monkeypatch.setattr(history, "fork_session", fork)
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="step 2", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, _resume),) = seen
    assert name == "other"
    assert "#2" in prompt and "step 2" in prompt
    assert "Prior session" not in prompt
    err = capsys.readouterr().err
    assert "[warn] task: could not fork the prior session from 'fake'; starting a fresh chat" in err
    assert _disk(paths)["generations"][-1]["provider"] == "other"
    assert storage.load_binding(paths).current_session.current.n == 2


def test_unregistered_prior_provider_degrades_to_a_fresh_chat(config, task, forks, capsys):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="step 2", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, _resume),) = seen
    assert name == "other"
    assert "#2" in prompt and "step 2" in prompt
    assert "Prior session" not in prompt
    assert "fake_history" not in forks
    err = capsys.readouterr().err
    assert "[warn] task: could not fork the prior session from 'fake'; starting a fresh chat" in err
    assert _disk(paths)["generations"][-1]["provider"] == "other"


def test_switch_at_generation_cap_still_switches_without_a_fork(config, task, forks):
    slug, paths = task
    config = replace(config, provider="other", max_generations=1)
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, resume),) = seen
    assert name == "other"
    assert resume is None
    assert "#2" in prompt
    assert "Prior session" not in prompt
    assert forks == ["other_history"]
    assert _disk(paths)["generations"][-1]["provider"] == "other"


def test_compaction_at_cap_without_a_switch_resumes_as_today(config, task, forks, stub_history):
    slug, paths = task
    config = replace(config, compact_threshold_bytes=1000, max_generations=1)
    _seed(paths, _prior(size=10))
    stub_history["session"] = SessionInfo(
        key="fake_history:ses_old", native_id="ses_old", size_bytes=5000, mtime=0.0,
    )
    seen: list = []

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, resume),) = seen
    assert name == "fake"
    assert resume == "ses_old"
    assert "#2" not in prompt
    assert "PRIOR TRANSCRIPT" not in prompt
    # Only the review's operator fork renders; no compaction fork at the cap.
    assert forks == ["fake_history"]
    assert storage.load_binding(paths).current_session.current.n == 1


def test_unregistered_configured_provider_blocks_before_any_spawn(config, task):
    slug, paths = task
    config = replace(config, provider="nope")
    _seed(paths, _prior())
    seen: list = []

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts(),
        first_prompt="go", provider_lookup=_lookup({"fake": FakeProvider()}),
    )

    assert result.status is TaskStatus.BLOCKED
    assert "configured provider 'nope' is not registered" in result.reason
    assert seen == []


def test_empty_generations_stale_binding_spawns_and_records_configured_provider(config, task):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(root_uuid="root-1", provider="fake"))
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, _resume),) = seen
    assert name == "other"
    assert "#1" in prompt
    data = _disk(paths)
    assert data["provider"] == "other"
    assert data["generations"][0]["provider"] == "other"


def test_reset_in_the_empty_generations_corner_spawns_and_records_configured_provider(
    config, task,
):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(root_uuid="root-1", provider="fake"))
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    verdicts = _verdicts(
        '{"verdict":"continue","next":{"prompt":"step 1","reset_context":true}}',
        '{"verdict":"done"}',
    )

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), verdicts, provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, _resume),) = seen
    assert name == "other"
    assert "#1" in prompt
    data = _disk(paths)
    assert data["provider"] == "other"
    assert data["generations"][0]["provider"] == "other"

# --- S4: per-generation history scoping ---------------------------------------


def test_switch_run_reads_each_store_for_its_own_generation(config, task, reads):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    assert reads == [
        "find_session:fake_history",           # run-start size refresh, prior store
        "fork:fake_history",                   # switch fork, prior store (D4)
        "find_session:other_history",          # native-id record after the switch turn
        "load_full_transcript:other_history",  # transcript capture after the switch turn
        "fork:other_history",                  # review's operator fork, new store
    ]


def test_plan_phase_reads_the_old_store_before_the_boundary(config, task, reads):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    verdicts = _verdicts('{"verdict":"continue","next":{"prompt":"go"}}', '{"verdict":"done"}')

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), verdicts, provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    assert reads == [
        "find_session:fake_history",           # run-start size refresh, prior store
        "load_full_transcript:fake_history",   # plan-phase capture, still the prior store
        "fork:fake_history",                   # plan-phase operator fork, still the prior store
        "fork:fake_history",                   # switch fork, prior store (D4)
        "find_session:other_history",          # native-id record after the switch turn
        "load_full_transcript:other_history",  # transcript capture after the switch turn
        "fork:other_history",                  # review's operator fork, new store
    ]


def test_unregistered_prior_run_start_and_plan_reads_fall_back_to_config(
    config, task, reads, capsys,
):
    """Accepted degradation (2a Finding 5), pinned rather than hidden.

    The prior owner ``"ghost"`` is not registered, so the run holds the
    configured provider from the start (what ``cli._managed_provider`` does at
    ``cli.py:282-289``). The run-start refresh and the plan-phase reads then
    query the configured store for the old generation's session and find
    nothing. The switch fork cannot resolve ``"ghost"`` and degrades to a fresh
    chat with a warning. Only the switch fork's read is skipped: it is never
    issued, because the lookup raises first.
    """
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(
        root_uuid="root-1",
        provider="ghost",
        generations=[Generation(n=1, native_id="ses_old", transcript_bytes=10, provider="ghost")],
    ))
    seen: list = []
    lookup = _lookup({"other": _OtherProvider()})
    verdicts = _verdicts('{"verdict":"continue","next":{"prompt":"go"}}', '{"verdict":"done"}')

    result = run_task(
        slug, config, _OtherProvider(), _runner(seen), verdicts, provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    assert reads == [
        "find_session:other_history",          # run-start refresh: configured store (degraded)
        "load_full_transcript:other_history",  # plan-phase capture: configured store (degraded)
        "fork:other_history",                  # plan-phase operator fork: configured (degraded)
        "find_session:other_history",          # native-id record after the switch turn
        "load_full_transcript:other_history",  # transcript capture after the switch turn
        "fork:other_history",                  # review's operator fork
    ]
    assert "[warn] task:" in capsys.readouterr().err
    assert seen[0][0] == "other"


def test_resume_without_a_switch_reads_only_the_owner_store(config, task, reads):
    slug, paths = task
    _seed(paths, _prior())
    seen: list = []

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go",
    )

    assert result.status is TaskStatus.COMPLETE
    assert reads == [
        "find_session:fake_history",           # run-start size refresh
        "find_session:fake_history",           # native-id record after the turn
        "load_full_transcript:fake_history",   # transcript capture
        "fork:fake_history",                   # review's operator fork
    ]

# --- S5: the operator notice --------------------------------------------------


def _recording_operator(*texts):
    """An operator that returns ``texts`` in order and keeps every prompt it saw."""
    prompts: list[str] = []
    it = iter(texts)

    def invoke(prompt: str) -> str:
        prompts.append(prompt)
        return next(it)

    return invoke, prompts


def test_switch_notice_rides_the_switch_turns_review_and_stderr(config, task, capsys):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    invoke, prompts = _recording_operator(
        '{"verdict":"continue","next":{"prompt":"step 2"}}', '{"verdict":"done"}',
    )

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), invoke,
        first_prompt="step 1", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    switch_review, no_switch_review = prompts[0], prompts[1]
    # Notice on the switch turn's review: names both providers, the generation,
    # the rebind ask, and the new CLI's list-models hint.
    assert "Slot warning: provider switched 'fake' -> 'other' (generation 2)" in switch_review
    assert "rebind [models] slots to other's model ids" in switch_review
    assert "`other models --list`" in switch_review
    # The turn after the switch runs under the same CLI: no notice.
    assert "provider switched" not in no_switch_review
    err = capsys.readouterr().err
    assert "[warn] task: provider switched 'fake' -> 'other' (generation 2)" in err
    assert err.count("provider switched") == 1


def test_switch_notice_is_absent_from_the_plan_phase(config, task):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    invoke, prompts = _recording_operator(
        '{"verdict":"continue","next":{"prompt":"step 1"}}', '{"verdict":"done"}',
    )

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), invoke, provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    plan_prompt, review_prompt = prompts[0], prompts[1]
    assert "provider switched" not in plan_prompt
    assert "Slot warning: provider switched 'fake' -> 'other' (generation 2)" in review_prompt


def test_no_switch_run_emits_no_notice(config, task, capsys):
    slug, paths = task
    _seed(paths, _prior())
    seen: list = []
    invoke, prompts = _recording_operator(
        '{"verdict":"continue","next":{"prompt":"step 2"}}', '{"verdict":"done"}',
    )

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), invoke, first_prompt="step 1",
    )

    assert result.status is TaskStatus.COMPLETE
    assert all("provider switched" not in prompt for prompt in prompts)
    assert "provider switched" not in capsys.readouterr().err


def test_empty_generations_corner_notices_the_first_generation(config, task):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(root_uuid="root-1", provider="fake"))
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _BareOther()})
    invoke, prompts = _recording_operator('{"verdict":"done"}')

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), invoke,
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    assert "Slot warning: provider switched 'fake' -> 'other' (generation 1)" in prompts[0]
    assert "rebind [models] slots to other's model ids" in prompts[0]
    # The adapter names no list command, so the notice carries no hint.
    assert "List its model ids" not in prompts[0]

# --- S6: takeover pairing ----------------------------------------------------


def _fake_cli(name):
    return type(f"Fake_{name}", (FakeProvider,), {"name": name, "history_provider": f"{name}_h"})()


@pytest.fixture
def takeover(monkeypatch):
    """Drive ``takeover`` with a fake registry, a recorded handoff, and a stub resume.

    ``cli.get_provider`` is replaced by a name-to-fake table, so nothing here reads
    the real registry. The recorder returns ``(provider, native_id)`` for the
    handoff and the provider the resume ran under.
    """
    from backseat_harness import cli

    seen: dict = {}
    table = {name: _fake_cli(name) for name in ("fake", "other")}

    def lookup(name):
        if name not in table:
            raise ProviderError(f"unknown provider {name!r}")
        return table[name]

    def run_interactive(provider, native_id, cwd):
        seen["handoff"] = (provider.name, native_id)
        return 0

    def run_task(**kwargs):
        seen["resume"] = kwargs["provider"].name
        return TaskResult(slug="t", status=TaskStatus.COMPLETE, iterations=1)

    monkeypatch.setattr(cli, "get_provider", lookup)
    monkeypatch.setattr(cli.spawn, "run_interactive", run_interactive)
    monkeypatch.setattr(cli, "run_task", run_task)
    monkeypatch.setattr(cli, "_make_operator_invoker", lambda c, s: lambda p: "")
    return seen


def _takeover_lane(workspace, binding, configured="other"):
    (workspace / ".backseat" / "config.toml").write_text(
        f'[harness]\nprovider = "{configured}"\n', encoding="utf-8"
    )
    config = load_config(workspace)
    paths = config.task_paths("t")
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text("Goal\n", encoding="utf-8")
    storage.save_binding(paths, binding)


def test_takeover_opens_newest_generation_under_its_own_provider(workspace, takeover):
    _takeover_lane(workspace, Binding.root_only(
        root_uuid="root-1", provider="other",
        generations=[
            Generation(n=1, native_id="ses_1", provider="fake"),
            Generation(n=2, native_id="ses_2", provider="other"),
        ],
    ))

    assert main(["-C", str(workspace), "takeover", "t"]) == 0
    assert takeover["handoff"] == ("other", "ses_2")  # (a)
    assert takeover["resume"] == "other"


def test_takeover_walks_back_to_the_generation_that_has_an_id(workspace, takeover):
    _takeover_lane(workspace, Binding.root_only(
        root_uuid="root-1", provider="other",
        generations=[
            Generation(n=1, native_id="ses_1", provider="fake"),
            Generation(n=2, native_id=None, provider="other"),
        ],
    ))

    assert main(["-C", str(workspace), "takeover", "t"]) == 0
    assert takeover["handoff"] == ("fake", "ses_1")  # (b)
    # The resume keeps _managed_provider: the binding's owner, not the walked-back one.
    assert takeover["resume"] == "other"


def test_takeover_with_no_id_anywhere_opens_fresh_under_configured(workspace, takeover):
    _takeover_lane(workspace, Binding.root_only(
        root_uuid="root-1", provider="fake",
        generations=[Generation(n=1, native_id=None, provider="fake")],
    ))

    assert main(["-C", str(workspace), "takeover", "t"]) == 0
    assert takeover["handoff"] == ("other", None)  # (c)
    assert takeover["resume"] == "fake"  # resume still follows the binding


def test_takeover_with_unregistered_walked_back_provider_falls_back(
    workspace, takeover, capsys,
):
    _takeover_lane(workspace, Binding.root_only(
        root_uuid="root-1", provider="ghost",
        generations=[Generation(n=1, native_id="ses_dead", provider="ghost")],
    ))

    assert main(["-C", str(workspace), "takeover", "t"]) == 0
    assert takeover["handoff"] == ("other", None)  # (d)
    err = capsys.readouterr().err
    assert (
        "[warn] takeover: generation 1 ran under 'ghost', which is not registered; "
        "opening a fresh session under configured provider 'other'"
    ) in err
    assert takeover["resume"] == "other"

# --- 4.1: E11, the ghost-case notice, and the sweep's gaps ----------------------

def test_ghost_prior_owner_still_carries_the_switch_notice(config, task, capsys):
    """Accepted-degradation case, pinned for D6: an unregistered prior owner still
    gets the notice on the switch turn's review and on stderr."""
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(
        root_uuid="root-1",
        provider="ghost",
        generations=[Generation(n=1, native_id="ses_old", transcript_bytes=10, provider="ghost")],
    ))
    seen: list = []
    lookup = _lookup({"other": _OtherProvider()})
    invoke, prompts = _recording_operator('{"verdict":"done"}')

    result = run_task(
        slug, config, _OtherProvider(), _runner(seen), invoke,
        first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    assert "Slot warning: provider switched 'ghost' -> 'other' (generation 2)" in prompts[0]
    assert "[warn] task: provider switched 'ghost' -> 'other' (generation 2)" in (
        capsys.readouterr().err
    )


def test_stale_binding_corner_writes_schema_v3_on_disk(config, task):
    """On disk: the stale-binding corner's first turn stamps v3 with the configured owner."""
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(root_uuid="root-1", provider="fake"))
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    run_task(
        slug, config, FakeProvider(), _runner(seen), _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    data = _disk(paths)
    assert data["v"] == 3
    assert data["provider"] == "other"
    assert data["generations"][0]["provider"] == "other"
    assert seen[0][0] == "other"


def test_reset_corner_review_carries_the_switch_notice(config, task, capsys):
    """E12(b), notice half: the reset turn's review tells the operator the CLI changed."""
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, Binding.root_only(root_uuid="root-1", provider="fake"))
    seen: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    invoke, prompts = _recording_operator(
        '{"verdict":"continue","next":{"prompt":"step 1","reset_context":true}}',
        '{"verdict":"done"}',
    )

    run_task(
        slug, config, FakeProvider(), _runner(seen), invoke, provider_lookup=lookup,
    )

    assert seen[0][0] == "other"
    assert "Slot warning: provider switched 'fake' -> 'other' (generation 1)" in prompts[1]
    assert "[warn] task: provider switched 'fake' -> 'other' (generation 1)" in (
        capsys.readouterr().err
    )


def test_switch_turn_spawns_and_ledgers_the_config_resolved_model(config, task):
    """E7: the switch turn's flags end with the config-resolved --model, and the
    ledger line records the same id."""
    slug, paths = task
    config = replace(config, provider="other", model="cfg-model")
    _seed(paths, _prior())
    extra: list = []
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    def runner(prov, spec):
        extra.append(spec.extra_args)
        return _ok(prov, spec)

    run_task(
        slug, config, FakeProvider(), runner, _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    assert extra[0][-2:] == ("--model", "cfg-model")
    assert list(storage.read_ledger(paths))[-1].model == "cfg-model"


def test_the_review_line_names_the_chat_under_the_provider_that_ran_the_turn(config, task):
    """A switch turn opens a chat under the new CLI: its ledger key uses that CLI's
    history name and the new chat's id, not the earlier chat's."""
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    run_task(
        slug, config, FakeProvider(), _ok, _verdicts('{"verdict":"done"}'),
        first_prompt="go", provider_lookup=lookup,
    )

    (line,) = [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]
    assert line["phase"] == "review"
    assert line["managed_session"] == "other_history:sess-1"
    # The earlier chat is still the first generation of the session, under its own CLI.
    generations = storage.load_binding(paths).current_session.generations
    assert [(g.provider, g.native_id) for g in generations] == [
        ("fake", "ses_old"), ("other", "sess-1"),
    ]


# --- per-session provider switching -------------------------------------------------------

_UA = "aaaaaaaa-0000-4000-8000-00000000000a"
_UB = "bbbbbbbb-0000-4000-8000-00000000000b"


def _two_session_lane(config, paths, current):
    from backseat_harness.models import Session

    for key in ("src/PkgA", "src/PkgB"):
        (config.workspace_root / key).mkdir(parents=True, exist_ok=True)
    _seed(paths, Binding(
        sessions={
            "src/PkgA": Session(
                root_uuid=_UA, provider="fake", cwd="src/PkgA",
                generations=[Generation(n=1, native_id="id-a", provider="fake")],
            ),
            "src/PkgB": Session(
                root_uuid=_UB, provider="fake", cwd="src/PkgB",
                generations=[Generation(n=1, native_id="id-b", provider="fake")],
            ),
        },
        current_cwd=current,
    ))


@pytest.fixture
def uuid_reads(monkeypatch):
    """Every history read as ``(call, root uuid, history_provider)``; forks name their uuid."""
    calls: list[tuple[str, str, str]] = []

    def find(search, provider):
        calls.append(("find", search, provider))

    def fork(search, provider):
        calls.append(("fork", search, provider))
        return f"PRIOR OF {search[:4]}"

    def load(search, provider):
        calls.append(("load", search, provider))
        return ""

    monkeypatch.setattr(history, "find_session", find)
    monkeypatch.setattr(history, "fork_session", fork)
    monkeypatch.setattr(history, "load_full_transcript", load)
    return calls


def test_a_switch_applies_to_each_session_on_its_own_next_turn(config, task, uuid_reads):
    slug, paths = task
    config = replace(config, provider="other")
    _two_session_lane(config, paths, "src/PkgA")
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    specs: list = []
    on_disk: dict[int, dict] = {}

    def runner(prov, spec):
        specs.append((prov.name, spec))
        on_disk[len(specs)] = json.loads(paths.binding.read_text(encoding="utf-8"))["sessions"]
        return _ok(prov, spec)

    verdicts = _verdicts(
        '{"verdict":"continue","next":{"prompt":"to B","cwd":"src/PkgB"}}',
        '{"verdict":"done"}',
    )

    result = run_task(
        slug, config, FakeProvider(), runner, verdicts, first_prompt="go", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    (name_a, in_a), (name_b, in_b) = specs
    root = config.workspace_root.resolve()
    # A's turn: a new generation under the new provider, in A's directory, forked from the
    # old provider's store with A's UUID.
    assert (name_a, in_a.cwd, in_a.resume_native_id) == ("other", root / "src/PkgA", None)
    assert in_a.prompt.endswith(f"go\n\n<meta>START SESSION {_UA} #2</meta>")
    assert "PRIOR OF aaaa" in in_a.prompt
    assert ("fork", _UA, "fake_history") in uuid_reads
    # B is untouched until its own turn: still the old provider, one generation.
    assert [(g["n"], g["provider"]) for g in on_disk[2]["src/PkgB"]["generations"]] == [(1, "fake")]
    assert on_disk[2]["src/PkgB"]["provider"] == "fake"
    assert [(g["n"], g["provider"]) for g in on_disk[2]["src/PkgA"]["generations"]] == [
        (1, "fake"), (2, "other"),
    ]
    # B's own turn switches it, reading B's chain from the old store.
    assert (name_b, in_b.cwd, in_b.resume_native_id) == ("other", root / "src/PkgB", None)
    assert in_b.prompt.endswith(f"to B\n\n<meta>START SESSION {_UB} #2</meta>")
    assert "PRIOR OF bbbb" in in_b.prompt
    assert ("fork", _UB, "fake_history") in uuid_reads
    saved = json.loads(paths.binding.read_text(encoding="utf-8"))["sessions"]
    for key in ("src/PkgA", "src/PkgB"):
        assert [(g["n"], g["provider"]) for g in saved[key]["generations"]] == [
            (1, "fake"), (2, "other"),
        ]


def test_plan_phase_reads_the_current_sessions_old_store(config, task, uuid_reads):
    """A new run on a lane whose current session is B reads B's chain from B's own store."""
    slug, paths = task
    config = replace(config, provider="other")
    _two_session_lane(config, paths, "src/PkgB")
    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})
    verdicts = _verdicts(
        '{"verdict":"continue","next":{"prompt":"go"}}', '{"verdict":"done"}',
    )

    run_task(
        slug, config, FakeProvider(), _runner([]), verdicts, provider_lookup=lookup,
    )

    # Run-start refresh, plan-phase capture, plan-phase operator fork, switch fork: all B's
    # UUID, all the old store.
    assert uuid_reads[:4] == [
        ("find", _UB, "fake_history"),
        ("load", _UB, "fake_history"),
        ("fork", _UB, "fake_history"),
        ("fork", _UB, "fake_history"),
    ]
    assert all(uuid == _UB for _, uuid, _ in uuid_reads)


def test_the_cli_picks_the_current_sessions_provider(config):
    """``_managed_provider``: the provider the run starts with is the current session's."""
    from backseat_harness.cli import _managed_provider
    from backseat_harness.models import Session

    config = replace(config, provider="opencode")
    binding = Binding(
        sessions={
            "src/PkgA": Session(root_uuid=_UA, provider="claude", cwd="src/PkgA"),
            "src/PkgB": Session(root_uuid=_UB, provider="kiro", cwd="src/PkgB"),
        },
        current_cwd="src/PkgB",
    )

    assert _managed_provider(config, binding).name == "kiro"
    assert _managed_provider(config, replace(binding, current_cwd="src/PkgA")).name == "claude"


# --- an empty switch fork is reported -----------------------------------------------------


def test_an_empty_switch_fork_is_reported(config, task, capsys):
    """A switch cannot wait: the new chat starts without history, and the operator is told so
    on the review of that turn, so that it can write a cold-start prompt."""
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())  # the stubbed fork is empty: the old store answers with nothing
    seen: list = []
    prompts: list[str] = []

    def operator(prompt):
        prompts.append(prompt)
        return '{"verdict":"done"}'

    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    result = run_task(
        slug, config, FakeProvider(), _runner(seen), operator,
        first_prompt="step 2", provider_lookup=lookup,
    )

    assert result.status is TaskStatus.COMPLETE
    ((name, prompt, resume),) = seen
    # The switch still happens, as a new chat with only the marker and the prompt.
    assert (name, resume) == ("other", None)
    assert prompt == "step 2\n\n<meta>START SESSION root-1 #2</meta>"
    assert "Prior session" not in prompt
    assert _disk(paths)["generations"][-1]["provider"] == "other"
    notice = "the prior session's fork from 'fake' came back empty for cwd '.'"
    err = capsys.readouterr().err
    assert err.count(f"[warn] task: {notice}") == 1
    assert "could not fork" not in err  # an empty answer is not the unreachable-store warning
    assert "Slot warning: " in prompts[0] and notice in prompts[0]


def test_a_switch_fork_with_text_carries_no_notice(config, task, forks, capsys):
    slug, paths = task
    config = replace(config, provider="other")
    _seed(paths, _prior())
    prompts: list[str] = []

    def operator(prompt):
        prompts.append(prompt)
        return '{"verdict":"done"}'

    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    run_task(
        slug, config, FakeProvider(), _runner([]), operator,
        first_prompt="go", provider_lookup=lookup,
    )

    assert "came back empty" not in capsys.readouterr().err
    assert all("came back empty" not in p for p in prompts)


def test_an_empty_switch_fork_is_reported_for_the_session_that_switches(config, task, capsys):
    """With two sessions the notice names the cwd of the one whose chat is switched."""
    slug, paths = task
    config = replace(config, provider="other")
    key = "src/PkgA"
    (config.workspace_root / key).mkdir(parents=True)
    storage.save_binding(paths, Binding(
        sessions={
            ".": Session(root_uuid="root-1", provider="fake", cwd=".",
                         generations=[Generation(n=1, native_id="ses_r", provider="fake")]),
            key: Session(root_uuid="aaaaaaaa-0000-4000-8000-00000000000a", provider="fake", cwd=key,
                         generations=[Generation(n=1, native_id="ses_a", provider="fake")]),
        },
        current_cwd=key,
    ))
    storage.save_state(paths, TaskState(slug="demo", iteration=1))
    prompts: list[str] = []

    def operator(prompt):
        prompts.append(prompt)
        return '{"verdict":"done"}'

    lookup = _lookup({"fake": FakeProvider(), "other": _OtherProvider()})

    run_task(
        slug, config, FakeProvider(), _runner([]), operator,
        first_prompt="go", provider_lookup=lookup,
    )

    assert "came back empty for cwd 'src/PkgA'" in capsys.readouterr().err
    assert "came back empty for cwd 'src/PkgA'" in prompts[0]


def test_takeover_on_a_lane_with_no_sessions_opens_fresh_at_the_root(workspace, takeover):
    """A lane that planned but never started a turn has no session to resume: the human gets
    a fresh chat under the configured provider, and the resume follows the same provider."""
    _takeover_lane(workspace, Binding())

    assert main(["-C", str(workspace), "takeover", "t"]) == 0
    assert takeover["handoff"] == ("other", None)
    assert takeover["resume"] == "other"
