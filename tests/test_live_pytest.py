"""Real pytest sessions in disposable projects (M4).

They need pytest in the environment that runs them and are skipped without it. Those about other
plugins need these as well. Run them with the rest of the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import json
import os
import signal
import subprocess
import sys
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from unittest import mock

from diditdrift import pytest_session
from diditdrift.comparator import GapReason, Outcome, SourceLocation, SuiteRun
from diditdrift.files import open_project
from diditdrift.pytest_session import run_suite
from support import LIVE_SETTINGS, Clock, Sandbox, call, sandbox

SECRET = b"synthetic comparison secret 0001"
PASS = "def test_a(): pass\n"
FAIL = "def test_a(): assert 0\n"
NO_TESTS = dict.fromkeys(("passed", "failed", "skipped", "xfailed", "xpassed"), 0)

# One test for each way to end. The expected outcome is next to it.
KINDS = """
import pytest, unittest

def test_1(): pass  # passed
def test_2(): assert 0  # failed
@pytest.mark.skip
def test_3(): pass  # skipped
def test_4(): pytest.skip()  # skipped
@pytest.mark.xfail
def test_5(): assert 0  # xfailed
@pytest.mark.xfail(run=False)
def test_6(): pass  # xfailed
@pytest.mark.xfail
def test_7(): pass  # xpassed
@pytest.mark.xfail(strict=True)
def test_8(): pass  # failed
@pytest.fixture
def broken_setup(): raise RuntimeError
@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError
def test_9(broken_setup): pass  # failed
def test_10(broken_teardown): pass  # failed
@pytest.mark.parametrize("value", [1, 2])
def test_11(value): assert value == 1  # passed failed
class TestUnit(unittest.TestCase):
    def test_12(self):  # failed
        for value in range(3):
            with self.subTest(value=value): self.assertNotEqual(value, 1)
    def test_13(self):  # skipped
        with self.subTest(value=1): self.skipTest("")
    def test_14(self):  # passed
        with self.subTest(value=1): pass
"""

# What a project may rely on when it runs with `python -m pytest`.
USUAL_SURROUNDINGS = """
import json, multiprocessing, os, sys
import pytest
import helper  # From the working directory, not from the directory of this file.

def describe_worker(value):
    return value, sys.modules["__main__"].__name__

def test_arguments():
    assert sys.argv == [os.path.join(os.path.dirname(pytest.__file__), "__main__.py")]
def test_import_path():
    assert os.getcwd() in sys.path
    assert not any(os.path.exists(os.path.join(path, "pytest_adapter.py")) for path in sys.path)
def test_other_processes():
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        # Otherwise the adapter was imported again there, where modules of the project come first.
        assert pool.apply_async(describe_worker, [7]).get(timeout=30) == (7, "__main__")
def test_replaced_functions(monkeypatch):
    for name in ("json.dumps", "hashlib.sha256", "builtins.print", "os.write", "os.getcwd"):
        monkeypatch.setattr(name, None)
def test_nobody_to_ask():  # Without -s, pytest itself would replace the standard input.
    assert sys.stdin.read() == ""
    with pytest.raises(OSError): open("/dev/tty")
"""

# Turns every file with this ending into a test, as plugins do for examples in a document.
OTHER_KIND_OF_FILE = """
import pytest

class Case(pytest.Item):
    def runtest(self): pass
class Cases(pytest.File):
    def collect(self): yield Case.from_parent(self, name="case")
def pytest_collect_file(file_path, parent):
    if file_path.suffix == ".case": return Cases.from_parent(parent, path=file_path)
