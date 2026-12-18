"""Live demo: a templated first plan, in the running product.

A disposable workspace holds ``.backseat/checklist-template.json`` (gap-numbered steps)
and a task made by the real ``init`` command, so its ``checklist.json`` is the empty
one ``init`` writes. The real ``run`` command then makes the first plan call to a real
operator provider. ``[harness] max_iterations = 0`` in the workspace config makes the
loop stop after the plan verdict is saved, so no managed turn runs and no managed agent
is ever started.

Only two things are added around the product, and neither changes what it does:

* ``cli._make_operator_invoker`` is wrapped so the prompt each operator attempt received
  and the reply it gave are kept. The wrapped function is the real one.
* ``cli.run_turn`` is replaced by a function that raises. With ``max_iterations = 0`` it
  is never reached; it is there so no managed agent can start if that ever stops holding.

Checks (each printed as PASS or FAIL; exit 1 on any FAIL, 2 when the operator's CLI is
not on PATH, nothing run):

  1 setup: an init-created task with an empty checklist.json, and a valid template
  2 the plan call's prompt: new-task wording, and the template steps in the normal
    checklist section
  3 the saved checklist.json after the first verdict holds every template step id
  4 nothing past the plan call ran: no managed turn, no session, iteration 0
  5 the real ~/.backseat/db.sqlite is untouched

    uv run python tests/manual/live_templated_plan.py [raw_capture_path] [--provider NAME]

Costs one real operator call (more if it has to be re-asked). The workspace and the
disposable home (see ``_demo_support``) are left in place.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import sys
import tempfile
import traceback
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path

from _demo_support import (
    Capture,
    Check,
    CliRun,
    isolated_home,
    missing_executable,
    read_registry,
    registry_check,
    run_cli,
    write_workspace_config,
)

from backseat_harness import checklist, cli, storage
from backseat_harness.config import TaskPaths, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RAW = (
    REPO_ROOT
    / ".backseat"
    / "tasks"
    / "goals-file-template-per-cwd-sessions"
    / "docs"
    / "10-template-live-raw.txt"
)
SLUG = "slugify"
GOAL = (
    "Write slugify.py in the workspace root with a function slugify(text: str) -> str that "
    "lowercases the text, replaces each run of characters that are not ASCII letters or "
    "digits with one hyphen, and strips leading and trailing hyphens. Add test_slugify.py "
    "with pytest tests for at least five inputs."
)
REMARK = "TEMPLATE-REMARK-3151: steps are numbered with gaps; insert new steps between them."

#: Gap-numbered steps, each with a ``model`` and one with ``notes``: the full step format.
TEMPLATE = {
    "steps": {
        "010-research": {
            "title": "Research the goal and the code it touches",
            "status": "pending",
            "model": "default",
            "notes": "Template step: read what exists before planning anything.",
        },
        "020-environment": {
            "title": "Set up the working environment",
            "status": "pending",
            "model": "default",
        },
        "030-plan": {
            "title": "Plan the work, including how it will be tested",
            "status": "pending",
            "model": "default",
        },
        "040-implement": {
            "title": "Implement the plan",
            "status": "pending",
            "model": "default",
        },
        "050-review": {
            "title": "Review the change against the goal",
            "status": "pending",
            "model": "default",
        },
        "060-qa": {
            "title": "Run the tests and check the behaviour",
            "status": "pending",
            "model": "default",
        },
        "070-approval": {
            "title": "Get sign-off with the evidence",
            "status": "pending",
            "model": "default",
        },
    },
    "remarks": [REMARK],
}

#: The operator prompt's wording for a new task whose checklist already holds steps, and the
#: two other plan wordings it must not carry.
NEW_TASK_WITH_STEPS = (
    "This is a new task: no managed turn has run yet, and the checklist already holds steps"
)
NEW_TASK_EMPTY = "the checklist is empty. Plan it."
RE_PLAN = "The loop is (re)starting with no prompt queued"
SECTION = re.compile(r"^## Current checklist[^\n]*\n(.*?)\n## ", re.DOTALL | re.MULTILINE)


@dataclass
class Attempt:
    """One operator invocation: the prompt it was given and the reply that came back."""

    prompt: str
    reply: str


@dataclass
class Facts:
    """Everything the checks read: what ran, and what is on disk before and after."""

    ws: Path
    paths: TaskPaths
    init: CliRun | None = None
    checklist_before: dict | None = None
    state_before: bool = False
    registry_after_init: dict = field(default_factory=dict)
    rc: int | None = None
    stdout: str = ""
    stderr: str = ""
    attempts: list[Attempt] = field(default_factory=list)
    managed_started: bool = False
    checklist_after: dict | None = None
    state_after: dict | None = None
    binding_sessions: list[str] | None = None
    ledger: list[dict] = field(default_factory=list)
    error: str | None = None


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_ledger(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def run_first_plan(facts: Facts) -> None:
    """``run <slug>`` through the real CLI entry point, with the operator's calls recorded."""
    real_invoker = cli._make_operator_invoker
    real_run_turn = cli.run_turn

    def recording_invoker(config, op_config, *args, **kwargs):
        invoke = real_invoker(config, op_config, *args, **kwargs)

        def recorded(prompt: str) -> str:
            reply = invoke(prompt)
            facts.attempts.append(Attempt(prompt, str(reply)))
            return reply

        return recorded

    def no_managed_turn(*args, **kwargs):
        facts.managed_started = True
        raise RuntimeError("a managed turn was about to start; this demo runs none")

    cli._make_operator_invoker = recording_invoker
    cli.run_turn = no_managed_turn
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            facts.rc = cli.main(["-C", str(facts.ws), "--format", "json", "run", SLUG])
    finally:
        cli._make_operator_invoker = real_invoker
        cli.run_turn = real_run_turn
        facts.stdout, facts.stderr = out.getvalue(), err.getvalue()


