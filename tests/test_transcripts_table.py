"""The Transcripts table, end to end: the loop writes the ledger, the page reads it.

Every other test of the table writes its ledger by hand, and every loop test reads the
ledger back as data. This is the one test that joins them: the lines are the ones
``run_task`` wrote through the real ``_persist``, and the HTML is the real task page.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

import pytest
from conftest import FakeProvider
from fastapi.testclient import TestClient

from backseat_harness import db, spawn, storage
from backseat_harness.loop import run_task
from backseat_harness.models import TaskStatus
from backseat_harness.providers.base import TurnResult
from backseat_harness.web.main import create_app

A = "src/PkgA"


@pytest.fixture(autouse=True)
def _history(stub_history):
    """Every loop test runs against stubbed chat history, never a live CLI."""
    return stub_history


class _MintingRunner:
    """A managed runner that mints an id for every spawn that does not resume one."""

    def __init__(self):
        self.specs: list = []

    def __call__(self, provider, spec):
        self.specs.append(spec)
        native = spec.resume_native_id or f"id-{len(self.specs)}"
        return TurnResult(
            exit_code=0, timed_out=False, duration_s=0.1,
            native_session_id=native, stdout="", stderr="",
        )


class _ReportingOperator:
    """An operator that reports its chat the way the real invoker does, then answers."""

    def __init__(self, *calls):
        self.calls = list(calls)

    def __call__(self, prompt: str) -> str:
        native_id, reply = self.calls.pop(0)
        spawn.record_session("fake_history", native_id)
        return reply


def _verdict(kind: str, steps: dict, *, cwd: str | None = None) -> str:
    body: dict = {"verdict": kind, "checklist_update": {"steps": steps}}
    if kind == "continue":
        body["next"] = {"prompt": "next step", **({"cwd": cwd} if cwd else {})}
    return json.dumps(body)


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def test_a_two_cwd_run_renders_its_own_ledger_as_the_transcripts_table(config, task):
    """W18: plan, a turn at the root, a turn in ``src/PkgA`` and a second turn at the root.

    The root's newest review is the third, so its row shows that call's chats and steps
    and none of the first review's.
    """
    slug, paths = task
    (config.workspace_root / A).mkdir(parents=True)
    runner = _MintingRunner()

    def step(step_id: str, title: str, status: str) -> dict:
        return {step_id: {"title": title, "status": status}}

    operator = _ReportingOperator(
        ("op-plan", _verdict("continue", step("s-plan", "Plan step", "pending"))),
        ("op-1", _verdict("continue", step("s-root", "Root step", "active"), cwd=A)),
        ("op-2", _verdict("continue", step("s-a", "Pkg step", "active"), cwd=".")),
        ("op-3", _verdict("done", step("s-root2", "Root again", "done"))),
    )

    result = run_task(slug, config, FakeProvider(), runner, operator)

    assert result.status is TaskStatus.COMPLETE
    assert operator.calls == []
    # The turns the fakes ran: root mints id-1, the package mints id-2, the root resumes id-1.
    assert [(s.cwd.name, s.resume_native_id) for s in runner.specs] == [
        (config.workspace_root.name, None), ("PkgA", None), (config.workspace_root.name, "id-1"),
    ]
    # The ledger is the loop's own: one plan line and three review lines, nothing hand-made.
    entries = list(storage.read_ledger(paths))
    assert [(e.phase, e.cwd) for e in entries] == [
        ("plan", None), ("review", "."), ("review", A), ("review", "."),
    ]

    with db.open_db() as conn:
        db.add_workspace(conn, config.workspace_root)
        ws_id = db._workspace_id(conn, config.workspace_root)
    with TestClient(create_app(port=8080), base_url="http://localhost:8080") as client:
        page = client.get(f"/ws/{ws_id}/tasks/{slug}")
    assert page.status_code == 200, page.text

    section = page.text.split("<h4>Transcripts</h4>")[1].split("</section>")[0]
    rows = [
        re.findall(r"<td>(.*?)</td>", row, flags=re.S)
        for row in re.findall(r"<tr>.*?</tr>", section.split("<tbody>")[1], flags=re.S)
    ]
    back = f"?from=/ws/{ws_id}/tasks/{slug}&amp;label={slug}"
    plan, pkg, root = rows

    # Rows run oldest Updated first, which here is the order the newest line of each place
    # was written; the order is checked against the ledger's own times, not the file order.
    newest = {"plan": entries[0], A: entries[2], ".": entries[3]}
    by_time = sorted(newest, key=lambda place: newest[place].at)
    assert by_time == ["plan", A, "."]
    assert [plan[0], pkg[0], root[0]] == ["plan", f"<code>{A}</code>", "<code>.</code>"]
    assert [plan[1], pkg[1], root[1]] == [_fmt(newest[p].at) for p in by_time]

    # Each row's chats are the ids the fakes reported for that place's newest call.
    assert plan[3] == f'<div><a href="/chat/fake_history/op-plan{back}">operator</a></div>'
    assert pkg[3] == (
        f'<div><a href="/chat/fake_history/op-2{back}">operator</a></div>'
        f'<div><a href="/chat/fake_history/id-2{back}">managed</a></div>'
    )
    assert root[3] == (
        f'<div><a href="/chat/fake_history/op-3{back}">operator</a></div>'
        f'<div><a href="/chat/fake_history/id-1{back}">managed</a></div>'
    )
    # Each row's steps are what that call's merge changed, titled from the saved checklist.
    assert plan[2] == '<code title="Plan step">s-plan</code>'
    assert pkg[2] == '<code title="Pkg step">s-a</code>'
    assert root[2] == '<code title="Root again">s-root2</code>'
    # The root's first review is superseded: its chats and its step are nowhere in the table.
    assert "op-1" not in section and ">s-root</code>" not in section