"""


@contextmanager
def project_with(files: dict[str, str], **environment: str) -> Iterator[Sandbox]:
    with sandbox() as box, mock.patch.dict(os.environ, {**LIVE_SETTINGS, **environment}):
        box.write(files)
        yield box


def observe(box: Sandbox, directory: str = ".") -> SuiteRun:
    with open_project(str(box.project / directory)) as project:
        return run_suite(project, SECRET)


def settings(text: str) -> dict[str, str]:
    """Give a project with one passing test these pytest settings."""
    return {"pytest.ini": f"[pytest]\n{text}\n", "test_a.py": PASS}


@unittest.skipUnless(find_spec("pytest"), "pytest is not installed for this Python")
class LiveTestCase(unittest.TestCase):
    maxDiff = None


class SessionTests(LiveTestCase):
    def test_every_way_to_end_is_recorded(self) -> None:
        expected = []
        for number, line in enumerate(KINDS.splitlines(), start=1):
            place, _, outcomes = line.partition("  # ")
            expected += [(number, Outcome(outcome)) for outcome in outcomes.split()]
        with project_with({"tests/test_kinds.py": KINDS}) as box:
            run = observe(box)
        self.assertIsNone(run.incomplete_reason)
        found = [(test.location.line, test.outcome) for test in run.tests]
        # Some pytest versions put the place of a decorated function at its decorator.
        lines = KINDS.splitlines()
        found = [
            (line + 1 if lines[line - 1].startswith("@") else line, outcome)
            for line, outcome in found
        ]
        self.assertEqual(sorted(found, key=str), sorted(expected, key=str))
        self.assertEqual({test.location.path for test in run.tests}, {"tests/test_kinds.py"})

    def test_an_unusable_session_gives_a_reason(self) -> None:
        def hook(text: str, test: str = PASS) -> dict[str, str]:
            return {"conftest.py": f"import pytest\n{text}\n", "test_a.py": test}

        cases = (
            ("a broken test file", {"test_a.py": "def"}, GapReason.COLLECTION_ERROR),
            ("a broken conftest.py", hook("canary"), GapReason.PYTEST_ERROR),
            ("an unknown option", settings("addopts = --canary"), GapReason.PYTEST_ERROR),
            ("help instead of tests", settings("addopts = --help"), GapReason.PYTEST_ERROR),
            ("a list of tests", settings("addopts = --collect-only"), GapReason.INTERRUPTED),
            ("a filter", settings("addopts = -k test_a"), GapReason.FILTERED_RUN),
            ("a filter without effect", settings("addopts = -m 'not b'"), GapReason.FILTERED_RUN),
            ("an exception", settings("addopts = --deselect test_b.py"), GapReason.FILTERED_RUN),
            ("old failures only", settings("addopts = --lf"), GapReason.FILTERED_RUN),
            ("one failure at a time", settings("addopts = --sw"), GapReason.FILTERED_RUN),
            (
                "a hook that drops a test",
                hook("def pytest_collection_modifyitems(items): items.pop()"),
                GapReason.FILTERED_RUN,
            ),
            (
                "a test that ends the process",
                {"test_a.py": "import os\ndef test_a(): os._exit(0)"},
                GapReason.PYTEST_ERROR,
            ),
            (
                "a crash",
                {"test_a.py": "import os\ndef test_a(): os.kill(os.getpid(), 9)"},
                GapReason.PYTEST_ERROR,
            ),
            (
                "an interrupt",
                {"test_a.py": "def test_a(): raise KeyboardInterrupt"},
                GapReason.INTERRUPTED,
            ),
            (
                "an early end that looks clean",
                {"test_a.py": "import pytest\ndef test_a(): pytest.exit('-', returncode=0)"},
                GapReason.INTERRUPTED,
            ),
            (
                "an error at the end",
                hook("def pytest_sessionfinish(): raise RuntimeError"),
                GapReason.PYTEST_ERROR,
            ),
            (
                "a hidden failure",
                hook("def pytest_sessionfinish(session): session.exitstatus = 0", FAIL),
                GapReason.CONFLICTING_RESULTS,
            ),
            (
                "a failure without a failed test",
                hook("def pytest_sessionfinish(session): session.exitstatus = 1"),
                GapReason.CONFLICTING_RESULTS,
            ),
            (
                "an outcome from a plugin",
                hook(
                    "@pytest.hookimpl(hookwrapper=True)\n"
                    "def pytest_runtest_makereport():\n"
                    "    (yield).get_result().outcome = 'rerun'"
                ),
                GapReason.UNSUPPORTED_RUN,
            ),
        )
        for name, files, reason in cases:
            with self.subTest(name), project_with(files) as box:
                run = observe(box)
                self.assertIs(run.incomplete_reason, reason)
                self.assertEqual(run.tests, ())

    def test_an_id_can_hold_any_text(self) -> None:
        option = "disable_test_id_escaping_and_forfeit_all_rights_to_community_support"
        files = {
            "pytest.ini": f"[pytest]\naddopts = -p no:cacheprovider\n{option} = true\n",
            "test_a.py": "import pytest\n"
            "@pytest.mark.parametrize('_', [1, 2, 3], ids=['\\udcff', '\\n', '\u65e5'])\n"
            "def test_a(_): pass\n",
        }
        with project_with(files) as box:
            run = observe(box)
        self.assertEqual(len({test.test_id for test in run.tests}), 3, run)

    def test_a_failure_does_not_end_a_session_early(self) -> None:
        files = {
            "pytest.ini": "[pytest]\naddopts = -x\n",
            "test_a.py": f"{FAIL}def test_b(): pass\n",
        }
        with project_with(files) as box:
            outcomes = [test.outcome for test in observe(box).tests]
        self.assertEqual(outcomes, [Outcome.FAILED, Outcome.PASSED])

    def test_tests_run_in_their_usual_surroundings(self) -> None:
        files = {"tests/test_surroundings.py": USUAL_SURROUNDINGS, "helper.py": ""}
        with project_with(files, PYTEST_ADDOPTS="-s") as box:
            run = observe(box)
        self.assertEqual([test.outcome for test in run.tests], [Outcome.PASSED] * 5, run)

    def test_the_adapter_uses_no_modules_of_the_project(self) -> None:
        names = ("diditdrift", "hashlib", "importlib", "json", "platform", "pytest", "warnings")
        with project_with({"test_a.py": PASS, **{f"{name}.py": "canary" for name in names}}) as box:
            self.assertIsNone(observe(box).incomplete_reason)

    def test_a_place_is_always_inside_of_the_project(self) -> None:
        contract = "class Contract:\n\n    def test_a(self): pass\n"
        inherited = "\nfrom {} import Contract\n\nclass TestB(Contract): pass\n"
        nameless = "\nfrom far import Contract\nTestB = type('TestB', (Contract,), {})\n"
        files = {
            "pytest.ini": "[pytest]\n",
            "sub/tests/test_near.py": inherited.format("near"),
            "sub/tests/near.py": contract,
            "sub/tests/test_far.py": inherited.format("far"),
            "sub/test_nameless.py": nameless,  # Its class has no line of its own.
            "sub/test_generated_\u00e9.py": "\nexec('def test_c(): pass')\n",
            "sub/data/one.case": "",
            "sub/conftest.py": OTHER_KIND_OF_FILE,
        }
        with project_with(files) as box:
            (box.other / "far.py").write_text(contract)
            search = os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), str(box.other)]))
            with mock.patch.dict(os.environ, PYTHONPATH=search):
                # The settings are one level up, so pytest itself names places from there.
                places = {test.location for test in observe(box, "sub").tests}
        self.assertEqual(
            places,
            {
                SourceLocation("tests/near.py", 3),
                SourceLocation("tests/test_far.py", 4),
                SourceLocation("test_nameless.py", 1),
                SourceLocation("test_generated_\u00e9.py", 1),
                SourceLocation("data/one.case", 1),
            },
        )

    def test_a_configuration_covers_every_pytest_setting(self) -> None:
        def table(options: str, version: str = "1") -> dict[str, str]:
            text = f"[project]\nversion = '{version}'\n[tool.pytest.ini_options]\n{options}\n"
            return {"pyproject.toml": text, "test_a.py": PASS}

        def configuration(files: dict[str, str], **environment: str) -> object:
            with project_with(files, **environment) as box:
                run = observe(box)
                self.assertIsNone(run.incomplete_reason)
                return run.configuration

        original = configuration(table("addopts = '-q'"))
        self.assertEqual(configuration(table("addopts = '-q'", version="2")), original)
        self.assertEqual(configuration({**table("addopts = '-q'"), "test_b.py": FAIL}), original)
        for name, files, environment in (
            ("a changed value", table("addopts = '-qq'"), {}),
            ("an added setting", table("addopts = '-q'\nmarkers = ['slow']"), {}),
            ("a date among them", table("addopts = '-q'\nmarkers = [2026-01-01]"), {}),
            ("more options", table("addopts = '-q'"), {"PYTEST_ADDOPTS": "-q"}),
            ("a plugin", table("addopts = '-q'"), {"PYTEST_PLUGINS": "pytester"}),
            ("no plugins", table("addopts = '-q'"), {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "yes"}),
        ):
            with self.subTest(name):
                changed = configuration(files, **environment)
                self.assertNotEqual(changed.settings_fingerprint, original.settings_fingerprint)
                self.assertEqual(changed.root, original.root)

        with project_with({"sub/test_a.py": PASS}) as box:
            alone = observe(box, "sub").configuration
            box.write({"pytest.ini": "[pytest]\n"})
            below = observe(box, "sub").configuration
        self.assertNotEqual(alone.root, below.root)
        self.assertEqual(alone.settings_fingerprint, below.settings_fingerprint)

    def test_a_test_that_hangs_is_ended_after_its_fixtures(self) -> None:
        hanging = """
