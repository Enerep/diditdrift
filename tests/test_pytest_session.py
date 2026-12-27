"""How a test session is judged and ended, without pytest (M4).

Synthetic events stand for what pytest does, including what a real one hardly ever does. The
sessions in test_live_pytest.py use the real adapter. Run both with the rest of the suite from the
repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

from diditdrift import pytest_session
from diditdrift.comparator import (
    SESSION_REASONS,
    GapReason,
    Outcome,
    SourceLocation,
    SuiteRun,
    find_unusable_reason,
)
from diditdrift.files import open_project
from diditdrift.pytest_session import run_suite
from diditdrift.store import open_state
from support import REPOSITORY, Clock, Sandbox, run, run_code, sandbox

SECRET = b"synthetic comparison secret 0001"
OTHER_SECRET = b"synthetic comparison secret 0002"

START = ("configured", "root", "cpython 3.14.0", "9.0.0", "settings")
PLACE = ("tests/test_a.py", 3)

PASSED = ("passed", False)
FAILED = ("failed", False)
SKIPPED = ("skipped", False)
XFAILED = ("skipped", True)
XPASSED = ("passed", True)


def phases(test: str, *results: tuple[str, bool]) -> list[tuple]:
    """Give the events of one test, from its setup to its teardown."""
    names = ("setup", "teardown") if len(results) == 2 else ("setup", "call", "teardown")
    return [("phase", test, name, *result) for name, result in zip(names, results, strict=True)]


def whole(*tests: list[tuple], exit_code: int = 0) -> list[tuple]:
    """Give the events of a session in which every given test was collected at first."""
    names = [test[0][1] for test in tests]
    collected = [("test", name, *PLACE) for name in names]
    return [START, *collected, *(event for test in tests for event in test), finished(exit_code)]


def finished(exit_code: int) -> tuple[str, int]:
    return ("finished", exit_code)


GOOD = phases("a", PASSED, PASSED, PASSED)


def judge(events: list, exit_code: int | None = None, secret: bytes = SECRET) -> SuiteRun:
    """Judge a session without any process. It ends with the exit code that it has announced."""
    if exit_code is None:
        exit_code = events[-1][1] if events[-1][0] == "finished" else 0

    def follow(_: object, session: object) -> int:
        for event in events:
            session.add(event if isinstance(event, bytes) else json.dumps(event).encode())
        return exit_code

    with mock.patch.object(pytest_session, "_follow", follow):
        return run_suite(None, secret)


class SessionTestCase(unittest.TestCase):
    def assert_unusable(self, run: SuiteRun, reason: GapReason) -> None:
        self.assertIs(run.incomplete_reason, reason)
        self.assertEqual(run.tests, (), "no part of an unusable run is kept")


class JudgementTests(SessionTestCase):
    def test_each_test_gets_its_most_telling_outcome(self) -> None:
        cases = (
            # name, results of setup, call and teardown, expected outcome
            ("an ordinary pass", (PASSED, PASSED, PASSED), Outcome.PASSED),
            ("a failure", (PASSED, FAILED, PASSED), Outcome.FAILED),
            ("an error in the setup", (FAILED, PASSED), Outcome.FAILED),
            ("an error after a pass", (PASSED, PASSED, FAILED), Outcome.FAILED),
            ("an error after a skip", (PASSED, SKIPPED, FAILED), Outcome.FAILED),
            ("a skip by a mark", (SKIPPED, PASSED), Outcome.SKIPPED),
            ("a skip in the test", (PASSED, SKIPPED, PASSED), Outcome.SKIPPED),
            ("a skip in the teardown", (PASSED, PASSED, SKIPPED), Outcome.SKIPPED),
            ("an expected failure", (PASSED, XFAILED, PASSED), Outcome.XFAILED),
            ("an expected failure that is not run", (XFAILED, PASSED), Outcome.XFAILED),
            ("an unexpected pass", (PASSED, XPASSED, PASSED), Outcome.XPASSED),
            ("an error after an unexpected pass", (PASSED, XPASSED, FAILED), Outcome.FAILED),
            ("an error after an expected failure", (PASSED, XFAILED, FAILED), Outcome.FAILED),
            ("a skip after an unexpected pass", (PASSED, XPASSED, SKIPPED), Outcome.SKIPPED),
            ("an expected error after the pass", (PASSED, XPASSED, XFAILED), Outcome.XFAILED),
        )
        for name, results, outcome in cases:
            with self.subTest(name):
                exit_code = 1 if outcome is Outcome.FAILED else 0
                run = judge(whole(phases("a", *results), exit_code=exit_code))
                self.assertIsNone(run.incomplete_reason)
                self.assertEqual([test.outcome for test in run.tests], [outcome])
                self.assertEqual(run.tests[0].location, SourceLocation(*PLACE))

    def test_a_subtest_counts_towards_its_test(self) -> None:
        cases = (
            # Results of the subtests in a passing call, as pytest 9 reports them.
            ((PASSED, PASSED), Outcome.PASSED),
            ((PASSED, FAILED, PASSED), Outcome.FAILED),
            ((SKIPPED, PASSED), Outcome.SKIPPED),
            ((XFAILED, SKIPPED), Outcome.XFAILED),
            ((XFAILED, FAILED), Outcome.FAILED),
        )
        setup, call, teardown = GOOD
        for results, outcome in cases:
            with self.subTest(results):
                subtests = [("phase", "a", "subtest", *result) for result in results]
                exit_code = 1 if outcome is Outcome.FAILED else 0
                run = judge(whole([setup, *subtests, call, teardown], exit_code=exit_code))
                self.assertEqual([test.outcome for test in run.tests], [outcome])

    def test_only_a_whole_and_consistent_session_counts(self) -> None:
        setup, call, teardown = GOOD
        failing = phases("a", PASSED, FAILED, PASSED)
        skipped = ("phase", "a", "setup", *SKIPPED)
        rerun = ("phase", "a", "call", "rerun", False)
        contradiction = ("phase", "a", "call", "failed", True)
        late = ("phase", "a", "subtest", *PASSED)
        collected = [("test", name, *PLACE) for name in ("a", "b")]
        interrupted = GapReason.INTERRUPTED
        conflicting = GapReason.CONFLICTING_RESULTS
        failed = GapReason.PYTEST_ERROR
        cases = (
            # name, events, exit code of the process, reason
            ("nothing at all", [], 0, failed),
            ("a crash by a signal", whole(GOOD), -9, failed),
            ("a crash at the start", [], 1, failed),
            ("no settings", whole(GOOD)[1:], 0, failed),
            ("no final event", whole(GOOD)[:-1], 0, failed),
            ("a crash after the final event", whole(GOOD), 139, failed),
            ("a final event with another exit code", whole(GOOD, exit_code=1), 0, failed),
            ("an internal error", [START, finished(3)], 3, failed),
            ("a wrong use of pytest", [START, finished(4)], 4, failed),
            ("an unknown exit code", whole(GOOD, exit_code=6), 6, failed),
            ("an interrupted session", whole(GOOD, exit_code=2), 2, interrupted),
            ("a test that never ran", [START, *collected, *GOOD, finished(0)], 0, interrupted),
            ("a test without teardown", whole([setup, call]), 0, interrupted),
            ("a test without call", whole([setup, teardown]), 0, conflicting),
            ("a call without setup", whole([call, teardown]), 0, conflicting),
            ("a call after a skipped setup", whole([skipped, call, teardown]), 0, conflicting),
            ("a second call", whole([setup, call, call, teardown]), 0, conflicting),
            ("a second run of a test", whole([*GOOD, *GOOD]), 0, conflicting),
            ("an unknown phase", whole([setup, ("phase", "a", "???", *PASSED)]), 0, conflicting),
            ("a phase of an unknown test", [START, *GOOD, finished(0)], 0, conflicting),
            ("a failure with a clean exit", whole(failing), 0, conflicting),
            ("a clean run with a failing exit", whole(GOOD, exit_code=1), 1, conflicting),
            ("tests in an empty session", whole(GOOD, exit_code=5), 5, conflicting),
            ("a rerun", whole([setup, rerun]), 0, GapReason.UNSUPPORTED_RUN),
            ("a contradiction", whole([setup, contradiction]), 1, GapReason.UNSUPPORTED_RUN),
            ("a subtest after the end", whole([*GOOD, late]), 0, conflicting),
            ("text that is not JSON", [START, b"canary"], 0, conflicting),
            ("deeply nested JSON", [START, b"[" * 60_000], 0, conflicting),
            ("text that is not UTF-8", [START, b'["\xff"]'], 0, conflicting),
            ("an unknown event", [START, ("canary",)], 0, conflicting),
            ("an event of another type", [START, {"canary": 1}], 0, conflicting),
            ("an absolute place", [START, ("test", "a", "/etc/hosts", 1)], 0, conflicting),
            ("a place outside", [START, ("test", "a", "../test_a.py", 1)], 0, conflicting),
            ("text as a line number", [START, ("test", "a", "test_a.py", "1")], 0, conflicting),
            ("a line before the first", [START, ("test", "a", "test_a.py", 0)], 0, conflicting),
            ("a repeated ID", [START, *collected, collected[0]], 0, GapReason.DUPLICATE_TEST_IDS),
        )
        for name, events, exit_code, reason in cases:
            with self.subTest(name):
                run = judge(events, exit_code)
                self.assert_unusable(run, reason)
                # Other settings can be the cause of a problem, so they are kept if possible.
                self.assertEqual(run.configuration is None, START not in events)

    def test_a_session_without_tests_is_empty_and_not_clean(self) -> None:
        for exit_code in (5, 0):  # A plugin can turn the first into the second.
            with self.subTest(exit_code=exit_code):
                run = judge([START, finished(exit_code)])
                self.assertIs(find_unusable_reason(run), GapReason.EMPTY_RUN)

    def test_the_adapter_only_refuses_for_known_reasons(self) -> None:
        source = Path(pytest_session._ADAPTER).read_text()
        reasons = re.findall(r'send\("refused", "(\w+)"\)', source)
        self.assertEqual(len(reasons), source.count('"refused"'))
        for reason in reasons:
            with self.subTest(reason):
                self.assertIn(GapReason(reason), SESSION_REASONS)
                self.assert_unusable(judge([START, ("refused", reason)]), GapReason(reason))

    def test_the_number_of_tests_is_limited(self) -> None:
        tests = [phases(name, PASSED, PASSED, PASSED) for name in "abc"]
        with mock.patch.object(pytest_session, "MAX_TESTS", 3):
            self.assertEqual(len(judge(whole(*tests)).tests), 3)
        with mock.patch.object(pytest_session, "MAX_TESTS", 2):
            self.assert_unusable(judge(whole(*tests)), GapReason.TOO_MANY_TESTS)

    def test_what_is_kept_only_matches_under_the_same_secret(self) -> None:
        events = whole(GOOD, phases("b", PASSED, PASSED, PASSED))
        first, again, other = judge(events), judge(events), judge(events, secret=OTHER_SECRET)
        self.assertEqual(first, again)

        def fingerprints(run: SuiteRun) -> set[str]:
            settings = run.configuration
            return {settings.root, settings.settings_fingerprint, *(t.test_id for t in run.tests)}

        self.assertEqual(len(fingerprints(first) | fingerprints(other)), 8, "all of them differ")
        for value in fingerprints(first):
            self.assertRegex(value, "^[0-9a-f]{64}$")


# Sends the planned events, runs the code after them and exits with the code that it has announced.
STAND_IN = """
import json, os, signal, subprocess, sys, time
signal.signal(signal.SIGINT, signal.default_int_handler)  # As the adapter does.
channel = int(sys.argv[1])
events, code = json.load(open({plan!r}))
for event in events:
    os.write(channel, json.dumps(event).encode() + b"\\n")
