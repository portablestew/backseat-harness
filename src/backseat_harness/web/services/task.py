"""Workspace-page task service (step 5.1, 7.1, 7.3).

Wraps the seams from 2-plan.md §5 so routes/templates stay thin:

- :func:`sanitize_slug` — task name → valid dirname (``[a-z0-9_-]+``).
- :func:`create_task` — writes **only** ``.backseat/tasks/<slug>/goal.md``
  (V8/V29: no ``state.json``/``checklist.json``; the daemon picks the lane
  up at the next check-in, and ``claim_task`` auto-registers the workspace
  on first run — no CLI call needed).
- :func:`list_incomplete` / :func:`list_recent` — filesystem scan of the
  workspace's ``tasks/`` dir joined with ``storage.load_state`` for status,
  sorted by ``state.updated_at`` desc; a lane with no ``state.json`` yet
  reads as ``pending`` with the ``goal.md`` mtime.
- :func:`resolve_workspace` — sqlite ``workspaces.id`` → path (stable
  across path renames).
- :func:`load_task` — loads goal.md, state.json, checklist.json, and any
  transcript.md for the read-only task viewer (step 7.1).
- :func:`run_task_detached` — launches ``backseat-harness run <slug> [brief]``
  for the task in a detached subprocess (step 7.3).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from backseat_harness import db, history, manager, spawn, storage
from backseat_harness.config import (
    DEFAULT_MANAGER_PROVIDER,
    STAGING_PREFIX,
    TaskPaths,
    is_task_lane,
    load_config,
    sanitize_slug,
)
from backseat_harness.models import BindingFormatError, TaskStatus
from backseat_harness.providers import get_provider
from backseat_harness.spawn import cli_argv
from backseat_harness.web.paths import resolve_inside


def create_task(workspace: Path | str, name: str, goal: str) -> str:
    """Create ``.backseat/tasks/<slug>/goal.md`` with ``goal``; return slug.

    Writes the goal file only — never ``state.json``/``checklist.json``
    (V29). Raises ``ValueError`` for an unusable name and
    ``FileExistsError`` when the lane's ``goal.md`` already exists.
    """
    slug = sanitize_slug(name)
    task_dir = Path(workspace).expanduser().resolve() / ".backseat" / "tasks" / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    goal_path = task_dir / "goal.md"
    if goal_path.exists():
        raise FileExistsError(f"task {slug!r} already exists at {goal_path}")
    goal_path.write_text((goal or "").rstrip() + "\n", encoding="utf-8")
    return slug


#: Status of a lane that has no ``state.json`` yet: it has never run.
PENDING_STATUS = "pending"


def status_value(task_dir: Path, status: TaskStatus | str) -> str:
    """The lane's status string, the one derivation every listing and page uses.

    ``storage.load_state`` answers a missing ``state.json`` with the
    ``TaskState`` default (``continue``); that default must not leak through,
    so a lane with no ``state.json`` reads :data:`PENDING_STATUS` instead.
    """
    if not (task_dir / "state.json").exists():
        return PENDING_STATUS
    return status.value if isinstance(status, TaskStatus) else str(status)


def badge_for(status: TaskStatus | str) -> str:
    """Status badge text: blocked → "needs attention", complete → "complete",
    continue → "in progress"; any other status keeps its own label."""
    value = status.value if isinstance(status, TaskStatus) else str(status)
    if value == TaskStatus.BLOCKED.value:
        return "needs attention"
    if value == TaskStatus.COMPLETE.value:
        return "complete"
    if value == TaskStatus.CONTINUE.value:
        return "in progress"
    return value


def format_uptime(seconds: float) -> str:
    """How long the harness has been up, without a leading word.

    ``0 min`` under an hour, ``Hh MMm`` under a day, then
    ``N day(s), Hh MMm``. Every form carries its units, so no value reads as
    two different unit pairs. Negative input (clock skew) reads as zero.
    """
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        hours, rest = divmod(seconds, 3600)
        return f"{hours}h {rest // 60:02d}m"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    unit = "" if days == 1 else "s"
    return f"{days} day{unit}, {hours}h {rest // 60:02d}m"


def run_action_for(task_dir: Path, status: str) -> str:
    """Verb for the Run block, from the lane's state (goal.md:35).

    The label is chosen from the stored status alone, not from whether a
    harness is live right now. A lane with no ``state.json`` has never run, so
    the control starts it ("Run"). A ``continue`` lane is in flight ("Interrupt").
    Any other status is run again from the top ("Restart"). A run from this form
    with a brief passes ``--interrupt``, so a live harness is stopped first
    whichever verb is shown. One rule feeds both the label and the button so they
    cannot drift.
    """
    if not (task_dir / "state.json").exists():
        return "Run"
    if status == TaskStatus.CONTINUE.value:
        return "Interrupt"
    return "Restart"


@dataclass(frozen=True)
class TaskInfo:
    """One task lane for the workspace page listings."""

    slug: str
    status: str
    badge: str
    updated_at: float


def _raw_state_status(task_dir: Path) -> str | None:
    """Raw ``status`` string from ``state.json`` if it parses as JSON.

    ``TaskState.from_dict`` raises when a status value is not one of the enum
    members, which would coerce the lane to ``continue`` and hide the real
    value from the ``data-status`` hook; this fallback keeps unknown statuses
    visible (goal G5: unknown keeps the grey badge default).
    """
    try:
        raw = json.loads((task_dir / "state.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    value = raw.get("status") if isinstance(raw, dict) else None
    return value if isinstance(value, str) and value else None


def _lane_info(task_dir: Path) -> TaskInfo:
    slug = task_dir.name
    goal_path = task_dir / "goal.md"
    try:
        state = storage.load_state(TaskPaths(task_dir), slug)
        status = state.status
        updated_at = state.updated_at
        if not (task_dir / "state.json").exists():
            try:
                updated_at = goal_path.stat().st_mtime
            except OSError:
                pass
    except Exception:
        status = _raw_state_status(task_dir) or TaskStatus.CONTINUE
        try:
            updated_at = goal_path.stat().st_mtime
        except OSError:
            updated_at = task_dir.stat().st_mtime
    value = status_value(task_dir, status)
    return TaskInfo(slug=slug, status=value, badge=badge_for(value), updated_at=updated_at)


def list_tasks(workspace: Path | str) -> list[TaskInfo]:
    """Every task lane in the workspace, newest ``updated_at`` first."""
    tasks_dir = Path(workspace).expanduser().resolve() / ".backseat" / "tasks"
    if not tasks_dir.is_dir():
        return []
    lanes = [p for p in tasks_dir.iterdir() if is_task_lane(p)]
    infos = [_lane_info(p) for p in lanes]
    infos.sort(key=lambda i: (i.updated_at, i.slug), reverse=True)
    return infos


def list_incomplete(workspace: Path | str) -> list[TaskInfo]:
    """Active lanes: every lane whose status is not ``complete`` (V10 table,
    uncapped -- the original design lists all incomplete work)."""
    return [i for i in list_tasks(workspace) if i.status != TaskStatus.COMPLETE.value]


def list_complete(workspace: Path | str, limit: int | None = None) -> list[TaskInfo]:
    """Completed lanes, newest ``updated_at`` first: the analogue of
    ``list_incomplete`` for the "Completed tasks" section (goal G6).

    ``limit`` caps the listing to the most recent lanes; the workspace page
    shows only the latest ten completed tasks (``limit=10``). ``None`` keeps
    every completed lane.
    """
    complete = [i for i in list_tasks(workspace) if i.status == TaskStatus.COMPLETE.value]
    return complete if limit is None else complete[:limit]


def list_recent(workspace: Path | str, limit: int = 10) -> list[TaskInfo]:
    """The newest lanes across statuses, capped (V11; 10 per goal G6)."""
    return list_tasks(workspace)[:limit]


def list_recent_task_dirs(
    workspace: Path | str, limit: int = 3
) -> tuple[list[str], int]:
    """Newest task-lane directory names by the directory's **own** mtime.

    Returns ``(slugs, more)``: up to ``limit`` slugs, newest first, plus how
    many lanes were left out. The homepage "Tasks" column orders by the task
    directory's ``st_mtime`` as the goal asks, not ``TaskInfo.updated_at``
    (goal.md:25).
    """
    tasks_dir = Path(workspace).expanduser().resolve() / ".backseat" / "tasks"
    if not tasks_dir.is_dir():
        return [], 0
    lanes: list[tuple[float, str]] = []
    for lane in tasks_dir.iterdir():
        if not is_task_lane(lane):
            continue
        try:
            mtime = lane.stat().st_mtime
        except OSError:
            continue
        lanes.append((mtime, lane.name))
    lanes.sort(key=lambda item: (item[0], item[1]), reverse=True)
    slugs = [name for _, name in lanes]
    return slugs[:limit], max(0, len(slugs) - limit)


def _chat_href(key: object) -> str | None:
    """A chat-viewer URL for a stored session key, or None when unusable.

    The key is chat-mother-forker's own ``provider:conversation_id`` shape, which
    is exactly what ``/chat/<provider>/<conversation_id>`` accepts. A key built
    from a CLI's native id (kiro's ``sess_<uuid>``) is put into the store's form
    first (``history.normalize_key``), or the viewer would not find the chat.
    """
    if not isinstance(key, str) or not key:
        return None
    provider, sep, conversation_id = history.normalize_key(key).partition(":")
    if not sep or not provider or not conversation_id:
        return None
    return f"/chat/{provider}/{quote(conversation_id, safe='')}"


#: One operator call's log: ``iter-<iteration>.operator.<attempt>.log``.
#: Iteration is zero-padded, the attempt is not, so ordering is parsed rather
#: than trusted to the filename.
_OPERATOR_LOG_RE = re.compile(r"^iter-(\d+)\.operator\.(\d+)\.log$")


def _newest_operator_log(task_dir: Path) -> Path | None:
    """The lane's most recent operator-call log, or None when none was written."""
    logs_dir = task_dir / "logs"
    if not logs_dir.is_dir():
        return None
    newest: tuple[int, int] | None = None
    newest_path: Path | None = None
    for path in logs_dir.iterdir():
        match = _OPERATOR_LOG_RE.match(path.name)
        if match is None or not path.is_file():
            continue
        key = (int(match.group(1)), int(match.group(2)))
        if newest is None or key > newest:
            newest, newest_path = key, path
    return newest_path


