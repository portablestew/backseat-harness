import json
import os
from pathlib import Path

import pytest

from backseat_harness import storage
from backseat_harness.models import (
    Binding,
    BindingFormatError,
    Generation,
    LedgerEntry,
    Next,
    Session,
    TaskState,
    VerdictKind,
)


def test_state_roundtrip(config):
    paths = config.task_paths("t1")
    state = TaskState(slug="t1", iteration=5)
    storage.save_state(paths, state)
    loaded = storage.load_state(paths, "t1")
    assert loaded.iteration == 5
    assert loaded.slug == "t1"


def test_state_json_has_no_generation(config):
    paths = config.task_paths("t1")
    storage.save_state(paths, TaskState(slug="t1", iteration=5))
    assert "generation" not in json.loads(paths.state.read_text(encoding="utf-8"))

    # A state.json an older version wrote still loads, and a rewrite drops the key.
    paths.state.write_text(
        json.dumps({"v": 2, "slug": "t1", "iteration": 6, "generation": 7}), encoding="utf-8"
    )
    loaded = storage.load_state(paths, "t1")
    assert loaded.iteration == 6
    storage.save_state(paths, loaded)
    assert "generation" not in json.loads(paths.state.read_text(encoding="utf-8"))


def test_binding_roundtrip(config):
    paths = config.task_paths("t1")
    binding = Binding.root_only(
        root_uuid="root-1",
        provider="fake",
        generations=[Generation(n=1, native_id="s1", transcript_bytes=42)],
    )
    storage.save_binding(paths, binding)
    loaded = storage.load_binding(paths)
    assert loaded.current_session.root_uuid == "root-1"
    assert loaded.current_session.current.native_id == "s1"
    assert loaded.current_session.current.transcript_bytes == 42


def test_binding_v3_round_trips_sessions_and_current(config):
    paths = config.task_paths("t1")
    binding = Binding(
        sessions={
            ".": Session(
                root_uuid="root-1",
                provider="fake",
                generations=[Generation(n=1, native_id="s1", transcript_bytes=42, provider="fake")],
            ),
            "src/PkgA": Session(root_uuid="root-2", provider="fake", cwd="src/PkgA"),
        },
        current_cwd="src/PkgA",
    )

    storage.save_binding(paths, binding)

    data = json.loads(paths.binding.read_text(encoding="utf-8"))
    assert data["v"] == 3
    assert data["current"] == "src/PkgA"
    assert list(data["sessions"]) == [".", "src/PkgA"]
    assert data["sessions"]["."]["root_uuid"] == "root-1"
    assert data["sessions"]["."]["generations"][0]["native_id"] == "s1"
    assert data["sessions"]["src/PkgA"]["generations"] == []
    assert storage.load_binding(paths) == binding


_V2_BINDING = {
    "v": 2,
    "root_uuid": "root-1",
    "provider": "fake",
    "generations": [
        {"n": 1, "native_id": "ses_old", "transcript_bytes": 10, "mtime": 0.0, "provider": "fake"}
    ],
}
_V1_BINDING = {
    "v": 1,
    "root_uuid": "root-1",
    "provider": "fake",
    "generations": [{"n": 1, "native_id": "ses_old", "transcript_bytes": 10, "mtime": 0.0}],
}


@pytest.mark.parametrize(
    "content",
    [
        _V2_BINDING,
        _V1_BINDING,
        [_V2_BINDING],
        {},
        {"v": 2, "current": ".", "sessions": {}},
    ],
    ids=["v2", "v1", "list", "empty-object", "v2-with-sessions-map"],
)
def test_old_format_binding_is_a_clear_error(config, content):
    paths = config.task_paths("t1")
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.binding.write_text(json.dumps(content), encoding="utf-8")

    with pytest.raises(BindingFormatError) as raised:
        storage.load_binding(paths)
    with pytest.raises(BindingFormatError):
        Binding.from_dict(content)

    message = str(raised.value)
    assert "older format" in message
    assert "previous" in message
    assert not isinstance(raised.value, KeyError)