# --- checks ---------------------------------------------------------------------


def template_steps() -> dict[str, dict]:
    return TEMPLATE["steps"]


def checklist_section(prompt: str) -> str | None:
    """The operator prompt's ``## Current checklist`` section: heading to the next heading."""
    found = SECTION.search(prompt)
    return found.group(1) if found else None


def check_setup(f: Facts) -> Check:
    c = Check(1, "setup: an init-created task with an empty checklist, and a valid template")
    ids = list(template_steps())
    c.expect(f.init is not None and f.init.returncode == 0, "init exited 0")
    c.expect(
        f.checklist_before is not None and not f.checklist_before.get("steps"),
        f"the checklist.json that init wrote has no steps ({f.checklist_before})",
    )
    c.expect(not f.state_before, "no state.json yet: no managed turn has run")
    try:
        loaded = checklist.load_template(f.ws / ".backseat" / "checklist-template.json")
    except checklist.TemplateError as exc:
        loaded = None
        c.note(f"template error: {exc}")
    c.expect(
        loaded is not None and list(loaded.steps) == ids,
        f"the template loads through the product's own validator with steps {ids}",
    )
    c.note(
        f"init registered the workspace in the disposable registry only: {f.registry_after_init}"
    )
    return c


def check_prompt(f: Facts) -> Check:
    c = Check(2, "the plan call's prompt: new-task wording and the template steps in its checklist")
    c.expect(bool(f.attempts), f"the operator was called ({len(f.attempts)} attempt(s))")
    if not f.attempts:
        return c
    prompt = f.attempts[0].prompt
    c.expect(NEW_TASK_WITH_STEPS in prompt, f"it says: {NEW_TASK_WITH_STEPS!r}")
    c.expect(NEW_TASK_EMPTY not in prompt, "it does not say the checklist is empty")
    c.expect(RE_PLAN not in prompt, "it does not use the re-plan wording")
    c.expect(prompt.count("## Current checklist") == 1, "it has one '## Current checklist' section")
    section = checklist_section(prompt)
    c.expect(section is not None, "that section can be cut out of the prompt")
    if section is not None:
        for step_id, step in template_steps().items():
            c.expect(
                f'"{step_id}"' in section and step["title"] in section,
                f"the section carries step {step_id!r} with its title",
            )
        c.expect(REMARK in section, "the section carries the template's remark")
    c.expect(
        all(NEW_TASK_WITH_STEPS in a.prompt for a in f.attempts),
        "every attempt carried the same new-task wording",
    )
    return c