def _operator_transcript_href(ws_path: Path, slug: str, task_dir: Path) -> str | None:
    """The newest operator call's transcript URL, or None.

    The per-call log is the exact record of which stored session the last
    operator invocation used, and it is already on disk. Reading it avoids a
    content search at page load, and it still resolves the most recent operator
    session for a lane that ran before this link existed. The provider adapter
    parses the id out of the same event stream it parses for a managed turn.
    """
    path = _newest_operator_log(task_dir)
    if path is None:
        return None
    try:
        config = load_config(ws_path, slug)
        provider = get_provider(config.operator.provider)
        text = path.read_text(encoding="utf-8", errors="replace")
        native_id = provider.parse_result(0, text, text)
    except Exception:
        # A diagnostic link is never worth failing the page for: an unregistered
        # operator provider, an unreadable log, or a stream with no id all leave
        # the row out, exactly as a lane that never ran does.
        return None
    if not native_id:
        return None
    return _chat_href(f"{provider.history_provider}:{native_id}")


def _manager_transcript_href(task_dir: Path) -> str | None:
    """The generate-task manager's transcript URL, when the lane records one.

    A lane promoted from a generation carries the manager call's
    ``provider:conversation_id`` in ``manager.json`` (see manager.PROVENANCE_KEYS).
    A hand-written lane has no manifest, so it has no manager transcript.
    """
    manifest = manager.read_manifest(task_dir)
    if manifest is None:
        return None
    return _chat_href(manifest.get("manager_session"))


