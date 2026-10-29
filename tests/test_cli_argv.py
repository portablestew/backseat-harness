"""Self-launch argv: every harness child runs through ``cli_argv``.

The invariant is that the child is this package's CLI under this interpreter. A
bare ``backseat-harness`` name is resolved on PATH and can be a different install
or none at all, so it must never be the launched program.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from backseat_harness import spawn
from backseat_harness.web.services import workspace as workspace_service


def test_cli_argv_is_this_interpreter_running_the_cli_module():
    assert spawn.cli_argv("run", "slug") == [
        sys.executable,
        "-m",
        "backseat_harness.cli",
        "run",
        "slug",
    ]


def test_cli_argv_with_no_args_is_just_the_module_launch():
    assert spawn.cli_argv() == [sys.executable, "-m", "backseat_harness.cli"]


def test_register_workspace_launches_the_cli_and_never_the_bare_name(
    monkeypatch, tmp_path
):
    target = str(tmp_path / "ws")
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="Registered\n", stderr="")

    monkeypatch.setattr(workspace_service.subprocess, "run", fake_run)

    ok, message = workspace_service.register_workspace(target)

    assert seen["argv"] == [
        sys.executable,
        "-m",
        "backseat_harness.cli",
        "register-workspace",
        target,
    ]
    assert "backseat-harness" not in seen["argv"]
    assert (ok, message) == (True, "Registered")


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError(2, "No such file or directory"),
        PermissionError(13, "Permission denied"),
    ],
)
def test_register_workspace_reports_a_launch_oserror_instead_of_raising(
    monkeypatch, tmp_path, exc
):
    def fake_run(argv, **kwargs):
        raise exc

    monkeypatch.setattr(workspace_service.subprocess, "run", fake_run)

    ok, message = workspace_service.register_workspace(str(tmp_path / "ws"))

    assert ok is False
    assert message.startswith("could not launch the harness CLI")
    assert str(exc) in message