def test_ledger_append_only(config):
    paths = config.task_paths("t1")
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=1, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=1.0,
        ),
    )
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=2, generation=1, verdict=VerdictKind.DONE,
            exit_code=0, timed_out=False, duration_s=2.0,
        ),
    )
    entries = list(storage.read_ledger(paths))
    assert len(entries) == 2
    assert entries[0].iteration == 1
    assert entries[1].verdict is VerdictKind.DONE


def test_ledger_records_next_prompt(config):
    paths = config.task_paths("t1")
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=1, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=1.0,
            notes="planned", next=Next(prompt="research the router"),
        ),
    )
    (entry,) = list(storage.read_ledger(paths))
    assert entry.next.prompt == "research the router"
    # Terminal entries carry no prompt; the field round-trips as None.
    assert LedgerEntry.from_dict(
        LedgerEntry(
            iteration=2, generation=1, verdict=VerdictKind.DONE,
            exit_code=0, timed_out=False, duration_s=0.0,
        ).to_dict()
    ).next is None


def test_a_ledger_line_carries_the_next_object(config):
    paths = config.task_paths("t1")
    queued = Next(prompt="p", cwd="src/PkgA", reset_context=True)
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=1, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=1.0, next=queued,
        ),
    )
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=2, generation=1, verdict=VerdictKind.DONE,
            exit_code=0, timed_out=False, duration_s=1.0,
        ),
    )

    rows = [json.loads(line) for line in paths.ledger.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["next"] == {"prompt": "p", "cwd": "src/PkgA", "reset_context": True}
    assert rows[1]["next"] is None
    for row in rows:
        assert "next_prompt" not in row and "reset_context" not in row
    first, last = list(storage.read_ledger(paths))
    assert first.next == queued
    assert last.next is None


def test_a_flat_ledger_line_loads_with_no_next(config):
    paths = config.task_paths("t1")
    paths.ledger.parent.mkdir(parents=True, exist_ok=True)
    paths.ledger.write_text(
        '{"at": 1790664771.0, "phase": "review", "model": null, "iteration": 3, '
        '"generation": 1, "verdict": "continue", "exit_code": 0, "timed_out": false, '
        '"duration_s": 1.0, "notes": "old", "next_prompt": "step 2", '
        '"owner_brief": null, "reset_context": true}\n',
        encoding="utf-8",
    )

    (entry,) = list(storage.read_ledger(paths))

    assert entry.iteration == 3
    assert entry.next is None  # the flat keys are not read
    written = entry.to_dict()
    assert written["next"] is None
    assert "next_prompt" not in written and "reset_context" not in written


def test_load_missing_returns_defaults(config):
    paths = config.task_paths("missing")
    assert storage.load_binding(paths) is None
    state = storage.load_state(paths, "missing")
    assert state.iteration == 0


def test_ledger_entry_carries_a_readable_timestamp(config):
    """Every entry gets `at` (epoch, for sorting) and `at_local` (for a human)."""
    import datetime
    import json

    paths = config.task_paths("t1")
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=1, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=1.0, at=1_750_000_000.0,
        ),
    )
    row = json.loads(paths.ledger.read_text(encoding="utf-8").splitlines()[0])
    assert row["at"] == 1_750_000_000.0
    assert "at_local" in row
    # Derived from `at`, local time with an offset, second resolution.
    local = datetime.datetime.fromisoformat(row["at_local"])
    assert local.utcoffset() is not None
    assert abs(local.timestamp() - 1_750_000_000.0) < 1.0
    assert len(row["at_local"]) == len("2025-06-15T09:46:40-07:00")


def test_ledger_reads_back_without_the_derived_field(config):
    """`at_local` is write-only: a row written before it existed still loads."""
    paths = config.task_paths("t1")
    paths.ledger.parent.mkdir(parents=True, exist_ok=True)
    paths.ledger.write_text(
        '{"at": 1750000000.0, "iteration": 1, "generation": 1, '
        '"verdict": "continue", "exit_code": 0, "timed_out": false, '
        '"duration_s": 1.0}\n',
        encoding="utf-8",
    )
    entries = list(storage.read_ledger(paths))
    assert [e.iteration for e in entries] == [1]


