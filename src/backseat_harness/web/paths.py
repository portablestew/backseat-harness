"""Workspace-relative path resolution shared by the web file surfaces.

``web/routes/files.py`` serves files under a workspace and
``web/services/task.py`` links task-page artifacts to that route; both need
the same containment answer, and the route already imports the service. The
helper therefore lives in its own module rather than on either side of that
import edge (docs 2-plan §A 3c, review R2).
"""

from __future__ import annotations

from pathlib import Path, PurePath


def _is_rooted(rel: str) -> bool:
    """True when ``rel`` is anchored by itself rather than by the workspace.

    Purely lexical: no filesystem call, no network. ``PurePath`` is the host's
    own flavour, so this asks exactly the question the OS would ask -- a drive
    (``C:``), a UNC share (``\\\\host\\share``), a rooted path (``\\x``,
    ``/x``) or an absolute one all say "replace the join", and a drive-relative
    ``C:foo`` says "use that drive's current directory". A value ``Path``
    cannot even represent (embedded null) is a refusal too, as is a pathlib
    construction error.
    """
    try:
        pure = PurePath(rel)
    except (OSError, RuntimeError, ValueError):
        return True
    return bool(pure.drive or pure.root)


def resolve_inside(root: Path, rel: str) -> Path | None:
    """Resolve ``rel`` against workspace ``root``; None unless it stays inside.

    The anchored shapes are refused *before* any filesystem call (C1, review
    F1): ``Path.resolve()`` on a UNC or otherwise rooted candidate leaves the
    local filesystem -- on Windows it is an SMB lookup that can block the
    calling thread for seconds and contacts a host the candidate names -- so
    the answer must be lexical first and the filesystem second. Only a
    workspace-relative candidate proceeds.

    The candidate is then fully resolved -- ``..`` normalized, symlinks
    followed -- so a single ``is_relative_to`` check answers containment (C1).
    ``is_relative_to`` returns False across drives; it does not raise.
    ``resolve()`` can raise ``OSError`` (symlink loop), ``RuntimeError``
    (over-long path) or ``ValueError`` (embedded null); every failure is a
    refusal, and the caller answers each one with the same 404.
    """
    if _is_rooted(rel):
        return None
    try:
        base = root.resolve()
        candidate = (base / rel).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_relative_to(base):
        return None
    return candidate