exec(code)
sys.exit(events[-1][1] if events[-1][0] == "finished" else 0)
"""

# Runs the command line like __main__.py does, with the adapter in argv[1].
RUN_WITH_ADAPTER = """
import signal, sys
from diditdrift import cli, pytest_session
pytest_session._ADAPTER = sys.argv.pop(1)
signal.signal(signal.SIGINT, signal.default_int_handler)  # A shell may have it ignored.
signal.signal(signal.SIGHUP, signal.SIG_DFL)
sys.exit(cli.main())
"""

# Starts a program in the background, notes both processes and then waits for a long time.
HANG = """
child = subprocess.Popen(["sleep", "60"])
with open("partial", "w") as file:
    file.write(f"{os.getpid()} {child.pid}")
os.rename("partial", "ready")
time.sleep(60)
"""


@contextmanager
def stand_in(box: Sandbox, events: list, code: str = "") -> Iterator[str]:
    """Replace the adapter by a script that sends these events and then runs this code."""
    script, plan = box.home.parent / "stand_in.py", box.home.parent / "plan.json"
    plan.write_text(json.dumps([events, code]))
    script.write_text(STAND_IN.format(plan=str(plan)))
    with mock.patch.object(pytest_session, "_ADAPTER", str(script)):
        yield str(script)


def observe(events: list, code: str = "") -> SuiteRun:
    with sandbox() as box, stand_in(box, events, code), open_project(str(box.project)) as project:
        return run_suite(project, SECRET)


def read_processes(box: Sandbox) -> list[int]:
    """Wait until a stand-in has noted its processes."""
    path = box.project / "ready"
    deadline = time.monotonic() + 30
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return [int(number) for number in path.read_text().split()]


def is_running(process: int) -> bool:
    """Tell whether a process still does anything. One that waits for its parent does not."""
    command = ["ps", "-o", "stat=", "-p", str(process)]
    state = subprocess.run(command, capture_output=True, text=True).stdout
    return state.strip()[:1] not in ("", "Z")


class ProcessTests(SessionTestCase):
    def assert_gone(self, processes: list[int]) -> None:
        deadline = time.monotonic() + 10
        while any(map(is_running, processes)) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse([process for process in processes if is_running(process)])

    def test_events_arrive_whole_however_they_are_split(self) -> None:
        tests = [phases(f"{number:05}", PASSED, PASSED, PASSED) for number in range(2000)]
        many = observe(whole(*tests))
        self.assertEqual(len(many.tests), 2000)
        slowly = "\n".join(
            f"os.write(channel, {part!r}); time.sleep(0.02)"
            for part in (b'["finis', b'hed", 0', b"]", b"\n")
        )
        self.assertIsNone(observe(whole(GOOD)[:-1], slowly).incomplete_reason)
        # The last event may be the only sign of a problem, so its line has to be complete.
        cut_off = "os.write(channel, b'[\"finished\", 0]')"
        self.assert_unusable(observe(whole(GOOD)[:-1], cut_off), GapReason.PYTEST_ERROR)

    def test_an_endless_event_is_not_collected(self) -> None:
        endless = "for _ in range(100): os.write(channel, b'x' * 60_000)"
        self.assert_unusable(observe([START], endless), GapReason.CONFLICTING_RESULTS)

    def test_the_last_events_count_even_if_the_process_has_ended(self) -> None:
        add = pytest_session._Session.add

        def add_slowly(session: object, line: bytes) -> None:
            add(session, line)
            if b"configured" in line:
                time.sleep(0.3)  # Meanwhile, the process sends everything else and ends.

        with mock.patch.object(pytest_session._Session, "add", add_slowly):
            rest = "".join(json.dumps(event) + "\n" for event in whole(GOOD)[1:])
            run = observe([START], f"time.sleep(0.05); os.write(channel, {rest.encode()!r})")
        self.assertIsNone(run.incomplete_reason)

    def test_a_group_that_has_just_ended_is_no_problem(self) -> None:
        for error in (ProcessLookupError, PermissionError):  # macOS has both for it.
            with self.subTest(error), mock.patch.object(os, "killpg", side_effect=error):
                self.assertIsNone(observe(whole(GOOD)).incomplete_reason)

    def test_a_crash_is_not_a_result(self) -> None:
        for code in ("os._exit(1)", "os.kill(os.getpid(), signal.SIGKILL)"):
            with self.subTest(code):
                self.assert_unusable(observe(whole(GOOD), code), GapReason.PYTEST_ERROR)

    def test_a_session_that_hangs_is_ended_with_everything_it_started(self) -> None:
        ignoring = "signal.signal(signal.SIGINT, signal.SIG_IGN)\n" + HANG
        for name, code in (("a hanging test", HANG), ("one that ignores Ctrl-C", ignoring)):
            with self.subTest(name), sandbox() as box, stand_in(box, whole(GOOD)[:-1], code):
                with (
                    open_project(str(box.project)) as project,
                    mock.patch.object(pytest_session, "time", Clock(box)),
                    mock.patch.object(pytest_session, "_GRACE_PERIOD", 0.2),
                ):
                    self.assert_unusable(run_suite(project, SECRET), GapReason.TIMED_OUT)
                self.assert_gone(read_processes(box))

    def test_a_session_that_never_exits_is_not_complete(self) -> None:
        with mock.patch.object(pytest_session, "TIME_LIMIT", 1):
            run = observe(whole(GOOD), "os.close(channel); time.sleep(60)")
        self.assert_unusable(run, GapReason.TIMED_OUT)

    def test_fixtures_can_clean_up_before_the_end(self) -> None:
        code = """