@pytest.mark.parametrize(
    "absent_field, line",
    [
        # `model` and `owner_brief` are absent from every line written before
        # each existed; those lines must keep loading, as null.
        (
            "model",
            '{"at": 1790664771.0685432, "at_local": "2026-09-29T10:00:00-07:00", '
            '"phase": "plan", "iteration": 0, "generation": 1, '
            '"verdict": "continue", "exit_code": 0, "timed_out": false, '
            '"duration_s": 0.0, "notes": "planned", '
            '"next": {"prompt": "step 1", "cwd": null, "reset_context": false}, '
            '"owner_brief": null}',
        ),
        (
            "owner_brief",
            '{"at": 1790664771.0685432, "at_local": "2026-09-29T10:00:00-07:00", '
            '"phase": "plan", "model": null, "iteration": 0, "generation": 1, '
            '"verdict": "continue", "exit_code": 0, "timed_out": false, '
            '"duration_s": 0.0, "notes": "planned", '
            '"next": {"prompt": "step 1", "cwd": null, "reset_context": false}}',
        ),
    ],
)
def test_ledger_reads_back_a_line_written_before_a_field_existed(config, absent_field, line):
    paths = config.task_paths("t1")
    paths.ledger.parent.mkdir(parents=True, exist_ok=True)
    paths.ledger.write_text(line + "\n", encoding="utf-8")
    (entry,) = list(storage.read_ledger(paths))
    assert getattr(entry, absent_field) is None
    assert entry.phase == "plan"
    assert entry.next.prompt == "step 1"
    # Round-tripping the old line back out writes the field as null.
    assert entry.to_dict()[absent_field] is None


def test_ledger_round_trips_owner_brief(config):
    """The run's brief lands on the plan line; the field round-trips."""
    paths = config.task_paths("t1")
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=0, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=0.0,
            phase="plan", owner_brief="Keep the shared budget.",
        ),
    )
    (entry,) = list(storage.read_ledger(paths))
    assert entry.owner_brief == "Keep the shared budget."
    assert entry.to_dict()["owner_brief"] == "Keep the shared budget."



