"""Harness configuration and the ``.backseat/`` workspace layout.

Defaults live in code, then config resolves in layers of increasing precedence:
``~/.backseat/config.toml`` (user) → ``.backseat/config.toml`` (workspace) →
``.backseat/tasks/<slug>/config.toml`` (task, when a slug is given). Higher
layers win; arrays are replaced wholesale; ``[models]`` slot names merge per
key instead, since slots are shared vocabulary and a layer rebinds a name
rather than restating all of them; the task layer may override anything,
``[operator]`` included. The user layer derives from the home dir via
``_default_home``; the rest comes from an explicit workspace root, so the library
stays cwd-independent and orchestrator-friendly. Nothing here reads global state
at import time.
"""

from __future__ import annotations

import re
import sys
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import tomllib

# One hour default managed-turn timeout, per the design. A one-shot turn should
# bail rather than hang, so this is a hard ceiling enforced by spawn.run_with_timeout:
# it kills the whole process tree on expiry (a bare kill leaves an npm shim's
# child holding the output pipe) and bounds every teardown step after the
# deadline -- the pipe close included, for a holder the tree walk misses -- to
# one grace budget, so the ceiling lands either way.
DEFAULT_TURN_TIMEOUT_S = 3600

# The operator's only job is to read a turn and emit one JSON verdict, so it gets
# a tighter ceiling than a managed turn that may run a test suite. Separate
# because the two are not the same kind of work: raise this per task when the
# operator runs expensive validation, and lower operator_retry_budget to keep the
# worst case bounded, since the budget multiplies this -- each call costs at most
# this plus one grace budget (spawn's enforced bound).
DEFAULT_OPERATOR_TIMEOUT_S = 1800

# The generate-task manager is a one-shot judging agent. It is the root of the
# provider, model, and agent defaults: the operator falls back to it, and the
# harness's managed agent falls back to the operator (see _resolve_defaults). The whole run
# is one manager call, which includes its reviewer subagent rounds, so the timeout
# bounds the run. Review rounds are the reviews the prompt allows before the draft
# is judged as it stands. Each round is a fresh reviewer subagent, which routinely
# takes 5-12 minutes on a long chat: a real run measured 751s and 401s for its
# first two rounds, so 1800s cut it off partway through the third. The ceiling has
# to cover the draft plus every allowed round, hence the same hour a managed turn
# gets rather than the operator's tighter value.
DEFAULT_MANAGER_PROVIDER = "opencode"
DEFAULT_MANAGER_TIMEOUT_S = 3600
DEFAULT_MANAGER_REVIEW_ROUNDS = 3

# ~1MB transcript ~= 250-300k tokens: the preemptive compaction trigger.
DEFAULT_COMPACT_THRESHOLD_BYTES = 1_000_000

# Loop budget guards, all scoped to one run_task call so no single invocation can
# pink-sky into infinity: a lane is bounded per run, and the owner's next `run` is
# a fresh budget. 30 rather than 50 to keep chunks small and let progress arrive in
# more, shorter runs instead of one long unattended one.
DEFAULT_MAX_ITERATIONS = 30
DEFAULT_MAX_WALL_CLOCK_S = 24 * 3600
# Cap on compaction generations to guard against a fork that itself exceeds the
# threshold immediately (re-fork loop).
DEFAULT_MAX_GENERATIONS = 20
# Consecutive identical-prompt PROBLEM verdicts before the loop gives up. Tighter
# than max_iterations on purpose: a stuck loop re-sends one prompt forever, and
# the interesting signal is the repetition, not the count. 0 disables the cap and
# leaves max_iterations governing.
DEFAULT_PROBLEM_REPEAT_CAP = 3
# Provider invocations allowed for one operator verdict, counting the first. A
# clean answer never touches it; an unparsable envelope and a bad model slot
# draw on the same budget, because to the loop they are one failure -- the
# operator's answer was not usable. Matches problem_repeat_cap's convention: a
# count of occurrences, not of retries on top. 1 means no re-ask.
DEFAULT_OPERATOR_RETRY_BUDGET = 3

