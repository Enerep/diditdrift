"""Disposable projects for the tests, next to an isolated state directory."""

import hashlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent


class Sandbox:
    """Two projects next to an isolated state directory."""

    def __init__(self, top: Path) -> None:
        self.home = top / "state"
        self.shared = self.home / "diditdrift"
        self.project = top / "project"
        self.other = top / "other"
        self.project.mkdir()
        self.other.mkdir()

    def own(self, project: Path | None = None) -> Path:
        """Give the private directory of a project, wherever the store puts it."""
        name = hashlib.sha256(os.fsencode(project or self.project)).hexdigest()
        return self.shared / name

    def files(self) -> set[str]:
        """List everything below the state directory."""
        return {str(path.relative_to(self.home)) for path in self.home.rglob("*")}


@contextmanager
def sandbox() -> Iterator[Sandbox]:
    with tempfile.TemporaryDirectory() as directory:
        box = Sandbox(Path(directory).resolve())
        with mock.patch.dict(os.environ, XDG_STATE_HOME=str(box.home)):
            yield box


def run(project: Path, *arguments: str, **environment: str) -> subprocess.CompletedProcess[str]:
    """Run a command the way a user does, in a process of its own inside of the project."""
    return _run_python(project, "-m", "diditdrift", *arguments, **environment)


def run_code(
    code: str, project: Path, *arguments: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    """Run a command through a script that prepares something in the same process."""
    return _run_python(project, "-c", code, *arguments, **environment)


def _run_python(
    project: Path, *arguments: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", *arguments],
        cwd=project,
        # Only the pipe can tell the command that nobody sees its colors.
        env={
            **os.environ,
            "PYTHONPATH": str(REPOSITORY),
            "PYTHONUTF8": "1",
            "TERM": "xterm-256color",
            **environment,
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
