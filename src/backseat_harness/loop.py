"""The core loop: plan -> (spawn -> wait -> review)* -> terminal state.

``run_task`` is the library entry point a future orchestrator imports. The CLI
(cli.py) is a thin wrapper over it. The loop is the only writer to the task's
``.backseat`` files; every persisted mutation (checklist merge, binding update,
state, ledger) happens here after the operator's verdict is parsed.

When a run starts with no prompt for the managed agent -- a brand-new task, or a
resumed one -- the operator goes first in a **plan** phase: it plans (or
re-plans) the checklist and writes the first prompt, exactly as a human operator
would before touching the keyboard. Every managed turn after that is followed
by a **review**.

The managed-agent spawn and operator invocation are injected so this module
has no hard dependency on a live CLI. cli.py wires the real runners; tests wire
fakes.
"""

from __future__ import annotations

import copy
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from backseat_harness import capture as capture_mod
from backseat_harness import checklist as checklist_mod
from backseat_harness import compact as compact_mod
from backseat_harness import cwd as cwd_mod
from backseat_harness import history, jobs, logs, progress, spawn, storage
from backseat_harness import marker as marker_mod
from backseat_harness import operator as op
from backseat_harness.config import Config, TaskPaths
from backseat_harness.models import (
    Binding,
    LedgerEntry,
    Next,
    Session,
    TaskResult,
    TaskState,
    TaskStatus,
    TurnOutcome,
    Verdict,
    VerdictKind,
)
from backseat_harness.providers import Provider, ProviderError, get_provider
from backseat_harness.providers.base import SpawnSpec, TurnResult, agent_args

# Runs one managed turn and returns its outcome. Injected (real subprocess/fake).
ManagedRunner = Callable[[Provider, SpawnSpec], TurnResult]
# Invokes the operator with an assembled prompt and returns its final text,
# an OperatorReply when the call was killed (any other str reply was not).
OperatorInvoker = Callable[[str], str]


class OperatorReply(str):
    """An operator reply that remembers whether its call was killed.

    A ``str`` subclass so an invoker that merely returns text (tests, other
    frontends) is still a valid reply: an unflagged reply was not timed out.
    The flag originates where the kill is actually known -- the cli layer
    reading ``spawn.run_with_timeout``'s ``timed_out`` -- so the loop's re-ask
    conditions the timeout story on the kill rather than on the text being
    empty: an empty reply from a completed call was never killed.
    """

    def __new__(cls, text: str, *, timed_out: bool = False) -> OperatorReply:
        reply = super().__new__(cls, text)
        reply.timed_out = timed_out
        return reply


def _slot_complaint(bad: list[tuple[str, str]], config: Config) -> str:
    """The correction text for a verdict naming slots no ``[models]`` defines.

    Names the offending step ids and values, the configured slots, and the two
    things that are always acceptable -- the reserved ``default`` name and
    omitting the field -- so the operator can fix the response without having to
    recall the rules from an earlier turn.
    """
    bad_text = ", ".join(f"{value!r} on step {sid!r}" for sid, value in bad)
    which = "which is" if len(bad) == 1 else "none of which is"
    slots = ", ".join(sorted(config.models))
    valid_line = (
        f'Valid slots: {slots} (or "default"; omit for the default model).'
        if slots
        else 'No model slots are configured; do not set "model".'
    )
    return (
        f'Your checklist_update set "model" to {bad_text}, {which} not a '
        f"configured slot. {valid_line} Re-send it with a valid \"model\" (or none)."
    )


def _cwd_complaint(verdict: Verdict, binding: Binding, config: Config) -> str | None:
    """The correction text for a verdict whose next turn has no usable cwd, or None.

    Checks the resolved target, not only an explicit ``next.cwd``: when the
    verdict sets none the next turn runs in the binding's current cwd, and that
    directory can have gone away. Only a verdict that queues a turn is checked;
    ``done`` and ``ask_human`` queue none, so a ``cwd`` in their ``next`` is
    ignored. The text names the value as the operator wrote it.
    """
    if verdict.kind not in (VerdictKind.CONTINUE, VerdictKind.PROBLEM):
        return None
    root = config.workspace_root
    raw = verdict.next.cwd if verdict.next is not None else None
    how = (
        'Set "next.cwd" to an existing directory inside the workspace root, '
        'written relative to it ("." is the root).'
    )
    if raw is None:
        try:
            cwd_mod.resolve_cwd(root, binding.current_cwd)
        except cwd_mod.CwdError as exc:
            return (
                'Your response left "next.cwd" unset, so the next turn would run in '
                f"the current cwd {_show(binding.current_cwd)}, which cannot be used: "
                f"{exc}. {how}"
            )
        return None
    try:
        cwd_mod.resolve_cwd(root, raw)
    except cwd_mod.CwdError as exc:
        return f'Your response set "next.cwd" to {_show(raw)}, which cannot be used: {exc}. {how}'
    return None


def _show(value: Any, limit: int = 200) -> str:
    """``value`` as JSON text for a complaint, cut to ``limit`` characters."""
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _model_rejection_warning(
    config: Config,
    provider: Provider,
    model_id: str,
    turn_model: str | None,
    slot_source: tuple[str, str] | None,
) -> str:
    """The loud complaint for a turn the provider refused to run.

    ``model_id`` is the id the CLI itself quoted back (kiro names it in its
    ``runError``), and the origin says who asked for it, so the operator can
    go straight to the binding that produced it: the step's slot when a slot
    supplied the id, otherwise the default binding's own name. A rejection
    with no ``--model`` composed at all cannot be the harness's doing, and
    says so rather than blaming a binding that was never used.

    The remedy hint rides with the complaint when the adapter knows the
    command that lists valid ids, so "which ids are valid?" is answered in
    the same breath as the failure.
    """
    subject = f"{config.provider} rejected model id {model_id!r}"
    if slot_source is not None:
        sid, slot = slot_source
        origin = f"step '{sid}' slot '{slot}'"
    elif turn_model is not None:
        bound = config.models.get("default")
        origin = "[models] default" if isinstance(bound, str) and bound else "[harness] model"
    else:
        return (
            f"{subject} with no --model composed for this turn; the turn "
            "produced no reply (the id came from the provider's own selection)"
        )
    hint = (
        f" Fix the model id -- `{provider.list_models_command}` lists the ids "
        f"{config.provider} accepts"
        if provider.list_models_command
        else ""
    )
    return f"{subject} ({origin}); the turn produced no reply.{hint}"


def _switch_notice(owner: str, effective: str, generation: int, provider: Provider) -> str:
    """The operator's notice that a turn's new chat runs under a different CLI (D6).

    Names both providers and the generation, and asks the operator to rebind
    the model slots, since slot ids are CLI-specific. The remedy hint rides
    along when the new CLI's adapter knows how to list its ids.
    """
    hint = (
        f" List its model ids with `{provider.list_models_command}`."
        if provider.list_models_command
        else ""
    )
    return (
        f"provider switched {owner!r} -> {effective!r} (generation {generation}); "
        "[models] slot ids are CLI-specific, so rebind [models] slots to "
        f"{effective}'s model ids.{hint}"
    )


@dataclass(frozen=True)
class SwitchDecision:
    """The provider comparison behind one turn's new-chat decision (D1).

    ``owner`` is the provider the lane's current chat runs under; ``switching``
    is True only when a chat already exists and config names a different
    provider; ``effective`` is the provider any new chat starts under.
    """

    owner: str
    switching: bool
    effective: str


def _switch_decision(binding: Binding, config: Config) -> SwitchDecision:
    session = _cur(binding)
    gen = session.current
    owner = session.provider if gen is None else (gen.provider or session.provider)
    switching = gen is not None and bool(config.provider) and owner != config.provider
    return SwitchDecision(owner=owner, switching=switching, effective=config.provider or owner)


# The operator boundary guard. The harness is the only writer of these three
# files; an operator call that changes their bytes is undone and re-asked.
_GUARD_LABEL = "a write to harness-owned files"
_GUARD_COMPLAINT = "Harness-owned files cannot be modified. Use checklist_update instead."

# Bounds on the handoff-docs listing inlined into every operator prompt. Best
# guesses at what stays readable, not hard technical limits; small bounded
# overshoots past the byte cap are fine, the spirit is "do not blow the prompt
# up". The entry cap counts files and collapsed directories together.
_DOC_ENTRY_CAP = 1_000
_DOC_LIST_BYTES_CAP = 100_000

# The composed operator prompt (persona + body, UTF-8 bytes) is rejected
# up-front past this, in both plan and review phases: fail fast instead of
# sending an oversized prompt to a provider that would answer "prompt too long".
_OPERATOR_PROMPT_BYTES_CAP = 1_000_000


class _OperatorPromptTooLarge(Exception):
    """Raised before an operator call whose composed prompt exceeds the cap."""


