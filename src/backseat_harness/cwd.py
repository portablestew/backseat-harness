"""Which directory a managed turn runs in: the operator's text, checked.

The operator names the next turn's directory as a string in ``next.cwd``,
relative to the workspace root. ``resolve_cwd`` turns that string into the
session key (the directory's path from the root, ``.`` for the root itself) or
raises ``CwdError`` with the reason. ``absolute_cwd`` is the other direction:
it turns a stored key back into the absolute directory a spawn runs in, and
re-runs the same checks, so a directory that has gone away since the key was
saved is refused rather than replaced by the root.

One real directory has one key however it is spelled: ``src/PkgA``,
``./src/PkgA/``, ``src/x/../PkgA`` and a symlink inside the root that points at
``src/PkgA`` all give ``src/PkgA``.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any


class CwdError(ValueError):
    """A cwd that cannot be used. ``str(exc)`` is the reason, without the value."""


def _is_absolute(raw: str) -> bool:
    """Absolute by POSIX or Windows rules: a leading separator, a drive or a UNC prefix."""
    if raw.startswith("/") or raw.startswith("\\"):
        return True
    win = PureWindowsPath(raw)
    return PurePosixPath(raw).is_absolute() or win.is_absolute() or bool(win.drive)


def _resolve(root: Path, raw: Any) -> tuple[Path, Path]:
    """``(resolved root, resolved directory)`` for ``raw``, or raise ``CwdError``."""
    if not isinstance(raw, str):
        raise CwdError("it must be a string")
    if not raw:
        raise CwdError('it is empty (use "." for the workspace root)')
    if "\0" in raw:
        raise CwdError("it contains a NUL character")
    if _is_absolute(raw):
        raise CwdError("it is an absolute path; give it relative to the workspace root")
    try:
        base = root.resolve()
        target = (base / raw).resolve()
        # Containment first, so a symlink that leaves the root reads as outside
        # whether or not its target exists.
        target.relative_to(base)
    except ValueError:
        raise CwdError("it resolves outside the workspace root") from None
    except (OSError, RuntimeError) as exc:
        raise CwdError(f"it cannot be resolved ({type(exc).__name__})") from None
    try:
        if not target.exists():
            raise CwdError("it does not exist")
        if not target.is_dir():
            raise CwdError("it is not a directory")
    except OSError as exc:
        raise CwdError(f"it cannot be read ({type(exc).__name__})") from None
    return base, target


def resolve_cwd(root: Path, raw: Any) -> str:
    """The session key for the operator's ``raw`` cwd under ``root``.

    Raises ``CwdError`` for a value that is not a non-empty string, is absolute
    (POSIX or Windows form), resolves outside ``root`` (through ``..`` or a
    symlink), does not exist, or is not a directory.
    """
    base, target = _resolve(root, raw)
    return target.relative_to(base).as_posix()


def absolute_cwd(root: Path, key: str) -> Path:
    """The absolute, resolved directory for a stored session ``key``.

    Runs the checks of ``resolve_cwd`` again, so a spawn never runs in a
    directory that is gone or that now leaves the workspace. Raises ``CwdError``.
    """
    return _resolve(root, key)[1]
