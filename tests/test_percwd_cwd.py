"""cwd validation: the operator's ``next.cwd`` text to a session key, or a complaint.

Unit rows for ``cwd.py`` and the complaint the loop builds from it. The loop's
re-ask behaviour is in ``test_percwd_loop.py``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from backseat_harness.config import Config
from backseat_harness.cwd import CwdError, absolute_cwd, resolve_cwd
from backseat_harness.loop import _cwd_complaint
from backseat_harness.models import (
    Binding,
    Next,
    Session,
    Verdict,
    VerdictKind,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A workspace root with two packages, a file and a few symlinks."""
    ws = tmp_path / "ws"
    (ws / "src" / "PkgA").mkdir(parents=True)
    (ws / "src" / "x").mkdir()
    (ws / "file.txt").write_text("not a directory\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, ws / "escape")
    os.symlink(tmp_path / "no-such-dir", ws / "escape-missing")
    os.symlink(ws / "src" / "PkgA", ws / "link")
    os.symlink(ws / "no-such-dir", ws / "dangling")
    return ws


BAD = [
    pytest.param("/abs", "absolute", id="posix-absolute"),
    pytest.param("/", "absolute", id="posix-root"),
    pytest.param("C:\\x", "absolute", id="windows-drive"),
    pytest.param("C:x", "absolute", id="windows-drive-relative"),
    pytest.param("\\\\host\\share", "absolute", id="windows-unc"),
    pytest.param("\\x", "absolute", id="windows-rooted"),
    pytest.param("//host/share", "absolute", id="posix-double-slash"),
    pytest.param("../x", "outside the workspace root", id="dotdot"),
    pytest.param("a/../../x", "outside the workspace root", id="dotdot-through-a-missing-dir"),
    pytest.param("src/../..", "outside the workspace root", id="dotdot-to-the-parent"),
    pytest.param("escape", "outside the workspace root", id="symlink-out"),
    pytest.param("escape-missing", "outside the workspace root", id="symlink-out-missing"),
    pytest.param("escape/inner", "outside the workspace root", id="through-a-symlink-out"),
    pytest.param("nope", "does not exist", id="missing"),
    pytest.param("src/PkgA/nope", "does not exist", id="missing-nested"),
    pytest.param("dangling", "does not exist", id="dangling-symlink"),
    pytest.param("file.txt", "not a directory", id="file"),
    pytest.param("", "empty", id="empty"),
    pytest.param(7, "must be a string", id="number"),
    pytest.param(True, "must be a string", id="bool"),
    pytest.param(["src"], "must be a string", id="list"),
    pytest.param({"a": 1}, "must be a string", id="object"),
    pytest.param(None, "must be a string", id="null"),
    pytest.param("src\0x", "NUL", id="nul"),
]


@pytest.mark.parametrize(("raw", "reason"), BAD)
def test_bad_cwd_is_rejected(root, raw, reason):
    with pytest.raises(CwdError) as err:
        resolve_cwd(root, raw)
    assert reason in str(err.value)
    # The key and the absolute directory share one rule, so neither lets it through.
    if isinstance(raw, str):
        with pytest.raises(CwdError):
            absolute_cwd(root, raw)


@pytest.mark.parametrize(("raw", "reason"), [p for p in BAD if p.values[0] is not None])
def test_the_complaint_names_the_value_the_operator_wrote(root, raw, reason):
    config = _config(root)
    verdict = Verdict(kind=VerdictKind.CONTINUE, next=Next(prompt="go", cwd=raw))

    complaint = _cwd_complaint(verdict, Binding.root_only("u", "fake"), config)

    assert complaint is not None
    assert json.dumps(raw, ensure_ascii=False) in complaint
    assert f'set "next.cwd" to {json.dumps(raw, ensure_ascii=False)}, which cannot be used' in (
        complaint
    )
    assert reason in complaint


def test_a_symlink_loop_is_rejected_not_raised(root):
    os.symlink(root / "loop", root / "loop")
    with pytest.raises(CwdError):
        resolve_cwd(root, "loop")


GOOD = [
    pytest.param("src/PkgA", "src/PkgA", id="plain"),
    pytest.param("./src/PkgA/", "src/PkgA", id="dot-slash-trailing"),
    pytest.param("src/x/../PkgA", "src/PkgA", id="dotdot-inside"),
    pytest.param("link", "src/PkgA", id="in-root-symlink"),
    pytest.param("src/PkgA/..", "src", id="parent-inside"),
    pytest.param(".", ".", id="root"),
    pytest.param("./", ".", id="root-slash"),
    pytest.param("src/..", ".", id="back-to-root"),
]


@pytest.mark.parametrize(("raw", "key"), GOOD)
def test_good_cwd_normalises_to_one_key(root, raw, key):
    assert resolve_cwd(root, raw) == key
    # The key is a fixed point: resolving it again gives the same key.
    assert resolve_cwd(root, key) == key


def test_the_key_does_not_depend_on_how_the_root_is_spelled(root, tmp_path):
    alias = tmp_path / "alias"
    os.symlink(root, alias)

    assert resolve_cwd(alias, "./src/PkgA/") == "src/PkgA"
    assert resolve_cwd(alias, "link") == "src/PkgA"
    assert absolute_cwd(alias, "src/PkgA") == (root / "src" / "PkgA").resolve()


def test_absolute_cwd_is_the_resolved_directory_of_a_key(root):
    assert absolute_cwd(root, "src/PkgA") == (root / "src" / "PkgA").resolve()
    assert absolute_cwd(root, ".") == root.resolve()
    assert absolute_cwd(root, "link") == (root / "src" / "PkgA").resolve()


def test_absolute_cwd_refuses_a_directory_that_has_gone_away(root, tmp_path):
    assert absolute_cwd(root, "src/PkgA").is_dir()
    shutil.rmtree(root / "src" / "PkgA")
    with pytest.raises(CwdError, match="does not exist"):
        absolute_cwd(root, "src/PkgA")

    # A key whose directory is swapped for a symlink that leaves the root.
    shutil.rmtree(root / "src" / "x")
    os.symlink(tmp_path / "outside", root / "src" / "x")
    with pytest.raises(CwdError, match="outside the workspace root"):
        absolute_cwd(root, "src/x")


# --- the complaint for a verdict that sets no cwd ----------------------------------


def _config(root: Path):
    return Config(workspace_root=root, provider="fake")


def _binding_in(cwd: str) -> Binding:
    return Binding(
        sessions={cwd: Session(root_uuid="u", provider="fake", cwd=cwd)}, current_cwd=cwd
    )


@pytest.mark.parametrize("kind", [VerdictKind.CONTINUE, VerdictKind.PROBLEM])
def test_an_omitted_cwd_is_checked_against_the_current_cwd(root, kind):
    config = _config(root)
    verdict = Verdict(kind=kind, next=Next(prompt="go"))
    null_next = Verdict(kind=kind)

    # The current cwd exists: nothing to say, with a `next` or a null one.
    assert _cwd_complaint(verdict, _binding_in("src/PkgA"), config) is None
    assert _cwd_complaint(null_next, _binding_in("src/PkgA"), config) is None

    shutil.rmtree(root / "src" / "PkgA")
    for candidate in (verdict, null_next):
        complaint = _cwd_complaint(candidate, _binding_in("src/PkgA"), config)
        assert complaint is not None
        assert '"next.cwd" unset' in complaint
        assert '"src/PkgA"' in complaint
        assert "does not exist" in complaint

    # A set cwd that exists is accepted even though the current one is gone.
    ok = Verdict(kind=kind, next=Next(prompt="go", cwd="src/x"))
    assert _cwd_complaint(ok, _binding_in("src/PkgA"), config) is None


@pytest.mark.parametrize("kind", [VerdictKind.DONE, VerdictKind.ASK_HUMAN])
def test_a_verdict_that_queues_no_turn_is_not_checked(root, kind):
    config = _config(root)
    bad = Verdict(kind=kind, next=Next(prompt=None, cwd="../x"))

    assert _cwd_complaint(bad, Binding.root_only("u", "fake"), config) is None
    shutil.rmtree(root / "src" / "PkgA")
    assert _cwd_complaint(Verdict(kind=kind), _binding_in("src/PkgA"), config) is None


def test_a_long_value_is_cut_in_the_complaint(root):
    config = _config(root)
    raw = "a" * 5000
    verdict = Verdict(kind=VerdictKind.CONTINUE, next=Next(prompt="go", cwd=raw))

    complaint = _cwd_complaint(verdict, Binding.root_only("u", "fake"), config)

    assert complaint is not None
    assert len(complaint) < 600
    assert "a" * 100 in complaint
    assert "..." in complaint