def test_atomic_write_retries_a_contended_replace(config, monkeypatch, capsys):
    """WinError 5 on the swap is a losing race, not a verdict: wait it out."""
    real_replace = os.replace
    calls = []

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            raise PermissionError(5, "Access is denied", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(storage.os, "replace", flaky)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    paths = config.task_paths("t1")
    storage.save_state(paths, TaskState(slug="t1", iteration=7))

    assert len(calls) == 2
    assert storage.load_state(paths, "t1").iteration == 7
    assert "retrying" in capsys.readouterr().err


def test_atomic_write_gives_up_and_reraises(config, monkeypatch, capsys):
    """Exhausting the attempts reports the failure; it never swallows it."""
    monkeypatch.setattr(
        storage.os,
        "replace",
        lambda src, dst: (_ for _ in ()).throw(PermissionError(5, "denied", str(dst))),
    )
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    paths = config.task_paths("t1")
    with pytest.raises(PermissionError):
        storage.save_state(paths, TaskState(slug="t1", iteration=7))

    assert not paths.state.exists()
    assert list(paths.root.glob("*.tmp")) == []


def test_atomic_write_leaves_no_temp_file_behind(config, monkeypatch):
    """Each attempt cleans up its own temp file, so a retry cannot strand one."""
    real_replace = os.replace
    seen = []

    def flaky(src, dst):
        seen.append(src)
        if len(seen) == 1:
            raise PermissionError(5, "denied", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(storage.os, "replace", flaky)
    monkeypatch.setattr(storage.time, "sleep", lambda _s: None)

    paths = config.task_paths("t1")
    storage.save_state(paths, TaskState(slug="t1", iteration=1))

    assert not Path(seen[0]).exists()
    assert list(paths.root.glob("*.tmp")) == []


def test_run_request_roundtrip(config):
    paths = config.task_paths("t1")
    storage.save_run_request(paths, "fix x", 123.5)
    assert storage.load_run_request(paths) == {"v": 1, "started_at": 123.5, "brief": "fix x"}
    storage.clear_run_request(paths)
    assert storage.load_run_request(paths) is None
    assert not paths.run_request.exists()


def test_unreadable_run_request_loads_as_none(config):
    paths = config.task_paths("t1")
    paths.root.mkdir(parents=True)
    paths.run_request.write_text("{not json", encoding="utf-8")
    assert storage.load_run_request(paths) is None
    paths.run_request.write_text("[1, 2]", encoding="utf-8")
    assert storage.load_run_request(paths) is None


def test_clear_run_request_without_a_journal_is_a_no_op(config):
    storage.clear_run_request(config.task_paths("t1"))


# --- owner remarks: the steer command's append-only channel ---


def test_owner_remarks_append_and_read_back_oldest_first(config):
    paths = config.task_paths("t1")
    storage.append_owner_remark(paths, "Keep the shared budget.", at=1_750_000_000.0)
    storage.append_owner_remark(paths, "Now split it.", at=1_750_000_060.0)
    assert storage.read_owner_remarks(paths) == [
        "Keep the shared budget.",
        "Now split it.",
    ]


def test_owner_remarks_missing_file_reads_empty(config):
    assert storage.read_owner_remarks(config.task_paths("missing")) == []


def test_owner_remarks_multiline_text_stays_one_jsonl_line(config):
    import json

    paths = config.task_paths("t1")
    storage.append_owner_remark(paths, "line one\nline two", at=1_750_000_000.0)
    lines = paths.owner_remarks.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["text"] == "line one\nline two"
    assert storage.read_owner_remarks(paths) == ["line one\nline two"]


def test_owner_remarks_record_a_readable_timestamp(config):
    import datetime
    import json

    paths = config.task_paths("t1")
    storage.append_owner_remark(paths, "hi", at=1_750_000_000.0)
    row = json.loads(paths.owner_remarks.read_text(encoding="utf-8").splitlines()[0])
    assert row["at"] == 1_750_000_000.0
    local = datetime.datetime.fromisoformat(row["at_local"])
    assert local.utcoffset() is not None
    assert abs(local.timestamp() - 1_750_000_000.0) < 1.0


def test_owner_remarks_skip_lines_that_do_not_parse(config):
    """One bad record must not take down the reader (operator prompt, task page)."""
    paths = config.task_paths("t1")
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.owner_remarks.write_text(
        '{"at": 1.0, "text": "kept"}\n{not json}\n["not", "an", "object"]\n',
        encoding="utf-8",
    )
    assert storage.read_owner_remarks(paths) == ["kept"]


def test_a_ledger_line_carries_its_cwd_and_an_old_line_has_none(config):
    paths = config.task_paths("t1")
    paths.root.mkdir(parents=True, exist_ok=True)
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=2, generation=3, verdict=VerdictKind.CONTINUE, exit_code=0,
            timed_out=False, duration_s=1.0, cwd="src/PkgA",
            next=Next(prompt="go", cwd="src/PkgA"),
        ),
    )
    old = {
        "iteration": 1, "generation": 1, "verdict": "continue", "exit_code": 0,
        "timed_out": False, "duration_s": 0.5, "next": None,
    }
    with paths.ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(old) + "\n")

    written, before = storage.read_ledger(paths)

    assert json.loads(paths.ledger.read_text(encoding="utf-8").splitlines()[0])["cwd"] == "src/PkgA"
    assert (written.cwd, written.next.cwd) == ("src/PkgA", "src/PkgA")
    # A line written before the field existed loads, with no cwd.
    assert before.cwd is None


# --- steps_changed, operator_session and managed_session ---------------------------


