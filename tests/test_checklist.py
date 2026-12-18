"""Checklist merge protocol: additive, whitelisted, free-status, no deletes."""

import json
import os
import warnings

import pytest

from backseat_harness.checklist import (
    STEP_FIELDS,
    Checklist,
    TemplateError,
    all_done,
    load_template,
    merge_update,
    parse_template,
    save_checklist,
)


def test_upsert_new_step():
    result = merge_update(Checklist(), {"steps": {"s1": {"title": "First", "status": "active"}}})
    assert result.steps["s1"]["title"] == "First"
    assert result.steps["s1"]["status"] == "active"


def test_unknown_fields_dropped():
    result = merge_update(Checklist(), {"steps": {"s1": {"status": "pending", "danger": "x"}}})
    assert "danger" not in result.steps["s1"]


def test_model_slot_survives_merge_and_roundtrip(tmp_path):
    delta = {"steps": {"s1": {"title": "Probe", "status": "active", "model": "thinker"}}}
    result = merge_update(Checklist(), delta)
    assert result.steps["s1"]["model"] == "thinker"
    # Round-trips through the on-disk JSON form unmolested.
    path = tmp_path / "checklist.json"
    save_checklist(path, result)
    assert json.loads(path.read_text(encoding="utf-8"))["steps"]["s1"]["model"] == "thinker"
    reloaded = Checklist.from_dict(json.loads(path.read_text(encoding="utf-8")))
    assert reloaded.steps["s1"]["model"] == "thinker"


def test_model_null_and_non_string_stripped():
    # nulls are stripped like every other field (deletes are forbidden, so a
    # slot is re-pointed, never removed); the value is loop-owned pass-through,
    # so a non-string is merged verbatim like any other whitelisted field.
    base = merge_update(Checklist(), {"steps": {"s1": {"model": "thinker", "status": "active"}}})
    result = merge_update(base, {"steps": {"s1": {"model": None}}})
    assert result.steps["s1"]["model"] == "thinker"  # null did not clear the slot
    result2 = merge_update(Checklist(), {"steps": {"s1": {"model": 7}}})
    assert result2.steps["s1"]["model"] == 7  # no semantics here; loop validates
    # Same rule for other fields: a null does not delete an existing value.
    base = merge_update(Checklist(), {"steps": {"s1": {"status": "active", "notes": "keep"}}})
    result3 = merge_update(base, {"steps": {"s1": {"notes": None, "status": "done"}}})
    assert result3.steps["s1"]["notes"] == "keep"  # null did not delete
    assert result3.steps["s1"]["status"] == "done"


# --- artifacts: whitelist + ordered union-append (docs 2-plan §A 3a) ------------


def test_artifacts_survive_the_whitelist_and_roundtrip(tmp_path):
    """DoD 1: the field is admitted by STEP_FIELDS, and the list survives the
    on-disk JSON form through save/load."""
    delta = {
        "steps": {
            "s1": {
                "title": "Probe",
                "status": "active",
                "artifacts": ["docs/1-research.md"],
            }
        }
    }
    result = merge_update(Checklist(), delta)
    assert result.steps["s1"]["artifacts"] == ["docs/1-research.md"]

    path = tmp_path / "checklist.json"
    save_checklist(path, result)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["steps"]["s1"]["artifacts"] == ["docs/1-research.md"]
    reloaded = Checklist.from_dict(on_disk)
    assert reloaded.steps["s1"]["artifacts"] == ["docs/1-research.md"]


def test_second_verdict_appends_artifacts_and_never_erases():
    """S1 is load-bearing: the operator can never see the stored list (the
    prompt omits artifacts), so replace would silently drop a closed step's
    artifacts. A later verdict appends; it can never erase."""
    first = merge_update(
        Checklist(), {"steps": {"s1": {"status": "done", "artifacts": ["a.md"]}}}
    )
    second = merge_update(
        first, {"steps": {"s1": {"status": "done", "artifacts": ["b.md"]}}}
    )
    assert second.steps["s1"]["artifacts"] == ["a.md", "b.md"]

    # Duplicates (from either verdict) dedupe by exact string, order preserved.
    third = merge_update(
        second, {"steps": {"s1": {"artifacts": ["b.md", "a.md", "c.md"]}}}
    )
    assert third.steps["s1"]["artifacts"] == ["a.md", "b.md", "c.md"]


