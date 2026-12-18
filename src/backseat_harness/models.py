"""Core data models and the on-disk contract for a task lane.

These dataclasses are the stable seam that a future orchestrator (e.g. a
workspace-templates tool) reads without importing the loop machinery. Every
model here round-trips to plain JSON via ``to_dict`` / ``from_dict`` so the
``.backseat/tasks/<slug>/`` files stay tool-agnostic.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Any

# Bump when the on-disk shape of any task file changes incompatibly.
SCHEMA_VERSION = 3


class VerdictKind(str, Enum):
    """What the operator decided after reviewing a managed turn."""

    CONTINUE = "continue"
    DONE = "done"
    ASK_HUMAN = "ask_human"
    PROBLEM = "problem"


class TaskStatus(str, Enum):
    """Lifecycle of a single task lane.

    ``continue`` = keep running (safe to auto-resume if abandoned); ``blocked``
    = needs a human (``ask_human``, a takeover, or harness budget exhaustion);
    ``complete`` = terminal and implicitly approved. There is deliberately no
    ``failed``: the harness cannot fail a goal, it can only run out of budget,
    which is ``blocked``.
    """

    CONTINUE = "continue"
    BLOCKED = "blocked"
    COMPLETE = "complete"


@dataclass(frozen=True)
class Next:
    """What the operator wants the next managed turn to be: the ``next`` object.

    ``prompt`` is the exact prompt to send, or None to send the one just sent
    again. ``cwd`` is the operator's own text for the directory of the next
    turn (None when it set none), kept as written here: ``cwd.resolve_cwd``
    checks it and the loop turns it into a session key. ``reset_context``
    starts the next turn in a brand-new session.
    """

    prompt: str | None = None
    cwd: Any = None
    reset_context: bool = False

    @classmethod
    def from_dict(cls, data: Any) -> Next:
        if not isinstance(data, dict):
            raise ValueError("next must be an object or null")
        prompt = data.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise ValueError("next.prompt must be a string or null")
        return cls(
            prompt=prompt,
            cwd=data.get("cwd"),
            reset_context=bool(data.get("reset_context", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "cwd": self.cwd,
            "reset_context": self.reset_context,
        }


@dataclass(frozen=True)
class Verdict:
    """The operator's structured output, parsed from its final message.

    The harness is the only writer to disk; ``checklist_update`` is a merge
    delta (see checklist.py) applied by the harness, never written verbatim.
    ``next`` is None for a verdict that queues nothing (``done``, ``ask_human``)
    and behaves as a null prompt, no cwd and no reset anywhere it is read.
    """

    kind: VerdictKind
    next: Next | None = None
    checklist_update: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Verdict:
        raw = data.get("verdict", "")
        try:
            kind = VerdictKind(raw)
        except ValueError as exc:
            raise ValueError(f"unknown verdict kind: {raw!r}") from exc
        # The flat shape is not read: a top-level reset_context ignored here
        # would silently drop a reset the operator asked for, so both flat keys
        # make the envelope invalid and the caller re-asks.
        for flat in ("next_prompt", "reset_context"):
            if flat in data:
                raise ValueError(f"{flat} is not a verdict field; use the next object")
        raw_next = data.get("next")
        update = data.get("checklist_update") or {}
        if not isinstance(update, dict):
            raise ValueError("checklist_update must be an object")
        return cls(
            kind=kind,
            next=None if raw_next is None else Next.from_dict(raw_next),
            checklist_update=update,
            notes=data.get("notes", "") or "",
            schema_version=int(data.get("v", SCHEMA_VERSION)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.schema_version,
            "verdict": self.kind.value,
            "next": self.next.to_dict() if self.next is not None else None,
            "checklist_update": self.checklist_update,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class TurnOutcome:
    """Result of a single managed-agent turn (one CLI process invocation)."""

    exit_code: int
    timed_out: bool
    duration_s: float
    native_session_id: str | None = None
    transcript_bytes: int = 0

    @property
    def had_problem(self) -> bool:
        """Uniform-exit philosophy: any nonzero exit or timeout is a hint only."""
        return self.timed_out or self.exit_code != 0


@dataclass(frozen=True)
class Generation:
    """One managed-session generation within a task's compaction chain.

    A new generation begins when the transcript is compacted by re-forking into
    a fresh session (see compact.py). ``n`` is the ordinal in the ``<meta>``
    marker; ``native_id`` is captured from the provider, never minted by us.
    """

    n: int
    native_id: str | None = None
    transcript_bytes: int = 0
    mtime: float = 0.0
    #: The provider this generation's chat runs under. Always written; a reader
    #: that finds it absent falls back to its session's provider.
    provider: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "native_id": self.native_id,
            "transcript_bytes": self.transcript_bytes,
            "mtime": self.mtime,
            "provider": self.provider,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Generation:
        return cls(
            n=int(data["n"]),
            native_id=data.get("native_id"),
            transcript_bytes=int(data.get("transcript_bytes", 0)),
            mtime=float(data.get("mtime", 0.0)),
            provider=data.get("provider"),
        )


#: Key of the session that runs in the workspace root.
ROOT_CWD = "."


class BindingFormatError(ValueError):
    """``binding.json`` is not in the v3 format this version reads.

    There is no migration and no reading of an older file: the message tells the
    owner to finish the task on the version that wrote it.
    """


OLD_FORMAT_MESSAGE = (
    "binding.json is in an older format (v2). This version reads v3 and does not "
    "migrate. Finish this task on the previous backseat-harness version."
)


@dataclass
class Session:
    """One managed chat chain: a root UUID and its generations, in one cwd.

    Identity is the ``<meta>START SESSION <root_uuid> #n</meta>`` marker in the
    managed session's first user message; the binding file is a recoverable
    cache, not the source of truth. If lost, the chain is reconstructible by
    searching for the marker. ``cwd`` is the session's key in the binding: the
    directory it runs in, relative to the workspace root (``.`` for the root).
    """

    root_uuid: str
    provider: str
    generations: list[Generation] = field(default_factory=list)
    cwd: str = ROOT_CWD
    #: The lane iteration (``TaskState.iteration``) of this session's last
    #: turn; 0 for a session that has not run one. Lets a reader tell how stale
    #: a session is, now that one lane iteration counter serves every session.
    last_iteration: int = 0

    @property
    def current(self) -> Generation | None:
        return self.generations[-1] if self.generations else None

    def next_generation(self, n: int, provider: str) -> Session:
        """Return a copy of this session with a fresh generation appended.

        The new generation is stamped with ``provider`` and ``self.provider`` is
        synced to it, so the session-level provider always names the current
        chat's.
        """
        gens = list(self.generations)
        gens.append(Generation(n=n, provider=provider, mtime=time.time()))
        return replace(self, provider=provider, generations=gens)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_uuid": self.root_uuid,
            "provider": self.provider,
            "last_iteration": self.last_iteration,
            "generations": [g.to_dict() for g in self.generations],
        }

    @classmethod
    def from_dict(cls, cwd: str, data: dict[str, Any]) -> Session:
        return cls(
            root_uuid=data["root_uuid"],
            provider=data["provider"],
            generations=[Generation.from_dict(g) for g in data.get("generations", [])],
            cwd=cwd,
            last_iteration=int(data.get("last_iteration", 0)),
        )


@dataclass
class Binding:
    """The task's sessions, keyed by cwd, and which one ran last.

    ``current_cwd`` is the key of the most recent managed turn's session. The
    JSON key is ``current``; the attribute is not named ``current`` because
    ``Session.current`` means the newest generation.
    """

    sessions: dict[str, Session] = field(default_factory=dict)
    current_cwd: str = ROOT_CWD
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def root_only(
        cls,
        root_uuid: str,
        provider: str,
        generations: list[Generation] | None = None,
    ) -> Binding:
        """A binding with the one root session, which is the current one."""
        session = Session(
            root_uuid=root_uuid, provider=provider, generations=list(generations or [])
        )
        return cls(sessions={ROOT_CWD: session})

    @property
    def current_session(self) -> Session | None:
        return self.sessions.get(self.current_cwd)

    def with_session(self, session: Session) -> Binding:
        """A copy holding ``session`` under its cwd, stamped with this version."""
        sessions = {**self.sessions, session.cwd: session}
        return replace(self, sessions=sessions, schema_version=SCHEMA_VERSION)

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.schema_version,
            "current": self.current_cwd,
            "sessions": {cwd: s.to_dict() for cwd, s in self.sessions.items()},
        }

    @classmethod
    def from_dict(cls, data: Any) -> Binding:
        """Parse a v3 binding; raise ``BindingFormatError`` for anything older.

        Older means no ``sessions`` map or a ``v`` below 3, whatever else the
        file holds (a v2 or v1 object, a list, ``{}``). Checked first so an old
        file is a named error rather than a ``KeyError`` further down.
        """
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            raise BindingFormatError(OLD_FORMAT_MESSAGE)
        try:
            version = int(data.get("v", 0))
        except (TypeError, ValueError):
            raise BindingFormatError(OLD_FORMAT_MESSAGE) from None
        if version < SCHEMA_VERSION:
            raise BindingFormatError(OLD_FORMAT_MESSAGE)
        return cls(
            sessions={cwd: Session.from_dict(cwd, raw) for cwd, raw in data["sessions"].items()},
            current_cwd=data.get("current") or ROOT_CWD,
            schema_version=version,
        )


@dataclass
class TaskState:
    """Mutable status of a task lane, persisted to state.json."""

    slug: str
    status: TaskStatus = TaskStatus.CONTINUE
    iteration: int = 0
    #: Why the lane is in a terminal state (an ``ask_human`` question or a
    #: budget guard). Empty while the lane is ``continue``.
    reason: str = ""
    updated_at: float = field(default_factory=time.time)
    schema_version: int = SCHEMA_VERSION

    def touch(self) -> TaskState:
        self.updated_at = time.time()
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.schema_version,
            "slug": self.slug,
            "status": self.status.value,
            "iteration": self.iteration,
            "updated_at": self.updated_at,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskState:
        return cls(
            slug=data["slug"],
            status=TaskStatus(data.get("status", TaskStatus.CONTINUE.value)),
            iteration=int(data.get("iteration", 0)),
            reason=data.get("reason", "") or "",
            updated_at=float(data.get("updated_at", time.time())),
            schema_version=int(data.get("v", SCHEMA_VERSION)),
        )


def _ledger_next(raw: Any) -> Next | None:
    """A ledger line's ``next``, or None for a null, absent or unreadable one."""
    try:
        return None if raw is None else Next.from_dict(raw)
    except ValueError:
        return None