try:
    open("ready", "w").close()
    time.sleep(60)
finally:
    time.sleep(0.2)
    open("cleaned", "w").close()
"""
        with sandbox() as box, stand_in(box, [START], code):
            with (
                open_project(str(box.project)) as project,
                mock.patch.object(pytest_session, "time", Clock(box)),
            ):
                self.assert_unusable(run_suite(project, SECRET), GapReason.TIMED_OUT)
            self.assertTrue((box.project / "cleaned").exists())

    def test_the_bytecode_of_a_session_is_private_and_goes_with_it(self) -> None:
        code = """
place = os.environ["PYTHONPYCACHEPREFIX"]
os.makedirs(os.path.join(place, "some", "package"))
open(os.path.join(place, "some", "package", "module.pyc"), "w").close()
with open("place", "w") as file:
    print(os.path.dirname(place), oct(os.stat(place).st_mode & 0o777), file=file)
"""
        for name, ending, reason in (
            ("a whole session", "", None),
            ("a crash", "os.kill(os.getpid(), signal.SIGKILL)", GapReason.PYTEST_ERROR),
            ("a test that hangs", HANG, GapReason.TIMED_OUT),
        ):
            with self.subTest(name), sandbox() as box, stand_in(box, whole(GOOD), code + ending):
                chosen = box.home.parent / "chosen"
                with (
                    open_project(str(box.project)) as project,
                    mock.patch.object(tempfile, "tempdir", str(box.other)),
                    mock.patch.object(pytest_session, "time", Clock(box)),
                    mock.patch.object(pytest_session, "_GRACE_PERIOD", 0.2),
                    mock.patch.dict(os.environ, PYTHONPYCACHEPREFIX=str(chosen)),
                ):
                    self.assertIs(run_suite(project, SECRET).incomplete_reason, reason)
                    self.assertEqual(os.environ["PYTHONPYCACHEPREFIX"], str(chosen))
                seen = (box.project / "place").read_text().rstrip("\n").rsplit(" ", 1)
                self.assertEqual(seen, [str(box.other), "0o700"])
                self.assertEqual(os.listdir(box.other), [])
                self.assertFalse(chosen.exists())

    def test_a_process_left_behind_neither_blocks_nor_survives(self) -> None:
        # A fork keeps the pipe open, so the end of the session is not the end of the pipe.
        code = """
