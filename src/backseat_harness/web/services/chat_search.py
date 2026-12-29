"""Workspace chat search service (step 5.3, 6.1, 6.3).

Wraps chat-mother-forker search scoped to a workspace path, filtering out
backseat-managed sessions -- those whose *first user message* carries a
``<meta>START SESSION`` or ``<meta>OPERATOR SESSION`` marker. The marker is read
only there because it is written only there: a later turn that merely quotes the
syntax is prose about the harness, not a harness session.
Also provides global session search and classification (step 6.1).
Also provides fork-provider selection helper (step 6.3).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from backseat_harness import history, marker
from backseat_harness.providers import binary_for, get_provider, on_path_providers
from backseat_harness.web.services import task as task_service
from backseat_harness.web.services import workspace as workspace_service
from backseat_harness.web.services.workspace import _workspace_dir_for


@dataclass(frozen=True)
class ChatInfo:
    """One chat session for the workspace page listing."""

    key: str
    provider: str
    native_id: str
    project: str | None
    mtime: float
    preview: str
    prompt: str


_META_LINE_RE = re.compile(r"^\s*<meta>.*</meta>\s*$")
# chat_fork quotes USER/ASSISTANT lines with a leading blockquote marker; drop
# one marker (and a single following space) so the listing shows the prompt.
_QUOTE_PREFIX_RE = re.compile(r"^\s*>\s?")
#: A rendered transcript opens each turn with a ``## USER`` / ``## ASSISTANT``
#: header (chat-mother-forker's ``render_conversation``). The first assistant
#: header therefore ends the first user message, whatever its body looks like.
_ASSISTANT_TURN_RE = re.compile(r"^## ASSISTANT[ \t]*$", re.MULTILINE)


def _first_user_message(text: str) -> str:
    """The transcript through the end of its first user turn.

    The harness writes a session's identity marker into its first user message
    and nowhere else, so that is the only region a marker may be read from.
    Scanning the whole transcript instead lets any later turn that merely
    *quotes* the marker syntax -- a chat about the harness, a grep result, a
    docstring -- masquerade as a harness session and hide an ordinary chat from
    the listings.

    Rendered transcripts put every turn under a ``## USER``/``## ASSISTANT``
    header and always open on the user's side (providers drop everything before
    the first user message), so the first user message is everything before the
    first assistant header. A headerless transcript -- the raw-prompt shape a
    one-shot capture or a test fixture may use -- is returned whole, since
    there is nothing to bound it with.

    Note the marker is not always the *first line* of that message: a managed
    turn puts it on the last line (``marker.append_marker``), while the operator
    and the manager have it after the persona (``cli._make_oneshot_invoker``).
    The region, not a line, is the unit.
    """
    m = _ASSISTANT_TURN_RE.search(text)
    return text[: m.start()] if m else text


def _prompt_excerpt(text: str, limit: int = 120) -> str:
    """The chat's prompt string, per the owner brief: the first 120 characters
    of the user's prompt, with newlines and tabs replaced by spaces.

    1. Strip the blockquote marker from every line -- a managed transcript is
       stored as a quoted fork, so its ``<meta>`` lines read ``> <meta>…</meta>``
       -- and drop ``<meta>…</meta>`` marker lines wherever they appear: they
       are harness identity, never prompt text.
    2. Prefer the body of the first ``## USER`` turn (after the header up to
       the next ``## `` header or end of text); without a header, the whole
       remaining text.
    3. Skip leading empty lines and a bare ``USER`` role label, so the excerpt
       starts at the actual prompt text.
    4. Collapse runs of whitespace into single spaces.
    5. Cut to ``limit`` characters and append ``"..."`` when text was dropped.

    Only a marker alone on its line is dropped: one that shares its line with other
    text, as in claude's ``<command-args>`` wrapper of a dispatched slash command,
    is kept.
    """
    if not text:
        return ""

    lines = [
        line
        for line in (_QUOTE_PREFIX_RE.sub("", raw) for raw in text.splitlines())
        if not _META_LINE_RE.match(line)
    ]
    body = "\n".join(lines)

    header = re.search(r"^## USER\s*$", body, re.MULTILINE)
    if header:
        body = body[header.end() :]
        nxt = re.search(r"^## ", body, re.MULTILINE)
        if nxt:
            body = body[: nxt.start()]

    body_lines = body.splitlines()
    i = 0
    while i < len(body_lines):
        stripped = body_lines[i].strip()
        if stripped == "" or stripped == "USER":
            i += 1
            continue
        break
    body = "\n".join(body_lines[i:])

    collapsed = re.sub(r"\s+", " ", body).strip()
    if len(collapsed) > limit:
        return collapsed[:limit] + "..."
    return collapsed


@dataclass(frozen=True)
class SessionSearchResult:
    """One session from global search (step 6.1)."""

    key: str
    native_id: str
    project: str | None
    mtime: float
    preview: str
    classification: str  # "backseat task" | "operator" | "ask" | "other"
    prompt: str = ""  # parsed user-prompt excerpt (other chats)
    marker_id: str = ""  # backseat task root UUID (task chats)
    operator_slug: str = ""  # task slug (operator chats)
    ask_slug: str = ""  # task slug (ask sessions)
    plan_uuid: str = ""  # plan-session uuid (plan sessions, classify "other")


def _normalize(path: str | Path) -> str:
    """Canonical form matching db._normalize (absolute, resolved)."""
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def _project_matches_workspace(project: str, workspace: Path) -> bool:
    """Check if a chat ref's project field matches the workspace.

    The project field from chat-mother-forker is often just the directory name.
    We match by:
    1. Exact normalized path match (if project is already a full path)
    2. Workspace name (last component) equals project
    3. Project resolves to workspace when resolved from workspace's parent
    """
    ws_norm = _normalize(workspace)
    ws_name = Path(workspace).name

    # Try exact match first
    try:
        proj_norm = _normalize(project)
        if proj_norm == ws_norm:
            return True
    except OSError:
        pass

    # Match by workspace name (common case: project is just the dir name)
    if project == ws_name:
        return True

    # Try resolving project from workspace parent directory
    try:
        ws_parent = Path(workspace).parent
        proj_resolved = _normalize(ws_parent / project)
        if proj_resolved == ws_norm:
            return True
    except OSError:
        pass

    return False


def _is_backseat_session(text: str) -> bool:
    """Return True when the session's *first user message* carries a backseat marker.

    Only that message is read (see ``_first_user_message``): a real
    ``START SESSION`` root-UUID marker, a real ``OPERATOR SESSION`` tag, or a
    real ``ASK SESSION`` tag. A later turn quoting any syntax is not a harness
    session, so it must not be filtered out of a listing as one. Ask sessions
    are filtered too: they are the harness's advisory session on a task, not an
    ordinary chat.
    """
    head = _first_user_message(text)
    if marker.parse_marker(head) is not None:
        return True
    if marker.OPERATOR_SESSION_RE.search(head):
        return True
    if marker.ASK_SESSION_RE.search(head):
        return True
    return False


def _ref_workspace_dir(ref: object, workspace: Path, ws_norm: str) -> str | None:
    """The workspace dir of ``ref`` when the chat belongs here, else ``None``.

    Store recovery first (``_workspace_dir_for``): it reads the provider's own
    store, never a message body, so the whole per-provider candidate window
    costs one directory probe per row. ``project`` -- which for a
    ``history.SessionRef`` parses that one conversation -- is consulted only
    when recovery came up empty, the posture ``_candidate_dirs`` already uses
    for the suggestion list.
    """
    raw = _workspace_dir_for(ref)
    if raw is not None:
        return raw if _normalize(raw) == ws_norm else None
    project = getattr(ref, "project", None)
    if project and _project_matches_workspace(project, workspace):
        return project
    return None


def list_recent_chats(workspace: Path | str, limit: int = 20) -> list[ChatInfo]:
    """Recent chat sessions in this workspace, excluding backseat sessions.

    The candidate window is the cheap, unparsed listing
    (``history.list_session_refs``), which takes each provider's newest
    ``_CANDIDATES_PER_PROVIDER`` rows *before* merging them -- so a chatty
    provider cannot push another provider's chats out of the window the way a
    single global recency cut did. Rows are then narrowed to this workspace by
    store recovery (no message bodies), their transcripts are read in
    newest-first batches until ``limit`` survivors remain (never one row at a
    time), backseat-marked and empty sessions are dropped, and the newest
    ``limit`` rows come back newest first (by mtime).
    """
    ws_path = Path(workspace)

    try:
        from backseat_harness import history
    except ImportError:
        return []

    try:
        refs = history.list_session_refs()
    except Exception:
        return []

    ws_norm = _normalize(ws_path)
    ws_candidates = []
    for ref in refs:
        project_dir = _ref_workspace_dir(ref, ws_path, ws_norm)
        if project_dir is not None:
            ws_candidates.append((ref, project_dir))

    # Sort by mtime desc (newest first)
    ws_candidates.sort(key=lambda pair: getattr(pair[0], "mtime", 0), reverse=True)

    # Cap how many transcripts to read. Nothing is starved at this point -- the
    # workspace filter above ran over every provider's own window -- but parsing
    # transcripts is the expensive half, so read at most twenty times what the
    # table shows (floor of 50). Backseat sessions dominate a harness
    # workspace's history, so the cap has to sit well above ``limit``.
    ws_candidates = ws_candidates[: max(limit * 20, 50)]

    # Then read those transcripts newest-first in batches and stop as soon as
    # ``limit`` rows survive the backseat/empty filters -- a batched read,
    # never one row at a time (rationale at history.load_sessions). Stopping
    # early only skips rows this workspace's own newer sessions have already
    # filled the table with.
    results = []
    batch_size = max(limit * 3, 10)
    for start in range(0, len(ws_candidates), batch_size):
        chunk = ws_candidates[start : start + batch_size]
        try:
            texts = history.load_sessions([ref.key for ref, _ in chunk])
        except Exception:
            texts = {}

        for ref, project_dir in chunk:
            if len(results) >= limit:
                break

            text = texts.get(ref.key)
            # Drop sessions with no transcript or an empty prompt (owner brief).
            if text is None or not text.strip():
                continue

            if _is_backseat_session(text):
                continue

            prompt = _prompt_excerpt(text)
            if not prompt:
                continue

            # Create a preview (first 200 chars of content, stripped of markers)
            preview = text.strip()
            if len(preview) > 200:
                preview = preview[:200] + "…"

            results.append(ChatInfo(
                key=ref.key,
                provider=_extract_provider_from_key(ref.key) or "",
                native_id=getattr(ref, "session", "") or ref.key.partition(":")[2],
                project=project_dir,
                mtime=getattr(ref, "mtime", 0),
                preview=preview,
                prompt=prompt,
            ))

        if len(results) >= limit:
            break

    return results


def classify_session(text: str) -> str:
    """Classify a session transcript: "backseat task", "operator", "ask", or "other".

    Only the session's *first user message* is inspected (``_first_user_message``),
    because that is the only place the harness writes its marker. A later turn
    that merely quotes the syntax -- a chat about the harness, a tool result, a
    docstring -- must not classify a session, or an ordinary chat is hidden from
    the listings as a harness session it never was.

    - "backseat task": a ``START SESSION`` marker naming a real root UUID
      (``marker.parse_marker``)
    - "operator": a real ``OPERATOR SESSION`` tag, i.e. one carrying at least one
      slug/phase token (``marker.OPERATOR_SESSION_RE``). The manager's sessions
      tag this way too, with ``manager-<phase>`` in the slug position.
    - "ask": a real ``ASK SESSION`` tag naming the task slug
      (``marker.ASK_SESSION_RE``) -- the harness's advisory session on one task
    - "other": no marker in the first user message
    """
    head = _first_user_message(text)
    if marker.parse_marker(head) is not None:
        return "backseat task"
    if marker.OPERATOR_SESSION_RE.search(head):
        return "operator"
    if marker.ASK_SESSION_RE.search(head):
        return "ask"
    return "other"


def search_all_sessions(query: str = "", limit: int = 200) -> list[SessionSearchResult]:
    """Search all default providers, return sessions newest-first by mtime.

    Args:
        query: Search string passed to chat-mother-forker's find_chats (empty = all)
        limit: Maximum number of sessions to return

    Returns:
        List of SessionSearchResult sorted by mtime descending (newest first),
        each with a classification label.
    """
    try:
        from backseat_harness import history
    except ImportError:
        return []

    try:
        # One parse per row for the whole request: the search parses the rows
        # it returns (project lives on the conversation) and the transcript
        # fetch below reads them back from this same memoized list.
        find_chats = history._load("find_chats")
        providers = history.memoized_providers()
    except Exception:
        return []

    try:
        refs = find_chats(query, providers=providers, limit=limit)
    except Exception:
        return []

    # Sort by mtime desc (newest first)
    refs.sort(key=lambda r: getattr(r, "mtime", 0), reverse=True)

    # Load transcripts and classify
    results = []
    try:
        texts = history.load_sessions([r.key for r in refs], providers=providers)
    except Exception:
        texts = {}
    # Lazily built registry index for the store-recovery fallback below: only a
    # marker-bearing hit needs it, so a search dominated by plain chats pays for
    # it only when one appears.
    workspaces_by_name: dict[str, str] | None = None
    for ref in refs:
        if len(results) >= limit:
            break

        text = texts.get(ref.key)
        if text is None:
            classification = "other"
            preview = ""
            prompt = ""
            marker_id = ""
            operator_slug = ""
            ask_slug = ""
            plan_uuid = ""
        else:
            # One scoped read of the first user message feeds the classification
            # and both marker extractions: the identity marker lives only there,
            # so a later turn quoting it cannot donate a task's UUID or slug.
            head = _first_user_message(text)
            classification = classify_session(head)
            preview = text.strip()
            if len(preview) > 200:
                preview = preview[:200] + "…"
            prompt = _prompt_excerpt(text)
            parsed_marker = marker.parse_marker(head)
            marker_id = parsed_marker[0] if parsed_marker else ""
            operator_slug = marker.parse_operator_marker(head) or ""
            ask_slug = marker.parse_ask_marker(head) or ""
            plan_uuid = marker.parse_plan_marker(head) or ""

        # Absolute workspace dir: ``ChatRef.project`` is only a basename, so the
        # dir is recovered from the provider's own store (the homepage search
        # resolves task hits to their lane through it). A marker-bearing hit whose
        # session directory the store no longer holds (the row was deleted) still
        # gets one from the registry when its name is a unique match -- the lane
        # lookup confirms it, and an unconfirmed "other" chat is left unplaced.
        project = _ref_workspace_path(ref)
        if project is None and classification != "other":
            if workspaces_by_name is None:
                workspaces_by_name = _registered_workspaces_by_name()
            project = workspaces_by_name.get(getattr(ref, "project", "") or "")
        results.append(SessionSearchResult(
            key=ref.key,
            native_id=getattr(ref, "session", "") or ref.key.partition(":")[2],
            project=project,
            mtime=getattr(ref, "mtime", 0),
            preview=preview,
            classification=classification,
            prompt=prompt,
            marker_id=marker_id,
            operator_slug=operator_slug,
            ask_slug=ask_slug,
            plan_uuid=plan_uuid,
        ))

    return results


def resolve_plan_source_key(plan_uuid: str, limit: int = 200) -> str | None:
    """The ``provider:conversation_id`` a plan session's uuid resolves to, or None.

    The ✨ Plan seed (``web/routes/plan.py``) writes one uuid twice: into the
    ``PLAN SESSION`` marker of the session's first user message and into the
    prompt's ``generate-task --plan <uuid> --detach`` invocation. This is the
    lookup that closes that loop: the CLI's ``--plan`` resolves the uuid back
    to the session key, and the existing generation then distils that session.

    Newest first (``search_all_sessions`` order); a uuid names exactly one
    session, so the first match is it. No classification branch: a plan
    session classifies ``other`` (step 4), which is why it is still in the
    results at all -- adding a filter here would hide the very sessions this
    resolves. An unknown uuid (or one whose transcript is not yet persisted,
    or outside the window ``limit`` covers) returns None and the caller
    refuses.
    """
    if not plan_uuid:
        return None
    for result in search_all_sessions(query="", limit=limit):
        if result.plan_uuid == plan_uuid:
            return result.key
    return None


# Map from chat-mother-forker provider key to backseat-harness fork provider name.
# Harness provider names match the registry keys in providers/__init__.py:
# 'opencode', 'kiro', 'claude', 'commandcode'. Kiro IDE variants map to 'kiro'
# (kiro-cli tool).
# opencode -> 'opencode', claude_code -> 'claude'.
_CHAT_PROVIDER_TO_FORK_PROVIDER = {
    "opencode": "opencode",
    "kiro_cli": "kiro",
    "kiro_ide": "kiro",          # Kiro IDE -> kiro (harness provider)
    "kiro_ide_v2": "kiro",       # Kiro IDE v2 -> kiro
    "claude_code": "claude",
    "command_code": "commandcode",
}

# Harness provider names a fork can launch as; the guard in pick_fork_provider checks this.
_SUPPORTED_FORK_PROVIDERS = ("opencode", "kiro", "claude", "commandcode")


def _extract_provider_from_key(key: str) -> str | None:
    """Extract provider name from a ChatRef key (e.g., 'opencode:ses_...' -> 'opencode')."""
    if not key or ":" not in key:
        return None
    return key.split(":", 1)[0]


def pick_fork_provider(current_session_key: str, configured_provider: str) -> str:
    """Select the provider to use for forking a session.

    Rules (goal.md, "Provider selection"):
    1. Source chat is already a supported fork provider (opencode, kiro_cli,
       claude_code, command_code) -> its own fork provider via
       ``_CHAT_PROVIDER_TO_FORK_PROVIDER``.
    2. Source is Kiro IDE (kiro_ide or kiro_ide_v2) -> kiro (kiro-cli).
    3. Otherwise -> ``configured_provider``, the effective ``[harness]`` provider
       from ``load_config``.
    4. Guard: a configured provider outside ``_SUPPORTED_FORK_PROVIDERS``, or
       whose CLI is not on PATH, raises RuntimeError.

    Only the session key is read; no candidate list, so no recent-chat or PATH
    scan preference can override the configured provider.
    """
    current_provider = _extract_provider_from_key(current_session_key)

    # Rule 1: a source that is already a supported fork provider keeps its own.
    fork_provider = _CHAT_PROVIDER_TO_FORK_PROVIDER.get(current_provider)
    if fork_provider in _SUPPORTED_FORK_PROVIDERS:
        return fork_provider

    # Rule 2: Kiro IDE -> kiro (kiro-cli)
    if current_provider in ("kiro_ide", "kiro_ide_v2"):
        return "kiro"

    # Rule 3: the configured harness provider.
    # Rule 4 (guard): it must be a supported fork provider with its CLI on PATH.
    if configured_provider not in _SUPPORTED_FORK_PROVIDERS:
        raise RuntimeError(
            f"configured [harness] provider {configured_provider!r} cannot fork a chat; "
            f"expected one of {', '.join(_SUPPORTED_FORK_PROVIDERS)}"
        )
    if configured_provider not in on_path_providers():
        raise RuntimeError(
            f"configured [harness] provider {configured_provider!r} has no CLI on PATH "
            f"(looked for {binary_for(configured_provider)}); "
            f"current provider was {current_provider or 'unknown'}"
        )
    return configured_provider


@dataclass(frozen=True)
class HomepageResult:
    """One row for the homepage search table.

    ``provider`` is always the chat's own provider (the session key's prefix),
    never a task name. Task rows carry ``status``/``badge`` for the status
    capsule and ``task_name`` (the lane's slug) for the prompt cell's heading;
    other-chat rows leave all three empty and render a plain ``N/A`` status.
    ``workspace`` is the registered workspace the chat's project belongs to and
    ``workspace_path`` its full path (the cell's tooltip); both empty mean the
    project is not a known workspace, which renders ``N/A`` as well.
    """

    href: str
    prompt: str
    provider: str
    mtime: float
    status: str = ""
    badge: str = ""
    workspace: str = ""
    workspace_path: str = ""
    task_name: str = ""


def _ref_workspace_path(ref: object) -> str | None:
    """Absolute workspace dir for a search ref, or ``None`` when unrecoverable.

    ``ChatRef.project`` is only a directory *basename* (models.py), so the
    absolute dir is recovered from the provider's own store
    (``_workspace_dir_for``) -- a ``project`` that is already absolute is
    accepted as-is.
    """
    raw = _workspace_dir_for(ref)
    if raw is not None:
        return raw
    project = getattr(ref, "project", None)
    if project:
        path = Path(project).expanduser()
        if path.is_absolute():
            return str(path)
    return None


def _registered_workspaces_by_name() -> dict[str, str]:
    """Registered workspace dirs keyed by directory name, unique names only.

    A hit whose store recovery failed (``_ref_workspace_path`` returned None)
    carries only ``ChatRef.project``, a bare basename, because the provider store
    no longer holds the session's directory. A directory name registered exactly
    once recovers the absolute dir; an ambiguous name is omitted rather than
    guessed. Only marker-bearing hits use this, and the caller's lane lookup then
    confirms the match -- a wrong dir holds no lane for the hit's marker.
    """
    seen: dict[str, str] = {}
    ambiguous: set[str] = set()
    try:
        pairs = workspace_service.list_workspaces_with_ids()
    except Exception:
        return {}
    for _ws_id, path in pairs:
        name = Path(path).expanduser().name
        if not name:
            continue
        if name in seen:
            ambiguous.add(name)
        else:
            seen[name] = path
    for name in ambiguous:
        seen.pop(name, None)
    return seen


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _lane_index(workspace: str) -> dict[str, Path]:
    """Map a task's identities to its lane, for one workspace.

    ``binding.json`` is the authoritative source: it carries each session's root
    UUID and every generation's native session id. The lane transcripts cannot
    serve here -- their markers are redacted to ``<task-root>`` on disk, so
    they never hold the real root UUID a chat's marker carries.
    """
    index: dict[str, Path] = {}
    tasks_dir = Path(workspace) / ".backseat" / "tasks"
    if not tasks_dir.is_dir():
        return index
    for lane in tasks_dir.iterdir():
        if not lane.is_dir():
            continue
        binding = _read_json(lane / "binding.json")
        if not isinstance(binding, dict):
            continue
        # A binding without a ``sessions`` map is in an older format: this
        # version does not read it, so its lane stays out of the index.
        sessions = binding.get("sessions")
        if not isinstance(sessions, dict):
            continue
        for session in sessions.values():
            if not isinstance(session, dict):
                continue
            root = session.get("root_uuid")
            if isinstance(root, str) and root:
                index.setdefault(root, lane)
            generations = session.get("generations")
            if isinstance(generations, list):
                for gen in generations:
                    native = gen.get("native_id") if isinstance(gen, dict) else None
                    if isinstance(native, str) and native:
                        provider = gen.get("provider") or session.get("provider")
                        index.setdefault(_store_id(provider, native), lane)
    return index


def _store_id(provider: object, native_id: str) -> str:
    """``native_id`` in the form chat search lists the session under.

    A search hit carries the store's id, which for kiro is not the id its CLI
    reported (``history.store_id``). A provider that is not registered any more
    leaves the id as it is.
    """
    try:
        history_provider = get_provider(str(provider)).history_provider
    except Exception:  # noqa: BLE001 - an unknown provider has no store form to map to
        return native_id
    return history.store_id(history_provider, native_id)


def _task_lane(
    result: SessionSearchResult,
    lane_index: dict[str, dict[str, Path]],
    ws_index: WsIndex,
) -> Path | None:
    """The lane for a task hit, looked up in ``lane_index``.

    A task's chats run in the session's own cwd, which for a package session is
    a sub-directory of the workspace that holds the lane. So the lookup walks
    from the chat's directory up through its ancestors and the first one whose
    lane index knows the chat's marker UUID or native id wins: the deepest
    claiming workspace, never a higher one that happens to know the same id.

    The chat's own directory is always read (a lane can live there, as before).
    An ancestor is read only when it is a registered workspace, so the walk
    never opens ``.backseat/tasks`` under ``/``, a home directory, or any other
    directory the user has not registered.

    Each index is built once per workspace (keyed by its normalized path) from
    the lanes' ``binding.json`` -- small reads, where re-scanning transcripts
    per hit would re-read megabytes.
    """
    project = result.project
    if not project:
        return None
    # Resolved once: the ancestors of a resolved path are resolved themselves, so
    # their strings are already the normalized keys the indexes use.
    start = Path(workspace_service._normalize(project))
    for directory in (start, *start.parents):
        key = str(directory)
        if directory is not start and key not in ws_index:
            continue
        index = lane_index.get(key)
        if index is None:
            index = _lane_index(key)
            lane_index[key] = index
        lane = index.get(result.marker_id) or index.get(result.native_id)
        if lane is not None:
            return lane
    return None


def _lane_root(lane: Path) -> Path:
    """The workspace root that holds ``lane`` (``<root>/.backseat/tasks/<slug>``)."""
    return lane.parents[2]


#: Registered-workspace lookup keyed by normalized path: ``(id, name, path)``.
WsIndex = dict[str, tuple[int, str, str]]


def _ws_index() -> WsIndex:
    """Every registered workspace by normalized path, for one search request.

    One pass over the registry feeds both the ``?ws=`` hrefs and the
    Workspace column, so the ids, names and paths can never disagree.
    """
    index: WsIndex = {}
    for ws_id, p in workspace_service.list_workspaces_with_ids():
        index[workspace_service._normalize(p)] = (ws_id, workspace_service.display_name(p), p)
    return index


def _ws_entry(project: str | None, ws_index: WsIndex) -> tuple[int, str, str] | None:
    """The registered workspace a search hit's project belongs to, or None.

    ``project`` is the hit's absolute dir (unrecoverable -> None); an
    unregistered dir simply has no entry, which the caller renders as ``N/A``.
    """
    if not project:
        return None
    return ws_index.get(workspace_service._normalize(project))


def _task_row(
    result: SessionSearchResult, lane: Path, ws_index: WsIndex
) -> HomepageResult:
    """Enrich a resolved task hit: its lane for the goal prompt and status.

    The row's ``provider`` is always the chat's own provider (its key prefix),
    even on a task row -- the task name rides ``task_name`` (rendered as the
    prompt cell's heading) so the Provider column never holds a lane slug.

    ``lane`` is always present: ``homepage_search`` drops a marker hit whose
    lane cannot be resolved rather than passing it here. A lane in an
    unregistered workspace has no ``/ws/`` id, so its href falls back to the
    chat link; the Workspace column reads the lane's workspace either way.
    """
    provider = _extract_provider_from_key(result.key) or ""
    # The lane's own workspace, not the chat's directory: a package-cwd session
    # runs in a sub-directory of it, which is no registered workspace.
    entry = _ws_entry(str(_lane_root(lane)), ws_index)
    ws_name, ws_path = (entry[1], entry[2]) if entry else ("", "")
    ws_id = entry[0] if entry else None
    info = task_service._lane_info(lane)
    href = (
        f"/ws/{ws_id}/tasks/{lane.name}"
        if ws_id is not None
        else f"/chat/{provider}/{result.native_id}"
    )
    return HomepageResult(
        href=href,
        prompt=_prompt_excerpt(_read_text(lane / "goal.md")),
        provider=provider,
        mtime=result.mtime,
        status=info.status,
        badge=info.badge,
        workspace=ws_name,
        workspace_path=ws_path,
        task_name=lane.name,
    )


def _operator_lane(result: SessionSearchResult) -> Path | None:
    """The task lane an operator-session hit belongs to, or None.

    The operator tag's slug names the lane; the lane-existence check also
    disambiguates a task-less operator tag, whose slug position holds the
    phase instead.
    """
    project = result.project
    if not project or not result.operator_slug:
        return None
    lane = Path(project) / ".backseat" / "tasks" / result.operator_slug
    return lane if lane.is_dir() else None


def homepage_search(query: str = "", limit: int = 20) -> list[HomepageResult]:
    """Homepage search rows: task chats (deduped, enriched) interleaved with
    other chats in chat-search order.

    All hits for one task collapse into a single row -- managed chats (root
    UUID marker) and operator chats (slug marker) alike -- keyed by the task's
    lane, keeping the first hit's sort position and metadata. A hit whose task
    lane no longer resolves (managed or operator) is harness-internal and is
    dropped: a marker-bearing session is a task by definition, so it is never
    shown as an ordinary chat. Ask sessions are dropped outright: they are the
    harness's advisory session on a task, so they are neither a task-history
    row nor an ordinary chat.
    """
    # Extra raw results so task dedup still fills the row cap.
    raw = search_all_sessions(query, limit * 3)

    ws_index = _ws_index()
    lane_index: dict[str, dict[str, Path]] = {}

    seen_tasks: set[tuple[str, str]] = set()
    rows: list[HomepageResult] = []
    for result in raw:
        if len(rows) >= limit:
            break

        if result.classification == "ask":
            # Advisory sessions belong to the task page's Ask button, not to
            # search results: never a task row, never an ordinary chat row.
            continue
        if result.classification == "backseat task":
            lane = _task_lane(result, lane_index, ws_index)
            if lane is None:
                # A session carrying a real START SESSION marker is a managed
                # task by definition, so it must never surface as an ordinary
                # chat. When its lane cannot be resolved -- the task was
                # deleted, its workspace is unregistered, or its project is
                # unrecoverable -- drop it, the same rule an operator hit with
                # no lane already follows.
                continue
            # Keyed by the lane's workspace: two sessions of one task run in
            # different directories but share it, so they give one row.
            key = (workspace_service._normalize(_lane_root(lane)), lane.name)
            if key in seen_tasks:
                continue
            seen_tasks.add(key)
            rows.append(_task_row(result, lane, ws_index))
        elif result.classification == "operator":
            lane = _operator_lane(result)
            if lane is None:
                continue
            key = (workspace_service._normalize(_lane_root(lane)), lane.name)
            if key in seen_tasks:
                continue
            seen_tasks.add(key)
            rows.append(_task_row(result, lane, ws_index))
        else:
            provider = _extract_provider_from_key(result.key) or ""
            # A chat in a registered workspace carries ``?ws=`` so its transcript
            # can offer Generate Task; an unmapped chat stays bare.
            entry = _ws_entry(result.project, ws_index)
            href = f"/chat/{provider}/{quote(result.native_id, safe='')}"
            if entry is not None:
                href = f"{href}?ws={entry[0]}"
            rows.append(
                HomepageResult(
                    href=href,
                    prompt=result.prompt,
                    provider=provider,
                    mtime=result.mtime,
                    workspace=entry[1] if entry else "",
                    workspace_path=entry[2] if entry else "",
                )
            )
    return rows