def _ledger_steps(raw: Any) -> tuple[str, ...]:
    """A ledger line's ``steps_changed``: a list of step ids, else ``()``.

    An absent key, a non-list and a list holding anything but strings all read
    as no recorded changes rather than failing the line.
    """
    if not isinstance(raw, list) or not all(isinstance(s, str) for s in raw):
        return ()
    return tuple(raw)


@dataclass(frozen=True)
class LedgerEntry:
    """One append-only record of a completed iteration (ledger.jsonl)."""

    iteration: int
    generation: int
    verdict: VerdictKind
    exit_code: int
    timed_out: bool
    duration_s: float
    notes: str = ""
    #: The verdict's ``next`` object: the exact prompt the operator sent the
    #: managed agent for the next turn, the cwd it named, and whether it
    #: abandoned the session chat (fresh context next turn). None for terminal
    #: verdicts that queue nothing. Recording it makes the ledger a full audit
    #: trail of the conversation the operator drove. A line written before
    #: ``next`` existed (flat ``next_prompt`` / ``reset_context`` keys) reads
    #: back as None: those keys are not read.
    next: Next | None = None
    #: The session key (the cwd, relative to the workspace root) of the turn this
    #: line reviews, and ``generation`` is that session's. None on a plan line,
    #: which spawns nothing, like ``model``, and on a line written before the
    #: field existed.
    cwd: str | None = None
    at: float = field(default_factory=time.time)
    #: "review" (after a managed turn) or "plan" (operator only, no turn).
    phase: str = "review"
    #: The model id the harness composed into this turn's ``--model`` -- what it
    #: asked for, not what served: read from the spawn's own flags rather than
    #: re-resolved when the line is written (the verdict being persisted may
    #: already have rewritten the active step's slot). The ask can be refused:
    #: a provider rejection ends the turn with no reply, and the review line
    #: still carries the refused id -- so a line never proves its model served.
    #: None when no ``--model`` was composed at all -- no step slot, no
    #: ``[models]`` default, no ``[harness].model``, none in the owner's
    #: ``extra_args`` -- and on every plan-phase line, which spawns nothing; a
    #: refusal is not None, it keeps the refused id. The provider's own default
    #: is not knowable from here, so none is claimed. Lines written before the
    #: field existed read back as None.
    model: str | None = None
    #: The task owner's brief in force from this plan call onward (``run <slug>
    #: "<text>"`` on a lane with a goal). Recorded on the plan line that opens
    #: the run -- where the owner's words enter the conversation the ledger
    #: audits -- and never repeated on the run's review lines: one record per
    #: brief. The brief is run-scoped, so the record is history, not standing
    #: steering. None on review lines and on runs without a brief. Lines
    #: written before the field existed read back as None.
    owner_brief: str | None = None
    #: The ids of the checklist steps whose saved entry changed in this call's
    #: merge, compared with the checklist the merge started from: steps that
    #: were added, or whose status, title, notes, evidence, artifacts or model
    #: changed. A step the verdict echoed back unchanged is not listed, and a
    #: call whose verdict changes nothing (an exhausted one) lists none. Lines
    #: written before the field existed read back as ``()``.
    steps_changed: tuple[str, ...] = ()
    #: The operator call's own chat, as ``history_provider:native_id`` (the shape
    #: the web chat viewer takes), when the provider reported one; None when it
    #: did not and on lines written before the field existed. When a call was
    #: re-asked, the last attempt's chat.
    operator_session: str | None = None
    #: The managed chat of the turn this review line judges, as
    #: ``history_provider:native_id``, from the session binding's resolved id.
    #: None on a plan line, which spawns no turn, when the turn left no id, and
    #: on lines written before the field existed.
    managed_session: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            # Derived, never read back: `at` stays the float so sorting and
            # arithmetic on the audit trail are unaffected, and this is what a
            # human reads. Written local-time with an offset rather than UTC so
            # the wall-clock in a log line matches the one in the terminal.
            "at_local": datetime.fromtimestamp(self.at).astimezone().isoformat(
                timespec="seconds"
            ),
            "phase": self.phase,
            "model": self.model,
            "iteration": self.iteration,
            "generation": self.generation,
            "cwd": self.cwd,
            "verdict": self.verdict.value,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_s": self.duration_s,
            "notes": self.notes,
            "next": self.next.to_dict() if self.next is not None else None,
            "owner_brief": self.owner_brief,
            "steps_changed": list(self.steps_changed),
            "operator_session": self.operator_session,
            "managed_session": self.managed_session,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LedgerEntry:
        return cls(
            iteration=int(data["iteration"]),
            generation=int(data.get("generation", 1)),
            verdict=VerdictKind(data["verdict"]),
            exit_code=int(data.get("exit_code", 0)),
            timed_out=bool(data.get("timed_out", False)),
            duration_s=float(data.get("duration_s", 0.0)),
            notes=data.get("notes", "") or "",
            next=_ledger_next(data.get("next")),
            cwd=data.get("cwd") or None,
            at=float(data.get("at", time.time())),
            phase=data.get("phase", "review") or "review",
            # Absent on lines written before the field existed; an empty id is
            # not one either (config parsing drops those), so both read None.
            model=data.get("model") or None,
            owner_brief=data.get("owner_brief") or None,
            steps_changed=_ledger_steps(data.get("steps_changed")),
            operator_session=data.get("operator_session") or None,
            managed_session=data.get("managed_session") or None,
        )


@dataclass(frozen=True)
class TaskResult:
    """Return value of run_task: the terminal outcome of a task lane."""

    slug: str
    status: TaskStatus
    iterations: int
    final_verdict: VerdictKind | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "status": self.status.value,
            "iterations": self.iterations,
            "final_verdict": self.final_verdict.value if self.final_verdict else None,
            "reason": self.reason,
        }