import pathlib, time
import pytest

@pytest.fixture(scope="session")
def server():
    yield
    pathlib.Path("cleaned").touch()

def test_a(server):
    pathlib.Path("ready").touch()
    time.sleep(60)
"""
        # A shell starts background jobs with Ctrl-C ignored, and every process inherits that.
        for handler in (signal.default_int_handler, signal.SIG_IGN):
            with self.subTest(handler), project_with({"test_a.py": hanging}) as box:
                original = signal.signal(signal.SIGINT, handler)
                try:
                    with mock.patch.object(pytest_session, "time", Clock(box)):
                        self.assertIs(observe(box).incomplete_reason, GapReason.TIMED_OUT)
                finally:
                    signal.signal(signal.SIGINT, original)
                self.assertTrue((box.project / "cleaned").exists())

    def test_an_input_that_a_test_writes_to_is_unknown(self) -> None:
        writing = """
import pathlib

def test_a():
    pathlib.Path("prices").write_text("tax: 6")
    pathlib.Path("export").write_text("id\\nA\\n")
"""
        files = {"test_a.py": writing, "prices": "tax: 5", "notes": "", "export": "id\nA\n"}
        scope = ("--keep", "prices", "--keep", "notes", "--csv", "export", "--key", "id")
        with project_with(files) as box:
            code, _, errors = call(box.project, "before", "--pytest", *scope)
            self.assertEqual(code, 2)
            # Only the content of a table counts, and the test writes the same again.
            self.assertIn("NOT SAVED  changed while the tests ran  |  prices\n  Next ", errors)
            # Now the test finds the content that it wants, and nothing is in doubt any more.
            self.assertEqual(call(box.project, "before", "--pytest", *scope)[0], 0)
            box.write({"prices": "tax: 5"})
            code, text, _ = call(box.project, "after", "--pytest", "--json")
            self.assertEqual(code, 2)
            document = json.loads(text)
            self.assertEqual(
                document["gaps"],
                [{"check": "file-1", "side": "after", "reason": "changed_during_tests"}],
            )
            self.assertEqual(document["checks"][0]["after_tests"]["passed"], 1)
            self.assertEqual(call(box.project, "after", "--pytest")[0], 0)


# The value of tax.py decides about the test. Each edit of it keeps the size of the file.
TAX = {
    "tax.py": "rate = 1\n",
    "test_tax.py": "from tax import rate\ndef test_tax(): assert rate == 1\n",
}
TAX_IN_ANOTHER_PYTHON = {
    "tax.py": "rate = 1\n",
    "test_tax.py": """
