from backseat_harness.marker import (
    OPERATOR_SESSION_RE,
    PLAN_SESSION_RE,
    append_marker,
    format_ask_marker,
    format_marker,
    format_operator_marker,
    format_plan_marker,
    new_root_uuid,
    parse_ask_marker,
    parse_marker,
    parse_operator_marker,
    parse_plan_marker,
)


def test_roundtrip():
    root = new_root_uuid()
    text = append_marker(root, 3, "do the thing")
    parsed = parse_marker(text)
    assert parsed == (root, 3)


def test_format():
    root = "12345678-1234-1234-1234-123456789abc"
    assert format_marker(root, 1) == f"<meta>START SESSION {root} #1</meta>"


def test_parse_absent():
    assert parse_marker("no marker here") is None


def test_append_puts_the_marker_last_on_its_own_line():
    root = new_root_uuid()
    text = append_marker(root, 2, "prompt body")
    assert text == f"prompt body\n\n<meta>START SESSION {root} #2</meta>"


def test_append_keeps_a_leading_slash_command_first():
    root = new_root_uuid()
    text = append_marker(root, 1, "/skill a b")
    assert text.startswith("/skill a b\n")
    assert text.splitlines()[-1] == format_marker(root, 1)


def test_parse_marker_returns_the_last_marker_in_the_text():
    root = new_root_uuid()
    other = new_root_uuid()
    # A different task's marker and the session's own older one sit ahead of its
    # own newest marker: the reader matches the writer, which puts its marker last.
    text = (
        f"quoted {format_marker(other, 7)}\n"
        f"{format_marker(root, 1)}\n\n"
        f"{append_marker(root, 2, 'the next prompt')}"
    )
    assert parse_marker(text) == (root, 2)
    # A session stored before the marker moved has it as its first line, alone.
    assert parse_marker(f"{format_marker(root, 3)}\n\nthe prompt") == (root, 3)


def test_redact_removes_root_uuid_but_keeps_generation():
    from backseat_harness.marker import REDACTED_ROOT, redact

    root = new_root_uuid()
    text = append_marker(root, 2, f"see {root} again")
    out = redact(text, root)
    assert root not in out
    assert f"<meta>START SESSION {REDACTED_ROOT} #2</meta>" in out
    # A redacted marker no longer parses, so it can't be mistaken for identity.
    assert parse_marker(out) is None


def test_operator_marker_bare():
    assert format_operator_marker() == "<meta>OPERATOR SESSION</meta>"


def test_operator_marker_with_slug_and_phase():
    assert (
        format_operator_marker(slug="demo", phase="review")
        == "<meta>OPERATOR SESSION demo review</meta>"
    )


def test_operator_marker_matches_and_never_holds_a_uuid():
    root = new_root_uuid()
    text = format_operator_marker(slug="demo", phase="plan")
    assert OPERATOR_SESSION_RE.search(text)
    # The operator tag is UUID-free by contract: an operator session must never
    # match the task's root-UUID marker search even if the slug were a UUID.
    assert root not in text
    assert parse_marker(text) is None


def test_operator_marker_requires_a_real_token():
    """A tag-shaped string with no slug/phase token is a description of the tag.

    The docs quote the syntax with an elision (``...``); the sanitized-slug and
    phase vocabularies never produce it, so neither form is a real marker --
    which is what keeps a chat *about* the harness from classifying as one.
    """
    for quoted in (
        "<meta>OPERATOR SESSION</meta>",
        "<meta>OPERATOR SESSION ...</meta>",
        "<meta>OPERATOR SESSION <slug> <phase></meta>",
    ):
        assert OPERATOR_SESSION_RE.search(quoted) is None, quoted
        assert parse_operator_marker(quoted) is None, quoted


