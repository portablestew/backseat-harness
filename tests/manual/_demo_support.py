"""Shared pieces of the goals-file and templated-plan live end-to-end drivers.

``live_goals_file.py`` and ``live_templated_plan.py`` run the real product against a
real provider CLI, so they must never touch the owner's registry. The registry lives
at ``<home>/.backseat/db.sqlite`` and nowhere else, so both drivers run under a
disposable home (:func:`isolated_home`): a directory that links every top-level entry
of the real home (the provider logins and settings) except ``.backseat``, and holds a
registry of its own. The installed daemon reads the real ``~/.backseat/db.sqlite``
only, so it never sees a workspace these drivers register.

``live_percwd_sessions.py`` predates this module and keeps its own copy of ``Check``.
POSIX only: the home is built from symlinks.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from backseat_harness import db, spawn
from backseat_harness.providers import get_provider
from backseat_harness.providers.base import SpawnSpec

#: Entries of the real home that the disposable home does not link. ``.backseat`` holds
#: the registry and the daemon's own files; the disposable home gets a fresh one.
UNLINKED = frozenset({".backseat"})


@dataclass
class Check:
    """One numbered check: every item must hold for a PASS. Notes never gate."""

    number: int
    title: str
    items: list[tuple[bool, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def expect(self, ok: object, text: str) -> bool:
        self.items.append((bool(ok), text))
        return bool(ok)

    def note(self, text: str) -> None:
        self.notes.append(text)

    @property
    def passed(self) -> bool:
        # An empty check proves nothing, so it cannot pass.
        return bool(self.items) and all(ok for ok, _ in self.items)

    def render(self) -> list[str]:
        head = f"{'PASS' if self.passed else 'FAIL'} check {self.number}: {self.title}"
        lines = [head]
        lines += [f"    {'ok  ' if ok else 'FAIL'} {text}" for ok, text in self.items]
        lines += [f"    note {text}" for text in self.notes]
        return lines


class Capture:
    """The raw capture: titled sections, written in the order they were added."""

    def __init__(self) -> None:
        self.sections: list[tuple[str, str]] = []

    def add(self, title: str, body: str) -> None:
        self.sections.append((title, body if body.endswith("\n") else body + "\n"))

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as fh:
            for title, body in self.sections:
                fh.write(f"########## {title} ##########\n{body}")


def clip(text: str, limit: int = 300_000) -> str:
    """``text``, or its head and tail with a marker when it is longer than ``limit``."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - limit} chars cut ...]\n{text[-half:]}"


# --- the registry and the disposable home -----------------------------------


