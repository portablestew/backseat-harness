"""The ``<meta>`` session markers: portable, provider-independent identity.

Every managed generation's first user message ends with a marker line so the
session chain is reconstructible by search even if the binding cache is lost. A
stable root UUID identifies the whole task chain; ``#n`` is the generation
ordinal that increments on compaction.

Operator sessions carry their own, UUID-free tag: ``<meta>OPERATOR SESSION
<slug> <phase></meta>``. It marks a stored session as an operator's so session
search can filter them out, without ever matching the task's root-UUID marker
search (see ``redact`` for why that matters).

Ask sessions -- the advisory session on one task's current state -- carry the
same kind of tag: ``<meta>ASK SESSION <slug></meta>``, UUID-free by the same
contract, recognizable as an Ask and never as a managed generation.

Plan sessions -- the pre-generation planning conversation -- carry their own
tag: ``<meta>PLAN SESSION <uuid></meta>``, whose UUID is the id the
``generate-task --plan <uuid>`` resolver looks up. The tag matches no other
family and no other family matches it: a plan session classifies as plain
"other", so the listings keep it visible as the ordinary chat it is.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable

# The managed marker's UUID token: exactly 36 hex/hyphen characters. Shared
# with the plan tag below, so both families accept the same real-UUID shape.
_MARKER_UUID = r"[0-9a-fA-F-]{36}"
_MARKER_RE = re.compile(rf"<meta>START SESSION\s+({_MARKER_UUID})\s+#(\d+)</meta>")

# Operator session tag: the constant prefix is the identity signal; the slug and
# phase that may follow are human context only. Never contains a root UUID.
#
# The token requirement is what keeps the tag from matching *prose about* the
# tag. ``format_operator_marker`` only ever emits real tokens -- a sanitized
# task slug (``[a-z0-9_-]``, see config.sanitize_slug) or a phase
# (``plan``/``review``/``manager-<phase>``) -- so a tag with no token at all
# (the bare formatter shape) or with a non-token such as the ``...`` elision the
# docs use when quoting this syntax is a description of a marker, not a marker.
_OPERATOR_TOKEN = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
OPERATOR_SESSION_RE = re.compile(
    rf"<meta>OPERATOR SESSION(?:[ \t]+{_OPERATOR_TOKEN}){{1,2}}[ \t]*</meta>"
)

# First token after the tag: the task slug for a task-scoped operator session.
_OPERATOR_SLUG_RE = re.compile(rf"<meta>OPERATOR SESSION[ \t]+({_OPERATOR_TOKEN})")


def parse_operator_marker(text: str) -> str | None:
    """Extract the task slug from an operator session marker, or None.

    The tag reads ``<meta>OPERATOR SESSION <slug> <phase></meta>``. A task-less
    operator session (slug empty) leaves the phase token in the slug position;
    callers disambiguate that against the filesystem, since a phase name is
    never a valid lane slug in practice.

    Only a real token parses: the tag must carry at least one slug/phase token,
    so a quoted or elided form such as ``<meta>OPERATOR SESSION ...</meta>``
    returns None rather than the ``...``. See ``OPERATOR_SESSION_RE``.
    """
    m = _OPERATOR_SLUG_RE.search(text)
    return m.group(1) if m else None


def new_root_uuid() -> str:
    return str(uuid.uuid4())


# Ask session tag: one slug token only -- the task the session advises on. Same
# token rule as the operator tag, so a description of the tag (the ``...``
# elision the docs use) never matches, and UUID-free by the same contract: an
# Ask session must never match the task's root-UUID marker search.
ASK_SESSION_RE = re.compile(rf"<meta>ASK SESSION[ \t]+{_OPERATOR_TOKEN}[ \t]*</meta>")

_ASK_SLUG_RE = re.compile(rf"<meta>ASK SESSION[ \t]+({_OPERATOR_TOKEN})")


def parse_ask_marker(text: str) -> str | None:
    """Extract the task slug from an ask session marker, or None.

    Only a real token parses, per ``ASK_SESSION_RE``: a quoted or elided form
    such as ``<meta>ASK SESSION ...</meta>`` is a description of the marker,
    not a marker.
    """
    m = _ASK_SLUG_RE.search(text)
    return m.group(1) if m else None


def format_ask_marker(slug: str) -> str:
    """Return the ask session tag: ``<meta>ASK SESSION <slug></meta>``.

    UUID-free by the operator tag's contract (see the module docstring): the
    Ask session is stored by the same CLI as the managed agent, so it must
    never match the task's root-UUID marker search.
    """
    return f"<meta>ASK SESSION {slug}</meta>"


# Plan session tag: one UUID token only -- the id minted for a pre-generation
# planning conversation, which ``generate-task --plan <uuid>`` resolves back to
# the session's provider key. Same token rule as the managed marker's UUID
# (``_MARKER_UUID``), so a description of the tag -- the ``...`` elision the
# docs use, or a ``<uuid>`` placeholder -- never parses. It is not a root-UUID
# marker (no ``#n`` generation) and neither an operator nor an ask tag: a plan
# session classifies as plain "other" (chat_search.classify_session), so the
# listings never filter it out.
PLAN_SESSION_RE = re.compile(rf"<meta>PLAN SESSION[ \t]+{_MARKER_UUID}[ \t]*</meta>")

_PLAN_UUID_RE = re.compile(rf"<meta>PLAN SESSION[ \t]+({_MARKER_UUID})")


def parse_plan_marker(text: str) -> str | None:
    """Extract the plan-session UUID from a plan session marker, or None.

    Only a real UUID token parses, per ``PLAN_SESSION_RE``: an elided or
    placeholder form such as ``<meta>PLAN SESSION ...</meta>`` is a description
    of the marker, not a marker.
    """
    m = _PLAN_UUID_RE.search(text)
    return m.group(1) if m else None


def format_plan_marker(plan_uuid: str) -> str:
    """Return the plan session tag: ``<meta>PLAN SESSION <uuid></meta>``.

    The UUID is the plan session's own identity -- the handle
    ``generate-task --plan`` resolves to the session's provider key. The tag
    name differs from every other family's, so a plan session never matches
    the task's root-UUID marker search (it carries no ``#n`` generation) and
    is never taken for an operator or ask session.
    """
    return f"<meta>PLAN SESSION {plan_uuid}</meta>"


def format_marker(root_uuid: str, generation: int) -> str:
    return f"<meta>START SESSION {root_uuid} #{generation}</meta>"


def append_marker(root_uuid: str, generation: int, prompt: str) -> str:
    """Return ``prompt`` followed by a blank line and the marker, as its last line.

    The prompt itself is not altered, so a prompt that starts with a slash command
    still starts with it and the CLI can dispatch the command. On claude a dispatched
    command stores everything after the command name, the marker included, as the
    command's arguments.
    """
    return f"{prompt}\n\n{format_marker(root_uuid, generation)}"


def format_operator_marker(slug: str = "", phase: str = "") -> str:
    """Return the operator session tag: ``<meta>OPERATOR SESSION [slug] [phase]</meta>``.

    UUID-free by contract: the operator's own stored session must never match
    the task's root-UUID marker search, while still being recognizable as an
    operator's for session filtering.
    """
    parts = ["<meta>OPERATOR SESSION"]
    if slug:
        parts.append(slug)
    if phase:
        parts.append(phase)
    return " ".join(parts) + "</meta>"


REDACTED_ROOT = "<task-root>"


def redact(text: str, root_uuid: str | Iterable[str]) -> str:
    """Remove the task's root UUID, or each of several, from ``text``.

    Used on the managed-session fork before it goes into an operator prompt.
    The operator's own session is stored by the same CLI, so an unredacted fork
    would make every review a second session matching the marker search -- and
    the newest match would win, pointing sizing and compaction at the operator
    instead of the managed agent. The generation ordinal stays visible.

    A task with one session per cwd has one UUID per session, and any of them
    reaching an agent's stored chat would match that session's search, so the
    callers pass every session's.
    """
    uuids = [root_uuid] if isinstance(root_uuid, str) else list(root_uuid)
    for one in uuids:
        if one:
            text = text.replace(one, REDACTED_ROOT)
    return text


def redact_all(text: str) -> str:
    """Remove every task root UUID that a ``START SESSION`` marker in ``text`` names.

    For a source transcript that is itself a backseat session. Every marker's
    UUID is replaced, not only the first, so a second chain's marker cannot
    survive into a prompt and match that task's session search. A UUID that
    appears bare, outside any marker, is replaced too: it is the same identity.
    """
    for root_uuid in {m.group(1) for m in _MARKER_RE.finditer(text)}:
        text = text.replace(root_uuid, REDACTED_ROOT)
    return text


def parse_marker(text: str) -> tuple[str, int] | None:
    """Extract ``(root_uuid, generation)`` from the last marker in ``text``, or None if absent.

    The last one, because ``append_marker`` writes the marker after everything else in the
    prompt.
    """
    matches = list(_MARKER_RE.finditer(text))
    if not matches:
        return None
    m = matches[-1]
    return m.group(1), int(m.group(2))