def test_operator_marker_accepts_the_slug_phase_and_phase_only_forms():
    # Task-scoped: slug then phase.
    assert OPERATOR_SESSION_RE.search(format_operator_marker(slug="demo", phase="plan"))
    # Task-less: the phase token sits in the slug position.
    phase_only = format_operator_marker(phase="review")
    assert OPERATOR_SESSION_RE.search(phase_only)
    assert parse_operator_marker(phase_only) == "review"
    # The manager tags with ``manager-<phase>`` in the slug position.
    manager = format_operator_marker(phase="manager-draft")
    assert OPERATOR_SESSION_RE.search(manager)
    assert parse_operator_marker(manager) == "manager-draft"


# --- plan session tag -------------------------------------------------------------


def test_plan_marker_roundtrip():
    plan_uuid = new_root_uuid()
    text = format_plan_marker(plan_uuid) + "\n\nnail down the requirements"
    assert PLAN_SESSION_RE.search(text)
    assert parse_plan_marker(text) == plan_uuid


def test_plan_marker_format():
    plan_uuid = "12345678-1234-1234-1234-123456789abc"
    assert format_plan_marker(plan_uuid) == f"<meta>PLAN SESSION {plan_uuid}</meta>"


def test_plan_marker_requires_a_real_uuid_token():
    """A tag-shaped string without a UUID token is a description of the tag.

    The docs quote the syntax with an elision or a ``<uuid>`` placeholder;
    neither is the 36-hex/hyphen token the marker carries, so neither form is a
    real marker -- which is what keeps a chat *about* the harness from
    classifying as one.
    """
    for quoted in (
        "<meta>PLAN SESSION</meta>",
        "<meta>PLAN SESSION ...</meta>",
        "<meta>PLAN SESSION <uuid></meta>",
        # 35 characters: one short of the token, so the elision-adjacent shape
        # of a truncated UUID never parses either.
        "<meta>PLAN SESSION 12345678-1234-1234-1234-123456789ab</meta>",
    ):
        assert PLAN_SESSION_RE.search(quoted) is None, quoted
        assert parse_plan_marker(quoted) is None, quoted


def test_plan_marker_is_never_another_family():
    """The plan tag is its own family, in both directions.

    A plan marker parses as no managed generation (no ``#n``), no operator
    tag, and no ask tag; and the other families' tags -- including a real
    root-UUID marker -- never parse as a plan marker.
    """
    plan_uuid = new_root_uuid()
    text = format_plan_marker(plan_uuid)
    assert parse_marker(text) is None
    assert parse_operator_marker(text) is None
    assert parse_ask_marker(text) is None

    root = new_root_uuid()
    for other in (
        format_marker(root, 1),
        format_operator_marker(slug="demo", phase="plan"),
        format_ask_marker("demo"),
    ):
        assert PLAN_SESSION_RE.search(other) is None, other
        assert parse_plan_marker(other) is None, other


def test_plan_session_classifies_other_and_is_never_filtered():
    """A plan session is no harness family: classify other, never filtered.

    DoD 7 / hard decision 6: plan sessions stay visible as the ordinary chats
    they are -- no listing hides them as a backseat session -- and the later
    ``generate-task --plan <uuid>`` lookup reads the UUID marker, not any
    classification branch.
    """
    from backseat_harness.web.services import chat_search

    plan_uuid = new_root_uuid()
    transcript = (
        f"## USER\nUSER\n> {format_plan_marker(plan_uuid)}\n>\n"
        "> plan the Plan button\n\n"
        "## ASSISTANT\nASSISTANT\n> which provider should it launch?\n"
    )
    assert chat_search.classify_session(transcript) == "other"
    # Not a harness session for the listings' backseat filter either: the
    # plan chat stays visible in ordinary-chat listings.
    assert chat_search._is_backseat_session(transcript) is False

    # A later turn quoting the syntax is prose about the harness, as always.
    later = (
        "## USER\nUSER\n> how do plan sessions work?\n\n"
        f"## ASSISTANT\nASSISTANT\n> they start with {format_plan_marker(plan_uuid)}\n"
    )
    assert chat_search.classify_session(later) == "other"
    assert chat_search._is_backseat_session(later) is False