def test_ledger_round_trips_steps_and_chats(config):
    paths = config.task_paths("t1")
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=2, generation=1, verdict=VerdictKind.CONTINUE,
            exit_code=0, timed_out=False, duration_s=1.0, cwd=".",
            steps_changed=("3-ledger", "4-session"),
            operator_session="kiro_ide_v2:sess_op", managed_session="kiro_ide_v2:sess_mg",
        ),
    )

    (raw,) = [json.loads(x) for x in paths.ledger.read_text(encoding="utf-8").splitlines()]
    assert raw["steps_changed"] == ["3-ledger", "4-session"]
    assert raw["operator_session"] == "kiro_ide_v2:sess_op"
    assert raw["managed_session"] == "kiro_ide_v2:sess_mg"
    (entry,) = list(storage.read_ledger(paths))
    assert entry.steps_changed == ("3-ledger", "4-session")
    assert entry.operator_session == "kiro_ide_v2:sess_op"
    assert entry.managed_session == "kiro_ide_v2:sess_mg"


def test_a_line_written_before_the_three_fields_loads_with_none_of_them(config):
    """An old line, as the harness wrote it before ``cwd`` too: it loads, and a
    rewrite of it writes the new keys empty rather than inventing values."""
    paths = config.task_paths("t1")
    paths.ledger.parent.mkdir(parents=True, exist_ok=True)
    paths.ledger.write_text(
        '{"at": 1790664771.0, "at_local": "2026-09-29T10:00:00-07:00", "phase": "review", '
        '"model": null, "iteration": 3, "generation": 1, "verdict": "continue", '
        '"exit_code": 0, "timed_out": false, "duration_s": 1.0, "notes": "old", '
        '"next_prompt": "step 2", "owner_brief": null, "reset_context": false}\n',
        encoding="utf-8",
    )

    (entry,) = list(storage.read_ledger(paths))

    assert entry.steps_changed == ()
    assert entry.operator_session is None
    assert entry.managed_session is None
    written = entry.to_dict()
    assert written["steps_changed"] == []
    assert written["operator_session"] is None
    assert written["managed_session"] is None


@pytest.mark.parametrize(
    "value",
    ["x", 5, [1, None], ["ok", 2], {"a": 1}, None],
    ids=["string", "number", "non-strings", "mixed", "object", "null"],
)
def test_an_unreadable_steps_changed_reads_as_none_recorded(value):
    line = {"iteration": 1, "verdict": "continue", "steps_changed": value}

    assert LedgerEntry.from_dict(line).steps_changed == ()


def test_an_empty_chat_key_reads_as_none():
    line = {"iteration": 1, "verdict": "continue", "operator_session": "", "managed_session": ""}

    entry = LedgerEntry.from_dict(line)

    assert entry.operator_session is None
    assert entry.managed_session is None


# --- read_ledger_lenient: the task page's read of a ledger it must not fail on ---------


def _ledger_text(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_lenient_ledger_read_skips_every_kind_of_bad_line_and_keeps_the_rest(config):
    paths = config.task_paths("t1")
    paths.ledger.parent.mkdir(parents=True, exist_ok=True)
    good = json.dumps({"iteration": 1, "verdict": "continue", "cwd": "."})
    later = json.dumps({"iteration": 2, "verdict": "done", "cwd": "src/A"})
    paths.ledger.write_text(
        _ledger_text(
            good,
            "{not json at all",  # garbage
            "[1, 2, 3]",  # JSON, but an array
            json.dumps({"iteration": 9}),  # no verdict
            json.dumps({"iteration": 9, "verdict": "no-such-verdict"}),
            "",  # blank
            later,
        ),
        encoding="utf-8",
    )

    entries = storage.read_ledger_lenient(paths)

    assert [(e.iteration, e.verdict, e.cwd) for e in entries] == [
        (1, VerdictKind.CONTINUE, "."),
        (2, VerdictKind.DONE, "src/A"),
    ]
    # The loop's own reader still refuses the same file.
    with pytest.raises(ValueError):
        list(storage.read_ledger(paths))


def test_lenient_ledger_read_of_a_missing_or_unreadable_ledger_is_empty(config):
    paths = config.task_paths("t1")
    assert storage.read_ledger_lenient(paths) == []  # no file, no lane directory

    paths.ledger.mkdir(parents=True)  # a directory where the file should be
    assert storage.read_ledger_lenient(paths) == []