def _prompt_sections(inputs: op.ReviewInputs, persona: str) -> dict[str, int]:
    """Byte sizes of the prompt's top-level sections, for the block reason."""
    return {
        "persona": len(persona.encode("utf-8")),
        "goal": len(inputs.goal_prompt.encode("utf-8")),
        "docs": sum(len(e.render().encode("utf-8")) for e in inputs.docs),
        "managed_fork": len(inputs.managed_fork.encode("utf-8")),
        "owner_brief": len(
            ((inputs.pending_question or "") + (inputs.owner_brief or "")).encode("utf-8")
        ),
        # Older remarks ride the prompt only as a pointer to the file, so the
        # section is measured over the inlined recent slice, as rendered.
        "owner_remarks": sum(
            len(r.encode("utf-8")) for r in inputs.owner_remarks[-op.OWNER_REMARKS_RECENT:]
        ),
        "checklist": len(
            op.render_checklist(inputs.checklist, inputs.task_dir).encode("utf-8")
        ),
    }


def _prompt_too_large_reason(size: int, sections: dict[str, int]) -> str:
    """The blocked reason: actual size, the cap, and the largest sections."""
    top = sorted(
        ((name, n) for name, n in sections.items() if n > 0),
        key=lambda kv: kv[1],
        reverse=True,
    )[:3]
    detail = ", ".join(f"{name} {n} bytes" for name, n in top)
    return (
        f"operator prompt {size} bytes exceeds {_OPERATOR_PROMPT_BYTES_CAP} byte cap "
        f"(largest: {detail})"
    )


def _guarded_files(paths: TaskPaths) -> tuple[Path, ...]:
    return (paths.checklist, paths.state, paths.binding)


def _snapshot_guarded(paths: TaskPaths) -> dict[Path, bytes | None]:
    """Byte-exact content of the guarded files before a call; None when absent."""
    return {p: p.read_bytes() if p.exists() else None for p in _guarded_files(paths)}


def _restore_guarded(paths: TaskPaths, before: dict[Path, bytes | None]) -> list[str]:
    """Put back any guarded file the call changed; return the names it changed.

    A file the call created is removed, a file it rewrote or deleted gets its
    prior bytes back, and an untouched file is left alone.
    """
    touched: list[str] = []
    for path, prior in before.items():
        now = path.read_bytes() if path.exists() else None
        if now == prior:
            continue
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            storage.atomic_write(path, prior)
        touched.append(path.name)
    return touched