def test_artifacts_keep_non_empty_strings_only():
    """Liberal entries: no path-shape or existence check, but element types
    other than non-empty strings are dropped from the incoming list."""
    result = merge_update(
        Checklist(),
        {"steps": {"s1": {"artifacts": ["ok.md", "", None, 3, "ok.md", "https://x/y"]}}},
    )
    assert result.steps["s1"]["artifacts"] == ["ok.md", "https://x/y"]


def test_artifacts_null_empty_and_non_list_never_touch_existing():
    base = merge_update(
        Checklist(), {"steps": {"s1": {"status": "active", "artifacts": ["a.md"]}}}
    )

    def artifacts_after(delta):
        return merge_update(base, {"steps": {"s1": delta}}).steps["s1"]["artifacts"]

    # null is stripped before the merge, so it never deletes (Known facts).
    assert artifacts_after({"artifacts": None}) == ["a.md"]
    # An empty list appends nothing.
    assert artifacts_after({"artifacts": []}) == ["a.md"]
    # A non-list incoming value is a no-op, whatever its shape.
    for junk in ("a.md", {"x": 1}, 7):
        assert artifacts_after({"artifacts": junk}) == ["a.md"]
    # A delta that resends the step without artifacts leaves the list alone.
    assert artifacts_after({"status": "done"}) == ["a.md"]


def test_artifacts_noop_resend_does_not_bump_updated_at():
    """Resending the same list is not a change, so the harness stamp survives."""
    created = merge_update(
        Checklist(),
        {"steps": {"s1": {"status": "active", "artifacts": ["a.md"]}}},
        now=100.0,
    )
    resent = merge_update(created, {"steps": {"s1": {"artifacts": ["a.md"]}}}, now=200.0)
    assert resent.steps["s1"]["updated_at"] == 100.0


def test_unrelated_delta_adds_no_empty_artifacts_key():
    """A step that never carried artifacts gains no empty key from a delta
    that does not mention artifacts."""
    result = merge_update(Checklist(), {"steps": {"s2": {"status": "active"}}})
    assert "artifacts" not in result.steps["s2"]


def test_non_list_existing_artifacts_coerce_to_empty():
    """A hand-edited non-list shape is not a list to union with; the plan
    coerces it to [] rather than crashing on it."""
    base = Checklist(steps={"s1": {"status": "active", "artifacts": "a.md"}})
    result = merge_update(base, {"steps": {"s1": {"artifacts": ["b.md"]}}})
    assert result.steps["s1"]["artifacts"] == ["b.md"]


def test_artifacts_merge_does_not_mutate_the_input_list():
    base = Checklist(steps={"s1": {"status": "active", "artifacts": ["a.md"]}})
    merge_update(base, {"steps": {"s1": {"artifacts": ["b.md"]}}})
    assert base.steps["s1"]["artifacts"] == ["a.md"]