# Web interface defaults (task web-interface §3): localhost-only.
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8090
_ALLOWED_WEB_HOSTS = {"127.0.0.1", "localhost"}


@dataclass(frozen=True)
class WebConfig:
    """Local web server binding (optional ``[web]`` table)."""

    host: str = DEFAULT_WEB_HOST
    port: int = DEFAULT_WEB_PORT
    #: Extra ``host[:port]`` values the Host/Origin allowlist admits, e.g. a
    #: reverse proxy or tunnel that does its own auth. Read from the user
    #: layer only (``~/.backseat/config.toml``): a workspace or task config is
    #: repo content and must not be able to widen who reaches the web app.
    allowed_origins: tuple[str, ...] = ()


def _normalize_origin(value: object) -> str | None:
    """``host[:port]`` for an allowlist entry, or None when unusable.

    Accepts a bare ``host[:port]`` or a full origin (``https://host``) and
    keeps only the netloc, lowercased, which is what the middleware compares.
    Wildcards, paths, userinfo, and whitespace are refused.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if "://" in text:
        parsed = urlparse(text)
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        text = parsed.netloc
    if not text or any(c in text for c in "*/@ \t"):
        return None
    return text


@dataclass(frozen=True)
class OperatorConfig:
    """Profile for the ephemeral operator agent.

    Same underlying CLI as the managed agent but a separate, often stronger
    model and its own agent definition. The harness grants it no permissions:
    ``agent`` and ``extra_args`` are the workspace owner's channel.
    """

    provider: str | None = None
    model: str | None = None
    agent: str | None = None  # maps to --agent / profile name where supported
    verify_commands: list[str] = field(default_factory=list)
    # Extra CLI flags for the operator's invocation (see Config.extra_args).
    extra_args: tuple[str, ...] = ()
    # Ceiling on one operator call, independent of the managed turn's: the
    # operator reads and decides, the agent builds and runs things, so the same
    # hour is generous for one and a stall for the other.
    timeout_s: int = DEFAULT_OPERATOR_TIMEOUT_S


@dataclass(frozen=True)
class ManagerConfig:
    """Settings for the generate-task manager (optional ``[manager]`` table).

    ``None`` provider and model fall back to the manager defaults (see
    ``_resolve_defaults``). ``extra_args`` is not overridable here: the manager
    shares the operator's extra arguments, with its own provider, model, agent,
    and ceiling.
    """

    provider: str | None = None
    model: str | None = None
    agent: str | None = None
    timeout_s: int = DEFAULT_MANAGER_TIMEOUT_S
    review_rounds: int = DEFAULT_MANAGER_REVIEW_ROUNDS


@dataclass(frozen=True)
class AskConfig:
    """Profile for the Ask advisor session (optional ``[ask]`` table).

    Inherits ``provider``, ``model``, and ``agent`` from ``[manager]`` (see
    ``_resolve_defaults``). ``extra_args`` is its own field -- ``ManagerConfig``
    has none -- taken from ``[ask].extra_args`` when set, else the operator's,
    the channel the manager already shares. There is deliberately no
    ``timeout_s``: an Ask session is a live interactive CLI the owner drives,
    so no harness-enforced call ceiling applies.
    """

    provider: str | None = None
    model: str | None = None
    agent: str | None = None
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    """Resolved harness configuration for a workspace."""

    workspace_root: Path
    provider: str | None = None
    model: str | None = None
    # Named provider agent for the managed side, passed with the provider's agent
    # flag (e.g. opencode ``--agent``). Where the provider has no agent flag it is
    # ignored, with a one-time warning. Unlike the operator, the harness writes no
    # managed profile: this simply forwards the flag so the workspace owner can run
    # a task under their own agent definition instead of the CLI default.
    agent: str | None = None
    turn_timeout_s: int = DEFAULT_TURN_TIMEOUT_S
    compact_threshold_bytes: int = DEFAULT_COMPACT_THRESHOLD_BYTES
    # Managed turns one run_task call may spend. Per run, not per lane:
    # TaskState.iteration keeps counting across runs for the ledger and the log
    # names, and this bounds a fresh budget against it.
    max_iterations: int = DEFAULT_MAX_ITERATIONS
    max_wall_clock_s: int = DEFAULT_MAX_WALL_CLOCK_S
    max_generations: int = DEFAULT_MAX_GENERATIONS
    # Max consecutive PROBLEM verdicts that re-send the same prompt before the
    # run is BLOCKED as stuck. Counts identical-prompt PROBLEMs only, so a
    # recovery that keeps changing the prompt is bounded by max_iterations as
    # before. 0 disables the cap.
    problem_repeat_cap: int = DEFAULT_PROBLEM_REPEAT_CAP
    # Provider invocations allowed per operator verdict, counting the first.
    # Bounds the worst case of a wedged operator at budget * operator.timeout_s;
    # lower it when raising that timeout for a validation-heavy task.
    operator_retry_budget: int = DEFAULT_OPERATOR_RETRY_BUDGET
    # Provider-specific flags passed through to every managed turn, on top of
    # the auto-approve grant each adapter applies by default (opencode --auto,
    # claude --permission-mode auto, kiro --trust-all-tools, commandcode --yolo).
    # This is how the workspace owner narrows the grant or passes per-workspace
    # adjustments, since the safe-vs-usable tradeoff is the owner's to make: the
    # harness does not narrow it itself. A turn that blocks on an approval prompt just burns
    # the timeout.
    extra_args: tuple[str, ...] = ()
    # Per-step model slots: names the operator may set on a checklist step to
    # route that step's turns through a concrete ``--model``. Keys are slots by
    # virtue of existing; ``default`` is the only reserved key (the binding for
    # a step naming no slot). Values are opaque model ids, passed verbatim to
    # the managed CLI. ``[operator].model`` is deliberately not a slot: it
    # profiles the operator itself, which is never routed per step.
    models: dict[str, str] = field(default_factory=dict)
    operator: OperatorConfig = field(default_factory=OperatorConfig)
    manager: ManagerConfig = field(default_factory=ManagerConfig)
    ask: AskConfig = field(default_factory=AskConfig)
    web: WebConfig = field(default_factory=WebConfig)

    def manager_profile(self) -> OperatorConfig:
        """The one-shot profile the generate-task manager runs under.

        Returned as an ``OperatorConfig`` so the shared invoker factory takes one
        shape for both roles. ``verify_commands`` is cleared: the manager judges
        text and never runs the workspace's validation.
        """
        return replace(
            self.operator,
            provider=self.manager.provider or DEFAULT_MANAGER_PROVIDER,
            model=self.manager.model,
            agent=self.manager.agent,
            timeout_s=self.manager.timeout_s,
            verify_commands=[],
        )

    def ask_profile(self) -> OperatorConfig:
        """The profile the Ask advisor session launches under.

        Returned as an ``OperatorConfig`` so the ask launch consumes one uniform
        profile shape (the ``manager_profile`` pattern) with ``extra_args``
        resolved once. ``verify_commands`` is cleared: the advisor is read-only
        and advisory, never a validation runner.
        """
        return replace(
            self.operator,
            provider=self.ask.provider,
            model=self.ask.model,
            agent=self.ask.agent,
            extra_args=self.ask.extra_args,
            verify_commands=[],
        )

    # --- Path helpers: the entire .backseat/ contract lives here. ---

    @property
    def backseat_dir(self) -> Path:
        return self.workspace_root / ".backseat"

    @property
    def config_path(self) -> Path:
        return self.backseat_dir / "config.toml"

    @property
    def tasks_dir(self) -> Path:
        return self.backseat_dir / "tasks"

    @property
    def checklist_template_path(self) -> Path:
        """The workspace's checklist template. Workspace level only: no task override."""
        return self.backseat_dir / "checklist-template.json"

    def task_dir(self, slug: str) -> Path:
        return self.tasks_dir / slug

    def task_paths(self, slug: str) -> TaskPaths:
        return TaskPaths(self.task_dir(slug))