def run_task(
    slug: str,
    config: Config,
    provider: Provider,
    managed_runner: ManagedRunner,
    operator_invoker: OperatorInvoker,
    first_prompt: str | None = None,
    owner_brief: str | None = None,
    provider_lookup: Callable[[str], Provider] = get_provider,
) -> TaskResult:
    """Drive a single task lane to a terminal state.

    ``first_prompt`` is an optional override for the first managed turn. Without
    it, the operator plans first and writes that prompt itself.

    ``owner_brief`` is the task owner's own words for this run, supplied when a
    lane that already has a goal-prompt is resumed with a second argument (see
    ``cli._cmd_run``). It rides every operator prompt of the run -- plan and
    review -- and dies with it: the parameter is per-run, a bare resume brings
    none, and a later run replaces it, so one brief is in force at a time. The
    operator bakes it into the checklist and the first prompt, and the run's
    plan line records it in the ledger for posterity. The ``ask_human``
    question it usually answers rides alongside it on the same prompts,
    captured from ``state.reason`` below -- the operator is invoked fresh and
    has no memory of having asked.

    ``provider_lookup`` resolves a provider name to its adapter. The default is
    the registry; tests inject a name-to-fake mapping.
    """
    paths = config.task_paths(slug)
    state = storage.load_state(paths, slug)
    # Read the escalated question before the status flip clears it, and only when
    # this run can actually carry it: --prompt skips the operator entirely, so a
    # brief paired with it is rejected upstream and nothing would ever read these.
    pending_question = (
        state.reason
        if owner_brief and first_prompt is None and state.status is not TaskStatus.COMPLETE
        else ""
    )
    state.status = TaskStatus.CONTINUE
    state.reason = ""
    # Named before the first slow step, which is a chat-history lookup: on a
    # resumed lane that is the first thing the process does, and without this
    # line a run that stalls in it looks identical to one that never started.
    progress.debug_note(f"task {slug}: starting, provider {provider.name}")
    binding = _refresh_size(_load_binding(paths), provider)
    goal = storage.read_goal(paths)
    task_dir = paths.root.relative_to(config.workspace_root).as_posix()
    paths.docs.mkdir(parents=True, exist_ok=True)
    # The composed-prompt cap (goal:23-29) measures the persona with the body:
    # the same default persona the CLI invoker prepends, loaded once per run.
    persona = op.load_persona()
    # The managed turn's flags are composed per spawn below (docs 2-plan §3):
    # extra_args and the agent flag are fixed, but --model is resolved from the active
    # step's slot on every turn, so nothing --model-related is baked in here.

    # §5a: a stripped bad slot rides the slot_warning channel of the NEXT
    # operator prompt — carried here across turns, never persisted to disk.
    slot_residue: str | None = None

    # The workspace checklist template. Loaded at most once per
    # run, the first time the first plan call asks for it, so a missing file is
    # read once and a malformed one is warned about once. ``None`` once loaded
    # means "no usable template".
    template_loaded = False
    template: checklist_mod.Checklist | None = None
    # Whether the plan call just made ran out of attempts, so the plan-phase
    # persist knows its verdict is the loop's own `problem`, not the operator's.
    plan_exhausted = False
    # The chat the operator call just made ran in, as ``provider:id``: what the
    # ledger line of the verdict it produced records. Set by the recorder below
    # while the invoker runs, and reset to None before every attempt, so it
    # names the last attempt's chat and never an earlier one's.
    operator_session: str | None = None

    def record_operator_session(history_provider: str, native_id: str) -> None:
        nonlocal operator_session
        operator_session = f"{history_provider}:{native_id}"

    def starting_checklist() -> checklist_mod.Checklist:
        """The checklist the first plan call starts from.

        The saved one, except when no managed turn has run (``state.iteration``
        is 0) and the saved one has no steps: then the workspace template's
        steps, with the saved remarks kept in front of the template's. The
        operator prompt, the plan-phase slot resolution and the plan-phase merge
        base all read this, so the steps the operator sees are the steps that
        get saved. Nothing is written here: a failed plan call leaves the file
        as it was, and the next attempt starts from the template again.
        """
        nonlocal template, template_loaded
        saved = checklist_mod.load_checklist(paths.checklist)
        if saved.steps or state.iteration != 0:
            return saved
        if not template_loaded:
            template_loaded = True
            path = config.checklist_template_path
            try:
                template = checklist_mod.load_template(path)
            except checklist_mod.TemplateError as exc:
                rel = path.relative_to(config.workspace_root).as_posix()
                reason = str(exc).removeprefix(f"{path}: ")
                print(
                    f"[warn] task: ignoring {rel} ({reason}); "
                    "starting from an empty checklist",
                    file=sys.stderr,
                )
                template = None
        if template is None:
            return saved
        return checklist_mod.Checklist(
            steps=copy.deepcopy(template.steps),
            remarks=[*saved.remarks, *template.remarks],
        )

    def call_operator(
        outcome: TurnOutcome | None,
        transcript_file: str | None,
        slot_warning: str | None = None,
    ) -> Verdict:
        nonlocal slot_residue, plan_exhausted, operator_session
        inputs = op.ReviewInputs(
            goal_prompt=goal,
            checklist=starting_checklist(),
            managed_fork=_operator_fork(binding, provider),
            outcome=outcome,
            iteration=state.iteration,
            task_dir=task_dir,
            verify_commands=list(config.operator.verify_commands),
            model_slots=tuple(sorted(config.models)),
            slot_warning=slot_warning,
            docs=_list_docs(paths, config.workspace_root),
            transcript_file=transcript_file,
            # Both ride every call of the run that supplies them: run-scoped by
            # construction (this closure is rebuilt per run_task), so nothing
            # leaks past the run's end into a later resume.
            owner_brief=owner_brief or None,
            pending_question=pending_question or None,
            # The steer command's append-only channel, read fresh on every call
            # so a remark recorded mid-run reaches the next review.
            owner_remarks=storage.read_owner_remarks(paths),
            # The sessions the operator may target, and the one whose chat it is shown.
            # `binding` here is the session that just ran: a verdict's cwd only becomes
            # the current one when the next turn is selected, after this prompt is built.
            sessions=_session_views(binding, task_dir),
            current_cwd=binding.current_cwd,
            reviewed=_reviewed_view(binding, task_dir, planning=outcome is None),
        )
        # One budget for every unusable reply, whatever made it unusable. An
        # unparsable envelope, a bad model slot and a bad cwd are the same
        # failure to the loop -- the operator's answer was not usable -- so they
        # draw on the same allowance, and each attempt names every complaint so
        # far so a re-ask corrects rather than repeats. A verdict that did not
        # parse has no checklist_update or cwd to check, so an attempt yields one
        # complaint, or two when a parsed verdict has both a bad slot and a bad
        # cwd.
        #
        # The re-ask re-uses the *same assembled prompt*: rebuilding from the
        # identical frozen inputs gives the identical text, and a checklist that
        # would persist on a strike stays unpersisted until the verdict is
        # accepted. Slot validation lives here, never in parse_verdict, because
        # this is the layer that owns config.models (§5a).
        budget = max(1, config.operator_retry_budget)
        complaints: list[tuple[str, str]] = []
        attempts = 0
        verdict: Verdict | None = None
        bad: list[tuple[str, str]] = []
        bad_cwd: str | None = None
        while True:
            attempts += 1
            prompt = op.build_prompt(inputs)
            if complaints:
                prompt += "\n\n" + " ".join(text for _, text in complaints) + (
                    " Re-send the complete JSON response."
                    " Output the JSON object only, no prose."
                )
            # Up-front cap (goal:23-29): the composed prompt the invoker will
            # actually see. Fail fast here, before the call log is created and
            # the operator is invoked -- no spawn, no retry, no ledger entry;
            # run_task turns the exception into a blocked lane.
            composed = f"{persona}\n\n{prompt}"
            size = len(composed.encode("utf-8"))
            if size > _OPERATOR_PROMPT_BYTES_CAP:
                raise _OperatorPromptTooLarge(
                    _prompt_too_large_reason(size, _prompt_sections(inputs, persona))
                )
            # One log per attempt, named before the call so a hung operator is
            # tailable, and redacted after it so the verdict is parsed from the
            # text exactly as emitted (see logs.redact_file).
            op_log = logs.call_log(paths, state.iteration, logs.ROLE_OPERATOR, attempts)
            logs.set_current(op_log)
            progress.debug_note(
                f"calling operator (attempt {attempts}/{budget}, "
                f"{config.operator.timeout_s}s ceiling)"
            )
            guarded = _snapshot_guarded(paths)
            # The invoker reports the chat it ran in through spawn's session
            # recorder; installed for this call only, as the manager does.
            operator_session = None
            spawn.set_session_recorder(record_operator_session)
            try:
                text = operator_invoker(prompt)
            finally:
                spawn.set_session_recorder(None)
            # Restored before anything below can fail, so a log that cannot be
            # rewritten cannot leave an operator write on disk.
            touched = _restore_guarded(paths, guarded)
            logs.redact_file(op_log, _all_uuids(binding))
            logs.set_current(None)
            if touched:
                print(
                    f"[warn] task: operator modified {', '.join(touched)}; "
                    "prior state restored",
                    file=sys.stderr,
                )
            verdict = None if touched else op.parse_verdict(text)
            if touched:
                # A strike is a write, not a reply: the verdict is not accepted,
                # and the reply text is not examined for a second complaint.
                complaints.append((_GUARD_LABEL, _GUARD_COMPLAINT))
            elif verdict is None:
                # Three faults, three corrections. An empty reply licenses the
                # timeout story only when the call actually timed out: the flag
                # rides the reply from the layer that killed it, while an empty
                # reply from a completed call was never killed -- claiming a
                # kill sends the operator to shorten a budget that never bound.
                # An unreadable reply is the envelope never being found, no
                # matter what made it non-empty.
                if text.strip():
                    complaints.append(
                        (
                            "unparsable",
                            "Your previous response contained no parsable verdict JSON.",
                        )
                    )
                elif getattr(text, "timed_out", False):
                    complaints.append(
                        (
                            "empty",
                            f"Your previous response was empty: the operator call hit "
                            f"its {config.operator.timeout_s}s timeout and its process "
                            "tree was terminated. Answer again, keeping any validation "
                            "tool calls short enough to finish inside that budget.",
                        )
                    )
                else:
                    complaints.append(
                        (
                            "empty",
                            "Your previous response was empty: the operator call ended "
                            "without timing out, so nothing was killed, but no text "
                            "came back. Answer again, sending the complete JSON "
                            "response.",
                        )
                    )
            else:
                bad = _bad_model_slots(verdict, config)
                bad_cwd = _cwd_complaint(verdict, binding, config)
                if not bad and bad_cwd is None:
                    break
                if bad:
                    complaints.append(("a bad model slot", _slot_complaint(bad, config)))
                if bad_cwd is not None:
                    complaints.append(("a bad cwd", bad_cwd))
            if attempts >= budget:
                break
            print(
                f"[warn] task: operator attempt {attempts}/{budget} was "
                f"{complaints[-1][0]}; retrying",
                file=sys.stderr,
            )

        residue: str | None = None
        # A bad cwd on the last attempt leaves no verdict to keep: unlike a bad
        # model slot, which is stripped, there is no safe directory to fall back
        # to. It is the loop's own `problem`, and in the plan phase it counts as
        # "no verdict" so no template step reaches the checklist.
        if verdict is not None and bad_cwd is not None:
            usable = "usable"
            verdict = None
        else:
            usable = "parsable"
        plan_exhausted = verdict is None
        if verdict is None:
            # Every attempt failed to yield a verdict. Say so in the ledger
            # notes (_persist) and the operator-note line a watcher reads
            # (_report) -- plus the finish reason if this verdict lands
            # terminal -- rather than leaving a bare 'problem' with no cause.
            # The notes reach no checklist and no later prompt; only those
            # sinks carry them.
            reasons = ", ".join(label for label, _ in complaints)
            verdict = Verdict(
                kind=VerdictKind.PROBLEM,
                notes=(
                    f"operator produced no {usable} verdict on {attempts} attempt(s) "
                    f"({reasons})"
                ),
            )
        elif bad:
            verdict, dropped = _strip_invalid_model_slots(verdict, config)
            residue = (
                "operator verdict still named unknown model slot(s) after "
                f"{attempts} attempt(s), dropping: "
                + "; ".join(f"{value!r} on step {sid!r}" for sid, value in dropped)
            )
            print(f"[warn] task: {residue}", file=sys.stderr)
        slot_residue = residue
        return verdict

    started = time.monotonic()
    pending_prompt = first_prompt
    pending_reset = False
    # The session key of the next turn: the binding's current cwd until a
    # verdict names another. `run --prompt` skips the operator, so it starts
    # from the current cwd, which is the root on a fresh lane.
    pending_cwd = binding.current_cwd
    last_verdict: VerdictKind | None = None
    # Turns this run may still spend. Run-scoped like `started`, and deliberately
    # not state.iteration: that one counts the lane's whole life and names its
    # logs, so budgeting against it would hand a resumed lane whatever was left
    # of an earlier run's cap instead of a fresh one.
    turns_this_run = 0
    # Consecutive PROBLEM verdicts that re-sent the prompt just sent (docs 2-plan
    # §6). Reset by any continue, and by a PROBLEM that changes the prompt.
    problem_repeats = 0
    # Sessions (by cwd key) whose compaction was already put off a turn for an empty
    # fork, so it happens once per session per run. In memory only: a new run
    # starts again, and nothing about it is written to binding.json.
    fork_waited: set[str] = set()

    # --- Plan phase: no prompt queued, so the operator drives first. ---
    if pending_prompt is None:
        progress.iteration_start(
            state.iteration, _gen_n(binding), "plan", cwd=binding.current_cwd
        )
        # Capture before the call, exactly as after a turn: on a resume the file
        # on disk predates whatever advanced the session since (a takeover, a
        # crash), and re-planning wants the same untruncated record reviewing
        # does. On a fresh task the lookup finds nothing -- this root UUID has
        # never run -- so no file is written and the prompt names none.
        prior = _capture_transcript(paths, binding, provider, config.workspace_root)
        # §5b, plan phase: this block runs no managed turn, so the per-turn
        # resolution below has not happened yet -- but the plan phase is the
        # default resume path (first_prompt defaults to None), and the operator
        # it calls is the one whose job is to correct the checklist, so an
        # on-disk bad slot has to reach this prompt too, on both channels.
        # Same fresh disk read the turn loop uses; the model is discarded
        # (nothing is spawned here) and the review phase re-resolves, so the
        # warning is one-shot rather than carried across the boundary.
        _plan_model, _plan_slot_source, plan_warning = _resolve_turn_model(
            starting_checklist(), config
        )
        try:
            verdict = call_operator(None, prior, slot_warning=plan_warning)
        except _OperatorPromptTooLarge as exc:
            return _finish(paths, state, TaskStatus.BLOCKED, last_verdict, str(exc))
        with progress.step("persist plan verdict"):
            # An accepted verdict merges onto what the operator was shown, the
            # template included. A plan call that ran out of attempts is the
            # loop's own `problem`: it merges onto the saved checklist, so no
            # template step reaches the file and the next run starts over from
            # the template.
            _persist(
                paths, state, binding, verdict, None,
                phase="plan", owner_brief=owner_brief,
                base=None if plan_exhausted else starting_checklist(),
                workspace_root=config.workspace_root,
                operator_session=operator_session,
            )
        _report(verdict, binding, config.workspace_root)
        last_verdict = verdict.kind
        terminal = _terminal(paths, state, verdict)
        if terminal is not None:
            return terminal
        pending_prompt = _queued_prompt(verdict)
        pending_reset = _queued_reset(verdict)
        pending_cwd = _queued_cwd(verdict, binding, config.workspace_root)

    while True:
        # --- Budget guards (cheap, forward-only). ---
        if turns_this_run >= config.max_iterations:
            # Names both counts: state.iteration is the lane total TaskResult
            # reports, so "continue after 45 iterations" against a 30-turn run
            # budget reads as a contradiction unless the run's own count is here.
            return _finish(
                paths,
                state,
                TaskStatus.CONTINUE,
                last_verdict,
                f"max_iterations reached after {config.max_iterations} turns this run "
                f"({state.iteration} total)",
            )
        if time.monotonic() - started >= config.max_wall_clock_s:
            return _finish(paths, state, TaskStatus.BLOCKED, last_verdict, "max_wall_clock reached")
        if pending_prompt is None:
            return _finish(
                paths, state, TaskStatus.BLOCKED, last_verdict, "no prompt to send"
            )

        # --- Which session this turn runs in. A directory that is gone
        # ends the run blocked before anything moves: there is no fallback to the
        # root, which the provider would accept silently and file the chat under.
        try:
            cwd_mod.absolute_cwd(config.workspace_root, pending_cwd)
        except cwd_mod.CwdError as exc:
            return _finish(
                paths, state, TaskStatus.BLOCKED, last_verdict, _cwd_block_reason(pending_cwd, exc)
            )
        # Whether this turn runs in another cwd than the turn before it, for a
        # capture that comes back empty (see _capture_transcript).
        other_cwd = binding.current_cwd != pending_cwd
        # Whether this turn starts a new chain, for the stuck-turn cap: the reset
        # flag is consumed below.
        turn_reset = pending_reset
        binding = _select_session(binding, pending_cwd, config.provider)
        # Whether the agent holds no chat of this lane yet: no generation in any
        # cwd has a native id. A job lane's prompt carries the job block until a
        # chat exists, so a first turn that failed before the provider made a
        # session is retried with the block. A later turn, a later generation and
        # another cwd's first turn do not carry it.
        lane_first_turn = not any(
            g.native_id for s in binding.sessions.values() for g in s.generations
        )
        lane_prompt = pending_prompt
        if lane_first_turn:
            job_block = jobs.prompt_block(slug, paths.root)
            if job_block:
                lane_prompt = f"{pending_prompt}\n\n{job_block}"
        _save_selection(paths, binding)

        # --- Provider in force for this turn's chat (D1, D2). Any chat that starts
        # under another CLI than the one held is spawned under that CLI, so the
        # reassignment lands before any state moves: a refused lookup ends the
        # run BLOCKED with nothing recorded under the wrong name.
        decision = _switch_decision(binding, config)
        if decision.effective != provider.name:
            try:
                provider = provider_lookup(decision.effective)
            except ProviderError:
                return _finish(
                    paths, state, TaskStatus.BLOCKED, last_verdict,
                    f"configured provider {decision.effective!r} is not registered",
                )

        turns_this_run += 1
        state.iteration += 1
        progress.iteration_start(
            state.iteration, _gen_n(binding), "review", cwd=binding.current_cwd
        )
        binding = binding.with_session(
            replace(_cur(binding), last_iteration=state.iteration)
        )

        # --- Context decision (before spawn): resume, compact, or reset. ---
        session = _cur(binding)
        gen = session.current
        transcript_bytes = gen.transcript_bytes if gen else 0
        prompt = pending_prompt
        # What this turn's context decision has to tell the operator, and whether
        # it puts the compaction off a turn instead of starting the new generation.
        fork_notices: list[str] = []
        put_off = False

        if pending_reset:
            # Operator abandoned the session chat: fresh session, no fork, no
            # resume -- only the next prompt and the marker.
            new_n = (gen.n + 1) if gen else 1
            binding = _advance(binding, new_n, decision.effective)
            prompt = marker_mod.append_marker(session.root_uuid, new_n, lane_prompt)
            pending_reset = False
        elif gen and (decision.switching or compact_mod.should_compact(transcript_bytes, config)):
            # A provider switch is a second cause of the same boundary. The cap
            # suppresses only the fork (D3), so a switch always starts the chat.
            can_fork = compact_mod.can_compact_again(gen.n, config)
            if decision.switching or can_fork:
                fork_text = ""
                if decision.switching and can_fork:
                    fork_text, fork_notice = _switch_fork(
                        session.root_uuid, decision.owner, provider_lookup, session.cwd
                    )
                    if fork_notice:
                        fork_notices.append(fork_notice)
                elif can_fork:
                    # Rendered inside the step because this is the one fork whose
                    # text is large enough to matter (the ~1MB session that tripped
                    # the threshold), and it happens immediately after the iteration
                    # header, so an untimed read here looks like a hung loop.
                    with progress.step(f"render compaction fork (gen {gen.n + 1})"):
                        fork_text = compact_mod.render_fork(
                            session.root_uuid, provider.history_provider
                        )
                    if not fork_text.strip():
                        # The marker lookup missed: the session sat idle while other
                        # sessions filled the store, so it is no longer the newest
                        # match. A raised read never gets here: a HistoryError
                        # propagates, and a read that gave up after its retries
                        # returns the same empty text, so a store that cannot be
                        # read still gets its size bound by the second turn below.
                        if session.cwd in fork_waited:
                            fork_notices.append(_empty_fork_notice(session.cwd, waited=True))
                        elif gen.native_id:
                            # Once per session per run, in memory only. The turn
                            # resumes by id and the session is the newest match
                            # again after it, so its next turn compacts with a fork.
                            fork_waited.add(session.cwd)
                            fork_notices.append(_empty_fork_notice(session.cwd, waited=False))
                            put_off = True
                        # With no id to resume there is nothing to wait for: the
                        # compaction goes ahead without the fork, as before.
                if not put_off:
                    # New generation: fresh session, marker with incremented #n.
                    binding = _advance(binding, gen.n + 1, decision.effective)
                    origin = decision.owner if decision.switching else None
                    # The fork is another chat's text, handed to a new one: any other
                    # session's UUID it quotes would make this chat match that
                    # session's marker search. Its own UUID is the marker below.
                    fork_text = marker_mod.redact(fork_text, _other_uuids(binding))
                    messages = compact_mod.build_compacted_prompt(
                        fork_text, pending_prompt, origin=origin
                    )
                    prompt = "\n\n".join(messages)
                    prompt = marker_mod.append_marker(session.root_uuid, gen.n + 1, prompt)
            # else: over budget on generations; proceed without compacting.
        elif gen is None:
            # First ever turn: apply the marker to establish identity.
            binding = _advance(binding, 1, decision.effective)
            prompt = marker_mod.append_marker(session.root_uuid, 1, lane_prompt)

        # The directory and the id to resume come from one helper, off the session
        # as the decision above left it, so no spawn pairs an id with a directory
        # the id was not minted in.
        try:
            spawn_cwd, resume_id = _spawn_target(config, binding)
        except cwd_mod.CwdError as exc:
            return _finish(
                paths, state, TaskStatus.BLOCKED, last_verdict,
                _cwd_block_reason(_cur(binding).cwd, exc),
            )
        # A job lane's retry of a first turn that made no chat: the generation
        # exists but there is nothing to resume, so this is the agent's first
        # prompt and it carries the job block.
        if lane_first_turn and resume_id is None and prompt == pending_prompt:
            prompt = lane_prompt
        # A provider that drops dead ids (see _record_native) can reach here with
        # no id to resume. Nothing above marked this prompt, so mark it now, or
        # the marker search can never bind the session the CLI starts.
        if (
            provider.drops_unpersisted_native_id
            and gen is not None
            and resume_id is None
            and prompt == lane_prompt
        ):
            prompt = marker_mod.append_marker(session.root_uuid, gen.n, lane_prompt)

        # --- Provider switch notice (D6): on any turn whose new chat runs under a
        # different CLI than its owner's. Logged now, merged into this turn's review.
        switch_notice = (
            _switch_notice(decision.owner, decision.effective, _gen_n(binding), provider)
            if decision.effective != decision.owner
            else None
        )
        if switch_notice:
            print(f"[warn] task: {switch_notice}", file=sys.stderr)

        # --- Model resolution (per turn, from the current checklist). ---
        turn_model, slot_source, slot_warning = _resolve_turn_model(
            checklist_mod.load_checklist(paths.checklist), config
        )
        if switch_notice:
            slot_warning = f"{switch_notice}; {slot_warning}" if slot_warning else switch_notice
        # The empty-fork notices go to stderr as they happen and ride this turn's review.
        for notice in fork_notices:
            print(f"[warn] task: {notice}", file=sys.stderr)
            slot_warning = f"{slot_warning}; {notice}" if slot_warning else notice
        # --- Spawn + wait (turn end == process exit). ---
        turn_log = logs.call_log(paths, state.iteration, logs.ROLE_MANAGED)
        spec = SpawnSpec(
            prompt=prompt,
            cwd=spawn_cwd,
            resume_native_id=resume_id,
            timeout_s=config.turn_timeout_s,
            # Order is a documented contract (docs 2-plan E8): the owner's
            # extra_args first, then the turn's --model (its own extra_args
            # --model is the baseline the slot appends after), then the agent
            # flag, when the provider has one (see agent_args).
            extra_args=(
                config.extra_args
                + (("--model", turn_model) if turn_model else ())
                + agent_args(provider, config.agent)
            ),
            log_path=turn_log,
        )
        progress.debug_note(
            f"calling managed provider {provider.name} "
            f"(timeout {config.turn_timeout_s}s, log {turn_log})"
        )
        result = managed_runner(provider, spec)
        logs.redact_file(turn_log, _all_uuids(binding))
        # The refusal that can be named exactly, caught where it happens. kiro
        # quotes the id back in its runError, so the binding that asked for it
        # can be quoted to the operator instead of the turn just ending as an
        # unnamed nonzero exit; fresh and resumed turns emit the same event, so
        # one check covers both paths (docs/12-kiro-loud-path-live.md). Warnings
        # collected before the spawn stay in ``slot_warning`` too: the review
        # prompt carries them and this complaint on one line.
        rejected = provider.rejected_model_id(result.stdout, result.stderr)
        if rejected is not None:
            rejection = _model_rejection_warning(
                config, provider, rejected, turn_model, slot_source
            )
            print(f"[warn] {rejection}", file=sys.stderr)
            slot_warning = (
                f"{slot_warning}; {rejection}" if slot_warning else rejection
            )
        with progress.step(f"record native session id (iter {state.iteration})"):
            changed = _changed_id_warning(_cur(binding).cwd, resume_id, result)
            binding = _record_native(binding, result, provider)
        if changed is not None:
            # The id is adopted; the operator is told, because what it reads
            # for this review may be the earlier chat. A first turn brings no id
            # to resume, so a minted one is never reported here.
            changed_text, changed_detail = changed
            print(f"[warn] task: {changed_text} ({changed_detail})", file=sys.stderr)
            slot_warning = f"{slot_warning}; {changed_text}" if slot_warning else changed_text
        recorded = _cur(binding).current
        outcome = TurnOutcome(
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            duration_s=result.duration_s,
            native_session_id=result.native_session_id,
            transcript_bytes=recorded.transcript_bytes if recorded else 0,
        )

        # --- Capture the full session transcript for review. ---
        transcript_file = _capture_transcript(
            paths, binding, provider, config.workspace_root, other_cwd=other_cwd
        )

        # --- Review: a fresh operator assesses the turn. ---
        # Any verdict-slot residue from the previous call rides this prompt
        # (one-shot: the delta it describes no longer exists after this).
        review_warning = slot_warning
        if slot_residue:
            review_warning = (
                f"{slot_residue}; {slot_warning}" if slot_warning else slot_residue
            )
        try:
            verdict = call_operator(outcome, transcript_file, slot_warning=review_warning)
        except _OperatorPromptTooLarge as exc:
            return _finish(paths, state, TaskStatus.BLOCKED, last_verdict, str(exc))
        with progress.step("persist review verdict"):
            # This turn's composed flags, not a fresh resolution: _persist
            # merges the verdict's checklist update first, and re-resolving
            # after that merge would record the rewritten slot instead.
            _persist(
                paths, state, binding, verdict, result,
                phase="review",
                model=_composed_model(spec.extra_args),
                workspace_root=config.workspace_root,
                managed_session=_session_key(provider, binding),
                operator_session=operator_session,
            )
        _report(verdict, binding, config.workspace_root)
        last_verdict = verdict.kind

        # --- Decide next action. ---
        terminal = _terminal(paths, state, verdict)
        if terminal is not None:
            return terminal
        # continue or problem: repeat with the next prompt (problem repeats
        # naturally). The fall-through above is unchanged and stays a parse-level
        # rule; the cap below bounds the loop, not the parse.
        effective_prompt = _queued_prompt(verdict) or pending_prompt
        next_cwd = _queued_cwd(verdict, binding, config.workspace_root)
        next_reset = _queued_reset(verdict)
        # A PROBLEM that asks for the very turn just run is the stuck shape: the
        # turn failed, the operator had nothing new to say, so the next turn is
        # the same one again. A turn is three values -- the prompt, the
        # session key and whether it starts with a reset -- and the verdict's
        # defaults are the turn just run: a null prompt is the prompt just sent,
        # a null cwd the cwd just used, a null reset no reset. The null-next
        # fall-through lands here too, by construction -- and so do the
        # synthesized PROBLEMs for an unusable verdict, which is the loop burning
        # turns on one prompt. Any change to the turn (or a continue) clears the
        # count, so a retry in another cwd, or with a reset added, is not stuck
        # and a genuinely iterating recovery is still bounded only by
        # max_iterations.
        same_turn = (effective_prompt, next_cwd, next_reset) == (
            pending_prompt, _cur(binding).cwd, turn_reset,
        )
        if verdict.kind is VerdictKind.PROBLEM and same_turn:
            problem_repeats += 1
            if 0 < config.problem_repeat_cap and problem_repeats >= config.problem_repeat_cap:
                return _finish(
                    paths, state, TaskStatus.BLOCKED, last_verdict,
                    f"problem stuck: same prompt resent {problem_repeats} turns in a row",
                )
        else:
            problem_repeats = 0
        pending_prompt = effective_prompt
        pending_reset = next_reset
        pending_cwd = next_cwd


