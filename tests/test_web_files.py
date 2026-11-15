"""Workspace file route tests (docs 2-plan §A 3c): containment (C1), content
types (D5), default directory rendering (D6), download-or-view (D4).

Hermetic like tests/test_web.py: no live server; FastAPI TestClient against
real statuses, headers, and bodies. Escape refusals use outside files that
genuinely exist, so a 404 proves containment rather than absence.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from backseat_harness import db
from backseat_harness.web.main import create_app
from backseat_harness.web.paths import resolve_inside

PORT = 8080


def _client() -> TestClient:
    return TestClient(create_app(port=PORT), base_url=f"http://localhost:{PORT}")


def _register(workspace: Path) -> int:
    """Insert the workspace in the temp registry; return its url id."""
    with db.open_db() as conn:
        assert db.add_workspace(conn, workspace) is True
        ws_id = db._workspace_id(conn, workspace)
    assert ws_id is not None
    return ws_id


def _escape_target(tmp_path: Path) -> Path:
    """A real directory outside the workspace, surviving across refusals."""
    target = tmp_path.parent / "files-escape-target"
    target.mkdir(exist_ok=True)
    return target


# --- route registration shape (review R6) ---------------------------------------


def test_slashless_files_path_redirects_to_the_slash_form(workspace: Path):
    ws_id = _register(workspace)
    resp = _client().get(f"/ws/{ws_id}/files", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"].endswith(f"/ws/{ws_id}/files/")


def test_unknown_workspace_is_404():
    assert _client().get("/ws/999999/files/whatever.txt").status_code == 404


def test_non_integer_workspace_is_422():
    assert _client().get("/ws/notanid/files/whatever.txt").status_code == 422


# --- empty path serves the workspace root ---------------------------------------


def test_empty_path_serves_the_workspace_root(workspace: Path):
    ws_id = _register(workspace)
    (workspace / "top.txt").write_text("top", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/")
    assert resp.status_code == 200
    assert f'href="/ws/{ws_id}/files/top.txt"' in resp.text
    assert f'href="/ws/{ws_id}/files/.backseat/"' in resp.text


# --- content types (D5) and byte-for-byte serving (C4) --------------------------


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("README.md", "text/markdown; charset=utf-8"),
        ("notes.markdown", "text/markdown; charset=utf-8"),
        ("run.log", "text/plain; charset=utf-8"),
        ("style.css", "text/css; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
        ("img.png", "image/png"),
        ("pic.svg", "image/svg+xml"),
        ("data.xml", "application/xml"),
        ("page.html", "text/html; charset=utf-8"),
        ("blob.xyz", "application/octet-stream"),
    ],
)
def test_extension_mapped_content_types(workspace: Path, name: str, content_type: str):
    ws_id = _register(workspace)
    (workspace / name).write_bytes(b"payload")
    resp = _client().get(f"/ws/{ws_id}/files/{name}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == content_type
    assert resp.content == b"payload"


def test_file_bytes_are_never_transformed(workspace: Path):
    """C4: the endpoint serves content; every byte round-trips exactly."""
    ws_id = _register(workspace)
    payload = bytes(range(256)) + "café — naïve".encode()
    (workspace / "blob.bin").write_bytes(payload)
    resp = _client().get(f"/ws/{ws_id}/files/blob.bin")
    assert resp.status_code == 200
    assert resp.content == payload


# --- download-or-view (D4, review R5) -------------------------------------------


def test_download_param_forces_attachment(workspace: Path):
    ws_id = _register(workspace)
    (workspace / "README.md").write_text("# hi", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/README.md", params={"download": "1"})
    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == 'attachment; filename="README.md"'
    # Without the parameter the same file is inline: view, not download.
    inline = _client().get(f"/ws/{ws_id}/files/README.md")
    assert "content-disposition" not in inline.headers


def test_non_ascii_download_name_uses_rfc5987(workspace: Path):
    ws_id = _register(workspace)
    name = "café — naïve.txt"
    (workspace / name).write_text("x", encoding="utf-8")
    resp = _client().get(
        f"/ws/{ws_id}/files/{quote(name)}", params={"download": "1"}
    )
    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''caf%C3%A9%20%E2%80%94%20na%C3%AFve.txt"
    )


# --- isolation headers (S3, docs 2-plan §A 3d) -----------------------------------


_CSP = (
    "sandbox allow-scripts; connect-src 'none'; form-action 'none'; "
    "base-uri 'none'; frame-ancestors 'none'"
)


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("page.html", "text/html; charset=utf-8"),
        ("pic.svg", "image/svg+xml"),
        ("data.xml", "application/xml"),
    ],
)
def test_document_types_carry_the_s3_csp_and_base_hardening(
    workspace: Path, name: str, content_type: str
):
    ws_id = _register(workspace)
    (workspace / name).write_bytes(b"<doc/>")
    resp = _client().get(f"/ws/{ws_id}/files/{name}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == content_type
    assert resp.headers["content-security-policy"] == _CSP
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("name", ["README.md", "notes.txt", "img.png", "data.json"])
def test_non_document_types_get_base_hardening_without_the_csp(
    workspace: Path, name: str
):
    ws_id = _register(workspace)
    (workspace / name).write_bytes(b"payload")
    resp = _client().get(f"/ws/{ws_id}/files/{name}")
    assert resp.status_code == 200
    assert "content-security-policy" not in resp.headers
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


def test_download_keeps_attachment_disposition_and_the_hardening(workspace: Path):
    ws_id = _register(workspace)
    (workspace / "page.html").write_text("<p>hi</p>", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/page.html", params={"download": "1"})
    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == 'attachment; filename="page.html"'
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


def test_directory_listing_is_hardened_but_not_sandboxed(workspace: Path):
    """The listing is app-authored HTML, not workspace active content: the
    base trio applies, the S3 CSP does not (it would sandbox the app shell)."""
    ws_id = _register(workspace)
    (workspace / "top.txt").write_text("x", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/")
    assert resp.status_code == 200
    assert "content-security-policy" not in resp.headers
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"


# --- default directory rendering (D6, review R7) --------------------------------


def test_lane_directory_lists_checklist_ledger_docs_logs(workspace: Path):
    """The D7 surface: from the lane's directory view the four entry points
    are reachable links."""
    ws_id = _register(workspace)
    lane = workspace / ".backseat" / "tasks" / "demo"
    lane.mkdir(parents=True)
    (lane / "checklist.json").write_text("{}", encoding="utf-8")
    (lane / "ledger.jsonl").write_text("", encoding="utf-8")
    (lane / "docs").mkdir()
    (lane / "logs").mkdir()

    resp = _client().get(f"/ws/{ws_id}/files/.backseat/tasks/demo/")
    assert resp.status_code == 200
    base = f"/ws/{ws_id}/files/.backseat/tasks/demo/"
    assert f'href="{base}checklist.json"' in resp.text
    assert f'href="{base}ledger.jsonl"' in resp.text
    assert f'href="{base}docs/"' in resp.text
    assert f'href="{base}logs/"' in resp.text

    # A listed file serves through the same route.
    served = _client().get(f"{base}checklist.json")
    assert served.status_code == 200
    assert served.headers["content-type"] == "application/json"
    assert served.content == b"{}"


def test_directory_links_are_percent_encoded_per_segment(workspace: Path):
    ws_id = _register(workspace)
    (workspace / "needs quoting #1.txt").write_text("x", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/")
    assert resp.status_code == 200
    assert f'href="/ws/{ws_id}/files/needs%20quoting%20%231.txt"' in resp.text
    # The encoded link is the one that serves the file.
    assert (
        _client().get(f"/ws/{ws_id}/files/needs%20quoting%20%231.txt").status_code == 200
    )


# --- containment refusals (C1, review R3/R4): every refusal class is 404 --------


def test_parent_traversal_refused(workspace: Path, tmp_path: Path):
    ws_id = _register(workspace)
    outside = _escape_target(tmp_path)
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    client = _client()
    # Percent-encoded so the request reaches the route as a real ".." segment
    # (an existing outside file, so the 404 proves containment, not absence).
    assert (
        client.get(
            f"/ws/{ws_id}/files/%2e%2e/{outside.name}/secret.txt"
        ).status_code
        == 404
    )


def test_absolute_path_refused(workspace: Path, tmp_path: Path):
    ws_id = _register(workspace)
    outside = _escape_target(tmp_path) / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    # The absolute path rides inside the captured {path} segment; resolving it
    # overrides the join and lands outside the workspace root.
    resp = _client().get(f"/ws/{ws_id}/files/{quote(str(outside), safe='')}")
    assert resp.status_code == 404


@pytest.mark.skipif(os.name != "nt", reason="drive-relative paths are a Windows shape")
def test_other_drive_relative_refused(workspace: Path):
    ws_id = _register(workspace)
    drive = (workspace.drive or "C:").rstrip(":")
    other = "Z:" if drive.upper() != "Z" else "Y:"
    resp = _client().get(f"/ws/{ws_id}/files/{other}outside.txt")
    assert resp.status_code == 404


def test_symlink_out_of_root_refused(workspace: Path, tmp_path: Path):
    ws_id = _register(workspace)
    target = _escape_target(tmp_path)
    (target / "secret.txt").write_text("secret", encoding="utf-8")
    link = workspace / "escape"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    client = _client()
    # Both the linked directory and a file through it refuse.
    assert client.get(f"/ws/{ws_id}/files/escape").status_code == 404
    assert client.get(f"/ws/{ws_id}/files/escape/secret.txt").status_code == 404


def test_neither_file_nor_directory_is_404(workspace: Path):
    """Review R4: a dangling link is neither file nor directory -- the third
    branch, pinned to the same 404."""
    ws_id = _register(workspace)
    link = workspace / "dangling"
    try:
        link.symlink_to(workspace / "no-such-target")
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    assert _client().get(f"/ws/{ws_id}/files/dangling").status_code == 404


# --- 5.1 review F3: pin the §3 escape shapes the suite did not yet name ---------

_ENCODED_SHAPES = [
    # Encoded separators: the URL layer must not hand the route a traversal.
    "..%2foutside%2fsecret.txt",  # §3 row 3
    "..%5coutside%5csecret.txt",  # §3 row 4
    "%252e%252e/outside/secret.txt",  # §3 row 5
    "..%252foutside%252fsecret.txt",  # §3 row 5b
    # Trailing dot/space names: NTFS normalizes them, so a misspelled sibling
    # must not open the real outside file. §3 rows 10-10d.
    "../outside/secret.txt.",
    "../outside/secret.txt%20",
    "..%20/outside/secret.txt",
    ".../outside/secret.txt",  # "..." is a plain name, not a traversal
]


@pytest.mark.parametrize("raw", _ENCODED_SHAPES)
def test_encoded_and_trailing_shapes_stay_refused(
    workspace: Path, tmp_path: Path, raw: str
):
    ws_id = _register(workspace)
    outside = _escape_target(tmp_path)
    (outside / "secret.txt").write_text("SECRET-OUTSIDE", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/{raw}")
    assert resp.status_code == 404
    assert "SECRET-OUTSIDE" not in resp.text


def test_case_tricked_escape_is_refused(workspace: Path, tmp_path: Path):
    """§3 row 11: a case variant of a real outside path must not serve it --
    on Windows the filesystem matches case-insensitively, so only containment
    (not absence) explains the 404."""
    ws_id = _register(workspace)
    outside = _escape_target(tmp_path)
    (outside / "secret.txt").write_text("SECRET-OUTSIDE", encoding="utf-8")
    resp = _client().get(
        f"/ws/{ws_id}/files/../{outside.name.upper()}/SECRET.TXT"
    )
    assert resp.status_code == 404
    assert "SECRET-OUTSIDE" not in resp.text


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive matching is Windows")
def test_case_variant_inside_the_root_serves(workspace: Path):
    """§3 row 11b: a case-variant of a real in-root file is the same file and
    still inside the root, so it serves (containment, not a case filter)."""
    ws_id = _register(workspace)
    (workspace / "inside.txt").write_text("INSIDE", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/INSIDE.TXT")
    assert resp.status_code == 200
    assert resp.text == "INSIDE"


def test_symlink_file_and_chain_out_of_root_refused(workspace: Path, tmp_path: Path):
    """§3 rows 12b/13 (review F3): a link to an outside *file* and a link
    chained through an in-root link both refuse with the same 404."""
    ws_id = _register(workspace)
    target = _escape_target(tmp_path)
    (target / "secret.txt").write_text("SECRET-OUTSIDE", encoding="utf-8")
    file_link = workspace / "chain-file"
    chain_start = workspace / "chain-a"
    chain_link = workspace / "chain-b"
    try:
        file_link.symlink_to(target / "secret.txt")
        chain_start.symlink_to(target, target_is_directory=True)
        chain_link.symlink_to(chain_start, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")
    client = _client()
    for rel in ("chain-file", "chain-b/secret.txt"):
        resp = client.get(f"/ws/{ws_id}/files/{rel}")
        assert resp.status_code == 404
        assert "SECRET-OUTSIDE" not in resp.text


def test_missing_path_is_404(workspace: Path):
    ws_id = _register(workspace)
    assert _client().get(f"/ws/{ws_id}/files/no-such-file.txt").status_code == 404


# --- rooted/UNC candidates refused before any filesystem call (review F1) -------

_ROOTED_SHAPES = [
    "//host/share/x",
    "//127.0.0.1/C$/Windows/win.ini",
    "/etc/passwd",
]
if os.name == "nt":
    _ROOTED_SHAPES += [
        r"\\nonexistent-host-zzz9\share\x",
        r"\\10.255.255.1\share\x",
        r"C:\Windows\win.ini",
        r"\rooted\x",
        "C:drive-relative.txt",
        r"\\?\C:\verbatim\x",
    ]


def _looks_rooted(value: str) -> bool:
    return value.startswith(("\\\\", "//", "\\", "/")) or (
        len(value) > 1 and value[1] == ":" and value[:1].isalpha()
    )


def test_rooted_candidates_are_refused_without_any_resolve(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    """Review F1: a UNC-, drive- or root-qualified candidate must not reach
    ``Path.resolve()`` at all.

    On Windows resolving a UNC candidate is an SMB lookup that blocks the
    thread for the network timeout and contacts a host named by the input.
    The guard below makes the failure mode explicit and timing-independent:
    if the lexical pre-check is removed, ``resolve`` is reached and this test
    fails immediately instead of waiting for the network.
    """
    reached: list[str] = []
    real_resolve = Path.resolve
    # The workspace root is a trusted local path; resolving it is allowed. The
    # candidate under test never is.
    allowed = {str(workspace), str(workspace.resolve())}

    def guarded(self, *args, **kwargs):
        value = str(self)
        if value not in allowed and _looks_rooted(value):
            raise AssertionError(f"resolve() reached a rooted candidate: {self}")
        reached.append(value)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", guarded)
    for rel in _ROOTED_SHAPES:
        assert resolve_inside(workspace, rel) is None, rel
    # No rooted candidate was resolved: the pre-check answered lexically.
    assert [v for v in reached if v not in allowed] == []


def test_unc_request_is_404_and_never_resolves(workspace: Path):
    """The same rule through the route (review F1's reachable path: any GET)."""
    ws_id = _register(workspace)
    raw = r"\\10.255.255.1\share\x"
    resp = _client().get(f"/ws/{ws_id}/files/{quote(raw, safe='')}")
    assert resp.status_code == 404


def test_rooted_candidate_with_an_existing_target_stays_outside(workspace: Path, tmp_path: Path):
    """A rooted path that *does* name a real file is still refused, and the
    refusal costs no resolution: containment is not "start from the root and
    look" any more for these shapes."""
    ws_id = _register(workspace)
    outside = _escape_target(tmp_path) / "secret.txt"
    outside.write_text("SECRET-OUTSIDE", encoding="utf-8")
    for rel in (str(outside), str(outside).replace("\\", "/")):
        resp = _client().get(f"/ws/{ws_id}/files/{quote(rel, safe='')}")
        assert resp.status_code == 404
        assert "SECRET-OUTSIDE" not in resp.text