#: A sanitized slug is a valid directory name: lowercase alphanumerics,
#: dash, underscore (2-plan.md §5).
_SLUG_CHARS = re.compile(r"[^a-z0-9_-]+")


def sanitize_slug(name: str) -> str:
    """Task name → filesystem-safe slug (V9).

    ``"My Task!"`` → ``"my-task"``; ``"a/b"`` → ``"a-b"``; Unicode is
    NFKD-folded to ASCII (``"Ünïcodé"`` → ``"unicode"``). Raises
    ``ValueError`` when nothing usable remains.
    """
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_CHARS.sub("-", folded.lower()).strip("-_")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug or slug in (".", ".."):
        raise ValueError(f"task name {name!r} has no usable slug characters")
    return slug


@dataclass(frozen=True)
class TaskPaths:
    """Resolved file paths for a single task lane."""

    root: Path

    @property
    def goal(self) -> Path:
        """The task's goal-prompt: what the owner asked for, fixed once written."""
        return self.root / "goal.md"

    @property
    def config(self) -> Path:
        return self.root / "config.toml"

    @property
    def checklist(self) -> Path:
        return self.root / "checklist.json"

    @property
    def binding(self) -> Path:
        return self.root / "binding.json"

    @property
    def ledger(self) -> Path:
        return self.root / "ledger.jsonl"

    @property
    def owner_remarks(self) -> Path:
        """Append-only owner remarks (``steer``'s remark channel).

        Written only by the ``steer`` command, read by the operator prompt and
        the task page. Deliberately not ``checklist.remarks``: the loop owns
        ``checklist.json`` via read-modify-write, and a second writer there can
        clobber a concurrent merge.
        """
        return self.root / "owner-remarks.jsonl"

    @property
    def ask(self) -> Path:
        """The Ask session's resume record: the task iteration at seed time.

        Written only by the web Ask route, read on the next Ask: a stored
        iteration that differs from the task's current one is the change
        signal for the resumed session. Never written by the loop.
        """
        return self.root / "ask.json"

    @property
    def docs(self) -> Path:
        """Handoff docs written by the managed agent (research, plan, reviews).

        The one place under ``.backseat`` the managed agent is asked to write.
        The harness creates it but never writes inside it.
        """
        return self.root / "docs"

    @property
    def logs(self) -> Path:
        """One log file per provider call: managed turns and operator attempts.

        The child's stdout *is* the file, handed to it as a descriptor, so a
        call that is still running -- or has hung -- is tailable while it
        happens. Written by the harness, read by whoever is diagnosing a run.
        """
        return self.root / "logs"

    @property
    def transcript(self) -> Path:
        """Full session transcript the harness overwrites after each managed turn.

        The complete, untruncated (marker-redacted) record of the managed
        session, for operator and human review -- including tool-call results,
        which the compaction fork elides. One file, rewritten each turn;
        compaction forks a new session per generation, so this tracks the
        current generation's work.
        """
        return self.root / "transcript.md"

    @property
    def state(self) -> Path:
        return self.root / "state.json"

    @property
    def run_request(self) -> Path:
        """Journal of the run in flight: its input, written at claim, cleared on a clean end."""
        return self.root / "run-request.json"