def test_artifacts_never_gate_completion():
    """DoD 8: nothing gates on artifacts -- junk lists leave all_done alone,
    and neither the merge nor completion emits any warning about them."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        merged = merge_update(
            Checklist(),
            {"steps": {"s1": {"status": "done", "artifacts": ["not a path", ""]}}},
        )
        assert all_done(merged)
        assert all_done(Checklist(steps={"s1": {"status": "done"}}))
    assert not caught


def test_invalid_status_ignored():
    base = merge_update(Checklist(), {"steps": {"s1": {"status": "done"}}})
    result = merge_update(base, {"steps": {"s1": {"status": "banana"}}})
    assert result.steps["s1"]["status"] == "done"


def test_remarks_append():
    base = merge_update(Checklist(), {"remarks": ["a"]})
    result = merge_update(base, {"remarks": ["b"]})
    assert result.remarks == ["a", "b"]


def test_merge_does_not_mutate_input():
    base = Checklist(steps={"s1": {"status": "active"}})
    merge_update(base, {"steps": {"s1": {"status": "done"}}})
    assert base.steps["s1"]["status"] == "active"


def test_updated_at_is_stamped_when_a_step_changes():
    created = merge_update(
        Checklist(), {"steps": {"s1": {"title": "Probe", "status": "active"}}}, now=100.0
    )
    assert created.steps["s1"]["updated_at"] == 100.0

    # A no-op resend is not a change, so the stamp survives.
    unchanged = merge_update(
        created, {"steps": {"s1": {"title": "Probe", "status": "active"}}}, now=200.0
    )
    assert unchanged.steps["s1"]["updated_at"] == 100.0

    changed = merge_update(unchanged, {"steps": {"s1": {"status": "done"}}}, now=300.0)
    assert changed.steps["s1"]["updated_at"] == 300.0


def test_updated_at_is_harness_owned():
    created = merge_update(
        Checklist(), {"steps": {"s1": {"title": "Probe", "updated_at": 1.0}}}, now=100.0
    )
    assert created.steps["s1"]["updated_at"] == 100.0

    # A delta that only carries the harness-owned field changes nothing.
    touched = merge_update(created, {"steps": {"s1": {"updated_at": 999.0}}}, now=200.0)
    assert touched.steps["s1"]["updated_at"] == 100.0


def test_all_done():
    assert not all_done(Checklist())  # empty is not done
    assert not all_done(Checklist(steps={"s1": {"status": "active"}}))
    assert all_done(Checklist(steps={"s1": {"status": "done"}, "s2": {"status": "done"}}))


@pytest.mark.parametrize(
    "before, after",
    [
        (None, "cancelled"),  # cancelled is a valid status
        ("done", "pending"),  # no forward-only ordering: the operator may move a step back
        ("cancelled", "active"),  # ...and a declined step can be revived
    ],
)
def test_status_transitions_are_free(before, after):
    if before is None:
        base = Checklist()
    else:
        base = merge_update(Checklist(), {"steps": {"s1": {"status": before}}})
    result = merge_update(base, {"steps": {"s1": {"status": after}}})
    assert result.steps["s1"]["status"] == after


def test_cancelled_satisfies_the_completion_gate():
    """The owner declining a step settles it; it is not outstanding work."""
    done_and_cancelled = {"s1": {"status": "done"}, "s2": {"status": "cancelled"}}
    assert all_done(Checklist(steps=done_and_cancelled))
    # A lane whose every step was declined is finished; the answer is "don't build it".
    assert all_done(Checklist(steps={"s1": {"status": "cancelled"}}))
    # But one still-open step keeps it open, cancelled or not.
    for open_status in ("active", "pending"):
        steps = {"s1": {"status": "cancelled"}, "s2": {"status": open_status}}
        assert not all_done(Checklist(steps=steps))


def test_save_checklist_is_atomic_and_retries_a_contended_swap(tmp_path, monkeypatch):
    """The checklist rides the same door as state/binding: no torn file, no
    crashed run on a losing replace race."""
    from backseat_harness import storage

    real_replace = os.replace
    calls = []

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            raise PermissionError(5, "Access is denied", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(storage.os, "replace", flaky)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    path = tmp_path / "checklist.json"
    result = merge_update(Checklist(), {"steps": {"s1": {"title": "First", "status": "active"}}})
    save_checklist(path, result)

    assert len(calls) == 2
    assert Checklist.from_dict(json.loads(path.read_text(encoding="utf-8"))).steps
    # The failed attempt's temp file is cleaned up rather than stranded.
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_checklist_never_leaves_a_half_written_file(tmp_path, monkeypatch):
    """A write that fails outright must leave the previous checklist intact --
    ``load_checklist`` parses unconditionally, so a truncated tail would raise."""
    from backseat_harness import storage

    path = tmp_path / "checklist.json"
    save_checklist(path, merge_update(Checklist(), {"steps": {"s1": {"status": "active"}}}))
    before = path.read_text(encoding="utf-8")

    def boom(src, dst):
        raise PermissionError(5, "Access is denied", str(dst))

    monkeypatch.setattr(storage.os, "replace", boom)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    with pytest.raises(PermissionError):
        save_checklist(path, merge_update(Checklist(), {"steps": {"s2": {"status": "done"}}}))

    assert path.read_text(encoding="utf-8") == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_checklist_keeps_non_ascii_unescaped(tmp_path):
    """``ensure_ascii=False`` survives the switch: the operator writes titles and
    remarks that are not ASCII, and they stay readable on disk."""
    path = tmp_path / "checklist.json"
    delta = {"steps": {"s1": {"title": "café — naïve", "status": "active"}}}
    save_checklist(path, merge_update(Checklist(), delta))

    assert "café — naïve" in path.read_text(encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))["steps"]["s1"]["title"] == "café — naïve"


# --- the workspace checklist template ---------------------------------------------

NOW = 1234.5


def _write_template(tmp_path, content):
    path = tmp_path / "checklist-template.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_text(text, encoding="utf-8")
    return path


def test_template_is_normalised_like_an_operator_update(tmp_path):
    template = {
        "steps": {
            "s1": {
                "title": "Write the probe",
                "status": "blocked",
                "notes": "waits on the fixture",
                "evidence": "none yet",
                "model": "thinker",
                "artifacts": ["probe.md", "notes/plan.md", "probe.md", "", 7],
                "updated_at": 1.0,
                "danger": "dropped",
            },
            "s2": {"title": "Ship", "status": "weird", "notes": None, "extra": 1},
        },
        "remarks": ["first", "second"],
    }
    path = _write_template(tmp_path, template)

    loaded = load_template(path, now=NOW)

    assert loaded is not None
    # Every per-step field the checklist knows survives, the harness clock is
    # stamped over the file's own updated_at, and the unknown field is gone.
    assert set(loaded.steps["s1"]) == STEP_FIELDS
    assert loaded.steps["s1"] == {
        "title": "Write the probe",
        "status": "blocked",
        "notes": "waits on the fixture",
        "evidence": "none yet",
        "model": "thinker",
        "artifacts": ["probe.md", "notes/plan.md"],
        "updated_at": NOW,
    }
    # An invalid status is pending and a null field is dropped, silently.
    assert loaded.steps["s2"] == {"title": "Ship", "status": "pending", "updated_at": NOW}
    assert loaded.remarks == ["first", "second"]
    # The same result as handing the template to merge_update as an operator update.
    assert loaded == merge_update(Checklist(), template, now=NOW)


@pytest.mark.parametrize(
    "template, why",
    [
        ([], "top-level list"),
        ("a string", "top-level string"),
        ({"steps": []}, "steps as a list"),
        ({"steps": "s1"}, "steps as a string"),
        ({"steps": {"s1": "Write it"}}, "a step that is a string"),
        ({"steps": {"s1": ["title"]}}, "a step that is a list"),
        ({"steps": {"s1": None}}, "a step that is null"),
        ({"steps": {"": {"title": "x"}}}, "an empty step id"),
        ({"remarks": 3}, "remarks as an int"),
        ({"remarks": "note"}, "remarks as a string"),
        ({"steps": {"s1": {"status": ["done"]}}}, "a status merge_update cannot take (list)"),
        ({"steps": {"s1": {"status": {"a": 1}}}}, "a status merge_update cannot take (object)"),
    ],
    ids=lambda value: value if isinstance(value, str) and len(value) > 12 else None,
)
def test_malformed_templates_raise_template_error(tmp_path, template, why):
    path = _write_template(tmp_path, template)

    with pytest.raises(TemplateError) as raised:
        load_template(path, now=NOW)

    assert str(path) in str(raised.value), why
    with pytest.raises(TemplateError):
        parse_template(template, now=NOW)


def test_a_string_status_that_is_not_a_status_is_pending_not_malformed():
    result = parse_template({"steps": {"s1": {"title": "x", "status": "weird"}}}, now=NOW)

    assert result.steps["s1"]["status"] == "pending"


def test_null_steps_and_remarks_count_as_absent():
    assert parse_template({"steps": None, "remarks": None}, now=NOW) == Checklist()


def test_missing_template_is_none_and_empty_steps_is_inert(tmp_path):
    assert load_template(tmp_path / "no-such-template.json") is None

    for inert in ({"steps": {}}, {}, {"steps": {}, "remarks": []}):
        path = _write_template(tmp_path, inert)
        assert load_template(path, now=NOW) == Checklist()

    only_remarks = _write_template(tmp_path, {"remarks": ["a note"]})
    assert load_template(only_remarks, now=NOW) == Checklist(remarks=["a note"])


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "",
        "   \n",
        b"\xff\xfe not utf-8 \x80",
        "[" * 1_000_000,
        '{"steps": {}} trailing',
    ],
    ids=["invalid-json", "empty-file", "blank-file", "not-utf8", "nested-1m", "trailing-text"],
)
def test_template_loader_wraps_every_failure(tmp_path, capsys, content):
    path = _write_template(tmp_path, content)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(TemplateError) as raised:
            load_template(path, now=NOW)

    assert str(path) in str(raised.value)
    # The loader prints nothing: warning is the caller's job.
    assert capsys.readouterr() == ("", "")


def test_a_template_path_that_is_a_directory_is_a_template_error(tmp_path):
    path = tmp_path / "checklist-template.json"
    path.mkdir()

    with pytest.raises(TemplateError):
        load_template(path)


def test_an_unreadable_template_is_a_template_error(tmp_path, monkeypatch):
    path = _write_template(tmp_path, {"steps": {}})

    def denied(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(type(path), "read_text", denied)

    with pytest.raises(TemplateError) as raised:
        load_template(path)

    assert "PermissionError" in str(raised.value)


def test_config_exposes_the_workspace_template_path(tmp_path):
    from backseat_harness.config import Config

    config = Config(workspace_root=tmp_path)

    assert config.checklist_template_path == tmp_path / ".backseat" / "checklist-template.json"
