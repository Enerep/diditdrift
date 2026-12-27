"""The commands as a user runs them, in disposable projects with isolated state (M3).

Test sessions are synthetic here. The real ones are in test_live_pytest.py. Run with the rest of
the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import errno
import fcntl
import io
import json
import os
import pty
import re
import signal
import struct
import subprocess
import sys
import termios
import unittest
from collections.abc import Callable, Iterator
from contextlib import (
    AbstractContextManager,
    chdir,
    contextmanager,
    redirect_stderr,
    redirect_stdout,
)
from pathlib import Path
from unittest import mock

from diditdrift import __version__, cli, pytest_session
from diditdrift.checks import Comparison, compare_nothing
from diditdrift.comparator import (
    GapReason,
    ObservedTest,
    Outcome,
    RunConfiguration,
    SourceLocation,
    SuiteRun,
)
from diditdrift.files import Project, open_project
from diditdrift.json_report import render_json
from diditdrift.store import open_state
from support import REPOSITORY, Sandbox, call, run, run_code, sandbox

PRICES = b"tax: 5\n"
ORDERS = b"id,total\nA,12.00\nB,17.00\n"
SELECT_BOTH = ("--keep", "config/pricing.json", "--csv", "data/orders.csv", "--key", "id")

SETTINGS = RunConfiguration("a" * 64, "cpython 3.14.0", "9.0.0", "b" * 64, "1")
ONE_PASSES = SuiteRun(
    (ObservedTest("c" * 64, Outcome.PASSED, SourceLocation("tests/test_a.py", 3)),), SETTINGS, None
)


@contextmanager
def shop() -> Iterator[Sandbox]:
    """A project with a price list and the orders from docs/mvp.md."""
    with sandbox() as box:
        (box.project / "config").mkdir()
        (box.project / "data").mkdir()
        (box.project / "config/pricing.json").write_bytes(PRICES)
        (box.project / "data/orders.csv").write_bytes(ORDERS)
        yield box


def fake_session(run: SuiteRun = ONE_PASSES) -> AbstractContextManager[mock.Mock]:
    """Replace every test session of this process by one result."""
    return mock.patch.object(pytest_session, "run_suite", return_value=run)


class CommandTestCase(unittest.TestCase):
    maxDiff = None

    def assert_run(
        self, project: Path, *arguments: str, code: int, says: str = "", **environment: str
    ) -> str:
        """Run a command for real. Its output goes to one stream only, depending on the command."""
        result = run(project, *arguments, **environment)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        expects_error = code == 2 and arguments[0] != "after"
        output, other = (
            (result.stderr, result.stdout) if expects_error else (result.stdout, result.stderr)
        )
        self.assertEqual(other, "")
        self.assertIn(says, output)
        return output


class EverydayUseTests(CommandTestCase):
    def test_a_baseline_survives_every_comparison_until_it_is_forgotten(self) -> None:
        with shop() as box:
            orders = box.project / "data/orders.csv"
            self.assert_run(
                box.project,
                "before",
                *SELECT_BOTH,
                code=0,
                says="  Saved    1 file  |  2 rows\n"
                "  Scope    config/pricing.json  |  data/orders.csv\n",
            )
            saved = box.snapshot()

            self.assert_run(box.project, "after", code=0, says="STABLE")
            # Two harmless edits together: another order of the rows and one more column.
            orders.write_bytes(b"shipping,total,id\n2,17.00,B\n2,12.00,A\n")
            self.assert_run(box.project, "after", code=0, says="STABLE")

            orders.write_bytes(b"id,total\nA,12.00\nC,17.00\n")
            broken = self.assert_run(box.project, "after", code=1, says="REGRESSED")
            self.assertIn("2 rows  ->  2 rows", broken)
            self.assertIn("removed row 2  |  added row 2", broken)
            self.assertEqual(self.assert_run(box.project, "after", code=1), broken)

            orders.write_bytes(ORDERS)
            self.assert_run(box.project, "after", code=0, says="STABLE")
            self.assertEqual(box.snapshot(), saved, "a comparison never changes the baseline")

            self.assert_run(box.project, "forget", code=0, says="  Forgot   the baseline")
            self.assertEqual(box.files(), {"diditdrift"})
            self.assert_run(box.project, "forget", code=0, says="  Forgot   nothing")
            self.assert_run(box.project, "after", code=2, says="no baseline for this directory")

    def test_a_second_baseline_is_refused(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", "--keep", "config/pricing.json", code=0)
            saved = box.snapshot()
            (box.project / "config/pricing.json").write_bytes(b"tax: 6\n")

            self.assert_run(
                box.project,
                "before",
                *SELECT_BOTH,
                code=2,
                says="NOT SAVED  this directory already has a baseline",
            )
            self.assertEqual(box.snapshot(), saved)
            with mock.patch.object(cli, "capture_baseline") as capture:
                self.assertEqual(call(box.project, "before", *SELECT_BOTH)[0], 2)
                capture.assert_not_called()  # Nothing is read for a baseline that nobody gets.
            self.assert_run(box.project, "after", code=1, says="content changed")

    def test_json_has_the_same_decision_as_the_terminal(self) -> None:
        def write(path: str, content: bytes) -> Callable[[Path], object]:
            return lambda project: (project / path).write_bytes(content)

        edits: tuple[tuple[str, Callable[[Path], object], int], ...] = (
            ("nothing", lambda project: None, 0),
            ("a changed value", write("data/orders.csv", b"id,total\nA,12.00\nB,17\n"), 1),
            ("a deleted file", lambda project: (project / "config/pricing.json").unlink(), 1),
            ("a repeated ID", write("data/orders.csv", b"id,total\nA,12.00\nA,17.00\n"), 2),
        )
        for name, edit, code in edits:
            with self.subTest(name), shop() as box:
                self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
                edit(box.project)
                page = self.assert_run(box.project, "after", code=code)
                text = self.assert_run(box.project, "after", "--json", code=code)
                document = json.loads(text)
                self.assertEqual(document["exit_code"], code)
                self.assertEqual(document["verdict"].upper(), page.split()[0])
                self.assertEqual(self.assert_run(box.project, "after", "--json", code=code), text)

    def test_incomplete_evidence_does_not_hide_a_broken_rule(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            (box.project / "config/pricing.json").write_bytes(b"tax: 6\n")
            (box.project / "data/orders.csv").write_bytes(b"id,total\nA,1\nA,2\n")

            page = self.assert_run(box.project, "after", code=2, says="INCOMPLETE")
            self.assertIn("1 unknown  |  1 broken", page)
            self.assertIn("BROKEN     content changed  |  config/pricing.json", page)
            document = json.loads(self.assert_run(box.project, "after", "--json", code=2))
            self.assertEqual([check["id"] for check in document["checks"]], ["file-1", "csv-1"])
            self.assertEqual([entry["rule"] for entry in document["findings"]], ["file.changed"])
            self.assertEqual([entry["reason"] for entry in document["gaps"]], ["duplicate_keys"])

    def test_uncommitted_work_is_part_of_the_baseline(self) -> None:
        with shop() as box:
            draft = box.project / "config/draft.json"
            draft.write_bytes(b"never committed")
            self.assert_run(box.project, "before", "--keep", "config/draft.json", code=0)
            self.assert_run(box.project, "after", code=0, says="STABLE")
            draft.unlink()
            page = self.assert_run(box.project, "after", code=1, says="1 file  ->  0 files")
            self.assertIn("BROKEN     file missing  |  config/draft.json", page)

    def test_projects_do_not_share_anything(self) -> None:
        with shop() as box:
            (box.other / "notes").write_bytes(b"other")
            self.assert_run(box.project, "before", "--keep", "config/pricing.json", code=0)
            self.assert_run(box.other, "after", code=2, says="no baseline")
            self.assert_run(box.other, "before", "--keep", "notes", code=0)

            self.assert_run(box.project, "forget", code=0, says="the baseline")
            self.assert_run(box.other, "after", code=0, says="STABLE")
            # A directory below a project is a project of its own.
            self.assert_run(box.project / "config", "after", code=2, says="no baseline")

    def test_repeated_paths_are_one_check(self) -> None:
        with shop() as box:
            path = "config/pricing.json"
            paths = ("--keep", path, "--keep", f"./{path}", "--keep", "config//pricing.json")
            says = f"  Saved    1 file  |  2 rows\n  Scope    {path}  |  data/orders.csv\n"
            self.assert_run(box.project, "before", *paths, *SELECT_BOTH[2:], code=0, says=says)
            self.assert_run(box.project, "forget", code=0)
            # Both promises about one path can hold independently of each other.
            table = "data/orders.csv"
            says = f"  Saved    1 file  |  2 rows\n  Scope    {table}\n"
            self.assert_run(
                box.project, "before", "--keep", table, *SELECT_BOTH[2:], code=0, says=says
            )
            (box.project / "data/orders.csv").write_bytes(b'"id","total"\nA,12.00\nB,17.00\n')
            page = self.assert_run(box.project, "after", code=1, says="1 broken")
            self.assertIn("original records unchanged  |  data/orders.csv", page)

    def test_help_and_version(self) -> None:
        with sandbox() as box:
            version = run(box.project, "--version")
            self.assertEqual((version.returncode, version.stderr), (0, ""))
            self.assertEqual(version.stdout, f"diditdrift {__version__}\n")
            for arguments in (("--help",), ("before", "-h"), ("after", "-h"), ("forget", "-h")):
                with self.subTest(arguments):
                    result = run(box.project, *arguments, FORCE_COLOR="1")
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    command = "diditdrift" if len(arguments) == 1 else f"diditdrift {arguments[0]}"
                    self.assertTrue(result.stdout.startswith(f"usage: {command} "), result.stdout)
                    self.assertTrue(result.stdout.isascii() and "\x1b" not in result.stdout)
            self.assertFalse(box.home.exists(), "asking for help creates nothing")


class ConsentTests(CommandTestCase):
    """Only --pytest on both commands runs the tests of a project."""

    def test_a_mismatch_stops_before_any_test_runs(self) -> None:
        cases = (
            (("--pytest",), (), "the baseline includes tests", "pytest_required"),
            (SELECT_BOTH, ("--pytest",), "the baseline has no tests", "pytest_not_in_baseline"),
        )
        for scope, flags, message, reason in cases:
            with self.subTest(reason), shop() as box:
                with fake_session():
                    self.assertEqual(call(box.project, "before", *scope)[0], 0)
                saved = box.snapshot()
                with fake_session() as session:
                    code, page, errors = call(box.project, "after", *flags)
                    self.assertEqual((code, errors), (2, ""))
                    self.assertIn(f"  UNKNOWN    {message}\n", page)
                    code, text, errors = call(box.project, "after", "--json", *flags)
                    self.assertEqual((code, errors), (2, ""))
                    self.assertEqual(
                        json.loads(text)["gaps"], [{"check": None, "side": None, "reason": reason}]
                    )
                    session.assert_not_called()
                self.assertEqual(box.snapshot(), saved)
                # The next step in the message is the right one.
                with fake_session():
                    command = re.search(r"diditdrift after( --pytest)?", page)[0].split()[1:]
                    self.assertEqual(call(box.project, *command)[0], 0)

    def test_tests_are_not_run_for_a_baseline_that_cannot_be_saved(self) -> None:
        with shop() as box, fake_session() as session:
            code, _, errors = call(box.project, "before", "--pytest", "--keep", "canary.json")
            self.assertEqual(code, 2)
            self.assertIn("NOT SAVED  no such file  |  canary.json", errors)
            self.assertIn("rerun diditdrift before --pytest.", " ".join(errors.split()))
            session.assert_not_called()
            self.assertEqual(call(box.project, "before", *SELECT_BOTH)[0], 0)
            code, _, errors = call(box.project, "before", "--pytest")
            self.assertEqual(code, 2)
            self.assertIn("NOT SAVED  this directory already has a baseline", errors)
            session.assert_not_called()

    def test_an_unusable_session_saves_nothing(self) -> None:
        for reason in (GapReason.COLLECTION_ERROR, GapReason.TIMED_OUT, None):
            stopped = SuiteRun((), SETTINGS, reason)
            with self.subTest(reason), shop() as box, fake_session(stopped):
                code, output, errors = call(box.project, "before", "--pytest", *SELECT_BOTH)
                self.assertEqual((code, output), (2, ""))
                self.assertRegex(errors, r"^  NOT SAVED  [^|]+\n  Next ")
                self.assertEqual(box.files(), {"diditdrift"})

    def test_an_input_that_changes_during_the_tests_is_unknown(self) -> None:
        def write_prices(project: Project, _: bytes) -> SuiteRun:
            Path(project.path, "config/pricing.json").write_bytes(os.urandom(8))
            return ONE_PASSES

        path = "config/pricing.json"
        with shop() as box:
            with mock.patch.object(pytest_session, "run_suite", write_prices):
                code, _, errors = call(box.project, "before", "--pytest", *SELECT_BOTH)
                self.assertEqual(code, 2)
                self.assertIn(f"NOT SAVED  changed while the tests ran  |  {path}\n", errors)
                self.assertNotIn("orders.csv", errors, "only the changed input is named")
            (box.project / path).write_bytes(PRICES)
            with fake_session():
                self.assertEqual(call(box.project, "before", "--pytest", *SELECT_BOTH)[0], 0)
            with mock.patch.object(pytest_session, "run_suite", write_prices):
                code, page, _ = call(box.project, "after", "--pytest")
                self.assertEqual(code, 2)
                self.assertIn(f"UNKNOWN    changed while the tests ran  |  {path}\n", page)
                self.assertIn("1 passed  ->  1 passed", page)
                self.assertIn("original records unchanged", page)
            # An edit before the tests is a finding, not a doubt about the run.
            with fake_session():
                code, page, _ = call(box.project, "after", "--pytest")
                self.assertEqual(code, 1)
                self.assertIn(f"BROKEN     content changed  |  {path}\n", page)

    def test_only_a_session_loads_what_can_start_programs(self) -> None:
        with shop() as box:
            for arguments, code in (
                (("before", *SELECT_BOTH), 0),
                (("after",), 0),
                (("after", "--pytest"), 2),
                (("forget",), 0),
                (("--help",), 0),
            ):
                with self.subTest(arguments):
                    result = run_code(LIST_PROGRAM_STARTERS, box.project, *arguments)
                    self.assertEqual((result.returncode, result.stderr), (code, "[]\n"))
            result = run_code(LIST_PROGRAM_STARTERS, box.project, "before", "--pytest")
            self.assertTrue(result.stderr.endswith("['diditdrift.pytest_session', 'subprocess']\n"))


# Runs the command line and lists the modules that can start a program.
LIST_PROGRAM_STARTERS = """
import sys
from diditdrift.cli import main
try:
    sys.exit(main())