def _default_binding(config: Config) -> tuple[str | None, str | None]:
    """The default model binding: ``[models].default`` when it binds a real id,
    else ``[harness].model``, else no flag at all (today's behavior, unchanged).

    Returns ``(model_id, warning)``. ``load_config`` already drops a ``default``
    whose value is not a non-empty string, so a warning here is only reachable
    from a ``Config`` built some other way — but reaching it composed *no*
    ``--model`` at all, on a run whose ``[harness].model`` was set, with nothing
    on any channel: the same never-silent shape the empty named slot has, and
    the one place the default path could still swallow a configured value. So
    the deviation is named here, once per turn, and rides back to the operator
    prompt beside the slot warnings.
    """
    bound = config.models.get("default")
    if isinstance(bound, str) and bound:
        return bound, None
    if bound is None:
        return config.model, None
    warning = (
        f"[models] default is {bound!r}, not a model id; using [harness].model "
        f"({config.model!r}) instead"
    )
    print(f"[warn] config: {warning}", file=sys.stderr)
    return config.model, warning


def _stamp_rank(step: dict[str, Any]) -> float:
    """A step's ``updated_at`` as a sort key; anything but a number sorts oldest."""
    stamp = step.get("updated_at")
    if isinstance(stamp, (int, float)):
        return float(stamp)
    return float("-inf")