def disposition(step: dict, original: dict) -> str:
    """What the operator did with a template step, from its saved fields."""
    if step.get("status") == "cancelled":
        return "cancelled"
    if step.get("title") != original["title"]:
        return "retitled"
    if step.get("status") != original["status"] or any(
        step.get(key) != original.get(key) for key in ("notes", "evidence", "model")
    ):
        return "filled in"
    return "kept as it was"


def disposition_table(f: Facts) -> str:
    saved = (f.checklist_after or {}).get("steps") or {}
    lines = []
    for step_id, original in template_steps().items():
        step = saved.get(step_id)
        if step is None:
            lines.append(f"{step_id}: REMOVED")
        else:
            lines.append(
                f"{step_id}: {disposition(step, original)} (status {step.get('status')!r}, "
                f"title {step.get('title')!r})"
            )
    added = [step_id for step_id in saved if step_id not in template_steps()]
    lines.append(f"steps the operator added: {added}")
    return "\n".join(lines)


def check_saved(f: Facts) -> Check:
    c = Check(3, "the saved checklist.json after the first verdict holds every template step")
    plan = [e for e in f.ledger if e.get("phase") == "plan"]
    kind = plan[0].get("verdict") if plan else None
    c.expect(
        kind is not None and kind != "problem",
        f"the ledger's plan line holds an accepted verdict (verdict {kind!r})",
    )
    saved = (f.checklist_after or {}).get("steps") or {}
    for step_id, original in template_steps().items():
        step = saved.get(step_id)
        c.expect(step is not None, f"step {step_id!r} is still in the file")
        if step is not None:
            c.expect(
                bool(str(step.get("title", "")).strip()),
                f"step {step_id!r} has a title ({step.get('title')!r})",
            )
            c.note(f"{step_id}: {disposition(step, original)}")
    remarks = (f.checklist_after or {}).get("remarks") or []
    c.expect(REMARK in remarks, "the template's remark is in the saved remarks")
    added = [step_id for step_id in saved if step_id not in template_steps()]
    c.note(f"steps the operator added: {added}")
    return c


def check_nothing_else(f: Facts) -> Check:
    c = Check(4, "nothing past the plan call ran: no managed turn, no session, iteration 0")
    c.expect(not f.managed_started, "no managed turn was started")
    iteration = (f.state_after or {}).get("iteration")
    c.expect(iteration == 0, f"state.json iteration is 0 ({iteration!r})")
    c.expect(
        f.binding_sessions == [] or f.binding_sessions is None,
        f"binding.json holds no session ({f.binding_sessions!r})",
    )
    c.note(f"run exited {f.rc}; stdout: {' '.join(f.stdout.split())[:300]}")
    return c


# --- the capture ------------------------------------------------------------------


def build_capture(
    f: Facts, home: Path, config_text: str, registries: str, checks: list[Check]
) -> Capture:
    cap = Capture()
    cap.add("SETUP", f"workspace: {f.ws}\ndisposable home: {home}\ngoal: {GOAL}\n")
    cap.add("TEMPLATE FILE .backseat/checklist-template.json", json.dumps(TEMPLATE, indent=2))
    cap.add("WORKSPACE CONFIG .backseat/config.toml", config_text or "(none)")
    cap.add("CLI init", f.init.render() if f.init else "(not run)")
    cap.add("CHECKLIST.JSON before the run", json.dumps(f.checklist_before, indent=2))
    streams = f"# stdout:\n{f.stdout}\n# stderr:\n{f.stderr}"
    cap.add(f"CLI run (in-process): exit code {f.rc}", streams)
    for i, attempt in enumerate(f.attempts, 1):
        cap.add(f"OPERATOR ATTEMPT {i} PROMPT", attempt.prompt)
        cap.add(f"OPERATOR ATTEMPT {i} REPLY", attempt.reply or "(empty)")
    cap.add("CHECKLIST.JSON after the first verdict", json.dumps(f.checklist_after, indent=2))
    cap.add("WHAT BECAME OF EACH TEMPLATE STEP", disposition_table(f))
    cap.add("LEDGER.JSONL", "".join(json.dumps(line) + "\n" for line in f.ledger) or "(empty)")
    cap.add("STATE.JSON", json.dumps(f.state_after, indent=2))
    cap.add("REGISTRIES", registries)
    if f.error:
        cap.add("DRIVER ERROR", f.error)
    cap.add("CHECKS", "\n".join(line for c in checks for line in c.render()))
    return cap