def _session_href(session) -> str | None:
    """The live-transcript URL of one session: its newest generation with an id.

    So a generation whose first turn has not reported an id yet still points at
    the previous turn's still-readable chat. The provider is the generation's
    own, so a chat started under another CLI before a switch opens under the
    store that holds it; a generation with none falls back to its session's.
    """
    gen = next((g for g in reversed(session.generations) if g.native_id), None)
    if gen is None:
        return None
    try:
        history_provider = get_provider(gen.provider or session.provider).history_provider
    except Exception:
        return None
    return _chat_href(f"{history_provider}:{gen.native_id}")


def _managed_transcript_href(task_dir: Path) -> str | None:
    """The managed session's live-transcript URL, or None.

    ``binding.json`` names the current generation's native session id, so the
    regular chat viewer can render the *session* -- which the CLI keeps writing
    as a turn runs -- rather than the ``transcript.md`` snapshot the loop only
    rewrites once a turn ends. The page link is the current session's (the one
    the last turn ran in); every session's own link is in the Sessions table.
    """
    try:
        binding = storage.load_binding(TaskPaths(task_dir))
    except Exception:
        return None
    session = binding.current_session if binding is not None else None
    if session is None:
        return None
    return _session_href(session)


#: Badge text for each :func:`manager.generation_state` value.
GENERATION_BADGES = {
    "generating": "generating",
    "failed": "generation failed",
    "interrupted": "interrupted",
}