import subprocess, sys

def test_tax():
    subprocess.run([sys.executable, "-c", "from tax import rate; assert rate == 1"], check=True)
""",
}

# Notes where the bytecode of a session goes, and checks what pytest adds to assertions.
OWN_CACHE = """
import os, pathlib, sys
import pytest
import helper

def test_rewritten_assertions():
    value = 1
    with pytest.raises(AssertionError, match="assert 1 == 2"): assert value == 2
    with pytest.raises(AssertionError, match="assert 1 == 2"): helper.check(value)
def test_cache():
    names = {path.name.split(".")[0] for path in pathlib.Path(sys.pycache_prefix).rglob("*.pyc")}
    assert {"conftest", "helper", "test_cache"} <= names
    with open("places", "a") as file:
        print(sys.pycache_prefix, oct(os.stat(sys.pycache_prefix).st_mode & 0o777), file=file)
"""


class BytecodeTests(LiveTestCase):
    """Python trusts its bytecode while the size and the whole second of the source still match.

    Every file here has the same fixed time, before and after an edit. So these edits always look
    like none to Python, however fast or slow a machine is.
    """

    def write(self, box: Sandbox, files: dict[str, str]) -> None:
        box.write(files)
        for name in files:
            os.utime(box.project / name, (1_700_000_000, 1_700_000_000))

    def run_python(self, box: Sandbox, *arguments: str) -> int:
        """Run Python as a user does, with the usual bytecode."""
        command = [sys.executable, *arguments]
        return subprocess.run(command, cwd=box.project, capture_output=True, timeout=60).returncode

    def run_usual_pytest(self, box: Sandbox) -> int:
        """Tell what pytest alone makes of the bytecode that is there, without a change to it."""
        return self.run_python(box, "-B", "-m", "pytest")

    def read_bytecode(self, box: Sandbox) -> dict[Path, tuple[bytes, int]]:
        """Read all bytecode of a user, with the time at which each file was written."""
        found = [*box.project.rglob("*.pyc"), *box.other.rglob("*.pyc")]
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in found}

    def assert_same_bytecode(self, box: Sandbox, saved: dict[Path, tuple[bytes, int]]) -> None:
        found = self.read_bytecode(box)
        paths = saved.keys() | found.keys()
        self.assertEqual([path for path in paths if saved.get(path) != found.get(path)], [])

    def assert_after(self, box: Sandbox, code: int, **after: int) -> None:
        """Compare with the baseline and expect these outcomes. All others have to be 0."""
        found, text, _ = call(box.project, "after", "--pytest", "--json")
        [check] = json.loads(text)["checks"]
        self.assertEqual((found, check["after_tests"]), (code, {**NO_TESTS, **after}))

    def test_an_edit_that_python_overlooks_is_noticed(self) -> None:
        other_value = {"tax.py": "rate = 2\n"}
        other_test = {"test_tax.py": TAX["test_tax.py"].replace("rate == 1", "rate == 2")}
        for name, original, edit, has_prefix in (
            ("an imported module", TAX, other_value, False),
            ("one with its bytecode in a chosen directory", TAX, other_value, True),
            ("one that only another Python imports", TAX_IN_ANOTHER_PYTHON, other_value, False),
            ("a test file", TAX, other_test, False),
        ):
            with self.subTest(name), project_with({}) as box:
                if has_prefix:
                    os.environ["PYTHONPYCACHEPREFIX"] = str(box.other)
                self.write(box, original)
                self.assertEqual(self.run_python(box, "-m", "pytest"), 0)
                saved = self.read_bytecode(box)
                self.assertEqual({box.other in path.parents for path in saved}, {has_prefix})
                self.assertEqual(call(box.project, "before", "--pytest")[0], 0)

                self.write(box, edit)
                # Some pytest versions compare the content of a test file, but never of others.
                is_overlooked = edit is not other_test or any(
                    path.name.startswith("test_tax.") and data[4:8] == bytes(4)
                    for path, (data, _) in saved.items()
                )
                self.assertEqual(self.run_usual_pytest(box), 0 if is_overlooked else 1)
                self.assert_after(box, 1, failed=1)
                self.write(box, original)
                self.assert_after(box, 0, passed=1)
                self.assert_same_bytecode(box, saved)

    def test_a_baseline_never_describes_outdated_bytecode(self) -> None:
        fine, broken = TAX, {**TAX, "tax.py": "rate = 2\n"}
        for name, mode, old, new, code, passed in (
            # As an old failure, the edit below would not need any attention.
            ("an outdated failure", "timestamp", broken, fine, 1, 1),
            # Python never compares this kind of bytecode with its source.
            ("an outdated pass", "unchecked-hash", fine, broken, 0, 0),
        ):
            with self.subTest(name), project_with({}) as box:
                self.write(box, old)
                compile_all = ("-m", "compileall", "-q", "--invalidation-mode", mode, ".")
                self.assertEqual(self.run_python(box, *compile_all), 0)
                self.write(box, new)
                self.assertEqual(self.run_usual_pytest(box), passed, "Python overlooks the edit")
                self.assertEqual(call(box.project, "before", "--pytest")[0], 0)
                self.assert_after(box, 0, passed=passed, failed=1 - passed)
                self.write(box, old)
                self.assert_after(box, code, passed=1 - passed, failed=passed)

    def test_an_unchanged_project_is_stable_and_gets_no_bytecode(self) -> None:
        with project_with({}) as box:
            self.write(box, TAX)
            self.assertEqual(call(box.project, "before", "--pytest")[0], 0)
            for _ in range(2):
                self.assert_after(box, 0, passed=1)
            self.assert_same_bytecode(box, {})

    def test_each_session_has_a_private_cache_that_it_does_not_leave_behind(self) -> None:
        files = {
            "conftest.py": "import pytest\npytest.register_assert_rewrite('helper')\n",
            "helper.py": "def check(value): assert value == 2\n",
            "test_cache.py": OWN_CACHE,
        }
        with project_with(files) as box:
            for prefix in ("", str(box.other)):
                with mock.patch.dict(os.environ, PYTHONPYCACHEPREFIX=prefix):
                    run = observe(box)
                self.assertEqual([test.outcome for test in run.tests], [Outcome.PASSED] * 2, run)
            places = [
                line.rsplit(" ", 1) for line in (box.project / "places").read_text().splitlines()
            ]
            self.assertEqual([mode for _, mode in places], ["0o700"] * 2)
            self.assertEqual(len({place for place, _ in places}), 2)
            self.assertFalse([place for place, _ in places if os.path.exists(place)])
            self.assertEqual(list(box.other.iterdir()), [])


class PluginTests(LiveTestCase):
    def assert_reason(self, files: dict[str, str], options: str, reason: GapReason | None) -> None:
        """Run a project with every installed plugin."""
        variables = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "", "PYTEST_ADDOPTS": options}
        with project_with(files, **variables) as box:
            self.assertIs(observe(box).incomplete_reason, reason)

    @unittest.skipUnless(find_spec("xdist"), "pytest-xdist is not installed for this Python")
    def test_only_parallel_runs_are_refused(self) -> None:
        for workers, reason in (("2", GapReason.UNSUPPORTED_RUN), ("0", None)):
            with self.subTest(workers=workers):
                self.assert_reason(settings(f"addopts = -n {workers}"), "", reason)
        with self.subTest("installed, but not used"):
            self.assert_reason({"test_a.py": PASS}, "", None)

    def test_possible_reruns_are_refused_before_they_happen(self) -> None:
        """Every test passes here. After an edit it would be too late to choose another setup."""
        marked = "import pytest\n@pytest.mark.flaky{}\ndef test_a(): pass\n"
        refused = GapReason.UNSUPPORTED_RUN
        plugins = {
            "pytest_rerunfailures": (
                ("a flag", settings("addopts = --reruns 2"), "", refused),
                ("a flag that wins", settings("addopts = --force-reruns 2"), "", refused),
                ("a setting", settings("reruns = 2"), "", refused),
                ("a setting that is off", settings("reruns = 2"), "--reruns 0", None),
                ("a mark", {"test_a.py": marked.format("(reruns=2)")}, "", refused),
                ("only installed", {"test_a.py": PASS}, "", None),
            ),
            "pytest_retry": (
                # The other plugin is refused in any case, so it must not be there.
                ("a flag", settings("addopts = --retries 2"), "-p no:flaky", refused),
                ("a setting", settings("retries = 2"), "-p no:flaky", refused),
                ("a mark", {"test_a.py": marked.format("(retries=2)")}, "-p no:flaky", refused),
                ("only installed", {"test_a.py": PASS}, "-p no:flaky", None),
            ),
            "flaky": (("only installed", {"test_a.py": PASS}, "", refused),),
        }
        installed = [name for name in plugins if find_spec(name)]
        if not installed:
            self.skipTest("no plugin for reruns is installed for this Python")
        for plugin in installed:
            for name, files, options, reason in plugins[plugin]:
                with self.subTest(plugin, case=name):
                    self.assert_reason(files, options, reason)