def _resolve_turn_model(
    checklist: checklist_mod.Checklist, config: Config
) -> tuple[str | None, tuple[str, str] | None, str | None]:
    """Resolve the concrete model for one managed turn (docs 2-plan §3/§5b/§7).

    The active step(s) drive the slot. The most recently updated active step
    decides: the newest ``updated_at`` wins, a tie goes to the later step in
    insertion order, and a missing or non-numeric stamp counts as oldest. Several
    active steps that disagree are warned about. None active — or a deciding step
    whose ``model`` is missing, null, or not a string — resolves to the default
    binding (see ``_default_binding``). Recomputed by the caller every turn from
    a fresh disk read, since the operator rewrites the checklist between turns,
    so a warning that describes an unresolved checklist is re-raised every turn
    until the operator fixes it.

    Returns ``(model_id, slot_source, slot_warning)``. ``slot_source`` is the
    ``(step_id, slot)`` pair when a step's named slot produced ``model_id``,
    and ``None`` for the default/config.model fallback — the rejection warning
    quotes that provenance back, naming the binding that asked for the id kiro
    refused. A step naming the literal ``default`` counts as the
    fallback (plan §1: naming it == omitting the field): no slot_source, no
    unknown-slot warning.

    ``slot_warning`` is the *joined* text of every cause that fired this turn —
    the disagreement, an on-disk bad or unusable slot, a non-string ``model``,
    an unusable ``[models].default``. Each prints to stderr here (never
    silent), and all of them surface in one ``Slot warning:`` line in the
    operator prompt, separated by ``"; "`` — the operator is the party that can
    correct any of them, so a cause that fires alongside another is not
    dropped. The two channels are the same ones §5b established for a bad slot,
    which is what plan §4 asked for the disagreement too.
    """
    warnings: list[str] = []
    active = [
        (sid, step)
        for sid, step in checklist.steps.items()
        if step.get("status") == "active"
    ]
    if not active:
        model, note = _default_binding(config)
        return model, None, note

    newest = max(range(len(active)), key=lambda i: (_stamp_rank(active[i][1]), i))
    sid, step = active[newest]

    if len(active) > 1 and len({step.get("model") for _, step in active}) > 1:
        detail = ", ".join(f"{s}: {s_step.get('model')!r}" for s, s_step in active)
        # Plan §4 asks for this "noted in the next operator prompt … so the
        # operator can fix it", and the operator is the only party who can: the
        # deterministic newest-active pick is the harness's tie-break, not an
        # answer. Collected before the step's own checks so a turn that is both
        # ambiguous and bad-slot reports both rather than the last one wins.
        warning = (
            f"active steps disagree on a model slot ({detail}); using the most "
            "recently updated active step's slot for this turn"
        )
        print(f"[warn] task: {warning}", file=sys.stderr)
        warnings.append(warning)

    raw = step.get("model")
    if raw is not None and not isinstance(raw, str):
        warning = (
            f"step '{sid}' has a non-string model field {raw!r}; treated as "
            "unset (no slot)"
        )
        print(f"[warn] task: {warning}", file=sys.stderr)
        warnings.append(warning)
        raw = None

    if isinstance(raw, str) and raw != "default":
        # On-disk unknown slot: fall back loudly, never silently. A literal
        # "default" is not unknown — plan §1: naming it == omitting the field,
        # so it resolves through the same fallback with no slot_source.
        bound = config.models.get(raw)
        if isinstance(bound, str) and bound:
            # A clean slot can still arrive on a warned turn (a disagreement
            # above), so the collected text rides back even though this path
            # raises nothing of its own.
            return bound, (sid, raw), "; ".join(warnings) or None
        if raw in config.models:
            # A slot that exists but binds nothing usable (an empty id). Parsing
            # already drops such pairs, so this needs a Config built some other
            # way — but the failure it causes is the silent one: returning it
            # would compose no --model (falsy at the spawn site) while the
            # prompt would still advertise the name. Same shape as unknown,
            # named.
            warning = (
                f"step '{sid}' names model slot '{raw}', whose [models] value "
                f"is {bound!r}, not a model id; running the default model instead"
            )
        else:
            warning = (
                f"step '{sid}' names model slot '{raw}', which no [models] "
                "config defines; running the default model instead"
            )
        print(f"[warn] task: {warning}", file=sys.stderr)
        warnings.append(warning)
    model, note = _default_binding(config)
    if note:
        warnings.append(note)
    return model, None, "; ".join(warnings) or None