child = os.fork()
if not child:
    time.sleep(60)
with open("ready", "w") as file:
    file.write(str(child))
"""
        started = time.monotonic()
        with sandbox() as box, stand_in(box, whole(GOOD), code):
            with open_project(str(box.project)) as project:
                run = run_suite(project, SECRET)
            self.assertEqual(len(run.tests), 1)
            self.assert_gone(read_processes(box))
        self.assertLess(time.monotonic() - started, 50)

    def test_an_unusable_session_is_not_waited_for(self) -> None:
        started = time.monotonic()
        run = observe([START, ("refused", "filtered_run")], "time.sleep(60)")
        self.assert_unusable(run, GapReason.FILTERED_RUN)
        self.assertLess(time.monotonic() - started, 50)

    def test_every_request_to_end_also_ends_the_tests(self) -> None:
        """Ctrl-C, a closed terminal and a kill all give a result, which is never a clean one."""
        with ExitStack() as cleanup:
            running = []
            for number in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
                box = cleanup.enter_context(sandbox())
                with stand_in(box, whole(GOOD)[:-1], HANG) as adapter:
                    command = [sys.executable, "-B", "-c", RUN_WITH_ADAPTER, adapter]
                    process = subprocess.Popen(
                        [*command, "before", "--pytest"],
                        cwd=box.project,
                        env={
                            **os.environ,
                            "PYTHONPATH": str(REPOSITORY),
                            "TMPDIR": str(box.other),
                        },
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                cleanup.callback(process.kill)
                running.append((number, box, process))
            for number, box, process in running:
                with self.subTest(number.name):
                    processes = read_processes(box)
                    process.send_signal(number)
                    output, errors = process.communicate(timeout=30)
                    self.assertEqual((process.returncode, output), (2, ""))
                    self.assertIn("NOT SAVED  stopped before the end\n", errors)
                    self.assert_gone(processes)
                    self.assertEqual(box.files(), {"diditdrift"})
                    self.assertEqual(os.listdir(box.other), [], "no bytecode is left")

    def test_signals_are_handled_as_before_afterwards(self) -> None:
        for handler in (signal.SIG_DFL, signal.SIG_IGN):
            original = signal.signal(signal.SIGHUP, handler)
            try:
                judge(whole(GOOD))
                self.assertIs(signal.getsignal(signal.SIGHUP), handler)
            finally:
                signal.signal(signal.SIGHUP, original)

    def test_the_child_gets_no_secret_and_only_one_extra_handle(self) -> None:
        """It also has no terminal, because only the leader of a session could get one."""
        code = """