finally:
    names = {"diditdrift.pytest_session", "multiprocessing", "subprocess"}
    print(sorted(names & sys.modules.keys()), file=sys.stderr)
"""


class FailureTests(CommandTestCase):
    def test_mistakes_in_the_arguments_are_explained(self) -> None:
        table = ("--csv", "data/orders.csv", "--key", "id")
        relative = "paths must be relative and stay below this directory"
        cases = (
            ((), "required"),
            (("befor",), "invalid choice"),
            (("before",), "select at least one check"),
            (("before", "--keep"), "expected one argument"),
            (("before", "--csv", "a.csv"), "--csv and --key belong together"),
            (("before", "--key", "id"), "--csv and --key belong together"),
            (("before", *table, *table), "only one --csv"),
            (("before", *table, "--key", "total"), "only one --csv"),
            (("before", "--csv", "a.csv", "--key", " "), "--key needs the name of a column"),
            (("before", "--keep", ""), relative),
            (("before", "--keep", "../secret"), relative),
            (("before", "--keep", "config/../../secret"), relative),
            (("before", "--keep", "/etc/hosts"), relative),
            (("before", "--csv", "/etc/hosts", "--key", "id"), relative),
            (("before", "--kee", "a"), "unrecognized arguments"),
            (("before", "--json", *table), "unrecognized arguments"),
            (("after", "extra"), "unrecognized arguments"),
            (("after", "--js"), "unrecognized arguments"),
            (("forget", "--all"), "unrecognized arguments"),
            (("after", "\x1b[31mred"), r"\x1b[31mred"),
        )
        with shop() as box:
            for arguments, message in cases:
                with self.subTest(arguments):
                    code, output, errors = call(box.project, *arguments)
                    self.assertEqual((code, output), (2, ""))
                    self.assertTrue(errors.startswith("  ERROR      "), errors)
                    self.assertIn(message, " ".join(errors.split()))
                    self.assertRegex(errors, r"\n  Next       See diditdrift( \w+)? --help\.\n$")
                    self.assertTrue(errors.isascii() and "\x1b" not in errors)
            self.assertFalse(box.home.exists(), "a mistake touches nothing")

    def test_a_failed_capture_saves_nothing(self) -> None:
        cases = (
            (("--keep", "nope.json"), "no such file  |  nope.json"),
            (("--keep", "config"), "a link, a directory or a special file  |  config"),
            (("--keep", "link.json"), "a link, a directory or a special file  |  link.json"),
            (("--csv", "data/orders.csv", "--key", "ID"), "no key column  |  data/orders.csv"),
            (("--csv", "config/pricing.json", "--key", "id"), "no key column"),
            (("--csv", "broken.csv", "--key", "id"), "not a well-formed CSV  |  broken.csv"),
            # One bad input is enough, and every one of them is named.
            (
                ("--keep", "config/pricing.json", "--keep", "a", "--keep", "b"),
                "  NOT SAVED  no such file  |  a\n             no such file  |  b\n",
            ),
        )
        with shop() as box:
            (box.project / "link.json").symlink_to("config/pricing.json")
            (box.project / "broken.csv").write_bytes(b"id,total\nA\n")
            for arguments, message in cases:
                with self.subTest(arguments):
                    code, output, errors = call(box.project, "before", *arguments)
                    self.assertEqual((code, output), (2, ""))
                    self.assertTrue(errors.startswith("  NOT SAVED  "), errors)
                    self.assertIn(message, errors)
                    self.assertEqual(box.files(), {"diditdrift"})

    def test_errors_of_after_are_one_json_object(self) -> None:
        def damage(box: Sandbox) -> None:
            (box.own() / "baseline").write_bytes(b"canary")

        def replace_project(box: Sandbox) -> None:
            box.project.rename(box.home / "moved")
            box.project.mkdir()

        cases: tuple[tuple[str, Callable[[Sandbox], object], tuple[str, ...]], ...] = (
            ("missing_baseline", lambda box: call(box.project, "forget"), ()),
            ("corrupt_baseline", damage, ()),
            ("replaced_directory", replace_project, ()),
            ("unsafe_state", lambda box: box.own().chmod(0o755), ()),
            ("invalid_usage", lambda box: None, ("--canary",)),
            ("invalid_usage", lambda box: None, ("canary",)),
        )
        for reason, prepare, extra in cases:
            with self.subTest(reason, extra=extra), shop() as box:
                self.assertEqual(call(box.project, "before", *SELECT_BOTH)[0], 0)
                prepare(box)
                result = run(box.project, "after", "--json", *extra)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(call(box.project, "after", "--json", *extra)[1], result.stdout)
                self.assertEqual(
                    json.loads(result.stdout),
                    {
                        "schema_version": 1,
                        "verdict": "incomplete",
                        "exit_code": 2,
                        "checks": [],
                        "findings": [],
                        "gaps": [{"check": None, "side": None, "reason": reason}],
                    },
                )
                self.assertEqual(result.stderr == "", not extra, "only a mistake is explained")
                if not extra:
                    code, page, errors = call(box.project, "after")
                    self.assertEqual((code, errors), (2, ""))
                    self.assertTrue(page.startswith("\n  INCOMPLETE  "))

    def test_an_input_without_permission_is_unknown(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read everything")
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            (box.project / "config/pricing.json").chmod(0)
            page = self.assert_run(box.project, "after", code=2, says="INCOMPLETE")
            self.assertIn("UNKNOWN    could not be read  |  config/pricing.json", page)
            self.assertIn("original records unchanged", page)
            # Without permission, the state cannot be used either.
            box.own().chmod(0)
            self.assert_run(box.project, "after", code=2, says="private state could not be used")
            self.assert_run(box.project, "forget", code=2, says="ERROR      the private state")
            box.own().chmod(0o700)

    def test_another_command_at_the_same_time_is_refused(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            saved = box.snapshot()
            with open_project(str(box.project)) as project, open_state(project):
                for command in (("before", *SELECT_BOTH), ("after",), ("forget",)):
                    with self.subTest(command):
                        self.assert_run(
                            box.project, *command, code=2, says="another command is using"
                        )
            self.assertEqual(box.snapshot(), saved)

    def test_a_deleted_working_directory_is_not_a_clean_result(self) -> None:
        with shop() as box:
            result = run_code(DELETE_THEN_RUN, box.project, "after", "--json")
            self.assertEqual((result.returncode, result.stderr), (2, ""))
            document = json.loads(result.stdout)
            self.assertEqual(document["verdict"], "incomplete")
            self.assertEqual(document["gaps"][0]["reason"], "unavailable_directory")

    def test_an_unexpected_error_is_never_a_verdict(self) -> None:
        def fail(*_: object) -> None:
            raise ValueError("canary")

        with shop() as box:
            call(box.project, "before", *SELECT_BOTH)
            saved = box.snapshot()
            with mock.patch.object(cli, "compare_with_baseline", fail):
                code, page, errors = call(box.project, "after")
                self.assertEqual(code, 2)
                self.assertTrue(page.startswith("\n  INCOMPLETE  "))
                self.assertRegex(errors, r"^diditdrift \S+: ValueError at cli\.py:\d+\n$")
                code, text, errors = call(box.project, "after", "--json")
                self.assertEqual(json.loads(text)["gaps"][0]["reason"], "internal_error")
                self.assertNotIn("canary", page + text + errors)
            self.assertEqual(box.snapshot(), saved)
            call(box.project, "forget")
            with mock.patch.object(cli, "capture_baseline", fail):
                code, output, errors = call(box.project, "before", *SELECT_BOTH)
                self.assertEqual((code, output), (2, ""))
                self.assertIn("NOT SAVED  an error in diditdrift", errors)
                self.assertNotIn("canary", errors)
                self.assertEqual(box.files(), {"diditdrift"})

    def test_an_error_while_showing_a_result_is_never_a_verdict(self) -> None:
        def fail(*_: object) -> None:
            raise ValueError("canary")

        def fail_with_checks(comparison: Comparison) -> str:
            return fail() if comparison.checks else render_json(comparison)

        nothing = render_json(compare_nothing(GapReason.INTERNAL_ERROR))
        with shop() as box:
            for command, renderer, failing, output in (
                (("before", *SELECT_BOTH), "render_saved", fail, ""),
                (("after",), "render_comparison", fail, ""),
                (("after", "--json"), "render_json", fail_with_checks, nothing),
                (("forget",), "render_forgotten", fail, ""),
            ):
                with self.subTest(command), mock.patch.object(cli, renderer, failing):
                    code, shown, errors = call(box.project, *command)
                    self.assertEqual((code, shown), (2, output))
                    self.assertRegex(errors, r"^diditdrift \S+: ValueError at cli\.py:\d+\n$")

    def test_an_interrupt_is_not_a_verdict(self) -> None:
        with shop() as box:
            call(box.project, "before", *SELECT_BOTH)
            saved = box.snapshot()
            for arguments, patch in (
                (("after",), "compare_with_baseline"),
                (("after", "--json"), "compare_with_baseline"),
            ):
                with self.subTest(arguments):
                    child = subprocess.Popen(
                        [sys.executable, "-B", "-c", WAIT_THEN_RUN, patch, *arguments],
                        cwd=box.project,
                        env={**os.environ, "PYTHONPATH": str(REPOSITORY)},
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self.addCleanup(child.kill)
                    self.assertEqual(child.stderr.readline(), "waiting\n")
                    child.send_signal(signal.SIGINT)
                    output, errors = child.communicate(timeout=10)
                    self.assertEqual((child.returncode, errors), (2, ""))
                    self.assertIn("interrupted" if "--json" in arguments else "stopped", output)
            self.assertEqual(box.snapshot(), saved)


# Both run the command line like __main__.py does, after preparing something.
DELETE_THEN_RUN = """
import os, shutil, sys
from diditdrift.cli import main
shutil.rmtree(os.getcwd())
sys.exit(main())
"""
WAIT_THEN_RUN = """
import signal, sys, time
from diditdrift import cli
signal.signal(signal.SIGINT, signal.default_int_handler)  # A shell may have it ignored.
def wait(*_):
    print("waiting", file=sys.stderr, flush=True)
    time.sleep(60)