#: Reason shown on an interrupted row when the manifest has none.
INTERRUPTED_REASON = "the generator stopped before it finished"


def list_generating(workspace: Path | str) -> list[dict]:
    """Generation staging dirs to show above the task lanes, newest first.

    Each dict has ``name`` (the ``_gen-*`` dir), ``status`` and ``badge`` (from
    :data:`GENERATION_BADGES`), ``reason``, ``source_key``, ``source_kind``
    (``"file"`` for a goals document, else ``"chat"``), ``source_path`` (the
    document's path for a file source, else empty), and ``created_at``.
    A staging dir has no task page, so these are plain rows, not links. A dir
    with no readable manifest, or one :func:`manager.generation_state` leaves
    out, is skipped.
    """
    tasks_dir = Path(workspace).expanduser().resolve() / ".backseat" / "tasks"
    if not tasks_dir.is_dir():
        return []
    rows: list[dict] = []
    for staging in tasks_dir.glob(f"{STAGING_PREFIX}*"):
        if not staging.is_dir():
            continue
        manifest = manager.read_manifest(staging)
        status = manager.generation_state(manifest) if manifest is not None else None
        if status is None:
            continue
        reason = str(manifest.get("reason") or "")
        if status == "interrupted" and not reason:
            reason = INTERRUPTED_REASON
        created = manifest.get("created_at")
        source_key = str(manifest.get("source_key") or "")
        is_file = manager.is_file_source(source_key)
        # A goals-file key has no chat to link: the row shows its path instead.
        provider, _, conversation_id = ("" if is_file else source_key).partition(":")
        rows.append(
            {
                "name": staging.name,
                "status": status,
                "badge": GENERATION_BADGES[status],
                "reason": reason,
                "source_key": source_key,
                "source_kind": "file" if is_file else "chat",
                "source_path": manager.file_source_label(source_key) if is_file else "",
                "provider": provider,
                "conversation_id": conversation_id,
                # The manager call's stored session, written as soon as the
                # call reports an id. It is the one place a generation in
                # flight or parked can be observed, so the row links it.
                "manager_href": _chat_href(manifest.get("manager_session")),
                "created_at": float(created) if isinstance(created, int | float) else 0.0,
            }
        )
    rows.sort(key=lambda row: (row["created_at"], row["name"]), reverse=True)
    return rows


def resolve_workspace(ws_id: int) -> Path | None:
    """Workspace path for a sqlite ``workspaces.id`` (URL key), or None."""
    from backseat_harness import db

    try:
        ws_int = int(ws_id)
    except (TypeError, ValueError):
        return None
    with db.open_db() as conn:
        row = conn.execute(
            "SELECT path FROM workspaces WHERE id = ?", (ws_int,)
        ).fetchone()
    return Path(row["path"]) if row is not None else None


