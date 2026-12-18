"""The two forms of a kiro session id.

kiro-cli 3.x reports and resumes ``sess_<uuid>``, so a binding holds that. The
chat store (chat-mother-forker's ``kiro_ide_v2``) lists the same session as
``<uuid>``, so a search hit and a ``/chat/<provider>/<id>`` URL hold that. The
places that set one against the other go through ``history.store_id``.

No live CLI: the ids are fixed strings, the store is never read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backseat_harness import db, history
from backseat_harness.providers import get_provider
from backseat_harness.web.main import create_app
from backseat_harness.web.services import chat_search as chat_search_service
from backseat_harness.web.services import task as task_service
from backseat_harness.web.services.chat_search import SessionSearchResult

BARE = "1de5d2f6-db06-4ff4-9ca8-df101dbd85bf"
KIRO_ID = f"sess_{BARE}"
ROOT_UUID = "0b6f1c52-8f6e-4f8e-8c43-6d1a5b9a7e21"


def test_kiro_lists_its_sessions_under_the_store_that_drops_the_prefix():
    """The mapping names the store the adapter really reads."""
    assert get_provider("kiro").history_provider == "kiro_ide_v2"


@pytest.mark.parametrize(
    ("history_provider", "native_id", "expected"),
    [
        ("kiro_ide_v2", KIRO_ID, BARE),
        ("kiro_ide_v2", BARE, BARE),  # already the store's form
        ("kiro_ide_v2", "sess_", "sess_"),  # no id after the prefix: left alone
        ("claude_code", "sess_abc", "sess_abc"),  # another store lists the id as reported
        ("opencode", "ses_abc", "ses_abc"),
        ("kiro_ide", "sess_abc", "sess_abc"),  # the legacy IDE store keeps its ids whole
    ],
)
def test_store_id(history_provider, native_id, expected):
    assert history.store_id(history_provider, native_id) == expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (f"kiro_ide_v2:{KIRO_ID}", f"kiro_ide_v2:{BARE}"),
        (f"kiro_ide_v2:{BARE}", f"kiro_ide_v2:{BARE}"),
        ("claude_code:sess_abc", "claude_code:sess_abc"),
        ("no-colon", "no-colon"),
        ("kiro_ide_v2:", "kiro_ide_v2:"),
    ],
)
def test_normalize_key(key, expected):
    assert history.normalize_key(key) == expected


def test_a_kiro_key_with_the_cli_id_links_to_the_stores_id():
    """Every transcript link is built from a key: the session's, the operator's, the manager's."""
    assert task_service._chat_href(f"kiro_ide_v2:{KIRO_ID}") == f"/chat/kiro_ide_v2/{BARE}"
    assert task_service._chat_href(f"kiro_ide_v2:{BARE}") == f"/chat/kiro_ide_v2/{BARE}"
    assert task_service._chat_href("claude_code:sess-polish") == "/chat/claude_code/sess-polish"


def _kiro_lane(workspace: Path, slug: str = "kiro-lane") -> Path:
    lane = workspace / ".backseat" / "tasks" / slug
    lane.mkdir(parents=True)
    (lane / "goal.md").write_text("goal for kiro-lane\n", encoding="utf-8")
    (lane / "state.json").write_text(json.dumps({"slug": slug, "status": "continue"}), "utf-8")
    (lane / "binding.json").write_text(
        json.dumps(
            {
                "v": 3,
                "current": ".",
                "sessions": {
                    ".": {
                        "root_uuid": ROOT_UUID,
                        "provider": "kiro",
                        "generations": [{"n": 1, "native_id": KIRO_ID, "provider": "kiro"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return lane


def test_the_lane_index_holds_a_kiro_id_in_the_stores_form(workspace: Path):
    lane = _kiro_lane(workspace)

    index = chat_search_service._lane_index(str(workspace))

    assert index == {ROOT_UUID: lane, BARE: lane}


def test_a_hit_found_by_the_stores_id_alone_resolves_to_the_lane(workspace: Path):
    """No marker match: the hit carries the store's id and the lane holds the CLI's."""
    lane = _kiro_lane(workspace)
    hit = SessionSearchResult(
        key=f"kiro_ide_v2:{BARE}",
        native_id=BARE,
        project=str(workspace),
        mtime=1.0,
        preview="",
        classification="backseat task",
        marker_id="",
    )

    assert chat_search_service._task_lane(hit, {}, {}) == lane


def test_a_generation_without_its_own_provider_uses_the_sessions(workspace: Path):
    lane = _kiro_lane(workspace)
    binding = lane / "binding.json"
    data = json.loads(binding.read_text(encoding="utf-8"))
    del data["sessions"]["."]["generations"][0]["provider"]
    binding.write_text(json.dumps(data), encoding="utf-8")

    assert BARE in chat_search_service._lane_index(str(workspace))


def test_a_generation_of_an_unregistered_provider_keeps_its_id_as_reported(workspace: Path):
    lane = _kiro_lane(workspace)
    binding = lane / "binding.json"
    data = json.loads(binding.read_text(encoding="utf-8"))
    data["sessions"]["."]["generations"][0]["provider"] = "gone"
    binding.write_text(json.dumps(data), encoding="utf-8")

    assert KIRO_ID in chat_search_service._lane_index(str(workspace))


def test_the_transcripts_table_links_a_kiro_chat_by_the_stores_id(workspace: Path):
    """A ledger key carries kiro's own ``sess_<uuid>``; the viewer URL carries the id in the
    store's form, for the operator's chat and the managed turn's alike."""
    lane = _kiro_lane(workspace)
    line = {
        "at": 1_000_000.0, "phase": "review", "iteration": 1, "generation": 1, "cwd": ".",
        "verdict": "continue", "exit_code": 0, "timed_out": False, "duration_s": 1.0,
        "operator_session": f"kiro_ide_v2:{KIRO_ID}", "managed_session": f"kiro_ide_v2:{KIRO_ID}",
    }
    (lane / "ledger.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    with db.open_db() as conn:
        assert db.add_workspace(conn, workspace) is True
        ws_id = db._workspace_id(conn, workspace)

    with TestClient(create_app(port=8080), base_url="http://localhost:8080") as client:
        page = client.get(f"/ws/{ws_id}/tasks/kiro-lane")

    assert page.status_code == 200, page.text
    table = page.text.split("<h4>Transcripts</h4>")[1].split("</table>")[0]
    for label in ("operator", "managed"):
        assert re.search(rf'<a href="/chat/kiro_ide_v2/{BARE}\?[^"]*">{label}</a>', table)
    assert "sess_" not in table