def _composed_model(extra_args: tuple[str, ...]) -> str | None:
    """The model id a spawn's composed flags name, or None when they name none.

    Read off the tuple handed to the provider rather than re-resolved from the
    checklist: it is the id the harness asked for, not a claim that it served --
    a provider may refuse it and the caller still records it -- and the verdict
    being persisted may already have rewritten the active step's slot. Last
    ``--model`` wins, matching the CLI and the documented flag order (owner's
    ``extra_args`` first, the turn's own ``--model`` after — docs 2-plan E8).
    With no ``--model`` anywhere the provider's own default answers, which is
    not knowable from here, so the caller records None rather than inventing
    one.
    """
    model: str | None = None
    for i, arg in enumerate(extra_args):
        if arg == "--model":
            model = extra_args[i + 1] if i + 1 < len(extra_args) else None
        elif arg.startswith("--model="):
            model = arg.split("=", 1)[1] or None
    return model


def _valid_model_slot(slot: Any, config: Config) -> bool:
    """A slot value is valid iff it names a ``[models]`` key (docs 2-plan §5a).

    Absent/None is fine (means the default binding), so is the literal
    ``"default"`` even when ``[models]`` does not define it: per plan §1 that
    name resolves exactly like naming no slot at all. Anything else — including
    an empty string or a non-string — is a bad slot.
    """
    return slot is None or (
        isinstance(slot, str) and (slot in config.models or slot == "default")
    )


def _bad_model_slots(verdict: Verdict, config: Config) -> list[tuple[str, str]]:
    """``(step_id, bad_value)`` pairs for verdict-set ``model`` fields (§5a).

    Only *present string values that are not valid slots* count: absent/None is
    "use the default model", not an error.
    """
    collect = []
    raw_steps = verdict.checklist_update.get("steps")
    if isinstance(raw_steps, dict):
        for sid, raw in raw_steps.items():
            if not isinstance(raw, dict):
                continue
            slot = raw.get("model")
            if slot is not None and not _valid_model_slot(slot, config):
                collect.append((sid, slot))
    return collect