#: Prefix of a generate-task staging dir under ``tasks/`` (the protocol is in manager.py).
STAGING_PREFIX = "_gen-"


def is_task_lane(task_dir: Path) -> bool:
    """Whether ``task_dir`` is a task lane that listings and the daemon may use.

    A lane is a directory with a ``goal.md`` file. An empty ``goal.md`` still
    counts, because ``init`` scaffolds one. A ``_gen-*`` staging dir never counts,
    even with a ``goal.md`` in it, so a parked generation can never run.
    """
    if task_dir.name.startswith(STAGING_PREFIX):
        return False
    return task_dir.is_dir() and (task_dir / "goal.md").is_file()


def child_files(root: Path, name: str) -> list[Path]:
    """Paths ``root/<subdir>/<name>`` that exist, sorted, or [] if the walk dies.

    The one-level-deeper scan shared by jobs and the daemon watch: ``goal.md``
    and ``job.toml`` always sit exactly one directory below their parent, so a
    recursive walk is wasted. Best-effort like the daemon's watch: a parent
    that is missing or unreadable counts as empty.
    """
    try:
        return sorted(
            d / name for d in root.iterdir() if d.is_dir() and (d / name).is_file()
        )
    except OSError:
        return []


def _tomllib():
    # tomllib is stdlib on 3.11+; fall back gracefully on 3.10.
    if sys.version_info >= (3, 11):
        return tomllib
    try:
        import tomli  # type: ignore

        return tomli
    except ModuleNotFoundError as exc:  # pragma: no cover - env dependent
        raise RuntimeError(
            "Reading .backseat/config.toml on Python 3.10 requires the 'tomli' package."
        ) from exc