@dataclass(frozen=True)
class SessionRow:
    """One managed session of a task (one cwd), as the Sessions table shows it.

    Carries no root UUID: a UUID is the session's identity in the chat history
    and the page has no use for it. ``href`` is the chat-viewer URL of the
    session's newest generation that recorded an id, or None before one has.
    """

    cwd: str
    provider: str
    #: Newest generation number; None for a session that has not run a turn.
    generation: int | None
    #: The lane iteration of the session's last turn; 0 if it has not run one.
    last_iteration: int
    current: bool
    href: str | None


def _task_sessions(task_dir: Path) -> list[SessionRow]:
    """Every session of the lane in the binding's order, the current one marked.

    Empty when the lane has no binding or one this version does not read: the
    page never fails on this read.
    """
    try:
        binding = storage.load_binding(TaskPaths(task_dir))
    except Exception:
        return []
    if binding is None:
        return []
    return [
        SessionRow(
            cwd=session.cwd,
            provider=session.provider,
            generation=session.current.n if session.current else None,
            last_iteration=session.last_iteration,
            current=session.cwd == binding.current_cwd,
            href=_session_href(session),
        )
        for session in binding.sessions.values()
    ]


@dataclass(frozen=True)
class TaskDetail:
    """Complete task data for the read-only viewer (step 7.1)."""

    slug: str
    goal: str
    status: str
    badge: str
    run_action: str
    provider: str
    iteration: int
    generation: int
    reason: str
    updated_at: float
    checklist: dict
    remarks: list[str]
    #: Uptime of the harness holding the lane, or the reason it is not running.
    uptime: str
    #: Status colour for ``uptime``: ``up`` (live), ``stalled`` (continue, not
    #: running), or ``neutral`` (anything else).
    uptime_tone: str
    #: The brief of the run in flight, from its run-request.json; None when the
    #: run was bare or there is no journal.
    user_brief: str | None
    #: The checklist step IDs whose status is ``active``, in checklist order;
    #: empty when no step is active, so the Status table shows no Active row.
    active_step_ids: list[str]
    #: Per-step artifact entries for the evidence cell (D3, D14, review R12):
    #: step ID -> ordered ``{"text": stored_string, "href_path": str | None}``.
    #: ``href_path`` is the stored string quoted for a URL, set only when that
    #: string is a workspace-relative path resolving to an existing file or
    #: directory inside the workspace (directories gain a trailing slash). A
    #: rooted/absolute/UNC string is refused (C1, review F1), so it stays plain
    #: text and no absolute href is produced. The template adds the
    #: ``/ws/{ws_id}/files/`` prefix because ``ws_id`` is its to know.
    step_artifacts: dict[str, list[dict]]
    #: Owner remarks recorded by ``steer`` in the lane's append-only
    #: ``owner-remarks.jsonl`` -- a separate channel from the checklist's own
    #: ``remarks``, rendered under its own heading.
    owner_remarks: list[str] = field(default_factory=list)
    #: Chat-viewer URL for the managed session itself (the live one), when the
    #: lane's binding records a native session id.
    managed_href: str | None = None
    #: Chat-viewer URL for the newest operator call, when one was logged.
    operator_href: str | None = None
    #: Chat-viewer URL for the generate-task manager, when the lane was promoted
    #: from a generation that recorded its session.
    manager_href: str | None = None
    #: One line saying the lane's ``binding.json`` is in an older format this
    #: version does not read; None for a v3 binding or none at all.
    binding_note: str | None = None
    #: One row per managed session (cwd) in the binding's order; empty when the
    #: lane has none or its binding is in an older format.
    sessions: list[SessionRow] = field(default_factory=list)


def _task_provider(ws_path: Path, task_dir: Path) -> str:
    """The provider that owns this lane, for the Status table's first row.

    A lane's ``binding.json`` is authoritative when present -- it records which
    CLI owns the lane's session chain (same precedence as
    ``cli._managed_provider``). A never-run lane has no binding, so it falls
    back to the workspace's configured ``[harness]`` provider; an unreadable
    binding or config resolves to the manager default rather than failing the
    page.
    """
    try:
        binding = storage.load_binding(TaskPaths(task_dir))
        session = binding.current_session if binding is not None else None
        if session is not None and session.provider:
            return session.provider
    except Exception:
        pass
    try:
        return load_config(ws_path).provider or DEFAULT_MANAGER_PROVIDER
    except Exception:
        return DEFAULT_MANAGER_PROVIDER