def _strip_invalid_model_slots(
    verdict: Verdict, config: Config
) -> tuple[Verdict, list[tuple[str, str]]]:
    """Copy ``verdict`` without invalid ``model`` keys in checklist_update.steps.

    Merge-protocol hygiene before ``_persist``: the stripped value never reaches
    disk. Returns the sanitized verdict and ``(step_id, bad_value)`` pairs.
    """
    steps = verdict.checklist_update.get("steps")
    if not isinstance(steps, dict):
        return verdict, []
    removed: list[tuple[str, str]] = []

    def clean(step_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        slot = raw.get("model")
        if slot is not None and not _valid_model_slot(slot, config):
            removed.append((step_id, slot))
            return {k: v for k, v in raw.items() if k != "model"}
        return raw

    cleaned_steps: dict[str, Any] = {
        sid: clean(sid, raw) if isinstance(raw, dict) else raw
        for sid, raw in steps.items()
    }
    verdict = replace(
        verdict,
        checklist_update={**verdict.checklist_update, "steps": cleaned_steps},
    )
    return verdict, removed


def _doc_stamp(path: Path) -> float:
    """A child's mtime for the docs/ listing sort.

    A child that cannot be stat'd (a vanished or unreadable entry) stamps as
    0.0, so it sorts oldest and the ``is_file``/``is_dir`` filter below drops
    it, the way the old ``rglob`` walk did, instead of crashing the listing.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _list_docs(paths: TaskPaths, workspace_root) -> list[op.DocEntry]:
    """A bounded, fully covering listing of the task's docs dir.

    Breadth-first, children sorted by mtime at each level. A directory that cannot be
    listed in full within the remaining entry or byte budget collapses into one
    entry naming its non-recursive direct child count, and traversal moves on to
    the smaller siblings behind it. Every file is therefore covered either by
    its own entry or by a collapsed ancestor; nothing is silently dropped. A
    directory (or child) that vanishes or cannot be read mid-walk costs its
    listing, not the walk, like the daemon's scans. Only the listing is built —
    docs/ itself is never touched.
    """
    if not paths.docs.is_dir():
        return []

    def rendered(path: str, children: int | None) -> tuple[op.DocEntry, int]:
        entry = op.DocEntry(path, children)
        return entry, len(entry.render().encode("utf-8"))

    entries: list[op.DocEntry] = []
    size = 0
    queue = [paths.docs]
    while queue:
        d = queue.pop(0)
        try:
            children = sorted(d.iterdir(), key=_doc_stamp)
        except OSError:
            continue
        files = [p for p in children if p.is_file()]
        subdirs = [p for p in children if p.is_dir()]
        child_count = len(files) + len(subdirs)
        files_bytes = sum(
            rendered(p.relative_to(workspace_root).as_posix(), None)[1] for p in files
        )
        # `len(entries) + len(queue)` is the recorded/queued list: entries emitted
        # so far plus directories still waiting to each become >= 1 entry. An
        # empty directory falls out naturally (no children, nothing to cover).
        if child_count and (
            len(entries) + len(queue) + child_count > _DOC_ENTRY_CAP
            or files_bytes > _DOC_LIST_BYTES_CAP - size
        ):
            entry, entry_bytes = rendered(
                d.relative_to(workspace_root).as_posix(), child_count
            )
            entries.append(entry)
            size += entry_bytes
            continue
        for f in files:
            entry, entry_bytes = rendered(
                f.relative_to(workspace_root).as_posix(), None
            )
            entries.append(entry)
            size += entry_bytes
        queue.extend(subdirs)
    return entries


def _capture_transcript(
    paths: TaskPaths,
    binding: Binding,
    provider: Provider,
    workspace_root,
    *,
    other_cwd: bool = False,
) -> str | None:
    """Overwrite ``transcript.md`` with the session so far; return its rel path.

    Best-effort observability: capture reads the managed session through
    chat-mother-forker, which can be unavailable or empty (e.g. the very first
    turn before anything is stored). Any failure is swallowed and returns None
    so an inspection artifact never takes down the run itself.

    The file holds one session's chat, overwritten by each successful capture.
    An empty or failed capture leaves it as it was, which is an older view of
    the same chain when the turn ran in the cwd of the turn before it. When
    ``other_cwd`` says it did not, the file is another cwd's chat, so it is
    removed rather than left to be read as this turn's.

    Timed as one step: this renders the *complete* session, untruncated, so on a
    resumed lane it is one of the longest things the loop does while holding no
    provider call.
    """
    session = binding.current_session
    text = None
    if session is not None:
        try:
            with progress.step("capture managed transcript"):
                text = capture_mod.capture(
                    session.root_uuid, provider.history_provider, _all_uuids(binding)
                )
        except Exception:  # noqa: BLE001 - capture is non-critical; never fail the loop
            text = None
    if not text:
        if other_cwd:
            paths.transcript.unlink(missing_ok=True)
        return None
    path = paths.transcript
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path.relative_to(workspace_root).as_posix()


def _switch_fork(
    root_uuid: str, owner: str, provider_lookup: Callable[[str], Provider], cwd_key: str
) -> tuple[str, str | None]:
    """Render the prior generation's fork from its owner's store (D4).

    Returns ``(fork, notice)``. The store is named by the owner, never the new
    provider. An unreachable one -- owner unregistered, or its history unreadable
    -- degrades to ``""`` (a fresh chat) with a warning on stderr rather than
    failing the run. A store that answers with nothing does the same and also
    returns a ``notice`` for the operator's warning line, because the new chat
    starts without the history and the operator can write a cold-start prompt.
    """
    try:
        with progress.step(f"render prior fork (from {owner})"):
            fork = compact_mod.render_fork(root_uuid, provider_lookup(owner).history_provider)
    except (ProviderError, history.HistoryError) as exc:
        print(
            f"[warn] task: could not fork the prior session from {owner!r}; "
            f"starting a fresh chat without it ({exc})",
            file=sys.stderr,
        )
        return "", None
    if not fork.strip():
        return "", (
            f"the prior session's fork from {owner!r} came back empty for cwd {cwd_key!r}, "
            "so the new chat starts without its history; the next prompt has to carry "
            "what it needs"
        )
    return fork, None


def _empty_fork_notice(cwd_key: str, *, waited: bool) -> str:
    """The warning for a compaction whose fork came back empty.

    ``waited`` is the second time for the session in this run: the compaction goes
    ahead without a fork instead of being put off again.
    """
    if waited:
        return (
            f"compaction of cwd {cwd_key!r} found its fork empty again; compacting without "
            "it, so the new generation starts without the earlier chat's history"
        )
    return (
        f"compaction of cwd {cwd_key!r} is put off one turn: its fork came back empty (the "
        "session is probably no longer the newest in the store), so this turn resumes the "
        "session and its next turn compacts"
    )


def _operator_fork(binding: Binding, provider: Provider) -> str:
    """Render the managed session for the operator, marker redacted.

    Redaction keeps the operator's own stored session from matching the task's
    marker search (see marker.redact). Timed because it renders the whole
    session, middle-truncated, on every operator call -- plan and review alike --
    so it is one of the two reads that can hold a run quiet before a provider
    is even launched.
    """
    session = binding.current_session
    if session is None or session.current is None:
        return ""
    with progress.step("render managed fork for operator"):
        fork = compact_mod.render_fork(session.root_uuid, provider.history_provider)
    return marker_mod.redact(fork, _all_uuids(binding))


def _persist(
    paths: TaskPaths,
    state: TaskState,
    binding: Binding,
    verdict: Verdict,
    result: TurnResult | None,
    phase: str,
    model: str | None = None,
    owner_brief: str | None = None,
    base: checklist_mod.Checklist | None = None,
    workspace_root: Path | None = None,
    operator_session: str | None = None,
    managed_session: str | None = None,
) -> None:
    """Apply a verdict to disk. The harness is the only writer.

    Order matters for crash-safety: checklist merge -> binding -> state ->
    ledger (ledger last = committed).

    ``model`` is the id the spawn named for the turn this verdict reviews (see
    ``_composed_model``), passed in from the turn that ran: re-resolving here
    would read the checklist *after* the merge above and record the next
    turn's slot on this turn's line. It defaults to None because a
    plan-phase verdict spawns no turn, so no ``--model`` was composed for it.

    ``owner_brief`` records the run's brief on the plan line that opens the
    run: the owner's words enter the conversation here, the ledger logs each
    utterance once, and the run's review lines never repeat it. None on review
    lines and on runs without a brief.

    ``base`` is the checklist the verdict merges onto. None, the default, is the
    one on disk. Only the plan phase passes one: the workspace template, which
    is not on disk yet.

    The line's ``cwd`` is the session the reviewed turn ran in (the binding's
    current one), and None for a plan line. The ``cwd`` inside its ``next`` is
    the session key the verdict's value resolved to under ``workspace_root``,
    so one directory is always written the same way; None when the
    verdict set none.

    The line also records ``steps_changed``, the step ids whose saved entry
    differs from the one in the checklist the merge started from, and the two
    chats the caller passes in: ``operator_session``, the operator call's, and
    ``managed_session``, the reviewed turn's. They are recorded only; nothing
    here reads them back.
    """
    current = base if base is not None else checklist_mod.load_checklist(paths.checklist)
    merged = checklist_mod.merge_update(current, verdict.checklist_update)
    checklist_mod.save_checklist(paths.checklist, merged)
    storage.save_binding(paths, binding)
    storage.save_state(paths, state)
    storage.append_ledger(
        paths,
        LedgerEntry(
            iteration=state.iteration,
            generation=_gen_n(binding),
            verdict=verdict.kind,
            exit_code=result.exit_code if result else 0,
            timed_out=result.timed_out if result else False,
            duration_s=result.duration_s if result else 0.0,
            notes=verdict.notes,
            next=_keyed_next(verdict.next, workspace_root),
            cwd=_cur(binding).cwd if phase == "review" else None,
            phase=phase,
            model=model,
            owner_brief=owner_brief,
            steps_changed=_changed_steps(current, merged),
            operator_session=operator_session,
            managed_session=managed_session,
        ),
    )


def _changed_steps(
    before: checklist_mod.Checklist, after: checklist_mod.Checklist
) -> tuple[str, ...]:
    """The ids of the steps whose entry in ``after`` differs from ``before``.

    Whole step entries are compared, not their ``updated_at`` stamps: a stamp
    can repeat across two writes and so miss a real change. ``merge_update``
    leaves a step it did not change equal to the saved one, so an echoed step is
    not listed. Ids come in ``after`` order.
    """
    return tuple(
        step_id for step_id, step in after.steps.items() if before.steps.get(step_id) != step
    )


def _session_key(provider: Provider, binding: Binding) -> str | None:
    """The chat-viewer key (``history_provider:native_id``) of the current session.

    The id is the binding's resolved one, after ``_record_native`` applied its
    fallbacks, so it is the chat the turn ran in and not just what the provider
    reported. None when the current session has no generation yet or its
    generation has no id: a link is only worth writing for a chat that exists.
    """
    session = binding.current_session
    generation = session.current if session is not None else None
    if generation is None or not generation.native_id:
        return None
    return f"{provider.history_provider}:{generation.native_id}"


def _keyed_next(next_: Next | None, root: Path | None) -> Next | None:
    """``next_`` with its cwd as the session key it resolves to, for the ledger.

    A value that does not resolve (a terminal verdict's ignored ``cwd``, or no
    root to resolve under) is recorded as the operator wrote it.
    """
    if next_ is None or next_.cwd is None or root is None:
        return next_
    try:
        return replace(next_, cwd=cwd_mod.resolve_cwd(root, next_.cwd))
    except cwd_mod.CwdError:
        return next_


def _queued_prompt(verdict: Verdict) -> str | None:
    """The prompt the verdict queues; None when ``next`` or its prompt is null."""
    return verdict.next.prompt if verdict.next is not None else None


def _queued_reset(verdict: Verdict) -> bool:
    """Whether the verdict asks for a fresh session; False when ``next`` is null."""
    return verdict.next is not None and verdict.next.reset_context


def _queued_cwd(verdict: Verdict, binding: Binding, root: Path) -> str:
    """The session key the verdict's next turn runs in.

    The key ``next.cwd`` resolves to when the verdict sets one; otherwise the
    binding's current cwd, which is where the last turn ran. The loop checked the
    value before it accepted the verdict, so a value that no longer resolves is
    only a directory that changed since. It is returned as written, and the
    check before the spawn blocks the run on it instead of replacing it.
    """
    raw = verdict.next.cwd if verdict.next is not None else None
    if raw is None or not isinstance(raw, str):
        return binding.current_cwd
    try:
        return cwd_mod.resolve_cwd(root, raw)
    except cwd_mod.CwdError:
        return raw


def _cwd_block_reason(cwd: str, exc: cwd_mod.CwdError) -> str:
    """The finish reason for a turn whose directory cannot be used."""
    return f"cannot run the next turn: its cwd {cwd!r} cannot be used: {exc}"


def _select_session(binding: Binding, cwd: str, provider: str) -> Binding:
    """``binding`` with ``cwd``'s session current, created when it has none.

    A new session has a new root UUID, the configured provider and no
    generations: its first turn writes generation 1 and the marker.
    """
    session = binding.sessions.get(cwd)
    if session is None:
        session = Session(root_uuid=marker_mod.new_root_uuid(), provider=provider, cwd=cwd)
    return replace(binding.with_session(session), current_cwd=cwd)


def _save_selection(paths: TaskPaths, binding: Binding) -> None:
    """Save the binding when the file does not yet name this turn's session.

    ``takeover`` stops the lane and reads ``binding.json``, and ``status`` and
    the web page read it at any time, so the file must name the session the turn
    runs in before the spawn, not after the review. A run that dies in the turn
    also leaves the new session's UUID on disk, so the retry reuses it and chat
    search can still tie the stored chat to the lane. Nothing is written when the
    file already has this session as current.
    """
    saved = storage.load_binding(paths)
    if (
        saved is not None
        and saved.current_cwd == binding.current_cwd
        and binding.current_cwd in saved.sessions
    ):
        return
    storage.save_binding(paths, binding)


def _spawn_target(config: Config, binding: Binding) -> tuple[Path, str | None]:
    """The directory to spawn in and the native id to resume, for the current session.

    The one source for both: a session is only ever spawned in its own
    directory, so an id is only ever resumed where it was minted. The directory
    is checked again here, so one that has gone away raises ``CwdError`` rather
    than becoming the root.
    """
    session = _cur(binding)
    gen = session.current
    return cwd_mod.absolute_cwd(config.workspace_root, session.cwd), (
        gen.native_id if gen else None
    )


def _report(verdict: Verdict, binding: Binding, root: Path) -> None:
    """Echo the operator's note, next cwd and queued prompt to stderr for a live watcher.

    The cwd is echoed only when the verdict sets one for a turn that will run: a
    terminal verdict's value is ignored, so naming it would mislead.
    """
    progress.operator_note(verdict.notes)
    sets_cwd = verdict.next is not None and verdict.next.cwd is not None
    if sets_cwd and verdict.kind in (VerdictKind.CONTINUE, VerdictKind.PROBLEM):
        progress.next_cwd(_queued_cwd(verdict, binding, root))
    progress.next_prompt(_queued_prompt(verdict))


def _terminal(paths: TaskPaths, state: TaskState, verdict: Verdict) -> TaskResult | None:
    """Return the terminal result a verdict implies, or None to keep going."""
    merged = checklist_mod.load_checklist(paths.checklist)
    if verdict.kind is VerdictKind.DONE or checklist_mod.all_done(merged):
        return _finish(paths, state, TaskStatus.COMPLETE, verdict.kind, verdict.notes)
    if verdict.kind is VerdictKind.ASK_HUMAN:
        return _finish(paths, state, TaskStatus.BLOCKED, verdict.kind, verdict.notes)
    return None


def _load_binding(paths: TaskPaths) -> Binding:
    """The saved binding, or an empty one.

    A lane that has not started a managed turn has no sessions: ``current`` is the
    root and the map is empty. A session is created by ``_select_session`` for the
    cwd a turn is about to start in, and nowhere else, so ``binding.json`` never
    lists a directory no turn was started in.

    Raises ``BindingFormatError`` for a binding that is not v3 (models.py): the
    error reaches the caller of ``run_task`` unchanged.
    """
    binding = storage.load_binding(paths)
    return binding if binding is not None else Binding()


def _gen_n(binding: Binding) -> int:
    """The current session's newest generation number; 1 when it has none."""
    session = binding.current_session
    newest = session.current if session is not None else None
    return newest.n if newest else 1


