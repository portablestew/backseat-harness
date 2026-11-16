"""Workspace file route (docs 2-plan §A 3c): ``GET /ws/<ws_id>/files/<path>``.

Serves files inside a registered workspace to the browser -- every response
displays inline (7a owner brief): no ``Content-Disposition: attachment`` on any
file response, whatever query params are sent; downloading stays the browser's
own save affordance (C4). Content bytes are never transformed. The task lane is
deliberately uninvolved (S2). Directories get a default HTML listing (D6). Only
workspace-relative paths are accepted: a rooted, drive-qualified or UNC
candidate is refused lexically, before any filesystem call (C1, review F1);
anything that resolves outside the workspace root, does not exist, or is
neither file nor directory is one indistinguishable 404 (C1, review R4/R14).
Every served response carries the §A 3d hardening headers; HTML/SVG/XML files
additionally the provisional S3 CSP (§A 3d, proven in 4b).
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates

from backseat_harness.web.paths import resolve_inside
from backseat_harness.web.services import task as task_service

router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

#: A few common content types mapped by extension (D5). Markdown serves as
#: ``text/plain`` per the 7a owner brief (inline viewing beats semantic
#: typing: Chrome downloads ``text/markdown``, so it was the wrong default),
#: and the text-source extensions a reviewer clicks from a raw listing
#: (``.py``, ``.jsonl``, configs, ...) join it so they display in the tab
#: instead of downloading. Renderable binary types (images, PDF) keep their
#: real types; anything else stays ``application/octet-stream``.
_CONTENT_TYPES = {
    ".md": "text/plain; charset=utf-8",
    ".markdown": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".pyw": "text/plain; charset=utf-8",
    ".jsonl": "text/plain; charset=utf-8",
    ".ndjson": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".ini": "text/plain; charset=utf-8",
    ".cfg": "text/plain; charset=utf-8",
    ".env": "text/plain; charset=utf-8",
    ".yml": "text/plain; charset=utf-8",
    ".yaml": "text/plain; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
    ".tsv": "text/plain; charset=utf-8",
    ".rst": "text/plain; charset=utf-8",
    ".sh": "text/plain; charset=utf-8",
    ".bat": "text/plain; charset=utf-8",
    ".cmd": "text/plain; charset=utf-8",
    ".ps1": "text/plain; charset=utf-8",
    ".sql": "text/plain; charset=utf-8",
    ".diff": "text/plain; charset=utf-8",
    ".patch": "text/plain; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".xml": "application/xml",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}
_DEFAULT_CONTENT_TYPE = "application/octet-stream"

#: Hardening on every served response (docs 2-plan §A 3d): no MIME sniffing,
#: no caching of workspace state, no referrer leakage from linked pages.
_SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

#: Content types that render as active documents (plan §A 3d). Files served as
#: one of these additionally get the provisional S3 CSP: ``sandbox`` without
#: ``allow-same-origin`` makes the document opaque-origin while ``allow-scripts``
#: keeps it rendering (so ``<img>`` still loads, C3), and the other directives
#: cut fetches, form posts, base hijacks and framing. Provisional only -- the
#: mechanism is proven behaviorally in 4b, not by the header's presence.
_DOCUMENT_TYPES = {"text/html", "image/svg+xml", "application/xml"}
_CSP = (
    "sandbox allow-scripts; connect-src 'none'; form-action 'none'; "
    "base-uri 'none'; frame-ancestors 'none'"
)


def _isolation_headers(media_type: str) -> dict[str, str]:
    """The §A 3d headers for one response: the base trio always, the CSP when
    the media type is an active-document type."""
    headers = dict(_SAFE_HEADERS)
    if media_type.split(";", 1)[0].strip().lower() in _DOCUMENT_TYPES:
        headers["Content-Security-Policy"] = _CSP
    return headers


def _not_found() -> HTMLResponse:
    return HTMLResponse("Not found", status_code=404)


def _file_response(candidate: Path) -> FileResponse:
    """Serve file bytes with an extension-mapped type, always inline (7a).

    No ``Content-Disposition`` is ever set: the browser renders what it can
    and offers its own save for the rest. The superseded ``?download=1``
    forcing is gone -- D4's download half stays reachable through that save
    affordance (C4), which is the client's concern.
    """
    media_type = _CONTENT_TYPES.get(candidate.suffix.lower(), _DEFAULT_CONTENT_TYPE)
    return FileResponse(candidate, media_type=media_type,
                        headers=_isolation_headers(media_type))


def _directory_response(
    request: Request, ws_id: int, ws_path: Path, directory: Path
) -> HTMLResponse:
    """The default directory rendering (D6): one link per entry, names escaped
    by the autoescaped template and hrefs quoted per segment (review R7)."""
    rel_posix = directory.relative_to(ws_path.resolve()).as_posix()
    prefix = "" if rel_posix == "." else rel_posix + "/"
    try:
        names = sorted(directory.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return _not_found()
    entries = []
    # A ".." link back to the parent directory. At the workspace root the
    # natural parent is the workspace page itself, not the file route.
    if rel_posix == ".":
        entries.append({"name": "..", "href": f"/ws/{ws_id}", "is_dir": True})
    else:
        parent_rel = directory.parent.relative_to(ws_path.resolve()).as_posix()
        parent_prefix = "" if parent_rel == "." else parent_rel + "/"
        entries.append(
            {
                "name": "..",
                "href": f"/ws/{ws_id}/files/{quote(parent_prefix, safe='/')}",
                "is_dir": True,
            }
        )
    for entry in names:
        try:
            is_dir = entry.is_dir()
        except OSError:
            is_dir = False
        href = f"/ws/{ws_id}/files/{quote(prefix + entry.name, safe='/')}"
        if is_dir:
            href += "/"
        entries.append({"name": entry.name, "href": href, "is_dir": is_dir})
    return templates.TemplateResponse(
        request,
        "directory.html",
        {
            "heading": ws_path.name if rel_posix == "." else directory.name,
            "sub": "(workspace root)" if rel_posix == "." else rel_posix,
            "entries": entries,
        },
        # App-authored HTML, not workspace active content: the base hardening
        # applies, the S3 CSP does not (it would sandbox the app shell).
        headers=dict(_SAFE_HEADERS),
    )


@router.get("/ws/{ws_id}/files/{path:path}")
def serve_file(request: Request, ws_id: int, path: str = ""):
    """Serve a workspace file, or a directory's default listing.

    An empty ``path`` is the workspace root itself. Every refusal -- unknown
    workspace, escape, missing path, dangling link -- is the same 404.
    """
    ws_path = task_service.resolve_workspace(ws_id)
    if ws_path is None:
        return _not_found()
    candidate = resolve_inside(ws_path, path)
    if candidate is None:
        return _not_found()
    try:
        if candidate.is_file():
            return _file_response(candidate)
        if candidate.is_dir():
            return _directory_response(request, ws_id, ws_path, candidate)
    except OSError:
        return _not_found()
    return _not_found()