def _task_generation(task_dir: Path) -> int:
    """The current session's newest generation number, for the Generation row.

    1 when the lane has no binding, no session or a session with no generation,
    and when the binding cannot be read: the page never fails on this read.
    """
    try:
        binding = storage.load_binding(TaskPaths(task_dir))
        session = binding.current_session if binding is not None else None
        if session is not None and session.current is not None:
            return session.current.n
    except Exception:
        pass
    return 1


def _lane_uptime(ws_path: Path, slug: str, status: str) -> tuple[str, str]:
    """``(text, tone)`` for the Status table's Uptime row.

    A live harness reads its uptime (``up``). Otherwise a lane still marked
    ``continue`` has stopped without finishing (``stalled``, "not running"), and
    any other lane has nothing running to report (``neutral``, "N/A"). The start
    is the one recorded at claim, so a recycled pid reads as not running.
    """
    with db.open_db() as conn:
        row = db.get_task(conn, ws_path, f".backseat/tasks/{slug}")
    if row is not None and row["harness_start"] is not None and db.pid_live(
        row["harness_pid"], row["harness_start"]
    ):
        return format_uptime(time.time() - row["harness_start"]), "up"
    if status == TaskStatus.CONTINUE.value:
        return "not running", "stalled"
    return "N/A", "neutral"


def _artifact_href(ws_path: Path, task_dir: Path, text: str) -> str | None:
    """The ``href_path`` for one stored artifact string, or None.

    A workspace-relative resolution wins; otherwise the same string is tried
    relative to the task lane, so the ``docs/2-plan.md`` an operator writes in
    the lane links to ``.backseat/tasks/<slug>/docs/2-plan.md``. Both roots use
    C1's containment, and the emitted href is always the workspace-relative
    path the file route serves. Files and directories both link (the route
    renders a directory as a default listing); a directory href gains a
    trailing slash, matching the listing's own links. Anything that resolves
    to no existing file or directory -- a missing path, an outside or rooted
    path, a non-path string -- stays plain text with no marker.
    """
    base = ws_path.resolve()
    for root in (base, task_dir):
        candidate = resolve_inside(root, text)
        if candidate is None:
            continue
        try:
            is_dir = candidate.is_dir()
            if not is_dir and not candidate.is_file():
                continue
        except OSError:
            continue
        try:
            href = quote(candidate.relative_to(base).as_posix(), safe="/")
        except ValueError:
            return None
        return href + "/" if is_dir else href
    return None


def _step_artifacts(
    ws_path: Path, task_dir: Path, steps: dict
) -> dict[str, list[dict]]:
    """Artifact entries for the task page's evidence cells (D3, D14, D12).

    Every stored string stays visible as ``text``; ``href_path`` is set only
    when the string resolves to an existing file or directory either
    workspace-relative or, failing that, task-relative (see
    :func:`_artifact_href`).
    """
    result: dict[str, list[dict]] = {}
    for step_id, step in steps.items():
        stored = step.get("artifacts")
        if not isinstance(stored, list):
            continue
        entries = []
        for text in stored:
            if not isinstance(text, str):
                continue
            entries.append(
                {
                    "text": text,
                    "href_path": _artifact_href(ws_path, task_dir, text),
                }
            )
        if entries:
            result[step_id] = entries
    return result


