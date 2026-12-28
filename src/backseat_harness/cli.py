"""Thin CLI wrapper over the loop library.

Subcommands: init (scaffold a task lane), run (drive a task), takeover, status,
list, register-workspace, daemon, setup-caddy (write ~/.backseat/caddyfile).
Most commands support ``--format json`` (``run-job`` does not) so a
parent workflow can wait on the process and parse machine-readable output. The
CLI wires real subprocess runners for the managed and operator agents; the loop
itself stays injectable.

``run <slug> [GOAL|BRIEF]`` reads its second argument two ways. On a lane with no
goal-prompt yet it is the goal, and it is required. On a lane that already has
one it is a brief from the task owner for this run only: it rides every
operator prompt of the run, outranks the goal-prompt where they conflict, and
ends with the run. That is how an ``ask_human`` pause gets answered without a
separate verb -- and it is why a lane that is blocked or complete refuses a bare
resume.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import psutil

from backseat_harness import (
    __version__,
    db,
    exitwatch,
    jobrun,
    logs,
    manager,
    progress,
    spawn,
    storage,
)
from backseat_harness import cwd as cwd_mod
from backseat_harness import platform as platform_mod
from backseat_harness.config import Config, OperatorConfig, TaskPaths, is_task_lane, load_config
from backseat_harness.daemon import Daemon
from backseat_harness.loop import OperatorReply, run_task
from backseat_harness.models import ROOT_CWD, Binding, BindingFormatError, TaskStatus
from backseat_harness.operator import load_persona
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import Provider, ProviderError, SpawnSpec, agent_args
from backseat_harness.spawn import run_turn
from backseat_harness.web.services.chat_search import resolve_plan_source_key


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    progress.set_debug(getattr(args, "debug", False))
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


#: Values ``daemon run --web`` accepts; ``none`` is decided here, before any web import.
_WEB_MODES = ("none", "auto", "direct", "caddy")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="backseat-harness", description=__doc__)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "-C",
        "--workspace",
        default=".",
        help="workspace root containing .backseat/ (default: cwd)",
    )
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.add_argument(
        "--debug",
        action="store_true",
        help="log each loop step with its elapsed time on stderr (provider call "
        "logs are always written to the task's logs/ dir)",
    )
    sub = p.add_subparsers(dest="command")

    init = sub.add_parser("init", help="scaffold a task lane under .backseat/tasks/")
    init.add_argument("slug", help="task slug (filesystem-safe)")
    init.add_argument(
        "goal", nargs="?", help="goal-prompt text; omit to create an empty goal.md"
    )
    init.set_defaults(func=_cmd_init)

    run = sub.add_parser(
        "run",
        help="drive a task lane (creates it when a goal-prompt is given for a new slug)",
    )
    run.add_argument("slug")
    run.add_argument(
        "goal",
        nargs="?",
        metavar="GOAL|BRIEF",
        help="the goal-prompt when the lane has none yet; on a lane that already "
        "has one, a brief from you added to this run's operator prompts. Required "
        "for a new task, and for one that is blocked or complete",
    )
    run.add_argument(
        "-p",
        "--prompt",
        help="override the first managed prompt (default: the operator plans first)",
    )
    run.add_argument(
        "--interrupt",
        action="store_true",
        help="if this lane is already running, stop it (its harness and providers "
        "only) and run with the brief instead of refusing",
    )
    run.set_defaults(func=_cmd_run)

    steer = sub.add_parser(
        "steer",
        help="record an owner remark on a live lane, or restart it with the brief",
    )
    steer.add_argument("slug")
    steer.add_argument(
        "brief",
        metavar="BRIEF",
        help="the owner's words: a remark recorded on a live lane, or the "
        "instruction a not-live lane restarts with",
    )
    steer.add_argument(
        "--interrupt",
        action="store_true",
        help="if this lane is already running, stop it (its harness and providers "
        "only) and run with the brief instead of only recording a remark",
    )
    steer.add_argument(
        "--foreground",
        action="store_true",
        help="run a restart in this process instead of detaching it (default: "
        "detach like the web Run button)",
    )
    steer.set_defaults(func=_cmd_steer)

    takeover = sub.add_parser(
        "takeover",
        help="open the managed session interactively to answer/unblock it, then resume",
    )
    takeover.add_argument("slug")
    takeover.add_argument(
        "--no-resume",
        action="store_true",
        help="just hand off interactively; don't run the loop again afterward",
    )
    takeover.set_defaults(func=_cmd_takeover)

    status = sub.add_parser("status", help="show a task's current state")
    status.add_argument("slug", nargs="?")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_cmd_status)

    ls = sub.add_parser("list", help="list task lanes")
    ls.set_defaults(func=_cmd_list)

    run_job = sub.add_parser(
        "run-job",
        help="run a job's fire now: its script, then its agent goal (what the daemon "
        "runs for a scheduled fire); the script's output is echoed as it appears",
    )
    run_job.add_argument("slug", help="the job's directory under .backseat/jobs/")
    run_job.set_defaults(func=_cmd_run_job)

    register = sub.add_parser(
        "register-workspace",
        help="add a workspace dir to the registry the daemon scans",
    )
    register.add_argument(
        "path", help="workspace directory to register (or drop with --unregister)"
    )
    register.add_argument(
        "--unregister",
        action="store_true",
        help="remove this path from the registry instead of adding it",
    )
    register.set_defaults(func=_cmd_register_workspace)

    daemon_parser = sub.add_parser(
        "daemon",
        help="daemon lifecycle: run, install, restart, status, stop",
    )
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_command")

    daemon_run = daemon_sub.add_parser(
        "run",
        help="run the background scheduler in the foreground until interrupted",
    )
    # SUPPRESS so the root --debug value survives when this one is absent;
    # argparse subparser defaults would otherwise overwrite it with False.
    daemon_run.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="forward --debug to daemon-spawned runs ([dbg] step lines in "
        "each lane's daemon.log); also accepted before the daemon subcommand",
    )
    # Same SUPPRESS pattern as --debug: absent means simply "no web server",
    # so the root-level value is never clobbered by a subparser default.
    daemon_run.add_argument(
        "--web",
        nargs="?",
        const="auto",
        choices=_WEB_MODES,
        default=argparse.SUPPRESS,
        help="also serve the web interface in this process (host/port from the [web] "
        "table; a refused start exits 2 before the daemon starts). MODE: auto (caddy "
        "when ~/.backseat/caddyfile exists, else direct; bare --web), direct, caddy "
        "(needs the caddyfile), or none (same as no --web)",
    )
    daemon_run.set_defaults(func=_cmd_daemon)

    daemon_install = daemon_sub.add_parser(
        "install",
        help="register the daemon artifact and start it",
    )
    daemon_install.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the artifact instead of installing",
    )
    daemon_install.add_argument(
        "--path-override",
        default=None,
        help="override the frozen PATH at install/reinstall time",
    )
    daemon_install.set_defaults(func=_cmd_daemon_install)

    daemon_restart = daemon_sub.add_parser(
        "restart",
        help="restart the registered daemon",
    )
    daemon_restart.set_defaults(func=_cmd_daemon_restart)

    daemon_status = daemon_sub.add_parser(
        "status",
        help="show the daemon's guard-row and registration status",
    )
    daemon_status.set_defaults(func=_cmd_daemon_status)

    daemon_stop = daemon_sub.add_parser(
        "stop",
        help="stop a registered daemon (does not kill unmanaged ones)",
    )
    daemon_stop.set_defaults(func=_cmd_daemon_stop)

    web = sub.add_parser("web", help="run the local web interface (localhost only)")
    web.add_argument(
        "--host", default=None, help="bind host (localhost only, default: config or 127.0.0.1)"
    )
    web.add_argument(
        "--port", type=int, default=None, help="bind port (default: config or 8090)"
    )
    web.add_argument(
        "--workspace",
        default=argparse.SUPPRESS,
        help="workspace root containing .backseat/ (default: cwd, or -C value)",
    )
    web.add_argument(
        "--mode",
        choices=("auto", "direct", "caddy"),
        default="auto",
        help="auto serves through caddy when ~/.backseat/caddyfile exists, "
        "direct serves plain uvicorn, caddy requires the caddyfile (default: auto)",
    )
    web.set_defaults(func=_cmd_web)

    setup = sub.add_parser(
        "setup-caddy",
        help="install caddy, open the site port, and write ~/.backseat/caddyfile",
    )
    setup.add_argument(
        "--host", default=None, help="site host name (skip the prompt)"
    )
    setup.add_argument(
        "--web-port",
        type=int,
        default=None,
        help="web app port reverse_proxy targets (skip the prompt; matches [web] port)",
    )
    setup.add_argument(
        "--user", default=None, help="basic-auth username (skip the prompt)"
    )
    setup.set_defaults(func=_cmd_setup_caddy)

    gen = sub.add_parser(
        "generate-task",
        help="draft a task's goal.md from a finished chat or a requirements "
        "document, then promote it to tasks/",
    )
    gen.add_argument(
        "source_key",
        nargs="?",
        default=None,
        help="chat to distil, as provider:conversation_id (or --plan UUID, or "
        "--goals-file PATH)",
    )
    gen.add_argument(
        "--plan",
        default=None,
        metavar="UUID",
        help="a plan session's uuid instead of SOURCE_KEY: resolved to that "
        "session's provider:conversation_id through the session history (the "
        "uuid the ✨ Plan seed's generate-task invocation carries)",
    )
    gen.add_argument(
        "--goals-file",
        default=None,
        metavar="PATH",
        help="a requirements document instead of SOURCE_KEY: the file is copied into "
        "the staging dir when the generation starts, and the manager reads that copy, "
        "so later edits to PATH do not reach it. PATH may be anywhere",
    )
    gen.add_argument(
        "--staging",
        default=None,
        help="an existing _gen-* staging dir under tasks/ (the web route creates it); "
        "default: create one",
    )
    gen.add_argument(
        "--detach",
        action="store_true",
        help="run as the detached parent: create the staging dir, spawn the "
        "generation as a background child (stdio to the staging's "
        "generate.log), print 'started' plus the staging name, and exit 0",
    )
    gen.set_defaults(func=_cmd_generate_task)

    return p


def _managed_provider(config: Config, binding: Binding | None) -> Provider:
    """Resolve the managed provider, preferring an existing binding's own.

    A binding records which CLI owns its session chain (the current session's
    ``provider``),
    and resuming that chain under a different CLI fails outright: an opencode
    ``ses_`` id means nothing to ``claude --resume``. So when a binding exists
    and this build still registers its provider, that provider wins -- config
    decides only for a fresh lane (no binding) or a binding whose provider has
    left the registry, where falling back keeps the lane drivable and the
    warning names the mismatch.
    """
    session = binding.current_session if binding is not None else None
    if session is not None:
        try:
            return get_provider(session.provider)
        except ProviderError:
            print(
                f"[warn] binding provider {session.provider!r} is not registered; "
                f"using configured provider {config.provider!r}",
                file=sys.stderr,
            )
    return get_provider(config.provider)


def _cmd_init(args) -> int:
    config = load_config(args.workspace, args.slug)
    # Register the workspace first (goal:3-5): the row must exist before any
    # task lane lives under it, and add_workspace bumps workspaces-version
    # only when this insert actually changes the set -- a repeat init in an
    # already-listed workspace leaves the counter alone.
    with db.open_db() as conn:
        db.add_workspace(conn, config.workspace_root)
    paths = config.task_paths(args.slug)
    paths.root.mkdir(parents=True, exist_ok=True)
    if not paths.goal.exists():
        paths.goal.write_text((args.goal or "") + "\n", encoding="utf-8")
    if not paths.checklist.exists():
        paths.checklist.write_text('{\n  "steps": {},\n  "remarks": []\n}\n', encoding="utf-8")
    _emit(
        args,
        {"initialized": args.slug, "path": str(paths.root)},
        f"Initialized task '{args.slug}' at {paths.root}",
    )
    return 0


def _cmd_run(args) -> int:
    config = load_config(args.workspace, args.slug)
    paths = config.task_paths(args.slug)
    error, brief = _ensure_goal(paths, args.goal)
    if error:
        _emit(args, {"slug": args.slug, "error": error}, error)
        return 2
    if brief and args.prompt:
        error = (
            "a brief needs the operator, and --prompt skips it; drop --prompt, "
            "or put the instruction in --prompt itself"
        )
        _emit(args, {"slug": args.slug, "error": error}, error)
        return 2
    if not brief and not args.prompt:
        # No brief means "just carry on", which is only true of a lane already
        # carrying on. Anything else -- blocked on a question, or finished --
        # needs the owner to say something, and resuming anyway is how a
        # pending question gets silently dropped on the floor.
        #
        # --prompt is exempt: it is the explicit "skip the operator" override,
        # so it is already the owner saying what happens next. Gating it would
        # remove the only way to drive a blocked lane with the operator out of
        # the loop entirely.
        block = _resume_block(paths, args.slug)
        if block is not None:
            _emit(args, {"slug": args.slug, "error": block}, block)
            return 2

    try:
        binding = storage.load_binding(paths)
    except BindingFormatError as exc:
        return _refuse_old_format(args, config, paths, str(exc))
    provider = _managed_provider(config, binding)
    managed_runner = run_turn
    operator_invoker = _make_operator_invoker(config, config.operator)

    # Registry hooks (2-plan §2), all *after* the rc-2 validation gates above
    # so a refused run claims nothing: sweep orphans, then hold this lane's
    # claim for the run (see _lane_claim).
    task_relpath = paths.root.relative_to(config.workspace_root).as_posix()
    with db.open_db() as conn:
        db.sweep_orphans(conn)
    with contextlib.ExitStack() as stack:
        refusal, stopped = _claim_or_interrupt(stack, config, task_relpath, args.interrupt)
        if refusal:
            _emit(args, {"slug": args.slug, "error": refusal}, refusal)
            return 2
        _stamp_run_request(paths, brief, stopped)
        result = run_task(
            slug=args.slug,
            config=config,
            provider=provider,
            managed_runner=managed_runner,
            operator_invoker=operator_invoker,
            first_prompt=args.prompt,
            owner_brief=brief,
        )
        if result.status in {TaskStatus.COMPLETE, TaskStatus.BLOCKED}:
            storage.clear_run_request(paths)
    _emit(args, result.to_dict(), _result_line(result))
    return 0 if result.status.value in {"complete", "blocked"} else 1


def _refuse_old_format(args, config: Config, paths: TaskPaths, message: str) -> int:
    """Refuse a ``run`` on a lane whose binding is not v3, and mark a ``continue`` lane blocked.

    The mark (``state.reason`` is the guard's message) takes a lane the daemon
    would respawn out of its eligible set. A ``complete`` lane and a lane blocked
    on a question are not respawned, so their ``state.json`` is left as it is:
    the guard must not discard a finished status or an open question. The mark
    is written under the lane's claim, taken without ``--interrupt``:
    ``state.json`` belongs to the loop while a harness is live, so a live holder
    means nothing is written and nothing is stopped. Either way the message is
    printed and the exit is 2; ``binding.json`` is never touched and nothing is
    spawned.
    """
    task_relpath = paths.root.relative_to(config.workspace_root).as_posix()
    with db.open_db() as conn:
        db.sweep_orphans(conn)
    with contextlib.ExitStack() as stack:
        refusal, _ = _claim_or_interrupt(stack, config, task_relpath, False)
        if refusal is None:
            state = storage.load_state(paths, args.slug)
            if state.status is TaskStatus.CONTINUE:
                state.status = TaskStatus.BLOCKED
                state.reason = message
                storage.save_state(paths, state)
    _emit(args, {"slug": args.slug, "error": message}, message)
    return 2


def _stamp_run_request(paths: TaskPaths, brief: str | None, stopped: bool) -> None:
    """Journal the run that now holds the claim, replacing any journal a prior run left.

    A journal still on disk when a new claim lands belongs to a run that never
    cleared it: it died or was killed. An ``--interrupt`` that stopped the live
    holder is a deliberate handover, so it replaces silently; any other overwrite
    warns, which lands in the lane's ``daemon.log``.
    """
    if paths.run_request.exists() and not stopped:
        prior = storage.load_run_request(paths)
        started = prior.get("started_at") if prior else None
        print(
            "[warn] task: prior run ended uncleanly; run-request.json replaced "
            f"(started_at={started or 'unknown'})",
            file=sys.stderr,
            flush=True,
        )
    storage.save_run_request(paths, brief, time.time())


def _claim_or_interrupt(
    stack: contextlib.ExitStack, config: Config, task_relpath: str, interrupt: bool
) -> tuple[str | None, bool]:
    """Enter this lane's claim on ``stack``; with ``interrupt``, stop a live holder first.

    Returns ``(refusal, stopped)``: ``refusal`` is None once the claim is held,
    else the refusal to print; ``stopped`` is True when the claim was taken after
    :func:`_stop_lane` stopped the holder. A live claim without ``interrupt``
    refuses at once and stops nothing. With it, the holder is stopped and the
    claim is taken again, so a second conflict (someone else claimed in the gap)
    is still a refusal.
    """
    try:
        stack.enter_context(_lane_claim(config, task_relpath))
        return None, False
    except db.ClaimConflict as exc:
        if not interrupt:
            return str(exc), False
    with db.open_db() as conn:
        refusal = _stop_lane(conn, config.workspace_root, task_relpath)
    if refusal:
        return refusal, False
    try:
        stack.enter_context(_lane_claim(config, task_relpath))
    except db.ClaimConflict as exc:
        return str(exc), False
    return None, True


def _daemon_live() -> bool:
    """Whether a live daemon holds the single-instance guard row right now.

    The guard row is the only record of a daemon that is actually running
    (the ``daemon status``/``install`` commands read it the same way), so
    liveness is pid live at its recorded start — the same rule everywhere
    else in the registry.
    """
    with db.open_db() as conn:
        record = db._daemon_record(conn)
    return record is not None and db.pid_live(record["pid"], record["start"])


def _cmd_steer(args) -> int:
    """One steering command, decided by the registry's live claim.

    The claim row is the only "in progress" signal: a ``continue`` state with no
    live harness is resumable, not running. On a live lane the brief is recorded
    as an owner remark -- an append-only write to ``owner-remarks.jsonl``, never
    a second writer to ``checklist.json``/``state.json``/``binding.json``, which
    the loop owns via read-modify-write -- unless ``--interrupt`` explicitly opts
    into stopping the holder. A not-live lane (or an interrupted one) restarts
    with the brief through ``run``'s whole machinery -- sweep, claim, journal,
    loop: ``--foreground`` runs it here; otherwise a live daemon that has
    registered this workspace owns it via a durable request row, and any
    other state -- no daemon, or a daemon that cannot adopt this workspace,
    which could never consume the row -- is spawned detached locally with a
    not-daemon-owned warning.
    """
    config = load_config(args.workspace, args.slug)
    paths = config.task_paths(args.slug)
    if not paths.goal.exists():
        _emit(args, {"slug": args.slug, "error": "unknown task"}, f"No task '{args.slug}'")
        return 2
    brief = (args.brief or "").strip()
    if not brief:
        error = "steer needs a brief: the owner's remark or new instruction"
        _emit(args, {"slug": args.slug, "error": error}, error)
        return 2

    task_relpath = paths.root.relative_to(config.workspace_root).as_posix()
    with db.open_db() as conn:
        row = db.get_task(conn, config.workspace_root, task_relpath)
    live = row is not None and db.pid_live(row["harness_pid"], row["harness_start"])

    if live and not args.interrupt:
        record = storage.append_owner_remark(paths, brief)
        _emit(
            args,
            {"slug": args.slug, "recorded": True, "restarted": False, "remark": record},
            f"Recorded owner remark on '{args.slug}' (lane is live; not restarted)",
        )
        return 0

    # Not live (restart with the brief), or live with an explicit --interrupt
    # (stop the holder, then claim): both are exactly `run`'s job, so the brief
    # rides run's whole machinery -- sweep, claim, journal, loop.
    if args.foreground:
        run_args = argparse.Namespace(**vars(args))
        run_args.goal = brief
        run_args.prompt = None
        return _cmd_run(run_args)

    daemon_owns = False
    if _daemon_live():
        # A live daemon adopts only registered workspaces (daemon._ingest
        # reads db.list_workspaces): enqueueing for an unregistered one
        # would strand the row behind a daemon_owned: true no daemon will
        # ever honor, so that state takes the detached fallback below.
        with db.open_db() as conn:
            registered = {Path(path).resolve() for path in db.list_workspaces(conn)}
        daemon_owns = config.workspace_root.resolve() in registered
    if daemon_owns:
        # Durable handoff: the row commits here, before anything is printed,
        # so closing this session cannot lose the restart (2-plan §b, DoD 3).
        # The daemon consumes it as its own work and spawns `run` itself.
        with db.open_db() as conn:
            db.enqueue_request(
                conn,
                kind="run",
                workspace=config.workspace_root,
                slug=args.slug,
                brief=brief,
                interrupt=bool(args.interrupt),
            )
        payload = {
            "slug": args.slug,
            "recorded": False,
            "restarted": True,
            "daemon_owned": True,
            "interrupt": bool(args.interrupt),
        }
        _emit(args, payload, f"Queued run for '{args.slug}' with the running daemon")
        return 0

    # No live daemon -- or a live one that has not registered this workspace:
    # today's detached local spawn, which stays a descendant of this session's
    # CLI and dies with its teardown -- warned, not silent.
    launched = spawn.run_detached(
        config.workspace_root,
        args.slug,
        brief,
        interrupt=bool(args.interrupt),
        hidden=True,
    )
    print(
        "[warn] steer: run is not daemon-owned; it will not survive closing "
        "this session",
        file=sys.stderr,
    )
    payload = {
        "slug": args.slug,
        "recorded": False,
        "restarted": True,
        "detached": True,
        "daemon_owned": False,
        "interrupt": bool(args.interrupt),
        "pid": launched.pid,
        "log": str(launched.log_path),
    }
    _emit(
        args,
        payload,
        f"Started run for '{args.slug}' in the background "
        f"(pid {launched.pid}; see {launched.log_path})",
    )
    return 0


@contextmanager
def _lane_claim(config: Config, task_relpath: str) -> Iterator[None]:
    """Hold this lane's registry claim for the body of the ``with``.

    Claims the row first, so a :class:`db.ClaimConflict` surfaces on entry before
    anything is installed. Then every provider spawn is recorded into the row,
    the heartbeat and exitwatch run, and the row is deleted on every exit path,
    exceptions and Ctrl-C included.
    """
    with db.open_db() as conn:
        db.claim_task(
            conn,
            config.workspace_root,
            task_relpath,
            os.getpid(),
        )

        def _note(line: str) -> None:
            print(f"[run] {line}", file=sys.stderr, flush=True)

        # Diagnostics from here to teardown land in stderr, which the daemon
        # redirects into the lane's daemon.log: the claim stamp, every exit
        # signal, and the 60s heartbeat prove which of pid/ppid/providers was
        # still alive right up to a silent death.
        restore_exitwatch = exitwatch.install(_note)
        _note(
            f"start pid={os.getpid()} ppid={os.getppid()} task={task_relpath} "
            f"debug={progress.debug_enabled()}"
        )
        stop_heartbeat = _start_run_heartbeat(config, task_relpath, _note)
        try:
            spawn.set_provider_recorder(
                lambda entries: db.record_provider(
                    conn,
                    config.workspace_root,
                    task_relpath,
                    [pid for pid, _ in entries],
                    [start for _, start in entries],
                )
            )
            yield
        finally:
            stop_heartbeat()
            # Clear first: a spawn during teardown must not write through a
            # connection that release_task is about to make stale.
            spawn.set_provider_recorder(None)
            _note("teardown: releasing task row")
            db.release_task(conn, config.workspace_root, task_relpath)
            _note("teardown: row released")
            restore_exitwatch()


def _start_run_heartbeat(
    config: Config, task_relpath: str, note: Callable[[str], None]
) -> Callable[[], None]:
    """Stamp liveness every 60s until the returned stop() is called.

    The run's log can legitimately go silent for the length of a provider
    call (up to the operator ceiling), so this is the run's half of the
    daemon's heartbeat: pid, parent (did the daemon go first?), and which
    recorded providers still answer as live.
    """
    stop = threading.Event()
    started = time.monotonic()

    def _beat() -> None:
        while not stop.wait(60.0):
            try:
                ppid = os.getppid()
                ppid_live = psutil.pid_exists(ppid)
                with db.open_db() as conn:
                    row = db.get_task(conn, config.workspace_root, task_relpath)
                live = (
                    [p for p, s in db.provider_entries(row) if db.pid_live(p, s)]
                    if row
                    else []
                )
            except Exception as exc:  # noqa: BLE001 - a failed beat still reports
                note(f"heartbeat: failed ({exc})")
                continue
            note(
                f"heartbeat uptime={int(time.monotonic() - started)}s "
                f"pid={os.getpid()} ppid={ppid} ppid_live={ppid_live} "
                f"providers_live={live}"
            )

    threading.Thread(target=_beat, daemon=True).start()
    return stop.set


def _resume_block(paths: TaskPaths, slug: str) -> str | None:
    """Why a bare ``run <slug>`` may not proceed, or None when it may.

    A lane is resumable only while it is ``continue``. ``blocked`` and
    ``complete`` both need the owner's word first, and the message says so with
    the exact command -- the question is quoted whole, because it is addressed
    to the person reading the terminal and ``progress`` truncated it to 110
    characters on the way out.
    """
    if not paths.state.exists():
        return None
    state = storage.load_state(paths, slug)
    if state.status is TaskStatus.CONTINUE:
        return None
    quoted = " ".join(state.reason.split()) or "(no reason recorded)"
    return (
        f"task '{slug}' is {state.status.value}, not continue, so it needs a "
        f"brief from you rather than a bare resume.\n"
        f"  reason: {quoted}\n"
        f"  resume it with: backseat-harness run {slug} \"<your answer or new instruction>\""
    )


def _result_line(result) -> str:
    """Final human-readable line for a finished ``run_task``.

    On ``complete`` the reason is the operator's last note, already echoed by
    the stderr progress line, so it is omitted. ``blocked`` keeps it (the
    question for the human, which progress truncated, or the budget guard, whose
    reason carries this run's turn count alongside the lane total because the two
    differ once a lane has been run more than once).
    """
    line = f"{result.slug}: {result.status.value} after {result.iterations} iterations"
    if result.status.value != "complete" and result.reason:
        line += f" ({result.reason})"
    return line


def _stop_lane(conn, workspace: Path, task_relpath: str) -> str | None:
    """Stop this lane's harness and providers, then wait until they are dead.

    Returns None once the lane is stopped or was never running, else the refusal
    to print. The harness goes first so it cannot spawn another provider. The
    providers are the ones known before the harness kill, plus any the harness
    recorded before it died, re-read from the row. Only confirmed pid+start
    pairs are killed or waited on; :func:`db.kill_lane_entry` refuses the rest.
    A harness with no recorded start that still answers to its pid is waited on
    too, so an unidentifiable live harness refuses here rather than being taken
    over under.
    """
    grace = _KILL_GRACE_S
    row = db.get_task(conn, workspace, task_relpath)
    if row is None or not db.pid_live(row["harness_pid"], row["harness_start"]):
        return None
    harness = (row["harness_pid"], row["harness_start"])
    providers = db.provider_entries(row)
    db.kill_lane_entry(conn, *harness)
    after = db.get_task(conn, workspace, task_relpath)
    if after is not None:
        providers += [e for e in db.provider_entries(after) if e not in providers]
    for pid, start in providers:
        db.kill_lane_entry(conn, pid, start)

    def _stopped() -> bool:
        if db.pid_live(*harness):
            return False
        return not any(db.pid_live(pid, start) for pid, start in providers if start is not None)

    if _wait_for(_stopped, grace):
        return None
    slug = task_relpath.rsplit("/", 1)[-1]
    return f"lane {slug} still running after {grace:g}s; not taking over"


class TakeoverTarget(NamedTuple):
    """What a takeover opens: one session's CLI, its id, and its own directory.

    The three come from the same session, so no hand-off pairs an id with a
    directory the id was not minted in.
    """

    provider: Provider
    native_id: str | None
    #: The session's key: its directory relative to the workspace root.
    cwd_key: str
    #: That directory, absolute and checked at the time of the call.
    cwd: Path


def _takeover_cwd(config: Config, binding: Binding | None) -> tuple[str, Path]:
    """The current session's key and its absolute directory.

    A lane with no binding yet has only the root. Raises ``CwdError`` when the
    directory has gone away: the caller refuses and never opens the root instead,
    which the provider would accept and file the chat under.
    """
    key = binding.current_cwd if binding is not None else ROOT_CWD
    return key, cwd_mod.absolute_cwd(config.workspace_root, key)


def _takeover_target(config: Config, binding: Binding | None) -> TakeoverTarget:
    """The provider, session and directory a takeover hands the human.

    The session is the binding's current one, the one the last managed turn ran
    in. Walks back through it to the newest generation that captured a native id
    and opens that id under the provider that generation ran under, so a session
    is never paired with another CLI's id. A generation whose provider is no
    longer registered, and a session with no id anywhere, open a fresh session
    under the configured provider; the unregistered case also warns. Either way
    the CLI starts in the session's own directory. The resume that follows does
    not use this pairing: it keeps ``_managed_provider``.

    Raises ``CwdError`` when the session's directory is gone.
    """
    cwd_key, cwd = _takeover_cwd(config, binding)
    session = binding.current_session if binding is not None else None
    if session is not None:
        for gen in reversed(session.generations):
            if gen.native_id:
                try:
                    return TakeoverTarget(
                        get_provider(gen.provider or session.provider), gen.native_id, cwd_key, cwd
                    )
                except ProviderError:
                    print(
                        f"[warn] takeover: generation {gen.n} ran under {gen.provider!r}, "
                        "which is not registered; opening a fresh session under "
                        f"configured provider {config.provider!r}",
                        file=sys.stderr,
                    )
                    break
    return TakeoverTarget(get_provider(config.provider), None, cwd_key, cwd)


def _takeover_cwd_refusal(slug: str, key: str, exc: cwd_mod.CwdError, *, stopped: bool) -> str:
    """The message for a takeover whose session directory cannot be used."""
    msg = f"cannot take over {slug}: the current session's cwd {key!r} cannot be used: {exc}."
    if stopped:
        return f"{msg} The lane is already stopped; resume it with `run {slug}`."
    return f"{msg} Nothing was stopped."


def _cmd_takeover(args) -> int:
    """Human takeover: drive the managed session by hand, then resume the loop.

    Complements ``run <slug> "brief"``, and the two are not interchangeable.
    Takeover mutates the *managed* session: the owner talks to the agent itself
    and the operator re-plans from the history that produced. A brief mutates the
    *operator's* brief and never reaches the agent. So a question about the
    agent's own work takes a takeover, while a decision the operator escalated
    -- a product call, a config choice, a ruling on a finding -- takes a brief,
    because the operator is the party that asked and the managed agent has no
    standing to answer.

    The pending question is printed before the handoff. The owner is about to be
    dropped into a chat window with an agent that has no idea a question is
    outstanding, and ``progress`` truncated that question to 110 characters on
    the way out; here it is whole.
    """
    config = load_config(args.workspace, args.slug)
    paths = config.task_paths(args.slug)
    if not paths.goal.exists():
        _emit(args, {"slug": args.slug, "error": "unknown task"}, f"No task '{args.slug}'")
        return 2
    # A format check ahead of everything that stops or claims the lane: a
    # takeover refused for the binding's format stops nothing. The binding the
    # handoff uses is loaded after the stop and the claim, below, because the live
    # harness may have saved since; this one only feeds the two checks that run
    # before anything is stopped.
    try:
        early = storage.load_binding(paths)
    except BindingFormatError as exc:
        _emit(args, {"slug": args.slug, "error": str(exc)}, str(exc))
        return 2
    # The session's directory, on the file as it is now: a lane whose session
    # directory is gone is refused before it is stopped, and a lane at rest is
    # left as it was. The same check runs again below on the binding actually used.
    try:
        _takeover_cwd(config, early)
    except cwd_mod.CwdError as exc:
        key = early.current_cwd if early is not None else ROOT_CWD
        msg = _takeover_cwd_refusal(args.slug, key, exc, stopped=False)
        _emit(args, {"slug": args.slug, "error": msg}, msg)
        return 2
    if paths.state.exists():
        state = storage.load_state(paths, args.slug)
        if state.status is TaskStatus.BLOCKED and state.reason:
            print(f"This lane is blocked on a question from the operator:\n  {state.reason}")

    task_relpath = paths.root.relative_to(config.workspace_root).as_posix()
    with db.open_db() as conn:
        msg = _stop_lane(conn, config.workspace_root, task_relpath)
    if msg:
        _emit(args, {"slug": args.slug, "error": msg}, msg)
        return 2

    # Hold the claim from here through the handover and the resume, so a daemon
    # check-in or a bare run sees a live lane and cannot start a second harness.
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_lane_claim(config, task_relpath))
        except db.ClaimConflict:
            msg = "lane was restarted; retry"
            _emit(args, {"slug": args.slug, "error": msg}, msg)
            return 2
        # A deliberate handover supersedes whatever run journal a crash left;
        # the resumed run is not journaled.
        storage.clear_run_request(paths)

        binding = storage.load_binding(paths)
        provider = _managed_provider(config, binding)
        try:
            target = _takeover_target(config, binding)
        except cwd_mod.CwdError as exc:
            # The lane is stopped by now, and the claim is released on the way out.
            key = binding.current_cwd if binding is not None else ROOT_CWD
            msg = _takeover_cwd_refusal(args.slug, key, exc, stopped=True)
            _emit(args, {"slug": args.slug, "error": msg}, msg)
            return 2

        where = f"session {target.native_id}" if target.native_id else "a fresh session"
        print(
            f"Handing you {target.provider.name} ({where}, cwd {target.cwd_key}). "
            "Advance it, then quit to resume."
        )
        code = spawn.run_interactive(target.provider, target.native_id, target.cwd)
        if code != 0:
            _emit(
                args,
                {"slug": args.slug, "interactive_exit_code": code},
                f"Interactive session exited with code {code}; not resuming.",
            )
            return code
        if args.no_resume:
            _emit(args, {"slug": args.slug, "resumed": False}, "Handed off; not resuming.")
            return 0

        # Resume: no first_prompt, so the operator re-plans from the advanced session.
        result = run_task(
            slug=args.slug,
            config=config,
            provider=provider,
            managed_runner=run_turn,
            operator_invoker=_make_operator_invoker(config, config.operator),
            first_prompt=None,
        )
    _emit(args, result.to_dict(), _result_line(result))
    return 0 if result.status.value in {"complete", "blocked"} else 1


def _status_envelope(args) -> int:
    """Emit `status`'s ``{generated_at, tasks}`` envelope (2-plan §1).

    Envelope mode is no slug or ``--json``: no slug lists every lane that has a
    ``state.json`` (never-run lanes omitted), ``<slug> --json`` covers just that
    task and prints the empty envelope with the diagnostic on stderr when it has
    no state. stdout carries only the envelope, so this bypasses ``_emit`` —
    ``--format`` does not apply here, and ``--json`` outranks it (OP-D2).
    """
    if args.slug is None:
        config = load_config(args.workspace)
        tasks_dir = config.tasks_dir
        slugs = (
            sorted(
                p.name
                for p in tasks_dir.iterdir()
                if p.is_dir() and (p / "state.json").is_file()
            )
            if tasks_dir.exists()
            else []
        )
        lanes = [(slug, config.task_paths(slug)) for slug in slugs]
        diagnostic, code = None, 0
    else:
        config = load_config(args.workspace, args.slug)
        paths = config.task_paths(args.slug)
        if paths.state.exists():
            lanes = [(args.slug, paths)]
            diagnostic, code = None, 0
        else:
            lanes = []
            diagnostic, code = f"No state for task '{args.slug}'", 1

    tasks = []
    with db.open_db() as conn:
        for slug, paths in lanes:
            state = storage.load_state(paths, slug)
            task_relpath = paths.root.relative_to(config.workspace_root).as_posix()
            row = db.get_task(conn, config.workspace_root, task_relpath)
            tasks.append(
                {
                    "slug": slug,
                    "state": state.status.value,
                    "iteration": state.iteration,
                    "running": row is not None
                    and db.pid_live(row["harness_pid"], row["harness_start"]),
                }
            )

    json.dump(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tasks": tasks,
        },
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")
    if diagnostic is not None:
        print(diagnostic, file=sys.stderr)
    return code


def _session_status(session) -> dict:
    """One entry of ``status --format json``'s ``sessions`` list.

    The newest generation's numbers, as the top-level ``generation``,
    ``native_session_id`` and ``transcript_bytes`` give them for the current
    session. A session that has not run a turn has no generation, so those three
    read null, null and 0 here.
    """
    newest = session.current
    return {
        "cwd": session.cwd,
        "provider": session.provider,
        "generation": newest.n if newest else None,
        "native_session_id": newest.native_id if newest else None,
        "transcript_bytes": newest.transcript_bytes if newest else 0,
    }


def _cmd_status(args) -> int:
    if args.json or args.slug is None:
        return _status_envelope(args)
    config = load_config(args.workspace, args.slug)
    paths = config.task_paths(args.slug)
    if not paths.state.exists():
        _emit(args, {"slug": args.slug, "status": "unknown"}, f"No state for task '{args.slug}'")
        return 1
    state = storage.load_state(paths, args.slug)
    # Status stays usable on a lane whose binding is in an older format.
    try:
        binding = storage.load_binding(paths)
        old_format = False
    except BindingFormatError:
        binding, old_format = None, True
    session = binding.current_session if binding else None
    gen_n = session.current.n if session and session.current else 1
    payload = {}
    for key, value in state.to_dict().items():
        payload[key] = value
        if key == "iteration":
            payload["generation"] = gen_n
    if session and session.current:
        payload["native_session_id"] = session.current.native_id
        payload["transcript_bytes"] = session.current.transcript_bytes
    if binding is not None:
        payload["cwd"] = binding.current_cwd
        payload["sessions"] = [_session_status(s) for s in binding.sessions.values()]
    line = f"{state.slug}: {state.status.value} | iter {state.iteration} | gen {gen_n}"
    if binding is not None and binding.current_cwd != ROOT_CWD:
        line += f" | cwd {binding.current_cwd}"
    if old_format:
        line += " | binding: older format (v2)"
    if state.reason:
        line += f" | {state.reason}"
    _emit(args, payload, line)
    return 0


def _cmd_list(args) -> int:
    config = load_config(args.workspace)
    tasks_dir = config.tasks_dir
    slugs = (
        sorted(p.name for p in tasks_dir.iterdir() if is_task_lane(p))
        if tasks_dir.exists()
        else []
    )
    _emit(args, {"tasks": slugs}, "\n".join(slugs) if slugs else "(no tasks)")
    return 0


def _echo_job_output(stream: str, data: bytes) -> None:
    """Write a script's new output to this process's stdout or stderr, now.

    Raw bytes, so a chunk that ends inside a multibyte character reaches the
    terminal intact and is decoded there. The flush after each chunk is what makes
    the echo live: a pipe (the daemon's log, a CI capture) is block-buffered, and
    without it a line would arrive only when the run is over.
    """
    out = sys.stdout if stream == "stdout" else sys.stderr
    raw = getattr(out, "buffer", None)
    if raw is None:  # a text-only stand-in for the stream
        out.write(data.decode("utf-8", errors="replace"))
        out.flush()
        return
    out.flush()  # anything already written through the text layer goes first
    raw.write(data)
    raw.flush()


def _job_summary(slug: str, result: jobrun.JobRunResult) -> str:
    """The one line a run ends with. A skip reads ``skipped: <reason>``."""
    if result.outcome == "skipped":
        return f"skipped: {result.detail}"
    facts = []
    if result.exit_code is not None:
        facts.append(f"exit {result.exit_code}")
    if result.detail:
        facts.append(result.detail)
    if result.lane is not None:
        facts.append(f"lane {result.lane.name}")
    return f"{result.outcome}: {slug}" + (f" ({', '.join(facts)})" if facts else "")


def _cmd_run_job(args) -> int:
    """``run-job <slug>``: one fire of a job, in the foreground.

    The daemon spawns this same command for a scheduled script fire, so there is
    no second code path: everything is :func:`jobrun.run_job`. Stdout carries
    only the script's own stdout, as it appears; the script's stderr and the
    summary line go to stderr (``--format json`` is not honoured: an object mixed
    into an echoed stream would corrupt both). It needs no config, registry or
    lane claim, since a job is not a task lane. Exit codes: 0 ran ok, created its
    lane, or a guard skipped the fire; 1 the script failed, timed out or did not
    start; 2 unknown or invalid job; 130 Ctrl-C.
    """
    try:
        result = jobrun.run_job(args.workspace, args.slug, echo=_echo_job_output)
    except jobrun.JobNotRunnable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"interrupted: {args.slug} (recorded as failed)", file=sys.stderr)
        return 130
    print(_job_summary(args.slug, result), file=sys.stderr)
    return 1 if result.outcome in ("failed", "timeout") else 0


def _cmd_daemon(args) -> int:
    """Run the background daemon until it is stopped (2-plan §3).

    The single-instance guard is claimed inside ``Daemon.run`` before anything
    is scheduled: a live daemon already out there is refused with exit 2, the
    same channel as the other pre-run refusals, and the running instance is
    left untouched. Ctrl-C is the normal way to stop — by the time it surfaces
    here the ``finally`` in ``run`` has already joined the watchers and
    released the guard, so both exits report the same stopped payload.

    ``--web`` (2-plan A/3a) also serves the web interface in this process, on
    a background thread started before the guard is claimed: a bad bind
    (non-localhost host, busy port) is refused with exit 2 and no daemon.
    uvicorn only installs signal handlers on the main thread, so Ctrl-C keeps
    reaching this handler chain and the web thread is joined and stopped here.
    """
    instance = Daemon(debug=getattr(args, "debug", False))
    web_handle = None
    caddy_handle = None
    requested = getattr(args, "web", "none")
    mode = "none"
    # What the post-claim try turns into exit 2; CaddyRefusal joins it once the
    # lazy web import below has run (only --web can raise it).
    refusals: tuple[type[Exception], ...] = (db.DaemonAlreadyRunning,)
    if requested != "none":
        # Lazily: the daemon process without --web never loads the web stack.
        from backseat_harness import config as config_mod
        from backseat_harness.web import caddy
        from backseat_harness.web.cli import start_web_in_thread

        refusals = (db.DaemonAlreadyRunning, caddy.CaddyRefusal)
        config = config_mod.load_config(args.workspace)
        caddyfile = caddy.caddyfile_path()
        extra_hosts: tuple[str, ...] = ()
        # Every check that can refuse runs here, before the guard is claimed.
        try:
            mode = caddy.resolve_mode(requested, caddyfile)
            if mode == "caddy":
                exe, extra_hosts = _caddy_checks(caddyfile)
            extra_hosts = (*extra_hosts, *config.web.allowed_origins)
            web_handle = start_web_in_thread(
                host=config.web.host, port=config.web.port, extra_hosts=extra_hosts
            )
        except (OSError, ValueError) as exc:
            _emit(args, {"error": str(exc)}, f"web: refused to start: {exc}")
            return 2

    def start_caddy() -> None:
        # Runs after the claim (Daemon.run's on_claimed), so a refused second
        # daemon never spawns a caddy that fights the live one.
        nonlocal caddy_handle
        caddy_handle = caddy.start(
            exe, caddyfile, log_path=caddyfile.parent / "caddy.log", on_exit=_caddy_exited
        )

    def _caddy_exited(rc: int) -> None:
        # Keep the daemon up: uvicorn is loopback-only, so losing caddy costs
        # remote access, not safety. The warning is the operator's signal.
        logging.getLogger("daemon").warning(
            "caddy exited rc=%s; the web interface keeps running without it", rc
        )

    def stop_caddy() -> None:
        # Runs in Daemon.run's finally, before the guard is cleared, so the site
        # port is free by the time a successor can claim the guard.
        if caddy_handle is not None:
            caddy_handle.stop()

    try:
        instance.run(
            on_claimed=start_caddy if mode == "caddy" else None,
            on_release=stop_caddy,
        )
    except refusals as exc:
        _emit(args, {"error": str(exc)}, str(exc))
        return 2
    except KeyboardInterrupt:
        pass
    finally:
        # uvicorn stops after caddy, as before.
        if web_handle is not None:
            web_handle.stop()
    _emit(args, {"daemon": "stopped"}, "daemon stopped")
    return 0


# The guard row is the only record of the daemon that is actually running, so
# both directions are confirmed against it rather than against a scheduler's
# return code: `schtasks /run` returns as soon as the request is accepted, and
# `schtasks /end` reports success even when the task has no running instance
# to end. A start only counts once something claimed the guard; a stop only
# counts once that pid stops being live.
_START_GRACE_S = 10.0
_STOP_GRACE_S = 5.0
#: Budget for the direct kill that follows an /end that reached no daemon.
_KILL_GRACE_S = 5.0


def _wait_for(check, grace_s: float):
    """Poll ``check`` until it returns a truthy answer, or None when time is up.

    Re-read rather than sampled once because both transitions land
    asynchronously: ``/end`` tears a tree down and the daemon's ``finally``
    clears the row a moment later, while a fresh daemon has to boot before it
    can claim. A check that raises reads as "no answer yet" rather than
    propagating, so an unreadable guard cannot wedge the command that exists
    to report on it.
    """
    deadline = time.monotonic() + grace_s
    while True:
        try:
            answer = check()
        except Exception:
            return None
        if answer:
            return answer
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def _wait_new_guard_owner(pid, start, grace_s: float) -> dict | None:
    """The first live guard owner that is not ``(pid, start)``.

    Evidence of a real start, since a restart that leaves the same live daemon
    in place has restarted nothing: the fresh instance died refusing a guard
    it could not take (``DaemonAlreadyRunning``, exit 2) while ``/run`` still
    returned 0.
    """

    def check() -> dict | None:
        with db.open_db() as conn:
            guard = db._daemon_record(conn)
        if guard is None or not db.pid_live(guard["pid"], guard.get("start")):
            return None
        if (guard["pid"], guard.get("start")) == (pid, start):
            return None
        return guard

    return _wait_for(check, grace_s)


def _wait_guard_gone(pid, start, grace_s: float) -> bool:
    """True once ``(pid, start)`` no longer owns a live daemon."""
    return _wait_for(lambda: not db.pid_live(pid, start), grace_s) is not None


def _cmd_daemon_install(args) -> int:
    original_path = os.environ.get("PATH")
    if args.path_override:
        os.environ["PATH"] = args.path_override

    foreign_warning = None
    guard_before = None
    try:
        with db.open_db() as conn:
            guard = db._daemon_record(conn)
        guard_before = guard
        if guard is not None and db.pid_live(guard.get("pid"), guard.get("start")):
                registered = platform_mod.is_registered()
                foreign_warning = (
                    f"daemon is already live (pid={guard.get('pid')}); "
                    f"install does not kill a running daemon; "
                    f"ownership undeterminable (guard={guard.get('pid')}) — "
                    f"if it was not started by this registration, use the "
                    f"owning registration's `daemon restart` or `stop`; "
                    f"otherwise foreground Ctrl-C to reclaim"
                    f"{' (stale artifact exists)' if registered else ''}"
                )
    except Exception:
        pass

    try:
        if args.uninstall:
            platform_mod.uninstall()
            payload = {"uninstalled": True, "path_override": args.path_override}
            text = "daemon uninstalled"
        else:
            platform_mod.register()
            start_ok = True
            start_err = None
            try:
                platform_mod.start()
            except Exception as exc:
                start_ok = False
                start_err = str(exc)
            else:
                # The scheduler accepting the request says nothing about the
                # task's action running: the wrapper can be missing or blocked,
                # and the fresh instance can die refusing a guard someone else
                # holds, all long after /run returned 0. Only a new owner of
                # the guard row proves the daemon came up.
                owner = _wait_new_guard_owner(
                    guard_before.get("pid") if guard_before else None,
                    guard_before.get("start") if guard_before else None,
                    _START_GRACE_S,
                )
                if owner is None:
                    start_ok = False
                    start_err = (
                        "scheduler accepted the start but no daemon claimed the "
                        "guard; the task instance did not stay up"
                    )
            linger_text = None
            try:
                user = os.environ.get("USER") or os.environ.get("USERNAME", "user")
                result = subprocess.run(
                    ["loginctl", "show-user", user, "--property=Linger"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                output = (result.stdout or "")
                if "Linger=no" in output:
                    linger_text = (
                        f"linger is disabled for {user}; "
                        f"enable with: loginctl enable-linger {user}"
                    )
                elif "Linger=yes" in output:
                    linger_text = f"linger enabled for {user}"
            except Exception:
                pass

            installed_claim = start_ok and (foreign_warning is None)
            payload = {
                "installed": installed_claim,
                "path_override": args.path_override,
                "start_ok": start_ok,
            }
            text_parts = ["daemon installed" if installed_claim else "daemon install incomplete"]
            if start_err:
                payload["start_error"] = start_err
                text_parts.append(f"start failed: {start_err}")
            if linger_text:
                text_parts.append(f"[linger] {linger_text}")
            if foreign_warning:
                payload["warn"] = foreign_warning
                text_parts.append(f"[warn] {foreign_warning}")
                installed_claim = False
                payload["installed"] = installed_claim
            text = "; ".join(text_parts)
    finally:
        if original_path is not None:
            os.environ["PATH"] = original_path
        elif args.path_override:
            os.environ.pop("PATH", None)

    _emit(args, payload, text)
    return 0


def _cmd_daemon_restart(args) -> int:
    if not platform_mod.is_registered():
        payload = {"restarted": False, "installed": False, "error": "nothing installed"}
        _emit(args, payload, payload["error"])
        return 2
    with db.open_db() as conn:
        before = db._daemon_record(conn)
    old_pid = before["pid"] if before else None
    old_start = before.get("start") if before else None
    try:
        platform_mod.restart()
    except Exception as exc:
        payload = {"restarted": False, "installed": True, "error": str(exc)}
        _emit(args, payload, f"restart failed: {exc}")
        return 0

    # A restart that left the same live daemon in place has restarted nothing,
    # so the claim is made once a different pid owns the guard -- never on the
    # strength of /end and /run both returning 0.
    owner = _wait_new_guard_owner(old_pid, old_start, _START_GRACE_S)
    if owner is None and old_pid is not None:
        # /run could not start a second daemon while the old one still holds
        # the guard, and the old one survives /end whenever the task's python
        # launcher sits between the scheduler and the daemon. End it directly
        # and ask the task to start again.
        if _end_recorded_daemon(old_pid, old_start, _STOP_GRACE_S):
            try:
                platform_mod.start()
                owner = _wait_new_guard_owner(old_pid, old_start, _START_GRACE_S)
            except Exception as exc:
                payload = {"restarted": False, "installed": True, "error": str(exc)}
                _emit(args, payload, f"restart failed: {exc}")
                return 0
    if owner is None:
        payload = {"restarted": False, "installed": True, "pid": old_pid}
        text = (
            f"restart failed: the previous daemon (pid={old_pid}) could not be "
            f"ended, so the task could not start a new one -- if it was "
            f"installed as Administrator its daemon runs elevated, so re-run "
            f"this command from an Administrator shell"
            if old_pid is not None
            else "restart failed: no new daemon claimed the guard"
        )
        _emit(args, payload, text)
        return 0
    payload = {"restarted": True, "installed": True, "pid": owner["pid"]}
    _emit(args, payload, f"daemon restarted: pid={owner['pid']}")
    return 0


def _cmd_daemon_status(args) -> int:
    with db.open_db() as conn:
        guard = db._daemon_record(conn)
        registered = platform_mod.is_registered()
        artifact_exists = platform_mod.artifact_path().exists()

    live_guard = False
    pid = None
    start = None
    if guard is not None:
        pid = guard.get("pid")
        start = guard.get("start")
        live_guard = db.pid_live(pid, start)

    # Four situations from 2-plan §5 / goal.md line 20-23
    if live_guard:
        owns = registered and artifact_exists
        payload = {
            "running": True,
            "installed": registered or artifact_exists,
            "pid": pid,
            "start": start,
            "uptime": round(time.time() - (start or 0), 2) if start else None,
            "owns": owns,
        }
        if owns:
            text = f"daemon running: pid={pid} start={start} owns={owns}"
        else:
            text = (
                f"unmanaged daemon is live: pid={pid} start={start} "
                f"(not owned by this installation); stop with Ctrl-C"
            )
    elif registered or artifact_exists:
        payload = {"running": False, "installed": True}
        text = "daemon installed but not running"
    else:
        payload = {"running": False, "installed": False}
        text = "daemon not installed"
    _emit(args, payload, text)
    return 0


def _end_recorded_daemon(pid, start, grace_s: float) -> bool:
    """Make the daemon named by the guard row stop, and report whether it did.

    ``schtasks /end`` only ends the task's action tree, and on a uv-managed
    venv the action's python.exe is a launcher that re-execs the real
    interpreter as a *child*: the daemon itself is that grandchild, so ending
    the task leaves it running. The guard row holds the daemon's real pid, so
    that process is what has to go when /end did not reach it. It dies hard
    (no graceful release; the next claim overwrites the stale row), and a
    daemon this shell cannot terminate -- one the task started elevated --
    simply survives, which the caller reports rather than hides.
    """
    if _wait_guard_gone(pid, start, grace_s):
        return True
    spawn.kill_pid_tree(pid, budget_s=_KILL_GRACE_S)
    return _wait_guard_gone(pid, start, grace_s)


def _cmd_daemon_stop(args) -> int:
    registered = platform_mod.is_registered()
    with db.open_db() as conn:
        guard = db._daemon_record(conn)
    live_before = guard is not None and db.pid_live(guard["pid"], guard.get("start"))
    if registered:
        try:
            platform_mod.stop()
        except Exception as exc:
            payload = {"stopped": False, "error": str(exc)}
            _emit(args, payload, f"stop failed: {exc}")
            return 0

        # /end succeeding is not evidence the daemon died: it reports success
        # with no running instance at all, and it cannot end an instance that
        # never was the daemon's parent. The guard row is what has to move.
        if not live_before:
            payload = {"stopped": True, "was_running": False}
            _emit(args, payload, "no daemon running; nothing to stop")
            return 0
        if _end_recorded_daemon(guard["pid"], guard.get("start"), _STOP_GRACE_S):
            payload = {"stopped": True, "pid": guard["pid"]}
            _emit(args, payload, "daemon stopped")
            return 0

        payload = {"stopped": False, "pid": guard["pid"], "start": guard.get("start")}
        text = (
            f"stop failed: the daemon is still live (pid={guard['pid']}); "
            f"`schtasks /end` ended no instance owning it and this shell could "
            f"not terminate it either -- if the task was installed as "
            f"Administrator its daemon runs elevated, so re-run this command "
            f"from an Administrator shell"
        )
        _emit(args, payload, text)
        return 0

    if live_before and guard is not None:
        payload = {
            "stopped": False,
            "unmanaged": True,
            "pid": guard["pid"],
            "start": guard.get("start"),
        }
        text = (
            f"daemon is unmanaged (live pid={guard['pid']} with no "
            f"registration); stop with foreground Ctrl-C instead"
        )
    else:
        payload = {"stopped": False}
        text = "daemon not installed; nothing to stop"
    _emit(args, payload, text)
    return 0


def _cmd_register_workspace(args) -> int:
    """Register (or ``--unregister``) a workspace dir in ``~/.backseat/db.sqlite``.

    The path is resolved to an absolute form before it reaches the db so the
    same workspace can never be listed twice under two spellings — the exact
    normalization ``db.add_workspace``/``db.unregister_workspace`` apply, done
    here too so the emitted payload reports the stored string.

    The version bump is not this command's to manage: the db helpers move
    ``workspaces-version`` exactly when the workspace set changes (2-plan §1),
    so re-registering a listed path is a no-op and unregistering an unlisted
    one succeeds silently — both required invariants (goal:18-22).

    The workspace-shape guard (``.backseat/`` present, 2-plan §5) applies to
    the add form only: registering points at an existing workspace, while
    init/run auto-add covers one being created right now. ``--unregister``
    stays a pure registry edit — a dir whose ``.backseat/`` already vanished
    still needs its row dropped, and the task rows it leaves behind remain
    visible to the pre-run sweep (db.py:243-245).
    """
    target = Path(args.path).expanduser().resolve()
    if args.unregister:
        with db.open_db() as conn:
            removed = db.unregister_workspace(conn, target)
            version = db.workspaces_version(conn)
        text = (
            f"Unregistered workspace {target}"
            if removed
            else f"Workspace {target} is not registered"
        )
        _emit(
            args,
            {"path": str(target), "unregistered": removed, "workspaces_version": version},
            text,
        )
        return 0
    if not (target / ".backseat").is_dir():
        error = f"{target} is not a workspace (no .backseat/ directory there)"
        _emit(args, {"path": str(target), "error": error}, error)
        return 2
    with db.open_db() as conn:
        added = db.add_workspace(conn, target)
        version = db.workspaces_version(conn)
    text = (
        f"Registered workspace {target}"
        if added
        else f"Workspace {target} is already registered"
    )
    _emit(
        args,
        {"path": str(target), "registered": added, "workspaces_version": version},
        text,
    )
    return 0


def _caddy_checks(caddyfile: Path) -> tuple[str, tuple[str, ...]]:
    """Run every caddy pre-run check; return (caddy executable, extra Host/Origin strings).

    Shared by ``daemon run --web`` (before the guard is claimed) and ``web``.
    Raises CaddyRefusal, OSError or ValueError; each caller exits 2 with it.
    """
    from backseat_harness.web import caddy

    exe = caddy.find_caddy()
    hosts, ports = caddy.site_hosts(caddyfile.read_text(encoding="utf-8"))
    caddy.validate(exe, caddyfile)
    caddy.probe_ports(ports)
    return exe, tuple(sorted(hosts))


def _cmd_web(args) -> int:
    """Serve the web app in this process (3e): direct, or behind caddy.

    Caddy mode gets the same pre-run checks as ``daemon run --web``, and caddy
    is stopped before uvicorn. There is no guard here, so a dead caddy stops
    the server and exits 1 rather than leaving a daemon running without it.
    """
    from backseat_harness.web import caddy
    from backseat_harness.web.cli import run_web

    workspace = getattr(args, "workspace", ".")
    config = load_config(workspace)
    host = args.host if args.host is not None else config.web.host
    port = args.port if args.port is not None else config.web.port
    caddyfile = caddy.caddyfile_path()
    try:
        mode = caddy.resolve_mode(args.mode, caddyfile)
        exe, extra_hosts, sidecar = "", (), None
        if mode == "caddy":
            exe, extra_hosts = _caddy_checks(caddyfile)

            def sidecar(on_exit):
                def report(rc: int) -> None:
                    print(f"web: caddy exited rc={rc}; stopping the web server", file=sys.stderr)
                    on_exit(rc)

                return caddy.start(exe, caddyfile, log_path=None, on_exit=report)

        extra_hosts = (*extra_hosts, *config.web.allowed_origins)
        return run_web(
            host=host, port=port, workspace=workspace, extra_hosts=extra_hosts, sidecar=sidecar
        )
    except (caddy.CaddyRefusal, OSError, ValueError) as exc:
        _emit(args, {"error": str(exc)}, f"web: refused to start: {exc}")
        return 2


def _cmd_setup_caddy(args) -> int:
    """Interactive caddy setup: install, open the port, write ~/.backseat/caddyfile.

    Lazily imported so the web stack stays out of every other subcommand, and so
    an existing wheel without this module still runs the rest of the CLI. A
    refusal (unelevated Windows, no caddy/winget, a validation failure) exits 2
    with the message, like the other pre-run refusals.
    """
    from backseat_harness.web.caddy_setup import ConsolePrompter, SetupRefusal, run_setup

    try:
        result = run_setup(
            prompter=ConsolePrompter(),
            site_host=args.host,
            web_port=args.web_port,
            username=args.user,
        )
    except SetupRefusal as exc:
        _emit(args, {"error": str(exc)}, str(exc))
        return 2
    payload = {
        "caddyfile": str(result.caddyfile),
        "site_hosts": list(result.site_hosts),
        "url": result.url,
        "username": result.username,
        "caddy_installed": result.caddy_installed,
        "firewall_updated": result.firewall_updated,
    }
    text = (
        f"Caddy setup complete ({result.caddyfile}).\n"
        "Next:\n"
        "  backseat-harness daemon install\n"
        "  backseat-harness daemon restart\n"
        f"Then open {result.url} and sign in as {result.username}."
    )
    _emit(args, payload, text)
    return 0


def _cmd_generate_task(args) -> int:
    """Draft a task's goal.md from a finished chat, then promote it to ``tasks/<slug>/``.

    The source is exactly one of ``SOURCE_KEY``, ``--plan <uuid>`` or
    ``--goals-file PATH``: the plan
    uuid resolves through the session history
    (``chat_search.resolve_plan_source_key``) to the plan session's stored
    key -- the same uuid the ✨ Plan seed's invocation carries, so
    ``generate-task --plan <uuid> --detach`` behaves like clicking ✨ Task on
    that session. A goals file is read once, here, and snapshotted into the new
    staging dir under the key ``file:<resolved path>``; every later step -- the
    detached child, the daemon's spawn -- re-enters with that key and
    ``--staging`` and reads only the snapshot. A typed ``file:`` key is accepted
    only in that re-entry shape. Exit 0 when promoted (or, under ``--detach``, as soon as
    the child is spawned), 1 when parked (the reason is in the payload and in
    the staging manifest, and the staging dir is kept), 2 for bad arguments.
    An unregistered workspace is refused, not registered here: registering a
    workspace is the user's act.

    Under ``--detach`` with a live daemon, this process is the enqueuer: it
    resolves the source, refuses an unregistered workspace and an
    already-active generation for the same source key, creates the staging
    dir, records a durable request row for the running daemon (which spawns
    the generation as its own child), prints ``started`` plus the staging
    name, and exits 0. Without a live daemon it stays today's detached
    parent -- it spawns the child itself (stdio to the staging's
    ``generate.log``) behind a not-daemon-owned warning -- and the child then
    runs the generation path below unchanged and records its own pid.
    """
    config = load_config(args.workspace)
    given = [bool(args.source_key), bool(args.plan), args.goals_file is not None]
    if sum(given) > 1:
        return _generate_refused(
            args, "give exactly one of SOURCE_KEY, --plan UUID or --goals-file PATH"
        )
    if not any(given):
        return _generate_refused(
            args, "give one of SOURCE_KEY, --plan UUID or --goals-file PATH"
        )
    document: manager.GoalsDocument | None = None
    if args.goals_file is not None:
        if args.staging is not None:
            return _generate_refused(
                args, "--goals-file starts a new generation; drop --staging"
            )
        try:
            document = manager.read_goals_file(args.goals_file)
        except manager.GoalsFileError as exc:
            return _generate_refused(args, str(exc))
        source_key = document.key
    elif args.plan:
        resolved = resolve_plan_source_key(args.plan)
        if resolved is None:
            return _generate_refused(args, f"no session for plan UUID {args.plan}")
        source_key = resolved
    else:
        source_key = args.source_key
    if document is None and manager.is_file_source(source_key) and args.staging is None:
        return _generate_refused(
            args,
            "a file: source key needs --staging; start from a document with "
            "--goals-file PATH",
        )
    if args.detach and args.staging is not None:
        return _generate_refused(args, "--detach creates its own staging dir; drop --staging")
    provider, _, conversation_id = source_key.partition(":")
    if not (provider and conversation_id):
        return _generate_refused(args, f"source key {source_key!r} is not provider:conversation_id")
    with db.open_db() as conn:
        registered = {Path(path).resolve() for path in db.list_workspaces(conn)}
    if config.workspace_root.resolve() not in registered:
        return _generate_refused(
            args, f"{config.workspace_root} is not a registered workspace; register it first"
        )
    if args.detach:
        if manager.active_generation(config.tasks_dir, source_key):
            return _generate_refused(
                args, f"a generation for {source_key} is already running"
            )
        staging = manager.new_staging(
            config.tasks_dir,
            source_key,
            str(config.workspace_root),
            snapshot=document.text if document else None,
        )
        if _daemon_live():
            # Durable handoff, staged first: the queued manifest (with its
            # source_key) is already on disk above, and the request row
            # commits before anything is printed (2-plan §b, DoD 3). The
            # daemon consumes it and spawns the generation itself.
            with db.open_db() as conn:
                db.enqueue_request(
                    conn,
                    kind="generate",
                    workspace=config.workspace_root,
                    staging_name=staging.name,
                )
            _emit(
                args,
                {"status": "started", "staging": str(staging), "daemon_owned": True},
                f"started\nStaging: {staging}",
            )
            return 0
        pid = spawn.generate_task_detached_cli(
            config.workspace_root,
            source_key,
            staging.name,
            staging / "generate.log",
        )
        print(
            "[warn] generate-task: generation is not daemon-owned; it will "
            "not survive closing this session",
            file=sys.stderr,
        )
        _emit(
            args,
            {
                "status": "started",
                "staging": str(staging),
                "pid": pid,
                "daemon_owned": False,
            },
            f"started\nStaging: {staging}",
        )
        return 0
    if args.staging is None:
        staging = manager.new_staging(
            config.tasks_dir,
            source_key,
            str(config.workspace_root),
            snapshot=document.text if document else None,
        )
    else:
        staging = config.tasks_dir / args.staging
        if (
            staging.parent != config.tasks_dir
            or not staging.name.startswith(manager.STAGING_PREFIX)
            or manager.read_manifest(staging) is None
        ):
            return _generate_refused(args, f"{args.staging!r} is not a staging dir under tasks/")
        if manager.is_file_source(source_key):
            # The child trusts the snapshot in this dir, so the dir must have been
            # made for this very document; the key is never opened as a path.
            recorded = (manager.read_manifest(staging) or {}).get("source_key")
            if recorded != source_key:
                return _generate_refused(
                    args,
                    f"staging dir {staging.name} was created for {recorded}, not {source_key}",
                )
    # The child is the sole writer of its pid after spawn , so the record
    # names the process that does the work, not the route that launched it.
    manifest = manager.read_manifest(staging) or {}
    manifest.update(pid=os.getpid(), pid_start=db.process_start(os.getpid()))
    manager.write_manifest(staging, manifest)

    invoker = _make_oneshot_invoker(
        config,
        config.manager_profile(),
        load_persona(manager.persona_file(source_key)),
        role="manager",
    )
    result = manager.run_generation(config, staging, source_key, invoker)
    slug: str | None = None
    reason = result.reason
    if result.approved:
        try:
            slug = manager.promote(staging, config.tasks_dir)
        except manager.PromotionParked as park:
            reason = park.reason
    if slug is None:
        _emit(
            args,
            {"status": "failed", "final_slug": None, "reason": reason, "staging": str(staging)},
            f"Generation parked: {reason}\nStaging kept at {staging}",
        )
        return 1
    _emit(
        args,
        {"status": "promoted", "final_slug": slug, "reason": "", "staging": None},
        f"Promoted task '{slug}' at {config.task_dir(slug)}",
    )
    return 0


def _generate_refused(args, error: str) -> int:
    _emit(args, {"status": "error", "error": error}, error)
    return 2


def _ensure_goal(paths: TaskPaths, text: str | None) -> tuple[str | None, str | None]:
    """Resolve the ``run``/``init`` positional into ``(error, brief)``.

The discriminator is whether ``goal.md`` has content, not whether this is the
first ``run``: a lane scaffolded by ``init`` has an empty ``goal.md`` and
still needs its goal, and a lane that has one is offering the slot as a brief
from the owner. A lane whose goal is the empty string and whose argument
differs is therefore a *goal*, not a brief, so the emptiness check has to
come first: `init` leaves the file empty, and testing a new lane's argument
against it for a difference first refuses the goal outright and then
dead-ends the alternative it suggests.

Text equal to the goal is ignored, not injected. Passing the goal back is
the shape of a wrapper that forwards its configuration blindly, and the
owner repeating their own brief back at the operator is noise, not signal.
"""
    if paths.goal.exists():
        existing = paths.goal.read_text(encoding="utf-8").strip()
        if not existing:
            # Scaffolded but never given a goal: the argument is the goal.
            if not text or not text.strip():
                return (
                    f"goal-prompt at {paths.goal} is empty; write the goal there "
                    "or pass it as the second argument",
                    None,
                )
            paths.goal.write_text(text.strip() + "\n", encoding="utf-8")
            return None, None
        if text is None or not text.strip() or text.strip() == existing:
            return None, None
        return None, text.strip()
    if not text or not text.strip():
        return f"new task: pass the goal as the second argument (no {paths.goal} yet)", None
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.goal.write_text(text.strip() + "\n", encoding="utf-8")
    return None, None


def _make_operator_invoker(config: Config, op_config: OperatorConfig):
    """Build the operator invoker: the shared one-shot call, with the operator persona.

    The operator's persona is read once, here, and the invoker is the shared
    one-shot path (``_make_oneshot_invoker``) that the generate-task manager uses
    too, with its own persona and profile.
    """
    return _make_oneshot_invoker(config, op_config, load_persona(), role="operator")


def _make_oneshot_invoker(
    config: Config, profile: OperatorConfig, persona: str, *, role: str = "operator"
):
    """Build a one-shot CLI invoker: one call, capture the final text.

    Uses ``profile``'s provider (may differ from the managed provider) and runs
    its default agent -- or ``profile.agent`` when set. The persona is prepended
    to every prompt, so one source of truth serves all providers and a
    workspace's own agent still gets the guidance. Permissions are the
    workspace owner's; the harness only forwards ``profile.model``/
    ``extra_args``.

    The call is bounded by ``profile.timeout_s``, not the managed turn's
    ceiling, and a timeout yields an empty reply flagged ``timed_out``
    (``OperatorReply``), so the caller tells a killed call from silence instead
    of inferring a kill from the emptiness. The caller owns what happens next;
    this layer only launches. ``role`` names the caller in the timeout warning.

    The output goes to this call's log file, declared by the caller immediately
    before the call (``logs.set_current``), so a call that hangs is tailable, and
    the reply is parsed out of that file. That is the same text the CLI emitted,
    read a moment later rather than off a pipe. See logs.py.
    """
    provider: Provider = get_provider(profile.provider)
    base_extra: tuple[str, ...] = agent_args(provider, profile.agent)

    def invoke(prompt: str) -> str:
        prompt = f"{persona}\n\n{prompt}"
        extra: list[str] = list(base_extra)
        if profile.model:
            extra += ["--model", profile.model]
        extra += list(profile.extra_args)
        spec = SpawnSpec(
            prompt=prompt,
            cwd=config.workspace_root,
            resume_native_id=None,
            timeout_s=profile.timeout_s,
            extra_args=tuple(extra),
        )
        cmd = spawn.resolve_argv(provider.build_command(spec))
        log_path = logs.current()
        call = spawn.run_with_timeout(
            cmd,
            cwd=config.workspace_root,
            input=prompt,
            timeout_s=profile.timeout_s,
            log_path=log_path,
        )
        # The stored session id is on the output we already hold (the adapter
        # parses it for a managed turn too). Report it before anything can park
        # or fail the call: a generate-task run that ends timed-out or
        # out-of-scope still leaves a readable manager transcript behind.
        output = _read_output(log_path, call)
        stdout, stderr = (
            (output, output) if log_path is not None else (call.stdout, call.stderr)
        )
        native = provider.parse_result(
            -1 if call.timed_out else call.returncode, stdout, stderr
        )
        if native:
            spawn.record_session(provider.history_provider, native)
        if call.timed_out:
            print(
                f"[warn] task: {role} call hit its {profile.timeout_s}s timeout "
                "and its process tree was terminated",
                file=sys.stderr,
            )
            return OperatorReply("", timed_out=True)
        # The operator's verdict JSON is inside its reply, so pull the assistant
        # text out of the event stream rather than handing back raw events.
        # Read off disk with the same substitution the stream was launched
        # with, so a character cut at a write boundary degrades rather than
        # raising -- which matters here, where an unreadable reply costs a whole
        # operator call out of the retry budget.
        return provider.extract_text(output)

    return invoke


def _read_output(log_path, call) -> str:
    """The finished call's output text.

    Off the log file when the loop declared one; otherwise whatever the spawn
    captured in memory, so an invoker built by a frontend that never declares a
    log still works.

    ``errors="replace"`` matches the encoding the stream was launched with, so
    a multibyte character cut at a write boundary degrades exactly as it would
    have on the pipe. A log that cannot be read yields "", which the loop already
    treats as an unusable reply and answers with a re-ask -- an artifact the
    harness cannot produce must not end the run.
    """
    if log_path is None:
        return call.stdout or ""
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _emit(args, payload: dict, text: str) -> None:
    if args.format == "json":
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        print(text)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
