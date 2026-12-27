"""Disposable projects for the tests, next to an isolated state directory."""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from diditdrift import cli, pytest_session

REPOSITORY = Path(__file__).resolve().parent.parent

# Real sessions see no settings and no plugins of whoever runs these tests.
LIVE_SETTINGS = {
    "PYTEST_ADDOPTS": "",
    "PYTEST_PLUGINS": "",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    # Python keeps bytecode where it usually does. An outdated one has to be noticed, not avoided.
    "PYTHONDONTWRITEBYTECODE": "",
    "PYTHONPYCACHEPREFIX": "",
}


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

    def snapshot(self) -> dict[str, bytes]:
        """Read everything below the state directory."""
        return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}

    def write(self, files: dict[str, str]) -> None:
        """Write text files into the project."""
        for name, content in files.items():
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")


class Clock:
    """A clock that passes the time limit of a session once a file called "ready" exists.

    Then it makes no difference how fast a machine is.
    """

    def __init__(self, box: Sandbox) -> None:
        self._ready = box.project / "ready"

    def monotonic(self) -> float:
        return time.monotonic() + (pytest_session.TIME_LIMIT if self._ready.exists() else 0)


@contextmanager
def sandbox() -> Iterator[Sandbox]:
    with tempfile.TemporaryDirectory() as directory:
        box = Sandbox(Path(directory).resolve())
        with mock.patch.dict(os.environ, XDG_STATE_HOME=str(box.home)):
            yield box


def recreate(directory: Path) -> None:
    """Replace a directory by an empty one, which Linux may give the same number."""
    shutil.rmtree(directory)
    time.sleep(0.02)  # Its clock for new files only moves every few milliseconds.
    directory.mkdir()


def call(project: Path, *arguments: str) -> tuple[int, str, str]:
    """Run a command in this process, which is faster for long lists of cases."""
    output, errors = io.StringIO(), io.StringIO()
    with chdir(project), redirect_stdout(output), redirect_stderr(errors):
        code = cli.main(arguments)
    return code, output.getvalue(), errors.getvalue()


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