def _default_home() -> Path:
    """The home dir for the user config layer.

    A single, private seam so tests can pin it and stay hermetic; nothing reads
    global state until ``load_config`` actually runs.
    """
    return Path.home()


def load_config(
    workspace_root: Path | str,
    slug: str | None = None,
    *,
    home: Path | str | None = None,
) -> Config:
    """Resolve config as code defaults ← user ← workspace ← task.

    Layers, lowest precedence first: ``~/.backseat/config.toml``,
    ``<workspace>/.backseat/config.toml``, and
    ``<workspace>/.backseat/tasks/<slug>/config.toml`` when ``slug`` is given.
    Missing layers are skipped; arrays replace wholesale, while ``[models]``
    slot names merge per key (higher layer wins). ``home`` overrides the
    user-layer directory (defaults to the real home dir).
    """
    root = Path(workspace_root).resolve()
    cfg = Config(workspace_root=root)
    home_dir = Path(home) if home is not None else _default_home()
    layers = (
        home_dir / ".backseat" / "config.toml",
        cfg.config_path,
        cfg.task_paths(slug).config if slug is not None else None,
    )
    for index, path in enumerate(layers):
        if path is not None and path.exists():
            data: dict[str, Any] = _tomllib().loads(path.read_text(encoding="utf-8"))
            cfg = _apply_overrides(cfg, data, user_layer=index == 0)
    cfg = _resolve_defaults(cfg)
    # Warn once, here, on the value that actually resolved -- not per layer in
    # _apply_overrides, which would name a value a higher layer may immediately
    # override (user sets -1, task sets 5) and so report a cap that is not in
    # effect. A negative cap silently disables the PROBLEM re-send bound, which
    # is the same silent-no-op class §5b refuses for a bad slot: a typo'd guard
    # must not quietly un-guard. 0 is the documented way to disable it, and is
    # deliberate, so it stays quiet.
    if cfg.problem_repeat_cap < 0:
        print(
            f"[warn] config: [harness] problem_repeat_cap = "
            f"{cfg.problem_repeat_cap} is negative, so the PROBLEM re-send cap "
            "is disabled and max_iterations governs; use 0 to disable it "
            "deliberately",
            file=sys.stderr,
        )
    # Same resolved-value rule: a review cap below one would park every draft
    # before it is reviewed, so it is clamped here, with a warning.
    if cfg.manager.review_rounds < 1:
        print(
            f"[warn] config: [manager] review_rounds = {cfg.manager.review_rounds} "
            "must be at least 1; using 1",
            file=sys.stderr,
        )
        cfg = replace(cfg, manager=replace(cfg.manager, review_rounds=1))
    return cfg