def _cur(binding: Binding) -> Session:
    """The session the next turn runs in.

    Only valid once ``_select_session`` has run for the turn: a lane that has
    started no turn has no session, and the readers that can run before that
    (the plan phase and the run-start size refresh) use ``current_session``.
    """
    return binding.sessions[binding.current_cwd]


def _session_view(session: Session, task_dir: str) -> op.SessionView:
    """What the operator is told about one session: no UUID and no native id.

    A chat that quotes a session's UUID matches that session's history search.
    """
    newest = session.current
    return op.SessionView(
        cwd=session.cwd,
        provider=session.provider,
        generation=newest.n if newest else None,
        last_iteration=session.last_iteration,
        task_dir=op.task_dir_from(task_dir, session.cwd),
    )


def _session_views(binding: Binding, task_dir: str) -> tuple[op.SessionView, ...]:
    """One view per session, ordered by cwd."""
    return tuple(
        _session_view(binding.sessions[cwd], task_dir) for cwd in sorted(binding.sessions)
    )


def _reviewed_view(binding: Binding, task_dir: str, *, planning: bool) -> op.SessionView | None:
    """The session whose chat the operator is shown, named in its headings.

    After a turn it is the session that ran, which is ``_cur(binding)``: the
    selection of the next turn has not happened yet. In a plan call it is the
    current session, once it has a chat to show.
    """
    session = binding.current_session
    if session is None or (planning and session.current is None):
        return None
    return _session_view(session, task_dir)


def _all_uuids(binding: Binding) -> tuple[str, ...]:
    """Every session's root UUID: what an agent's text and a log must not carry."""
    return tuple(s.root_uuid for s in binding.sessions.values())


def _other_uuids(binding: Binding) -> tuple[str, ...]:
    """The root UUIDs of every session but the current one."""
    return tuple(s.root_uuid for s in binding.sessions.values() if s.cwd != binding.current_cwd)


def _advance(binding: Binding, n: int, provider: str) -> Binding:
    """``binding`` with a fresh generation appended to the current session."""
    return binding.with_session(_cur(binding).next_generation(n, provider))


def _changed_id_warning(
    cwd_key: str, resume_id: str | None, result: TurnResult
) -> tuple[str, str] | None:
    """The warning for a resumed turn that came back under another session id.

    ``(text, detail)``: the text names the cwd and goes to the operator's warning
    line and stderr; the detail names the two ids and goes to stderr only. None
    when the turn did not resume an id (a first turn mints one, and that is not a
    change), when the CLI reported no id (the stored one stays) or when it
    reported the same one.
    """
    reported = result.native_session_id
    if resume_id is None or not reported or reported == resume_id:
        return None
    text = (
        f"the resumed turn in cwd {cwd_key!r} continued under a new session id, so "
        "the transcript and fork shown here may be the earlier chat"
    )
    return text, f"resumed {resume_id}, the CLI reported {reported}"


def _record_native(binding: Binding, result: TurnResult, provider: Provider) -> Binding:
    """Capture the native session id and transcript size into the current gen.

    The id is taken from the CLI's own output when it printed one, and otherwise
    recovered by searching history for the task's marker -- the authoritative
    path, since the marker is in the transcript whether or not the process got a
    chance to report anything. Size always comes from history: opencode stores
    sessions in SQLite, so there is no file for us to stat.
    """
    session = _cur(binding)
    if not session.generations:
        return binding
    gens = list(session.generations)
    cur = gens[-1]
    native = result.native_session_id or cur.native_id
    size = cur.transcript_bytes

    info = history.find_session(session.root_uuid, provider.history_provider)
    if info is not None:
        native = native or info.native_id
        size = info.size_bytes
    elif provider.drops_unpersisted_native_id and (result.timed_out or result.exit_code != 0):
        # History holds no session for this task, and the turn failed or was
        # killed, so the id may name nothing that persisted (L9: a turn killed
        # after run_start). Resuming it fails every later turn; clear it and let
        # the next prompt's marker rebind. A turn that completed keeps its id: the
        # CLI may simply not have reached history yet.
        native = None

    gens[-1] = replace(cur, native_id=native, transcript_bytes=size, mtime=time.time())
    return binding.with_session(replace(session, generations=gens))


def _refresh_size(binding: Binding, provider: Provider) -> Binding:
    """Re-read the current generation's transcript size at run start.

    ``_record_native`` only refreshes the size after a *managed* turn, so a
    session advanced any other way -- a ``takeover`` the human drove by hand, or
    a crash before the next turn -- leaves the recorded size stale. The first
    resumed turn feeds exactly that number to ``compact_mod.should_compact``, so
    a stale size resumes a bloated session instead of compacting it.

    In memory only; the next ``_persist`` commits it with the rest of the
    binding, so this adds no write outside the crash-safety ordering. Like every
    other history read it degrades quietly: a ``None`` lookup leaves the
    recorded size standing, and a misconfigured ``history_provider`` still
    raises ``HistoryError`` rather than silently disabling compaction.
    """
    session = binding.current_session
    if session is None or not session.generations:
        return binding
    info = history.find_session(session.root_uuid, provider.history_provider)
    if info is None:
        return binding
    gens = list(session.generations)
    gens[-1] = replace(gens[-1], transcript_bytes=info.size_bytes, mtime=time.time())
    return binding.with_session(replace(session, generations=gens))


def _finish(
    paths,
    state: TaskState,
    status: TaskStatus,
    verdict: VerdictKind | None,
    reason: str,
) -> TaskResult:
    state.status = status
    state.reason = reason
    storage.save_state(paths, state)
    return TaskResult(
        slug=state.slug,
        status=status,
        iterations=state.iteration,
        final_verdict=verdict,
        reason=reason,
    )
