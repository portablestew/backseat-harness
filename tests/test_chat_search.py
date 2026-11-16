"""The plan-uuid plumbing in the session search (the plan-button task).

The ✨ Plan seed writes one uuid twice -- the ``PLAN SESSION`` marker in the
session's first user message and the ``generate-task --plan`` invocation in
the prompt body. These tests pin the search-side half of that loop:
``search_all_sessions`` parses the uuid off the first user message beside the
other families' slugs, and ``resolve_plan_source_key`` maps it back to the
session's ``provider:conversation_id`` for the CLI's ``--plan``.
"""

from __future__ import annotations

from backseat_harness import marker
from backseat_harness.web.services import chat_search as chat_search_service
from backseat_harness.web.services.chat_search import SessionSearchResult

PLAN_UUID = "12345678-1234-1234-1234-123456789abc"
OTHER_UUID = "abcdefab-cdef-abcd-efab-cdefabcdefab"

PLAN_TRANSCRIPT = (
    f"## USER\nUSER\n> <meta>PLAN SESSION {PLAN_UUID}</meta>\n>\n> plan it\n\n"
    "## ASSISTANT\nASSISTANT\n> what should the task do?\n"
)
MANAGED_TRANSCRIPT = (
    "## USER\nUSER\n> "
    f"<meta>START SESSION {OTHER_UUID} #1</meta>\n>\n> go\n\n"
    "## ASSISTANT\nASSISTANT\n> done\n"
)
ASK_TRANSCRIPT = (
    "## USER\nUSER\n> <meta>ASK SESSION demo</meta>\n>\n> advise\n\n"
    "## ASSISTANT\nASSISTANT\n> it stands at step one\n"
)


class _Ref:
    """The ChatRef shape ``search_all_sessions`` reads."""

    def __init__(self, key: str, mtime: float = 1.0, project: str | None = None):
        self.key = key
        self.session = key.partition(":")[2]
        self.mtime = mtime
        self.project = project


def _stub_history(monkeypatch, transcripts: dict[str, str]) -> None:
    """Fixed keys/transcripts; the sort, classification and parse stay real.

    ``default_providers`` yields nothing: ``search_all_sessions`` swallows
    history-setup failures into an empty result list, so an unstubbed seam
    here would look like zero sessions instead of an error.
    """
    from backseat_harness import history

    def fake_load(attr: str):
        if attr == "find_chats":
            refs = [_Ref(key) for key in transcripts]
            return lambda query="", providers=None, limit=None: refs
        if attr == "default_providers":
            return lambda: []
        raise AssertionError(f"unexpected history seam requested: {attr}")

    monkeypatch.setattr(history, "_load", fake_load)
    monkeypatch.setattr(
        history,
        "load_sessions",
        lambda keys, providers=None: {k: transcripts[k] for k in keys if k in transcripts},
    )


def _search(monkeypatch, transcripts: dict[str, str]) -> list[SessionSearchResult]:
    _stub_history(monkeypatch, transcripts)
    return chat_search_service.search_all_sessions()


def test_search_all_sessions_populates_plan_uuid_from_the_first_user_message(
    monkeypatch,
):
    [row] = _search(monkeypatch, {"claude_code:ses_plan": PLAN_TRANSCRIPT})

    assert row.key == "claude_code:ses_plan"
    assert row.plan_uuid == PLAN_UUID
    # A plan session is no harness family: "other", and still carried.
    assert row.classification == "other"
    assert row.native_id == "ses_plan"


def test_search_all_sessions_leaves_plan_uuid_empty_outside_the_plan_family(
    monkeypatch,
):
    rows = _search(
        monkeypatch,
        {
            "claude_code:ses_task": MANAGED_TRANSCRIPT,
            "claude_code:ses_ask": ASK_TRANSCRIPT,
            "claude_code:ses_plain": "## USER\nUSER\n> an ordinary chat\n",
        },
    )

    by_key = {row.key: row for row in rows}
    assert by_key["claude_code:ses_task"].plan_uuid == ""
    assert by_key["claude_code:ses_task"].marker_id == OTHER_UUID
    assert by_key["claude_code:ses_ask"].plan_uuid == ""
    assert by_key["claude_code:ses_ask"].ask_slug == "demo"
    assert by_key["claude_code:ses_plain"].plan_uuid == ""


def test_search_all_sessions_later_turn_quoting_the_marker_is_not_a_plan(
    monkeypatch,
):
    later = (
        "## USER\nUSER\n> how do plan sessions work?\n\n"
        "## ASSISTANT\nASSISTANT\n> they start with "
        f"{marker.format_plan_marker(PLAN_UUID)}\n"
    )

    [row] = _search(monkeypatch, {"claude_code:ses_chat": later})

    assert row.plan_uuid == ""
    assert row.classification == "other"


def test_resolve_plan_source_key_returns_the_matching_session_key(monkeypatch):
    _stub_history(
        monkeypatch,
        {
            "opencode:ses_a": PLAN_TRANSCRIPT.replace(PLAN_UUID, OTHER_UUID),
            "claude_code:ses_b": PLAN_TRANSCRIPT,
        },
    )

    key = chat_search_service.resolve_plan_source_key(PLAN_UUID)

    assert key == "claude_code:ses_b"


def test_resolve_plan_source_key_unknown_or_blank_uuid_is_none(monkeypatch):
    _stub_history(monkeypatch, {"claude_code:ses_b": PLAN_TRANSCRIPT})

    assert chat_search_service.resolve_plan_source_key(OTHER_UUID) is None
    assert chat_search_service.resolve_plan_source_key("") is None


def test_resolve_plan_source_key_reads_the_real_rows_not_a_classification_branch(
    monkeypatch,
):
    # The resolver filters on plan_uuid alone: no classification filter may
    # creep in, or the "other"-classified plan sessions would be invisible to
    # the very lookup that exists for them. The matching row is the *older*
    # one: newest-first order is the search's, and the uuid names exactly one
    # session, so position does not matter to the resolver.
    rows = [
        SessionSearchResult(
            key="cmdc:ses_y",
            native_id="ses_y",
            project=None,
            mtime=2.0,
            preview="",
            classification="other",
            plan_uuid="",
        ),
        SessionSearchResult(
            key="cmdc:ses_x",
            native_id="ses_x",
            project=None,
            mtime=1.0,
            preview="",
            classification="other",
            plan_uuid=PLAN_UUID,
        ),
    ]
    seen: dict[str, object] = {}

    def fake_search(query="", limit=200):
        seen["query"] = query
        seen["limit"] = limit
        return list(rows[:limit])

    monkeypatch.setattr(chat_search_service, "search_all_sessions", fake_search)

    assert chat_search_service.resolve_plan_source_key(PLAN_UUID) == "cmdc:ses_x"
    assert seen == {"query": "", "limit": 200}
    # A tighter window that excludes the row resolves to nothing: the limit
    # rides through, so the transcript-persistence timing caveat is real.
    assert chat_search_service.resolve_plan_source_key(PLAN_UUID, limit=1) is None
    assert seen["limit"] == 1