def _merge_models(cfg: Config, data: dict[str, Any]) -> dict[str, str]:
    """Merge this layer's ``[models]`` slots into the inherited vocabulary.

    Slot names are shared, owner-configured vocabulary, so layers merge per key
    (higher layer wins) instead of replacing wholesale: a task layer rebinds
    one name and keeps the rest, exactly like the scalar fields above merge via
    their per-field ``.get`` fall-backs. Values are opaque model-id strings;
    any pair that is not ``non-empty-str: non-empty-str`` is dropped with a
    stderr warning (never silent), so a typo'd slot can never silently reroute
    a step or fall through to the wrong model. An empty value is dropped for
    the same reason, one step later: it would resolve, be advertised to the
    operator as an available slot, and then compose no ``--model`` at all
    (``""`` is falsy at the spawn site), so the step would silently run the
    CLI's own default under a name that promised otherwise. Dropping the pair
    also stops the prompt advertising a slot that cannot produce a flag.
    ``default`` is honored like any other key here — reservation is a
    resolution-time rule, not a parse-time one.
    """
    raw = data.get("models", {})
    merged = dict(cfg.models)
    if not isinstance(raw, dict):
        print(
            "[warn] config: [models] must be a table of slot = \"model-id\" "
            f"pairs; got {type(raw).__name__}, so this layer adds no slots",
            file=sys.stderr,
        )
        return merged
    for key, value in raw.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            print(
                f"[warn] config: dropped [models] slot {key!r} = {value!r}: "
                "slot names and model ids must be non-empty strings",
                file=sys.stderr,
            )
            continue
        merged[key] = value
    return merged


def _merge_web(
    current: WebConfig, data: dict[str, Any], *, user_layer: bool = False
) -> WebConfig:
    """Resolve one layer's ``[web]`` table (warn + fall back on malformed).

    ``allowed_origins`` is honored only when ``user_layer`` is set; any other
    layer setting it is warned about and ignored.
    """
    raw = data.get("web", None)
    if raw is None:
        return current
    if not isinstance(raw, dict):
        print(
            "[warn] config: [web] must be a table with host/port keys; "
            f"got {type(raw).__name__}, so this layer keeps prior web values",
            file=sys.stderr,
        )
        return current
    host = current.host
    port = current.port
    if "host" in raw:
        candidate = raw["host"]
        if isinstance(candidate, str) and candidate in _ALLOWED_WEB_HOSTS:
            host = candidate
        else:
            print(
                f"[warn] config: dropped [web] host {candidate!r}: "
                "must be 127.0.0.1 or localhost",
                file=sys.stderr,
            )
    if "port" in raw:
        candidate = raw["port"]
        try:
            port_int = int(candidate)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            port_int = -1
        if 1 <= port_int <= 65535:
            port = port_int
        else:
            print(
                f"[warn] config: dropped [web] port {candidate!r}: "
                "must be an int 1-65535",
                file=sys.stderr,
            )
    allowed = current.allowed_origins
    if "allowed_origins" in raw:
        candidate = raw["allowed_origins"]
        if not user_layer:
            print(
                "[warn] config: ignored [web] allowed_origins: only "
                "~/.backseat/config.toml may set it",
                file=sys.stderr,
            )
        elif not isinstance(candidate, list):
            print(
                f"[warn] config: dropped [web] allowed_origins {candidate!r}: "
                "must be a list of host[:port] strings",
                file=sys.stderr,
            )
        else:
            kept: list[str] = []
            for entry in candidate:
                normalized = _normalize_origin(entry)
                if normalized is None:
                    print(
                        f"[warn] config: dropped [web] allowed_origins entry {entry!r}: "
                        "must be host[:port] or scheme://host[:port], no wildcards",
                        file=sys.stderr,
                    )
                elif normalized not in kept:
                    kept.append(normalized)
            allowed = tuple(kept)
    return replace(current, host=host, port=port, allowed_origins=allowed)