def load_task(workspace: Path | str, slug: str) -> TaskDetail | None:
    """Load all task lane files for the read-only viewer.

    Returns None if the task lane doesn't exist.
    """
    ws_path = Path(workspace).expanduser().resolve()
    task_dir = ws_path / ".backseat" / "tasks" / slug
    if not task_dir.is_dir():
        return None

    goal_path = task_dir / "goal.md"
    checklist_path = task_dir / "checklist.json"

    # Load goal.md (always exists if task dir exists)
    try:
        goal = goal_path.read_text(encoding="utf-8").strip()
    except OSError:
        goal = ""

    # Load state.json
    try:
        from backseat_harness import storage
        state = storage.load_state(TaskPaths(task_dir), slug)
        status = status_value(task_dir, state.status)
        iteration = state.iteration
        reason = state.reason
        updated_at = state.updated_at
    except Exception:
        status = _raw_state_status(task_dir) or TaskStatus.CONTINUE.value
        iteration = 0
        reason = ""
        try:
            updated_at = goal_path.stat().st_mtime
        except OSError:
            updated_at = task_dir.stat().st_mtime

    # Load checklist.json
    try:
        from backseat_harness import checklist as checklist_mod
        checklist_obj = checklist_mod.load_checklist(checklist_path)
        checklist_data = checklist_obj.to_dict()
    except Exception:
        checklist_data = {"steps": {}, "remarks": []}
    steps = checklist_data.get("steps", {})
    active_step_ids = [
        step_id for step_id, step in steps.items() if step.get("status") == "active"
    ]

    uptime, uptime_tone = _lane_uptime(ws_path, slug, status)
    journal = storage.load_run_request(TaskPaths(task_dir))
    user_brief = (journal or {}).get("brief") or None
    try:
        owner_remarks = storage.read_owner_remarks(TaskPaths(task_dir))
    except Exception:
        # The page never fails on a diagnostic read.
        owner_remarks = []
    try:
        storage.load_binding(TaskPaths(task_dir))
        binding_note = None
    except BindingFormatError:
        binding_note = "older format (v2)"
    except Exception:
        # The page never fails on a diagnostic read.
        binding_note = None

    return TaskDetail(
        slug=slug,
        goal=goal,
        status=status,
        badge=badge_for(status),
        run_action=run_action_for(task_dir, status),
        provider=_task_provider(ws_path, task_dir),
        iteration=iteration,
        generation=_task_generation(task_dir),
        reason=reason,
        updated_at=updated_at,
        checklist=steps,
        remarks=checklist_data.get("remarks", []),
        uptime=uptime,
        uptime_tone=uptime_tone,
        user_brief=user_brief,
        active_step_ids=active_step_ids,
        step_artifacts=_step_artifacts(ws_path, task_dir, steps),
        owner_remarks=owner_remarks,
        managed_href=_managed_transcript_href(task_dir),
        operator_href=_operator_transcript_href(ws_path, slug, task_dir),
        manager_href=_manager_transcript_href(task_dir),
        binding_note=binding_note,
        sessions=_task_sessions(task_dir),
    )


def run_task_detached(
    workspace: Path | str, slug: str, brief: str | None = None, *, interrupt: bool = False
) -> None:
    """Launch ``backseat-harness run <slug> [brief]`` as a detached subprocess.

    The child's stdout and stderr are appended to the lane's ``daemon.log``, the
    same file the daemon's spawns write to, so a refusal or a crash is readable
    afterwards. ``interrupt`` adds ``--interrupt``, so a live lane is stopped
    before the run claims it. The call does not wait for the run.

    Args:
        workspace: Workspace root path (containing .backseat/)
        slug: Task slug to run
        brief: Optional brief text to pass to the run command
        interrupt: Stop a live lane and run with the brief (``run --interrupt``)
    """
    spawn.run_detached(workspace, slug, brief, interrupt=interrupt)


def generate_task_detached(workspace: Path | str, source_key: str, staging_name: str):
    """Launch ``backseat-harness generate-task`` for a chat as a detached subprocess.

    ``staging_name`` is the ``_gen-*`` dir the route already created with its
    ``queued`` manifest. The child writes its own pid into it first. Stdio
    is discarded and stdin is closed, because the child builds its own prompts.
    The Popen handle is returned but never waited on, so the request returns as
    soon as the child has started.
    """
    import subprocess
    import sys

    ws_path = Path(workspace).expanduser().resolve()
    cmd = cli_argv("-C", str(ws_path), "generate-task", source_key, "--staging", staging_name)
    if sys.platform == "win32":
        return subprocess.Popen(
            cmd,
            cwd=str(ws_path),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return subprocess.Popen(
        cmd,
        cwd=str(ws_path),
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
