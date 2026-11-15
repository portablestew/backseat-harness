"""Workspace-relative path resolution shared by the web file surfaces.

``web/routes/files.py`` serves files under a workspace and
``web/services/task.py`` links task-page artifacts to that route; both need
the same containment answer, and the route already imports the service. The
helper therefore lives in its own module rather than on either side of that
import edge (docs 2-plan §A 3c, review R2).
"""

from __future__ import annotations

from pathlib import Path


def resolve_inside(root: Path, rel: str) -> Path | None:
    """Resolve ``rel`` against workspace ``root``; None unless it stays inside.

    The candidate is fully resolved -- ``..`` normalized, symlinks followed,
    absolute or drive-relative input overriding the join -- so a single
    ``is_relative_to`` check answers containment (C1). ``is_relative_to``
    returns False across drives; it does not raise. ``resolve()`` can raise
    ``OSError`` (symlink loop), ``RuntimeError`` (over-long path), or
    ``ValueError`` (embedded null); every failure is a refusal, and the
    caller answers each one with the same 404.
    """
    try:
        base = root.resolve()
        candidate = (base / rel).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_relative_to(base):
        return None
    return candidate
