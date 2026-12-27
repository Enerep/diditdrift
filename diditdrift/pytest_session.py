"""Run the tests of a project in a process of their own and judge what it reports.

The design comes from docs/architecture.md. The adapter only passes on events. Here they add up to
one outcome for each test, or to the reason why the whole run proves nothing. No other module
starts a program, and this one is only loaded once the user has allowed that with --pytest.
"""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from tempfile import TemporaryDirectory

from diditdrift.capture import fingerprint
from diditdrift.comparator import (
    GapReason,
    ObservedTest,
    Outcome,
    RunConfiguration,
    SourceLocation,
    SuiteRun,
)
from diditdrift.files import Project, normalize_path

ADAPTER_VERSION = "2"  # Changes when the same session would be recorded in another way.
MAX_TESTS = 250_000
TIME_LIMIT = 30 * 60  # Seconds for one whole session.

_ADAPTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pytest_adapter.py")
_GRACE_PERIOD = 5  # Seconds in which fixtures can clean up after an interrupt.
_POLL_INTERVAL = 0.1
_CHUNK_SIZE = 64 * 1024
_MAX_EVENT_BYTES = 64 * 1024  # More than the longest path needs.

# What pytest says about a phase, and whether that was marked as an expected failure.
_OUTCOMES = {
    ("passed", False): Outcome.PASSED,
    ("passed", True): Outcome.XPASSED,
    ("skipped", False): Outcome.SKIPPED,
    ("skipped", True): Outcome.XFAILED,
    ("failed", False): Outcome.FAILED,
}
# The last of these in any phase describes the test, so a failing teardown overrides a pass.
_BY_WEIGHT = (Outcome.PASSED, Outcome.XPASSED, Outcome.SKIPPED, Outcome.XFAILED, Outcome.FAILED)

# Exit codes of pytest. Any other one means that it could not do its work.
_ALL_PASSED, _SOME_FAILED, _INTERRUPTED, _NO_TESTS = 0, 1, 2, 5