# --- main ----------------------------------------------------------------------


def run_demo(args: argparse.Namespace, real_home: Path, home: Path, before: dict) -> int:
    ws = Path(tempfile.mkdtemp(prefix="live-template-ws-")).resolve()
    (ws / ".backseat").mkdir()
    (ws / ".backseat" / "checklist-template.json").write_text(
        json.dumps(TEMPLATE, indent=2) + "\n", encoding="utf-8"
    )
    config_text = write_workspace_config(
        ws, max_iterations=0, provider=args.provider, agent=args.agent
    )
    operator_provider = str(load_config(ws, SLUG).operator.provider)
    missing = missing_executable(operator_provider)
    if missing is not None:
        print(f"{missing!r} ({operator_provider}) is not on PATH; nothing was run", file=sys.stderr)
        shutil.rmtree(ws)
        shutil.rmtree(home)  # symlinks only: rmtree unlinks them, never follows them
        return 2
    paths = load_config(ws, SLUG).task_paths(SLUG)
    facts = Facts(ws=ws, paths=paths)
    print(f"workspace (disposable temp)  : {ws}")
    print(f"disposable home (registry)   : {home}")
    print(f"operator provider            : {operator_provider}")
    print(f"template steps               : {list(template_steps())}")
    print(f"real registry rows before    : {before.get('workspaces')}")
    try:
        facts.init = run_cli(ws, "init", SLUG, GOAL)
        facts.registry_after_init = read_registry(home)
        facts.checklist_before = read_json(paths.checklist)
        facts.state_before = paths.state.exists()
        print(f"init: exit code {facts.init.returncode}; first plan call running ...", flush=True)
        run_first_plan(facts)
        print(f"run: exit code {facts.rc}; operator attempts: {len(facts.attempts)}")
    except Exception:  # noqa: BLE001 - kept in the capture; the checks then FAIL
        facts.error = traceback.format_exc()
        print("RUN RAISED:\n" + facts.error)
    facts.checklist_after = read_json(paths.checklist)
    facts.state_after = read_json(paths.state)
    binding = storage.load_binding(paths) if paths.binding.exists() else None
    facts.binding_sessions = list(binding.sessions) if binding is not None else None
    facts.ledger = read_ledger(paths.ledger)

    after_real, after_demo = read_registry(real_home), read_registry(home)
    checks = [
        check_setup(facts),
        check_prompt(facts),
        check_saved(facts),
        check_nothing_else(facts),
        registry_check(5, before, after_real, real_home),
    ]
    registries = (
        f"real before: {json.dumps(before)}\nreal after : {json.dumps(after_real)}\n"
        f"disposable ({home}) after: {json.dumps(after_demo)}\n"
    )
    build_capture(facts, home, config_text, registries, checks).write(args.raw_capture_path)

    print()
    for check in checks:
        print("\n".join(check.render()))
    print()
    print("what became of each template step:\n" + disposition_table(facts))
    failed = [c.number for c in checks if not c.passed]
    print()
    summary = f"{len(checks) - len(failed)} PASS, {len(failed)} FAIL"
    print(summary + (f" (checks {failed})" if failed else ""))
    print(f"raw capture written to: {args.raw_capture_path}")
    print(f"left in place: {ws}  {home}")
    print("(rm -r on the home removes its symlinks, not what they point to)")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="The first plan call of a templated task in the running product."
    )
    parser.add_argument(
        "raw_capture_path",
        nargs="?",
        type=Path,
        default=DEFAULT_RAW,
        help=f"where the raw capture goes (default: {DEFAULT_RAW})",
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="CLI for the operator (default: what ~/.backseat/config.toml says)",
    )
    parser.add_argument(
        "--agent",
        default=None,
        help="agent for the operator; '' clears one inherited from ~/.backseat/config.toml "
        "(for a --provider whose global agent is another CLI's)",
    )
    args = parser.parse_args(argv[1:])
    real_home = Path.home()
    before = read_registry(real_home)
    with isolated_home(real_home) as home:
        return run_demo(args, real_home, home, before)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