def read_registry(home: Path) -> dict:
    """The workspace rows and change counter of ``<home>/.backseat/db.sqlite``, read-only.

    Never creates the file: a home with no registry reads as ``exists: False``.
    """
    path = home / ".backseat" / db.DB_FILENAME
    if not path.exists():
        return {"exists": False, "workspaces": [], "version": None}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = [
                [r[0], r[1]] for r in conn.execute("SELECT id, path FROM workspaces ORDER BY id")
            ]
            row = conn.execute(
                "SELECT value FROM kv WHERE key = ?", (db.WORKSPACES_VERSION_KEY,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"error": str(exc)}
    return {"exists": True, "workspaces": rows, "version": row[0] if row else None}


def registry_check(number: int, before: dict, after: dict, real_home: Path) -> Check:
    """The real registry's workspace rows and counter are the same before and after."""
    c = Check(number, f"{real_home}/.backseat/db.sqlite is untouched")
    c.expect(
        "error" not in before and "error" not in after,
        f"both reads succeeded (before: {before.get('error')}, after: {after.get('error')})",
    )
    c.expect(
        before.get("workspaces") == after.get("workspaces"),
        f"workspace rows before {before.get('workspaces')} == after {after.get('workspaces')}",
    )
    c.expect(
        before.get("version") == after.get("version"),
        f"workspaces-version before {before.get('version')} == after {after.get('version')}",
    )
    return c


@contextlib.contextmanager
def isolated_home(real_home: Path) -> Iterator[Path]:
    """Point ``HOME`` at a disposable home for the duration of the block.

    The home links every entry of ``real_home`` except :data:`UNLINKED`, so the
    provider CLIs find their logins and settings, and holds its own ``.backseat/``
    with a copy of the user config layer. Every child process inherits the changed
    ``HOME``. The directory is left in place; it holds symlinks and the demo's registry,
    and ``rm -r`` on it removes the links without following them.
    """
    home = Path(tempfile.mkdtemp(prefix="demo-home-")).resolve()
    for entry in real_home.iterdir():
        if entry.name not in UNLINKED:
            (home / entry.name).symlink_to(entry)
    (home / ".backseat").mkdir()
    user_config = real_home / ".backseat" / "config.toml"
    if user_config.is_file():
        shutil.copyfile(user_config, home / ".backseat" / "config.toml")
    names = ("HOME", "USERPROFILE")
    saved = {name: os.environ.get(name) for name in names}
    for name in names:
        os.environ[name] = str(home)
    try:
        yield home
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


# --- running the product ------------------------------------------------------


@dataclass
class CliRun:
    """One run of the real CLI in a child process."""

    argv: list[str]
    returncode: int
    stdout: str
    stderr: str

    def json(self) -> dict | None:
        try:
            data = json.loads(self.stdout)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def render(self) -> str:
        out = self.stdout or "(empty)\n"
        err = self.stderr or "(empty)\n"
        return (
            f"$ {' '.join(self.argv)}\n# exit code: {self.returncode}\n"
            f"# stdout:\n{out}\n# stderr:\n{err}"
        )


def run_cli(workspace: Path, *args: str, timeout: float = 120) -> CliRun:
    """``python -m backseat_harness.cli -C <workspace> --format json <args>``, as a child.

    The same interpreter and code as this process (``spawn.cli_argv``), under the
    current ``HOME``. A detached grandchild keeps no pipe of ours, so this returns when
    the CLI itself does.
    """
    argv = spawn.cli_argv("-C", str(workspace), "--format", "json", *args)
    proc = subprocess.run(
        argv,
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return CliRun(argv, proc.returncode, proc.stdout, proc.stderr)


def missing_executable(provider_name: str) -> str | None:
    """The provider CLI's executable name when it is not on PATH, else None."""
    provider = get_provider(provider_name)
    argv = provider.build_command(SpawnSpec(prompt="", cwd=Path.cwd()))
    return None if shutil.which(argv[0]) else argv[0]


def write_workspace_config(
    workspace: Path,
    *,
    max_iterations: int | None = None,
    provider: str | None = None,
    agent: str | None = None,
) -> str:
    """Write ``<workspace>/.backseat/config.toml`` (the workspace layer); return its text.

    Nothing is written when there is nothing to set, and the returned text is empty.
    ``provider`` names the CLI for both the manager and the operator. ``agent`` sets
    both their agents; ``""`` clears an agent inherited from ``~/.backseat/config.toml``
    (an empty agent passes no ``--agent`` flag), for a provider override whose global
    agent belongs to another CLI.
    """
    lines: list[str] = []
    if provider is not None or agent is not None:
        for section in ("manager", "operator"):
            lines.append(f"[{section}]")
            if provider is not None:
                lines.append(f"provider = {json.dumps(provider)}")
            if agent is not None:
                lines.append(f"agent = {json.dumps(agent)}")
            lines.append("")
    if max_iterations is not None:
        lines += ["[harness]", f"max_iterations = {max_iterations}", ""]
    text = "\n".join(lines)
    if text:
        (workspace / ".backseat").mkdir(parents=True, exist_ok=True)
        (workspace / ".backseat" / "config.toml").write_text(text, encoding="utf-8")
    return text