class _Unusable(Exception):
    """The run cannot be compared, whatever else it still reports."""

    def __init__(self, reason: GapReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def run_suite(project: Project, secret: bytes) -> SuiteRun:
    """Run every test once and never again. This executes code of the project."""
    session = _Session(secret)
    try:
        with _ended_by(signal.SIGHUP, signal.SIGTERM):
            session.conclude(_follow(project, session))
    except _Unusable as error:
        return SuiteRun((), session.configuration, error.reason)
    return SuiteRun(session.list_tests(), session.configuration, None)


@dataclass
class _SeenTest:
    """What is known about one test while its session still runs."""

    location: SourceLocation
    outcome: Outcome = Outcome.PASSED
    awaited: str | None = "setup"  # The next phase, or None after the last one.

    def add(self, phase: str, outcome: Outcome) -> None:
        if phase == "subtest" and self.awaited is not None:
            pass  # There can be any number of them, between or even inside of the phases.
        elif phase != self.awaited:
            raise _Unusable(GapReason.CONFLICTING_RESULTS)
        elif phase == "setup" and outcome is Outcome.PASSED:
            self.awaited = "call"
        else:
            self.awaited = None if phase == "teardown" else "teardown"
        self.outcome = max(self.outcome, outcome, key=_BY_WEIGHT.index)


class _Session:
    """What the events of one session add up to. Tests are known by the digests of their IDs."""

    def __init__(self, secret: bytes) -> None:
        self.configuration: RunConfiguration | None = None
        self._secret = secret
        self._tests: dict[str, _SeenTest] = {}
        self._announced_exit: int | None = None

    def add(self, line: bytes) -> None:
        """Take in one event. An unusable session ends here, without waiting for the rest."""
        try:
            event = json.loads(line)
        except (RecursionError, ValueError):
            event = None
        match event:
            case ["configured", str(root), str(interpreter), str(version), str(settings)]:
                self.configuration = RunConfiguration(
                    root=fingerprint(self._secret, "root", root),
                    interpreter_version=interpreter,
                    pytest_version=version,
                    settings_fingerprint=fingerprint(self._secret, "settings", settings),
                    adapter_version=ADAPTER_VERSION,
                )
            case ["test", str(digest), str(path), int(line_number)] if (
                normalize_path(path) == path and line_number >= 1
            ):
                if digest in self._tests:
                    raise _Unusable(GapReason.DUPLICATE_TEST_IDS)
                if len(self._tests) == MAX_TESTS:
                    raise _Unusable(GapReason.TOO_MANY_TESTS)
                self._tests[digest] = _SeenTest(SourceLocation(path, line_number))
            case ["phase", str(digest), str(phase), str(said), bool(expected)]:
                outcome = _OUTCOMES.get((said, expected))
                if outcome is None:  # Only a plugin has other ones, such as "rerun".
                    raise _Unusable(GapReason.UNSUPPORTED_RUN)
                if digest not in self._tests:
                    raise _Unusable(GapReason.CONFLICTING_RESULTS)
                self._tests[digest].add(phase, outcome)
            case ["refused", str(reason)]:
                raise _Unusable(GapReason(reason))
            case ["finished", int(exit_code)]:
                self._announced_exit = exit_code
            case _:
                raise _Unusable(GapReason.CONFLICTING_RESULTS)

    def conclude(self, exit_code: int) -> None:
        """Accept only a whole session whose exit code agrees with its tests."""
        known = (_ALL_PASSED, _SOME_FAILED, _INTERRUPTED, _NO_TESTS)
        if self.configuration is None or exit_code != self._announced_exit:
            raise _Unusable(GapReason.PYTEST_ERROR)
        if exit_code not in known:
            raise _Unusable(GapReason.PYTEST_ERROR)
        tests = self._tests.values()
        if exit_code == _INTERRUPTED or any(test.awaited is not None for test in tests):
            raise _Unusable(GapReason.INTERRUPTED)
        has_failed = any(test.outcome is Outcome.FAILED for test in tests)
        # Without any test, the comparator states that itself.
        if tests and exit_code != (_SOME_FAILED if has_failed else _ALL_PASSED):
            raise _Unusable(GapReason.CONFLICTING_RESULTS)

    def list_tests(self) -> tuple[ObservedTest, ...]:
        return tuple(
            ObservedTest(fingerprint(self._secret, "test", digest), test.outcome, test.location)
            for digest, test in self._tests.items()
        )


def _follow(project: Project, session: _Session) -> int:
    """Feed a session from a new process and give its exit code. Nothing of it keeps running."""
    deadline = time.monotonic() + TIME_LIMIT
    with ExitStack() as cleanup:
        channel, child_end = os.pipe()
        cleanup.callback(os.close, channel)
        try:
            # Python trusts cached bytecode while the size and the whole second of its source match,
            # which an edit can keep. So each session starts without any and compiles what is there
            # now. Its own bytecode is removed after its processes have ended.
            bytecode = cleanup.enter_context(
                TemporaryDirectory(prefix="diditdrift-", ignore_cleanup_errors=True)
            )
            process = subprocess.Popen(
                # Without -P, Python would search for modules next to the adapter first.
                [sys.executable, "-P", _ADAPTER, str(child_end)],
                cwd=project.path,
                # Unlike an option, this also reaches every Python that a test starts.
                env={**os.environ, "PYTHONPYCACHEPREFIX": bytecode},
                pass_fds=(child_end,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # A group of its own, which can be ended as a whole.
            )
        except OSError:
            raise _Unusable(GapReason.PYTEST_ERROR) from None
        finally:
            os.close(child_end)
        cleanup.callback(_stop, process)
        for line in _read_lines(channel, process, deadline):
            session.add(line)
        try:
            return process.wait(deadline - time.monotonic())
        except subprocess.TimeoutExpired:
            raise _Unusable(GapReason.TIMED_OUT) from None


def _read_lines(channel: int, process: subprocess.Popen, deadline: float) -> Iterator[bytes]:
    """Give each line as soon as it is complete, until the process has ended or the time is up."""
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(channel, selectors.EVENT_READ)
        while True:
            # A process that a test left behind can hold the pipe open, so its end is not enough.
            # This comes before the look into the pipe, or the last events could be missed.
            has_ended = process.poll() is not None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Unusable(GapReason.TIMED_OUT)
            if not selector.select(0 if has_ended else min(remaining, _POLL_INTERVAL)):
                if has_ended:
                    return
                continue
            chunk = os.read(channel, _CHUNK_SIZE)
            if not chunk:
                return
            *lines, pending = (pending + chunk).split(b"\n")
            yield from lines
            if len(pending) > _MAX_EVENT_BYTES:
                raise _Unusable(GapReason.CONFLICTING_RESULTS)


def _stop(process: subprocess.Popen) -> None:
    """End a session like Ctrl-C does, then remove whatever is left of it."""

    def send(number: signal.Signals) -> None:
        # If only ended processes are left, macOS refuses instead of finding none.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)

    try:
        if process.poll() is None:
            send(signal.SIGINT)
            process.wait(_GRACE_PERIOD)
    except subprocess.TimeoutExpired:
        pass
    finally:  # A second Ctrl-C ends the grace period.
        send(signal.SIGKILL)
        process.wait()


@contextmanager
def _ended_by(*numbers: signal.Signals) -> Iterator[None]:
    """Treat other requests to end like Ctrl-C, so that closing a terminal also ends the tests."""

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    # What is already ignored stays so, as with nohup.
    handled = [number for number in numbers if signal.getsignal(number) is signal.SIG_DFL]
    for number in handled:
        signal.signal(number, interrupt)
    try:
        yield
    finally:
        for number in handled:
            signal.signal(number, signal.SIG_DFL)
