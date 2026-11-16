"""Workspace file route tests (docs 2-plan §A 3c): containment (C1), content
types (D5), default directory rendering (D6), inline serving (D4 per the 7a
owner brief: no attachment response ever; text sources display in the tab).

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


def test_directory_listing_links_to_its_parent(workspace: Path):
    """Every listing offers a ``..`` back to its parent: an in-workspace parent
    directory below the root, and the workspace page at the root."""
    ws_id = _register(workspace)
    lane = workspace / ".backseat" / "tasks" / "demo"
    lane.mkdir(parents=True)

    client = _client()
    root = client.get(f"/ws/{ws_id}/files/")
    assert root.status_code == 200
    # At the root the parent is the workspace page, not the file route.
    assert f'<a href="/ws/{ws_id}">..</a>/' in root.text

    listing = client.get(f"/ws/{ws_id}/files/.backseat/tasks/demo/")
    assert listing.status_code == 200
    parent_href = f"/ws/{ws_id}/files/.backseat/tasks/"
    assert f'<a href="{parent_href}">..</a>/' in listing.text
    # The parent link lands on the parent listing.
    parent = client.get(parent_href)
    assert parent.status_code == 200
    assert f'href="{parent_href}demo/"' in parent.text

    # A one-level-down directory links all the way back to the root.
    tasks = client.get(parent_href)
    assert f'<a href="/ws/{ws_id}/files/.backseat/">..</a>/' in tasks.text
    top = client.get(f"/ws/{ws_id}/files/.backseat/")
    assert f'<a href="/ws/{ws_id}/files/">..</a>/' in top.text


# --- content types (D5) and byte-for-byte serving (C4) --------------------------


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        # 7a brief: markdown serves the text/plain family so Chrome displays
        # it inline (text/markdown made Chrome download it).
        ("README.md", "text/plain; charset=utf-8"),
        ("notes.markdown", "text/plain; charset=utf-8"),
        # The text-source classes a reviewer clicks from a raw listing.
        ("app.py", "text/plain; charset=utf-8"),
        ("ledger.jsonl", "text/plain; charset=utf-8"),
        ("run.log", "text/plain; charset=utf-8"),
        ("config.toml", "text/plain; charset=utf-8"),
        ("notes.txt", "text/plain; charset=utf-8"),
        # Renderable binary types keep their real types; json views inline.
        ("img.png", "image/png"),
        ("report.pdf", "application/pdf"),
        ("data.json", "application/json"),
        ("style.css", "text/css; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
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


# --- inline serving (D4 per the 7a owner brief): no attachment ever --------------


@pytest.mark.parametrize("name", ["README.md", "app.py", "ledger.jsonl", "img.png"])
def test_download_param_never_makes_a_file_an_attachment(workspace: Path, name: str):
    """7a: files are never served as downloads/attachments. The superseded
    ``?download=1`` forcing is gone -- the parameter is ignored and the same
    bytes come back inline (the browser's own save covers D4's download half)."""
    ws_id = _register(workspace)
    (workspace / name).write_bytes(b"payload")
    forced = _client().get(f"/ws/{ws_id}/files/{name}", params={"download": "1"})
    assert forced.status_code == 200
    assert "content-disposition" not in forced.headers
    assert forced.content == b"payload"
    plain = _client().get(f"/ws/{ws_id}/files/{name}")
    assert plain.status_code == 200
    assert "content-disposition" not in plain.headers


def test_non_ascii_name_never_carries_a_disposition(workspace: Path):
    """7a: the RFC 5987 attachment encoding is gone with the forcing; a
    non-ASCII name is served exactly like any other file -- inline, headerless."""
    ws_id = _register(workspace)
    name = "café — naïve.txt"
    (workspace / name).write_text("x", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/{quote(name)}", params={"download": "1"})
    assert resp.status_code == 200
    assert "content-disposition" not in resp.headers
    assert resp.content == b"x"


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


def test_hardening_holds_and_no_disposition_with_download_param(workspace: Path):
    """The hardening trio is unconditional, and the superseded ``?download=1``
    adds nothing -- in particular never an attachment disposition (7a)."""
    ws_id = _register(workspace)
    (workspace / "page.html").write_text("<p>hi</p>", encoding="utf-8")
    resp = _client().get(f"/ws/{ws_id}/files/page.html", params={"download": "1"})
    assert resp.status_code == 200
    assert resp.headers["content-security-policy"] == _CSP
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "content-disposition" not in resp.headers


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