setattr(cli, sys.argv.pop(1), wait)
sys.exit(cli.main())
"""


class OutputTests(CommandTestCase):
    def run_on_terminal(
        self, project: Path, *arguments: str, columns: int = 80, **environment: str
    ) -> tuple[int, str]:
        """Run a command on a real pseudo-terminal of a given width."""
        terminal, child_side = pty.openpty()
        fcntl.ioctl(child_side, termios.TIOCSWINSZ, struct.pack("4H", 24, columns, 0, 0))
        settings = {"TERM": "xterm-256color", "PYTHONUTF8": "1", "PYTHONPATH": str(REPOSITORY)}
        inherited = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "NO_COLOR")}
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "diditdrift", *arguments],
            cwd=project,
            env={**inherited, **settings, **environment},
            stdin=child_side,
            stdout=child_side,
            stderr=child_side,
        ) as child:
            os.close(child_side)
            chunks = []
            try:
                while chunk := os.read(terminal, 4096):
                    chunks.append(chunk)
            except OSError:  # Linux reports the end of a terminal as an error.
                pass
            finally:
                os.close(terminal)
        return child.returncode, b"".join(chunks).decode().replace("\r\n", "\n")

    def test_a_terminal_gets_color_and_a_pipe_does_not(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            (box.project / "config/pricing.json").unlink()
            piped = self.assert_run(box.project, "after", code=1)
            self.assertTrue(piped.isascii() and "\x1b" not in piped)

            code, colored = self.run_on_terminal(box.project, "after")
            self.assertEqual(code, 1)
            self.assertIn("  \x1b[1;31mREGRESSED\x1b[0m", colored)
            self.assertIn("1 file  \u2192  0 files", colored)
            plain_words = re.sub(r"\x1b\[[0-9;]*m", "", colored)
            self.assertEqual(plain_words.replace("\u2192", "->").replace("\u00b7", "|"), piped)

            for environment, unicode in (
                ({"NO_COLOR": "1"}, True),
                ({"NO_COLOR": ""}, True),  # An empty value does not count.
                ({"TERM": "dumb"}, False),
                ({"TERM": ""}, False),
                ({"PYTHONUTF8": "0", "PYTHONIOENCODING": "latin-1"}, False),
            ):
                with self.subTest(environment):
                    code, text = self.run_on_terminal(box.project, "after", **environment)
                    self.assertEqual(code, 1, text)
                    self.assertIn("REGRESSED", text)
                    has_color = "TERM" not in environment and environment.get("NO_COLOR") != "1"
                    self.assertEqual("\x1b[" in text, has_color)
                    self.assertEqual("\u2192" in text, unicode)
                    self.assertTrue(unicode or text.isascii())

    def test_only_a_terminal_hears_that_the_tests_are_running(self) -> None:
        # With or without pytest, there is no test to run here.
        with shop() as box:
            note = "  Running the tests ..."
            cases = (({}, True), ({"NO_COLOR": "1"}, True), ({"TERM": ""}, False))
            for environment, shown in cases:
                with self.subTest(environment):
                    code, text = self.run_on_terminal(
                        box.project, "before", "--pytest", **environment
                    )
                    self.assertEqual(code, 2)
                    self.assertEqual(text.startswith(f"{note}\r\x1b[K  "), shown, repr(text))
                    self.assertIn("NOT SAVED", text)
                    self.assertEqual(note in text, shown)
            result = run(box.project, "before", "--pytest")
            self.assertNotIn(note, result.stderr + result.stdout)
            code, text = self.run_on_terminal(box.project, "before", *SELECT_BOTH)
            self.assertEqual(code, 0)
            self.assertNotIn(note, text, "nothing runs without --pytest")

    def test_the_page_follows_the_width_of_the_terminal(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            (box.project / "data/orders.csv").write_bytes(b"id,total\nC,1\nD,2\nE,3\n")
            for columns in (30, 48, 80):
                with self.subTest(columns=columns):
                    code, text = self.run_on_terminal(
                        box.project, "after", columns=columns, NO_COLOR="1"
                    )
                    self.assertEqual(code, 1)
                    self.assertTrue(text.startswith("\n  REGRESSED"))
                    self.assertLessEqual(max(map(len, text.splitlines())), columns)
                    self.assertIn("removed rows 1-2", text)
            # A chosen width also works without a terminal. Nonsense falls back to 80.
            widths = (("40", 40), ("0", 80), ("wide", 80), ("999", 100), ("9" * 5000, 80))
            for chosen, columns in widths:
                with self.subTest(COLUMNS=chosen[:5]):
                    text = self.assert_run(box.project, "after", code=1, COLUMNS=chosen)
                    self.assertLessEqual(max(map(len, text.splitlines())), columns)
                    self.assertEqual("\n  Files\n" in text, columns == 40)
                    text = self.assert_run(
                        box.project, "forget", *["word"] * 50, code=2, COLUMNS=chosen
                    )
                    longest = max(map(len, text.splitlines()))
                    self.assertTrue(columns - len(" word") < longest <= columns, text)

    def test_a_reader_that_stops_early_does_not_change_the_result(self) -> None:
        with shop() as box:
            self.assert_run(box.project, "before", *SELECT_BOTH, code=0)
            (box.project / "config/pricing.json").unlink()
            for arguments, code in ((("after",), 1), (("after", "--json"), 1), (("forget",), 0)):
                with self.subTest(arguments):
                    reader, writer = os.pipe()
                    os.close(reader)
                    result = subprocess.run(
                        [sys.executable, "-B", "-m", "diditdrift", *arguments],
                        cwd=box.project,
                        env={**os.environ, "PYTHONPATH": str(REPOSITORY)},
                        stdout=writer,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    os.close(writer)
                    self.assertEqual((result.returncode, result.stderr), (code, ""))

    def test_a_lost_report_is_not_a_clean_result(self) -> None:
        class FullDisk(io.StringIO):
            def flush(self) -> None:
                raise OSError(errno.ENOSPC, "canary")

            def fileno(self) -> int:
                return spare

        with shop() as box, open(box.home.parent / "spare", "wb") as file:
            spare = file.fileno()
            for arguments, code in (
                (("before", *SELECT_BOTH), 0),  # It is saved, with or without the words.
                (("after",), 2),
                (("after", "--json"), 2),
                (("forget",), 0),
            ):
                errors = io.StringIO()
                with self.subTest(arguments), chdir(box.project), redirect_stderr(errors):
                    with redirect_stdout(FullDisk()):
                        self.assertEqual(cli.main(arguments), code)
                    self.assertEqual(
                        errors.getvalue(), "diditdrift: the output could not be written\n"
                    )


class PrivacyTests(CommandTestCase):
    def test_nothing_private_is_kept_or_shown(self) -> None:
        with sandbox() as box:
            project = box.project.rename(box.project.with_name("canary-directory"))
            (project / "table.csv").write_bytes(
                b"canary-id,canary-total\ncanary-A,1\ncanary-B,canary-2\n"
            )
            (project / "file").write_bytes(b"canary-content")
            select = ("--keep", "file", "--csv", "table.csv", "--key", "canary-id")
            outputs = [self.assert_run(project, "before", *select, code=0)]
            state = b"".join(box.snapshot().values())
            self.assertNotIn(b"canary", state)
            self.assertNotIn("canary", " ".join(box.files()))

            (project / "file").write_bytes(b"canary-edit")
            (project / "table.csv").write_bytes(
                b"canary-id,canary-total\ncanary-A,canary-3\ncanary-C,canary-2\n"
            )
            for edit, code in ((None, 1), (b"canary-id\ncanary-A,1,canary\n", 2), (b"\xff", 2)):
                if edit is not None:
                    (project / "table.csv").write_bytes(edit)
                outputs.append(self.assert_run(project, "after", code=code))
                outputs.append(self.assert_run(project, "after", "--json", code=code))
            outputs.append(self.assert_run(project, "forget", code=0))
            self.assertNotIn("canary", "".join(outputs))
            for text in outputs:
                # Also no fingerprint, no comparison key and no absolute path.
                self.assertNotRegex(text, r"[0-9a-f]{16}|(^|[\s\"])/")

    def test_every_baseline_has_a_key_of_its_own(self) -> None:
        with shop() as box:
            (box.other / "config").mkdir()
            (box.other / "config/pricing.json").write_bytes(PRICES)
            states = []
            for project in (box.project, box.other):
                self.assertEqual(call(project, "before", "--keep", "config/pricing.json")[0], 0)
                states.append((box.own(project) / "baseline").read_text())
                call(project, "forget")
            first, second = (set(re.findall("[0-9a-f]{64}", state)) for state in states)
            self.assertEqual((len(first), len(second)), (3, 3), "checksum, key and fingerprint")
            self.assertFalse(first & second, "equal files cannot be recognized")

    def test_only_the_working_directory_leaves_the_import_path(self) -> None:
        with sandbox() as box:
            for safe in ("", "1"):
                with self.subTest(PYTHONSAFEPATH=safe):
                    result = run_code(
                        COMPARE_IMPORT_PATHS, box.project, "--version", PYTHONSAFEPATH=safe
                    )
                    expected = "[]" if safe else "['']"
                    self.assertEqual(result.stdout.splitlines()[-1], expected, result.stderr)

    def test_no_command_runs_project_files_or_reaches_out(self) -> None:
        with shop() as box:
            planted = "import pathlib; pathlib.Path('ran').write_text(__file__)\n"
            names = ("argparse", "csv", "hmac", "json", "re", "sitecustomize", "conftest", "cli")
            for name in (*names, "struct", "textwrap", "ctypes", "fcntl", "hashlib", "typing"):
                (box.project / f"{name}.py").write_text(planted)
            for command in (("before", *SELECT_BOTH), ("after",), ("forget",)):
                with self.subTest(command):
                    self.assert_run(box.project, *command, code=0)
                    self.assertFalse((box.project / "ran").exists())
            for command in (("before", *SELECT_BOTH), ("after",), ("forget",)):
                with self.subTest(command, audited=True):
                    result = run_code(AUDIT_THEN_RUN, box.project, *command, PYTHONSAFEPATH="1")
                    self.assertEqual((result.returncode, result.stderr), (0, ""))


# Lists what is no longer on the import path after running __main__.py. Python puts an empty entry
# for the working directory first with -c, just as it puts the directory itself there with -m.
COMPARE_IMPORT_PATHS = """
import runpy, sys
before = list(sys.path)
try:
    runpy.run_module("diditdrift", run_name="__main__")
except SystemExit:
    print([entry for entry in before if entry not in sys.path])
"""

# Reports each attempt to start a process or to use a network.
AUDIT_THEN_RUN = """
import sys
from diditdrift.cli import main
def watch(event, arguments):
    if event.split(".")[0] in ("socket", "subprocess", "pty", "urllib"):
        print(event, file=sys.stderr)
    if event in ("os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.system"):
        print(event, file=sys.stderr)
sys.addaudithook(watch)
sys.exit(main())
"""