handles = []
for handle in range(3, 200):
    try:
        os.fstat(handle)
        handles.append(handle)
    except OSError:
        pass
with open("seen", "w") as file:
    is_leader = os.getsid(0) == os.getpid()
    json.dump([handles == [channel], is_leader, sys.argv, dict(os.environ)], file)
"""
        with sandbox() as box, stand_in(box, whole(GOOD), code):
            with open_project(str(box.project)) as project, open_state(project, create=True):
                run_suite(project, SECRET)
            seen = (box.project / "seen").read_text()
        self.assertEqual(json.loads(seen)[:2], [True, True], seen)
        self.assertNotIn(SECRET.decode(), seen)
        self.assertNotIn(SECRET.hex(), seen)

    def test_an_environment_without_pytest_is_named(self) -> None:
        """This runs the real adapter. A module that cannot be loaded hides any pytest there is."""
        with sandbox() as box:
            (box.other / "pytest.py").write_text("raise ImportError('canary')")
            search = os.pathsep.join((str(REPOSITORY), str(box.other)))
            result = run(box.project, "before", "--pytest", PYTHONPATH=search)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertTrue(result.stderr.startswith("  NOT SAVED  no pytest next to diditdrift\n"))
        self.assertNotIn("canary", result.stderr)

    def test_no_handle_is_left_open(self) -> None:
        def count() -> int:
            return len(os.listdir("/dev/fd"))

        original = count()
        observe(whole(GOOD))
        observe([START, ("refused", "filtered_run")])
        with mock.patch.object(sys, "executable", "/nonexistent/python"):
            self.assert_unusable(observe([START]), GapReason.PYTEST_ERROR)
        with mock.patch.object(pytest_session, "TemporaryDirectory", side_effect=OSError):
            self.assert_unusable(observe([START]), GapReason.PYTEST_ERROR)
        self.assertEqual(count(), original)

    def test_the_child_cannot_write_into_the_output(self) -> None:
        code = "print('canary', flush=True); print('canary', file=sys.stderr, flush=True)"
        commands = (
            (("before", "--pytest"), "1 passing test"),
            (("after", "--pytest", "--json"), '"passed": 1'),
        )
        with sandbox() as box, stand_in(box, whole(GOOD), code) as adapter:
            for command, says in commands:
                with self.subTest(command):
                    result = run_code(RUN_WITH_ADAPTER, box.project, adapter, *command)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertIn(says, result.stdout)
                    self.assertNotIn("canary", result.stdout)