def _resolve_defaults(cfg: Config) -> Config:
    """Fill unset provider, model, and agent from the layer above, once every layer is read.

    The provider runs downhill from the manager: the operator falls back to it,
    and the harness's managed agent falls back to the operator. A model is
    inherited only along with its provider: a section that sets its own provider
    takes only its own model, so a manager model is never sent to another CLI. A
    model that nothing sets stays unset, and the provider CLI's own default applies.
    The operator's agent falls back to the manager's. This runs after all layers,
    so a value set in a later layer is never frozen in early.
    """
    manager_provider = cfg.manager.provider or DEFAULT_MANAGER_PROVIDER
    operator_inherits = cfg.operator.provider is None
    operator_provider = cfg.operator.provider or manager_provider
    operator_model = cfg.operator.model or (cfg.manager.model if operator_inherits else None)
    harness_inherits = cfg.provider is None
    ask_inherits = cfg.ask.provider is None
    ask_provider = cfg.ask.provider or manager_provider
    ask_model = cfg.ask.model or (cfg.manager.model if ask_inherits else None)
    return replace(
        cfg,
        provider=cfg.provider or operator_provider,
        model=cfg.model or (operator_model if harness_inherits else None),
        operator=replace(
            cfg.operator,
            provider=operator_provider,
            model=operator_model,
            agent=cfg.operator.agent or cfg.manager.agent,
        ),
        manager=replace(cfg.manager, provider=manager_provider),
        ask=replace(
            cfg.ask,
            provider=ask_provider,
            model=ask_model,
            agent=cfg.ask.agent or cfg.manager.agent,
        ),
    )


def _apply_overrides(cfg: Config, data: dict[str, Any], *, user_layer: bool = False) -> Config:
    harness = data.get("harness", {})
    op_data = data.get("operator", {})
    operator = replace(
        cfg.operator,
        provider=op_data.get("provider", cfg.operator.provider),
        model=op_data.get("model", cfg.operator.model),
        agent=op_data.get("agent", cfg.operator.agent),
        verify_commands=list(op_data.get("verify_commands", cfg.operator.verify_commands)),
        extra_args=tuple(op_data.get("extra_args", cfg.operator.extra_args)),
        timeout_s=int(op_data.get("timeout_s", cfg.operator.timeout_s)),
    )
    mgr_data = data.get("manager", {})
    manager = replace(
        cfg.manager,
        provider=mgr_data.get("provider", cfg.manager.provider),
        model=mgr_data.get("model", cfg.manager.model),
        agent=mgr_data.get("agent", cfg.manager.agent),
        timeout_s=int(mgr_data.get("timeout_s", cfg.manager.timeout_s)),
        review_rounds=int(mgr_data.get("review_rounds", cfg.manager.review_rounds)),
    )
    ask_data = data.get("ask", {})
    ask = replace(
        cfg.ask,
        provider=ask_data.get("provider", cfg.ask.provider),
        model=ask_data.get("model", cfg.ask.model),
        agent=ask_data.get("agent", cfg.ask.agent),
        # Fall back on the same-layer operator local (built above), so a config
        # file that sets [operator].extra_args steers [ask] too; an
        # [ask].extra_args already resolved from a lower layer still wins.
        extra_args=tuple(
            ask_data.get("extra_args", cfg.ask.extra_args or operator.extra_args)
        ),
    )
    return replace(
        cfg,
        provider=harness.get("provider", cfg.provider),
        model=harness.get("model", cfg.model),
        agent=harness.get("agent", cfg.agent),
        extra_args=tuple(harness.get("extra_args", cfg.extra_args)),
        turn_timeout_s=int(harness.get("turn_timeout_s", cfg.turn_timeout_s)),
        compact_threshold_bytes=int(
            harness.get("compact_threshold_bytes", cfg.compact_threshold_bytes)
        ),
        max_iterations=int(harness.get("max_iterations", cfg.max_iterations)),
        max_wall_clock_s=int(harness.get("max_wall_clock_s", cfg.max_wall_clock_s)),
        max_generations=int(harness.get("max_generations", cfg.max_generations)),
        problem_repeat_cap=int(
            harness.get("problem_repeat_cap", cfg.problem_repeat_cap)
        ),
        operator_retry_budget=int(
            harness.get("operator_retry_budget", cfg.operator_retry_budget)
        ),
        models=_merge_models(cfg, data),
        operator=operator,
        manager=manager,
        ask=ask,
        web=_merge_web(cfg.web, data, user_layer=user_layer),
    )
