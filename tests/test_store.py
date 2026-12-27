"""Synthetic cases for private baselines in an isolated state directory (M3).

Run with the rest of the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import errno
import hashlib
import json
import os
import pickle
import shutil
import signal
import subprocess
import sys
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from itertools import product
from pathlib import Path
from unittest import mock

from diditdrift import store
from diditdrift.capture import capture_file, capture_table
from diditdrift.comparator import (
    STATE_REASONS,
    FileSnapshot,
    GapReason,
    ObservedTest,
    Outcome,
    RunConfiguration,
    SourceLocation,
    SuiteRun,
    TableSnapshot,
)
from diditdrift.files import DirectoryIdentity, open_project
from diditdrift.store import Baseline, SavedInput, StateError, open_state
from support import REPOSITORY, Sandbox, recreate, sandbox

SECRET = b"synthetic comparison secret 0001"
OTHER_SECRET = b"synthetic comparison secret 0002"
CANARY = "canary"

BASELINE = Baseline(
    SECRET,
    (
        SavedInput("config/pricing.json", capture_file(b"tax: 5\n", SECRET)),
        SavedInput("empty", capture_file(b"", SECRET)),
        SavedInput("data/orders.csv", capture_table(b"id,total\nA,1\nB,2\n", "id", SECRET)),
    ),
)
OTHER_BASELINE = Baseline(OTHER_SECRET, (SavedInput("a", capture_file(b"a", OTHER_SECRET)),))

# A run of two parameter cases, with fingerprints in place of its test IDs and settings.
SUITE = SuiteRun(
    (
        ObservedTest("a" * 64, Outcome.PASSED, SourceLocation("tests/test_a.py", 3)),
        ObservedTest("b" * 64, Outcome.FAILED, SourceLocation("tests/test_a.py", 3)),
    ),
    RunConfiguration("c" * 64, "cpython 3.14.0", "9.0.0", "d" * 64, "1"),
    None,
)
WITH_TESTS = replace(BASELINE, suite=SUITE)

PARTIAL = "baseline.partial"

# Saves BASELINE for the project in argv[1], after running the code in argv[2].
SAVE_IN_CHILD = """
import os, signal, sys, time
from diditdrift.files import open_project
from diditdrift.store import open_state
from test_store import BASELINE
with open_project(sys.argv[1]) as project:
    with open_state(project, create=True) as state:
        exec(sys.argv[2])
        state.save(BASELINE)
"""


def save(path: Path, baseline: Baseline = BASELINE) -> None:
    with open_project(str(path)) as project, open_state(project, create=True) as state:
        state.save(baseline)


def load(path: Path) -> Baseline | None:
    with open_project(str(path)) as project, open_state(project) as state:
        return None if state is None else state.load()


def forget(path: Path) -> bool:
    with open_project(str(path)) as project, open_state(project) as state:
        return state is not None and state.forget()


def start_child(path: Path, code: str) -> subprocess.Popen:
    """Save a baseline in another process, which keeps the isolated state directory."""
    search = os.pathsep.join((str(REPOSITORY), str(REPOSITORY / "tests")))
    command = [sys.executable, "-B", "-c", SAVE_IN_CHILD, str(path), code]
    return subprocess.Popen(
        command,
        env={**os.environ, "PYTHONPATH": search},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class StoreTestCase(unittest.TestCase):
    @contextmanager
    def assert_refused(self, reason: GapReason) -> Iterator[None]:
        """Expect a reason and nothing else, not even a hidden original error."""
        with self.assertRaises(StateError) as raised:
            yield
        self.assertIs(raised.exception.reason, reason)
        self.assertEqual(str(raised.exception), reason.value)
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)


class SavedBaselineTests(StoreTestCase):
    def test_a_baseline_is_read_back_as_it_was_saved(self) -> None:
        header_only = capture_table(b"id\n", "id", SECRET)
        odd_paths = ("caf\u00e9 \n\x1b[31m.csv", os.fsdecode(b"not-\xff-text"), '"', "..a")
        odd_places = tuple(
            ObservedTest(f"{number:064}", outcome, SourceLocation(path, number + 1))
            for number, (path, outcome) in enumerate(product(odd_paths, Outcome))
        )
        cases = (
            BASELINE,
            OTHER_BASELINE,
            WITH_TESTS,
            Baseline(SECRET, (), replace(SUITE, tests=odd_places)),
            Baseline(SECRET, (SavedInput("orders.csv", header_only),)),
            Baseline(
                SECRET, tuple(SavedInput(path, capture_file(b"", SECRET)) for path in odd_paths)
            ),
        )
        for baseline in cases:
            with self.subTest(baseline=baseline), sandbox() as box:
                self.assertIsNone(load(box.project))
                save(box.project, baseline)

                for _ in range(2):
                    self.assertEqual(load(box.project), baseline)
                    self.assertEqual(load(box.project).secret, baseline.secret)

    def test_a_baseline_is_never_overwritten(self) -> None:
        with sandbox() as box:
            save(box.project)

            with self.assert_refused(GapReason.EXISTING_BASELINE):
                save(box.project, OTHER_BASELINE)

            self.assertEqual(load(box.project), BASELINE)

    def test_only_the_owner_can_use_the_state(self) -> None:
        with sandbox() as box:
            original = os.umask(0)  # Even without any restriction from the environment.
            try:
                save(box.project)
            finally:
                os.umask(original)

            modes = {path.name: path.stat().st_mode & 0o777 for path in box.shared.rglob("*")}
            self.assertEqual(modes, {box.own().name: 0o700, "baseline": 0o600, "lock": 0o600})
            self.assertEqual(box.shared.stat().st_mode & 0o777, 0o700)

    def test_state_lives_outside_the_project_under_an_opaque_name(self) -> None:
        with sandbox() as box:
            save(box.project)

            self.assertEqual(list(box.project.iterdir()), [])
            self.assertEqual([path.name for path in box.shared.iterdir()], [box.own().name])
            self.assertNotIn(box.project.name, "".join(box.files()))

    def test_a_project_around_the_state_is_refused(self) -> None:
        with sandbox() as box:
            for home in (box.project, box.project / ".state/deep"):
                with self.subTest(home=home.name):
                    os.environ["XDG_STATE_HOME"] = str(home)
                    with self.assert_refused(GapReason.STATE_INSIDE_PROJECT):
                        save(box.project)
                    self.assertEqual(list(box.project.iterdir()), [])
                    self.assertFalse(forget(box.project))
            with self.subTest("the state directory itself"):
                own = box.project.rename(box.project.with_name("diditdrift"))
                os.environ["XDG_STATE_HOME"] = str(own.parent)
                with self.assert_refused(GapReason.STATE_INSIDE_PROJECT):
                    save(own)

    def test_the_platform_decides_where_state_lives(self) -> None:
        mac = "/home/synthetic/Library/Application Support"
        linux = "/home/synthetic/.local/state"
        cases = (
            # platform, XDG_STATE_HOME, expected
            ("darwin", None, mac),
            ("linux", None, linux),
            ("darwin", "/chosen", "/chosen"),
            ("linux", "/chosen", "/chosen"),
            ("linux", "relative", linux),
            ("linux", "", linux),
        )
        for platform, chosen, expected in cases:
            with (
                self.subTest(platform=platform, chosen=chosen),
                mock.patch.dict(os.environ, HOME="/home/synthetic"),
                mock.patch.object(store.sys, "platform", platform),
            ):
                os.environ.pop("XDG_STATE_HOME", None)
                if chosen is not None:
                    os.environ["XDG_STATE_HOME"] = chosen
                self.assertEqual(store._find_state_home(), expected)


class DirectoryBindingTests(StoreTestCase):
    def test_each_directory_has_its_own_baseline(self) -> None:
        with sandbox() as box:
            (box.project / "nested").mkdir()
            save(box.project)

            for path in (box.other, box.project / "nested", box.project.parent):
                with self.subTest(path=path.name):
                    self.assertIsNone(load(path))
            save(box.other, OTHER_BASELINE)
            self.assertEqual(load(box.project), BASELINE)
            self.assertEqual(load(box.other), OTHER_BASELINE)

    def test_a_replacement_does_not_inherit_the_baseline(self) -> None:
        with sandbox() as box:
            save(box.project)
            recreate(box.project)

            with self.assert_refused(GapReason.REPLACED_DIRECTORY):
                load(box.project)
            self.assertTrue(forget(box.project))
            save(box.project, OTHER_BASELINE)
            self.assertEqual(load(box.project), OTHER_BASELINE)

    def test_a_directory_keeps_its_baseline_when_it_looks_older(self) -> None:
        # Restoring an old modification time on macOS also moves the creation time back.
        with sandbox() as box, open_project(str(box.project)) as project:
            save(box.project)
            number, created = project.identity.number, project.identity.created
            older = replace(project, identity=DirectoryIdentity(number, created - 1))
            younger = replace(project, identity=DirectoryIdentity(number, created + 1))

            with open_state(older) as state:
                self.assertEqual(state.load(), BASELINE)
            with open_state(younger) as state, self.assert_refused(GapReason.REPLACED_DIRECTORY):
                state.load()

    def test_a_link_leads_to_the_same_baseline(self) -> None:
        with sandbox() as box:
            save(box.project)
            link = box.project.with_name("link")
            link.symlink_to(box.project)

            self.assertEqual(load(link), BASELINE)


class ForgetTests(StoreTestCase):
    def test_forgetting_removes_the_state_of_one_project_only(self) -> None:
        with sandbox() as box:
            save(box.project)
            save(box.other, OTHER_BASELINE)

            self.assertTrue(forget(box.project))

            self.assertFalse(box.own().exists())
            self.assertIsNone(load(box.project))
            self.assertEqual(load(box.other), OTHER_BASELINE)

    def test_forgetting_nothing_is_harmless(self) -> None:
        with sandbox() as box:
            self.assertFalse(forget(box.project))
            self.assertFalse(box.home.exists())

            save(box.project)
            self.assertTrue(forget(box.project))
            self.assertFalse(forget(box.project))
            self.assertEqual(box.files(), {"diditdrift"})

            save(box.project)
            (box.own() / "baseline").unlink()  # Only leftovers without a baseline.
            self.assertFalse(forget(box.project))
            self.assertEqual(box.files(), {"diditdrift"})

    def test_a_baseline_that_cannot_be_read_can_still_be_forgotten(self) -> None:
        for content in (b"", b"damaged", b"diditdrift-baseline 2 later\n{}"):
            with self.subTest(content=content), sandbox() as box:
                save(box.project)
                (box.own() / "baseline").write_bytes(content)

                self.assertTrue(forget(box.project))
                self.assertEqual(box.files(), {"diditdrift"})

    def test_unknown_files_are_left_alone(self) -> None:
        with sandbox() as box:
            save(box.project)
            (box.own() / "notes").write_bytes(b"mine")

            self.assertTrue(forget(box.project))
            self.assertEqual([path.name for path in box.own().iterdir()], ["notes"])
            self.assertIsNone(load(box.project))


class InterruptedWriteTests(StoreTestCase):
    def test_a_failure_at_any_step_leaves_no_baseline(self) -> None:
        for step in ("open", "fsync", "rename"):
            for error in (OSError(28, "canary-error", "/canary/path"), KeyboardInterrupt()):
                with self.subTest(step=step, error=type(error).__name__), sandbox() as box:
                    with open_project(str(box.project)) as project:
                        with open_state(project, create=True) as state:
                            with mock.patch.object(store.os, step, side_effect=error):
                                self.expect_failure(state, error)
                            self.assertFalse(state.has_baseline())

                    self.assertEqual(box.files(), {"diditdrift"})
                    save(box.project)
                    self.assertEqual(load(box.project), BASELINE)

    def test_a_failure_after_publication_takes_it_back(self) -> None:
        # A caller that is told about a failure must not find a baseline later.
        real_fsync, calls = os.fsync, []

        def fail_second(handle: int) -> None:
            calls.append(handle)
            if len(calls) == 2:
                raise KeyboardInterrupt
            real_fsync(handle)

        with sandbox() as box:
            with mock.patch.object(store.os, "fsync", side_effect=fail_second):
                with self.assertRaises(KeyboardInterrupt):
                    save(box.project)
            self.assertEqual(len(calls), 2)
            self.assertEqual(box.files(), {"diditdrift"})

    def expect_failure(self, state: store.ProjectState, error: BaseException) -> None:
        if isinstance(error, OSError):
            with self.assert_refused(GapReason.UNAVAILABLE_STATE):
                state.save(BASELINE)
        else:
            with self.assertRaises(type(error)):
                state.save(BASELINE)

    def test_a_killed_process_leaves_no_usable_baseline(self) -> None:
        kill = "os.kill(os.getpid(), signal.SIGKILL)"
        cases = (
            # name, code to run in the child, files it leaves behind
            ("before writing", kill, {"lock"}),
            ("before publishing", f"os.rename = lambda *a, **k: {kill}", {"lock", PARTIAL}),
        )
        for name, code, left in cases:
            with self.subTest(name), sandbox() as box:
                child = start_child(box.project, code)
                _, errors = child.communicate(timeout=30)

                self.assertEqual((child.returncode, errors), (-signal.SIGKILL, ""))
                self.assertEqual({path.name for path in box.own().iterdir()}, left)
                self.assertIsNone(load(box.project))  # This also cleans up.
                self.assertFalse(box.own().exists())

    def test_leftovers_of_a_killed_process_do_not_block_the_next_one(self) -> None:
        with sandbox() as box:
            kill = "os.rename = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)"
            start_child(box.project, kill).communicate(timeout=30)
            self.assertTrue((box.own() / PARTIAL).exists())

            save(box.project)

            self.assertEqual(load(box.project), BASELINE)
            self.assertFalse((box.own() / PARTIAL).exists())

    def test_a_failed_capture_leaves_nothing(self) -> None:
        with sandbox() as box:
            with open_project(str(box.project)) as project:
                with open_state(project, create=True) as state:
                    self.assertFalse(state.has_baseline())
            self.assertEqual(box.files(), {"diditdrift"})

    def test_an_oversized_baseline_is_not_saved(self) -> None:
        with sandbox() as box:
            save(box.project)
            size = (box.own() / "baseline").stat().st_size
            forget(box.project)
            with mock.patch.object(store, "MAX_BASELINE_BYTES", size - 1):
                with self.assert_refused(GapReason.BASELINE_TOO_LARGE):
                    save(box.project)
                self.assertEqual(box.files(), {"diditdrift"})
            with mock.patch.object(store, "MAX_BASELINE_BYTES", size):
                save(box.project)
                self.assertEqual(load(box.project), BASELINE)


class ConcurrencyTests(StoreTestCase):
    def test_a_locked_project_is_refused_at_once(self) -> None:
        with sandbox() as box, open_project(str(box.project)) as project:
            with open_state(project, create=True) as state:
                state.save(BASELINE)
                for use in (load, forget, save):
                    with self.subTest(use=use.__name__):
                        with self.assert_refused(GapReason.BASELINE_IN_USE):
                            use(box.project)
                save(box.other)  # Another project has a lock of its own.
            self.assertEqual(load(box.project), BASELINE)

    def test_the_lock_ends_with_its_process(self) -> None:
        with sandbox() as box:
            child = start_child(box.project, "print('locked', flush=True); time.sleep(60)")
            try:
                self.assertEqual(child.stdout.readline(), "locked\n")
                with self.assert_refused(GapReason.BASELINE_IN_USE):
                    save(box.project)
            finally:
                child.kill()
                child.communicate()

            save(box.project)
            self.assertEqual(load(box.project), BASELINE)

    def test_a_lock_on_a_removed_file_does_not_count(self) -> None:
        # Its previous owner can remove it after this process opened it, but before the lock.
        def replace_lock(box: Sandbox) -> None:
            (box.own() / "lock").unlink()
            (box.own() / "lock").touch(mode=0o600)

        def replace_directory(box: Sandbox) -> None:
            shutil.rmtree(box.own())
            box.own().mkdir(mode=0o700)
            (box.own() / "lock").touch(mode=0o600)

        changes: tuple[tuple[str, Callable[[Sandbox], object]], ...] = (
            ("lock removed", lambda box: (box.own() / "lock").unlink()),
            ("lock replaced", replace_lock),
            ("directory removed", lambda box: shutil.rmtree(box.own())),
            ("directory replaced", replace_directory),
            ("directory moved", lambda box: box.own().rename(box.home / "moved")),
        )
        for name, change in changes:
            with self.subTest(name), sandbox() as box:
                interfere = mock.Mock(side_effect=lambda *_: change(box))
                with mock.patch.object(store.fcntl, "flock", interfere):
                    with self.assert_refused(GapReason.BASELINE_IN_USE):
                        save(box.project)
                interfere.assert_called_once()

    def test_a_directory_that_is_just_being_removed_is_in_use(self) -> None:
        # Creating the lock in it fails, and macOS has two errors for that.
        real_open = os.open
        for number in (errno.ENOENT, errno.EINVAL):

            def fail_for_lock(path: str, *args: int, **options: int) -> int:
                if path == "lock":
                    raise OSError(number, "canary-error")
                return real_open(path, *args, **options)

            with self.subTest(errno.errorcode[number]), sandbox() as box:
                with mock.patch.object(store.os, "open", side_effect=fail_for_lock):
                    with self.assert_refused(GapReason.BASELINE_IN_USE):
                        save(box.project)

    def test_competing_processes_publish_one_whole_baseline(self) -> None:
        for _ in range(3):
            with sandbox() as box:
                children = [start_child(box.project, "") for _ in range(6)]
                results = []
                for child in children:
                    _, errors = child.communicate(timeout=30)
                    results.append((child.returncode, errors.strip().splitlines()[-1:]))

                refused = ["diditdrift.store.StateError: baseline_in_use"]
                too_late = ["diditdrift.store.StateError: existing_baseline"]
                self.assertEqual(results.count((0, [])), 1)
                for result in results:
                    self.assertIn(result, ((0, []), (1, refused), (1, too_late)))
                self.assertEqual(load(box.project), BASELINE)


class DamagedStateTests(StoreTestCase):
    def test_damaged_state_is_refused(self) -> None:
        with sandbox() as box:
            save(box.project)
            path = box.own() / "baseline"
            good = path.read_bytes()
            header, body = good.split(b"\n", 1)
            digit = good.index(b'"content":"') + 11
            flipped = b"0" if good[digit : digit + 1] != b"0" else b"1"
            cases = (
                ("empty", b""),
                ("cut off in the header", good[:30]),
                ("only a header", header),
                ("no content", header + b"\n"),
                ("cut off in the content", good[:-1]),
                ("cut in half", good[: len(good) // 2]),
                ("longer", good + b"\n"),
                ("twice", good + good),
                ("another name", b"x" + good),
                ("no version", good.replace(b" 1 ", b" ", 1)),
                ("a version that is not a number", good.replace(b" 1 ", b" one ", 1)),
                ("one other digit in a fingerprint", good[:digit] + flipped + good[digit + 1 :]),
                ("no header", body),
                ("a pickle", pickle.dumps(BASELINE)),
                ("not text", b"\xff" * 100),
            )
            for name, content in cases:
                with self.subTest(name):
                    path.write_bytes(content)
                    with self.assert_refused(GapReason.CORRUPT_BASELINE):
                        load(box.project)
            path.write_bytes(good)
            self.assertEqual(load(box.project), BASELINE)

    def test_every_partial_baseline_is_refused(self) -> None:
        with sandbox() as box:
            save(box.project, OTHER_BASELINE)
            good = (box.own() / "baseline").read_bytes()
        for length in range(len(good)):
            with self.subTest(length=length), self.assert_refused(GapReason.CORRUPT_BASELINE):
                store._decode(good[:length])

    def test_state_of_another_version_is_refused_as_such(self) -> None:
        with sandbox() as box:
            save(box.project)
            path = box.own() / "baseline"
            body = path.read_bytes().split(b"\n", 1)[1]
            for header in (b"diditdrift-baseline 2 x", b"diditdrift-baseline 10", b"%s 0 a b"):
                with self.subTest(header=header):
                    path.write_bytes(header.replace(b"%s", b"diditdrift-baseline") + b"\n" + body)
                    with self.assert_refused(GapReason.UNSUPPORTED_BASELINE):
                        load(box.project)

    def test_oversized_state_is_refused_unread(self) -> None:
        with sandbox() as box:
            save(box.project)
            os.truncate(box.own() / "baseline", store.MAX_BASELINE_BYTES + 1)  # Takes no space.

            with mock.patch.object(store, "_decode") as decode:
                with self.assert_refused(GapReason.CORRUPT_BASELINE):
                    load(box.project)
                decode.assert_not_called()

    def test_only_the_exact_format_is_accepted(self) -> None:
        def change(**values: object) -> Callable[[dict], object]:
            return lambda document: document.update(values)

        def change_input(number: int, **values: object) -> Callable[[dict], object]:
            return lambda document: document["inputs"][number].update(values)

        digest = "0" * 64
        short = "ab" * 31
        edits: tuple[tuple[str, Callable[[dict], object]], ...] = (
            ("an added field", change(added=1)),
            ("a missing field", lambda document: document.pop("secret")),
            ("a short secret", change(secret=short)),
            ("a secret that is not hexadecimal", change(secret="x" * 64)),
            ("a secret in capitals", lambda d: d.update(secret=d["secret"].upper())),
            ("another secret with the same values", change(secret="")),
            ("no checks", change(inputs=[])),
            ("checks of another type", change(inputs={})),
            ("a check of another type", change(inputs=[1])),
            ("a repeated check", lambda d: d["inputs"].append(d["inputs"][0])),
            ("text as an identity", change(directory=["1", "2"])),
            ("a truth value as an identity", change(directory=[True, 0])),
            ("a fraction as an identity", change(directory=[1.5, 0])),
            ("half an identity", change(directory=[1])),
            ("no identity", change(directory=None)),
            ("an unknown kind", change_input(0, kind="canary")),
            ("a kind with the fields of another", change_input(0, kind="csv")),
            ("an added field in a check", change_input(0, content_type="text")),
            ("an absolute path", change_input(0, path="/etc/hosts")),
            ("a path out of the project", change_input(0, path="../private")),
            ("a path that is not plain", change_input(0, path="./config")),
            ("a blank path", change_input(0, path="")),
            ("a path of another type", change_input(0, path=7)),
            ("a short fingerprint", change_input(0, content=digest[1:])),
            ("a fingerprint with a line break", change_input(0, content=digest + "\n")),
            ("a fingerprint in capitals", change_input(0, content="A" * 64)),
            ("a fingerprint of another type", change_input(0, content=None)),
            ("a repeated column", change_input(2, columns=[digest, digest], key_column=digest)),
            ("an unknown key column", change_input(2, key_column=digest)),
            ("a repeated row", change_input(2, rows=[[digest, digest]] * 2)),
            ("half a row", change_input(2, rows=[[digest]])),
            ("a raw key", change_input(2, rows=[["canary", digest]])),
            ("rows of another type", change_input(2, rows=None)),
        )
        self.assert_every_edit_refused(BASELINE, edits)

        with sandbox() as box:
            save(box.project)
            path = box.own() / "baseline"
            text = path.read_bytes().split(b"\n", 1)[1].decode()
            texts = (
                ("spaces", json.dumps(json.loads(text))),
                ("a repeated field", text.replace("{", '{"secret":"",', 1)),
                ("not a number", text.replace("[", "[NaN,", 1)),
                ("deep nesting", "[" * 5_000_000),
                ("a number that is too long", text.replace("[", "[" + "9" * 5000, 1)),
                ("another type", "null"),
            )
            for name, content in texts:
                with self.subTest(name):
                    path.write_bytes(with_checksum(content))
                    with self.assert_refused(GapReason.CORRUPT_BASELINE):
                        load(box.project)

            path.write_bytes(with_checksum(text))
            self.assertEqual(load(box.project), BASELINE)

    def test_only_the_exact_format_of_a_run_is_accepted(self) -> None:
        def change(**values: object) -> Callable[[dict], object]:
            return lambda document: document["suite"].update(values)

        def configure(**values: object) -> Callable[[dict], object]:
            return lambda document: document["suite"]["configuration"].update(values)

        def change_test(position: int, value: object) -> Callable[[dict], object]:
            def edit(document: dict) -> None:
                document["suite"]["tests"][0][position] = value

            return edit

        test_id, outcome, place, line = range(4)
        edits: tuple[tuple[str, Callable[[dict], object]], ...] = (
            ("no word about a run", lambda document: document.pop("suite")),
            ("a run of another type", lambda document: document.update(suite=[])),
            ("an added field", change(incomplete_reason=None)),
            ("a missing field", lambda document: document["suite"].pop("tests")),
            ("no tests", change(tests=[])),
            ("tests of another type", change(tests=None)),
            ("a repeated test", lambda d: d["suite"]["tests"].append(d["suite"]["tests"][0])),
            ("half a test", change(tests=[["a" * 64, "passed"]])),
            ("a raw test ID", change_test(test_id, "tests/test_a.py::canary")),
            ("a test ID in capitals", change_test(test_id, "A" * 64)),
            ("an unknown outcome", change_test(outcome, "canary")),
            ("no outcome", change_test(outcome, None)),
            ("an absolute place", change_test(place, "/etc/hosts")),
            ("a place out of the project", change_test(place, "../test_a.py")),
            ("a place that is not plain", change_test(place, "tests//test_a.py")),
            ("a place of another type", change_test(place, 7)),
            ("a line before the first", change_test(line, 0)),
            ("a truth value as a line", change_test(line, True)),
            ("a fraction as a line", change_test(line, 3.0)),
            ("text as a line", change_test(line, "3")),
            ("no settings", change(configuration=None)),
            ("an added setting", configure(canary="1")),
            ("a missing setting", lambda d: d["suite"]["configuration"].pop("root")),
            ("a raw root", configure(root="canary")),
            ("raw settings", configure(settings_fingerprint="-k canary")),
            ("a blank version", configure(pytest_version=" ")),
            ("a version of another type", configure(interpreter_version=3.14)),
        )
        self.assert_every_edit_refused(WITH_TESTS, edits)

    def assert_every_edit_refused(
        self, baseline: Baseline, edits: tuple[tuple[str, Callable[[dict], object]], ...]
    ) -> None:
        """Give every edit a valid checksum, so that only the validation can refuse it."""
        with sandbox() as box:
            save(box.project, baseline)
            path = box.own() / "baseline"
            good = path.read_bytes()
            for name, edit in edits:
                with self.subTest(name):
                    document = json.loads(good.split(b"\n", 1)[1])
                    edit(document)
                    path.write_bytes(with_checksum(json.dumps(document, separators=(",", ":"))))
                    with self.assert_refused(GapReason.CORRUPT_BASELINE):
                        load(box.project)
            path.write_bytes(good)
            self.assertEqual(load(box.project), baseline)

    def test_a_failed_read_gives_a_reason_without_its_text(self) -> None:
        with sandbox() as box:
            save(box.project)
            failure = OSError(5, "canary-error", "/canary/path")
            with open_project(str(box.project)) as project:
                with mock.patch.object(store.os, "fstat", side_effect=failure):
                    with self.assert_refused(GapReason.UNAVAILABLE_STATE):
                        with open_state(project) as state:
                            state.load()


def with_checksum(body: str) -> bytes:
    data = body.encode()
    return b"diditdrift-baseline 1 " + hashlib.sha256(data).hexdigest().encode() + b"\n" + data


class UnsafeStateTests(StoreTestCase):
    def test_links_in_the_state_are_refused_and_their_targets_kept(self) -> None:
        cases = (
            # name, what to replace by a link to a copy of it
            ("the shared directory", lambda box: box.shared),
            ("the project's directory", lambda box: box.own()),
            ("the baseline", lambda box: box.own() / "baseline"),
            ("the lock", lambda box: box.own() / "lock"),
        )
        for name, choose in cases:
            with self.subTest(name), sandbox() as box:
                save(box.project)
                path = choose(box)
                target = box.home / "elsewhere"
                path.rename(target)
                path.symlink_to(target)
                kept = target.read_bytes() if target.is_file() else sorted(target.rglob("*"))

                with self.assert_refused(GapReason.UNSAFE_STATE):
                    load(box.project)
                exists = name == "the baseline"
                with self.assert_refused(
                    GapReason.EXISTING_BASELINE if exists else GapReason.UNSAFE_STATE
                ):
                    save(box.project)
                if exists:
                    self.assertTrue(forget(box.project))  # Removes the link itself.
                else:
                    with self.assert_refused(GapReason.UNSAFE_STATE):
                        forget(box.project)

                left = target.read_bytes() if target.is_file() else sorted(target.rglob("*"))
                self.assertEqual(left, kept)

    def test_state_that_others_could_use_is_refused(self) -> None:
        for name in ("shared", "own", "baseline", "lock"):
            for extra in (0o040, 0o020, 0o010, 0o004, 0o002, 0o001):
                with self.subTest(name=name, extra=oct(extra)), sandbox() as box:
                    save(box.project)
                    path = {"shared": box.shared, "own": box.own()}.get(name, box.own() / name)
                    path.chmod(path.stat().st_mode | extra)

                    with self.assert_refused(GapReason.UNSAFE_STATE):
                        load(box.project)

    def test_state_of_another_user_is_refused(self) -> None:
        with sandbox() as box:
            save(box.project)
            with mock.patch.object(store.os, "geteuid", return_value=os.geteuid() + 1):
                for use in (load, save, forget):
                    with self.subTest(use=use.__name__):
                        with self.assert_refused(GapReason.UNSAFE_STATE):
                            use(box.project)
            self.assertEqual(load(box.project), BASELINE)

    def test_state_that_is_not_a_regular_file_is_refused_without_waiting(self) -> None:
        def make_pipe(path: Path) -> None:
            os.mkfifo(path, 0o600)

        for name in ("baseline", "lock"):
            for make in (make_pipe, lambda path: path.mkdir(mode=0o700)):
                with self.subTest(name=name, make=make.__name__), sandbox() as box:
                    save(box.project)
                    (box.own() / name).unlink()
                    make(box.own() / name)

                    with self.assertRaises(StateError) as raised:
                        load(box.project)
                    self.assertIn(
                        raised.exception.reason,
                        (GapReason.UNSAFE_STATE, GapReason.UNAVAILABLE_STATE),
                    )

    @unittest.skipIf(os.geteuid() == 0, "root can write everywhere")
    def test_a_state_directory_without_permission_is_unavailable(self) -> None:
        with sandbox() as box:
            box.home.mkdir(mode=0o500)
            try:
                with self.assert_refused(GapReason.UNAVAILABLE_STATE):
                    save(box.project)
            finally:
                box.home.chmod(0o700)

    def test_no_handle_is_left_open(self) -> None:
        with sandbox() as box:
            before = len(os.listdir("/dev/fd"))
            for _ in range(3):
                forget(box.project)
                save(box.project)
                load(box.project)
                (box.own() / "lock").chmod(0o644)
                with self.assertRaises(StateError):
                    load(box.project)
                (box.own() / "lock").chmod(0o600)
                forget(box.project)
            self.assertEqual(len(os.listdir("/dev/fd")), before)


class PrivacyTests(StoreTestCase):
    def test_state_holds_no_original_content(self) -> None:
        secret = b"synthetic comparison secret 0003"
        table = b"canary-id,canary-total\ncanary-1,canary-a\ncanary-2,canary-b\n"
        baseline = Baseline(
            secret,
            (
                SavedInput("prices", capture_file(b"canary", secret)),
                SavedInput("orders", capture_table(table, "canary-id", secret)),
            ),
        )
        with sandbox() as box:
            save(box.project, baseline)

            for path in box.shared.rglob("*"):
                stored = path.read_bytes() if path.is_file() else b""
                for private in (CANARY.encode(), CANARY.encode().hex().encode()):
                    self.assertNotIn(private, stored.lower())
                    self.assertNotIn(private, str(path.relative_to(box.home)).encode())

    def test_a_raw_test_id_or_setting_is_never_saved(self) -> None:
        test = replace(SUITE.tests[0], test_id="tests/test_a.py::canary")
        settings = replace(SUITE.configuration, settings_fingerprint="-k canary")
        for suite in (replace(SUITE, tests=(test,)), replace(SUITE, configuration=settings)):
            with self.subTest(suite=suite), sandbox() as box:
                with self.assert_refused(GapReason.CORRUPT_BASELINE):
                    save(box.project, Baseline(SECRET, (), suite))
                self.assertEqual(box.files(), {"diditdrift"})

    def test_a_baseline_does_not_show_its_secret(self) -> None:
        for text in (repr(BASELINE), str(BASELINE)):
            self.assertNotIn("synthetic comparison secret", text)
            self.assertNotIn(SECRET.hex(), text)

    def test_a_baseline_only_holds_what_belongs_together(self) -> None:
        file = capture_file(b"canary", SECRET)
        table = capture_table(b"id\n", "id", SECRET)
        self.assertIsInstance(file, FileSnapshot)
        self.assertIsInstance(table, TableSnapshot)
        cases = (
            # name, secret, inputs
            ("no checks", SECRET, ()),
            ("a short secret", b"canary", (SavedInput("a", file),)),
            ("another secret", OTHER_SECRET, (SavedInput("a", file),)),
            ("a path out of the project", SECRET, (SavedInput("../canary", file),)),
            ("a repeated check", SECRET, (SavedInput("a", file), SavedInput("a", file))),
        )
        for name, secret, inputs in cases:
            with self.subTest(name), self.assertRaises(ValueError) as raised:
                Baseline(secret, inputs)
            self.assertNotIn(CANARY, str(raised.exception))
        # One path can hold both kinds of check.
        Baseline(SECRET, (SavedInput("a", file), SavedInput("a", table)))

        test = SUITE.tests[0]
        suites = {
            "a run that stopped": replace(SUITE, incomplete_reason=GapReason.INTERRUPTED),
            "a run without tests": replace(SUITE, tests=()),
            "a repeated test": replace(SUITE, tests=(test, test)),
        }
        for path, line in (("../canary", 1), ("/canary", 1), ("a", 0), ("a", True), ("a", "1")):
            moved = replace(test, location=SourceLocation(path, line))
            suites[f"a test at {path}:{line!r}"] = replace(SUITE, tests=(moved,))
        for name, suite in suites.items():
            with self.subTest(name), self.assertRaises(ValueError) as raised:
                Baseline(SECRET, (SavedInput("a", file),), suite)
            self.assertNotIn(CANARY, str(raised.exception))
        # The tests alone are enough.
        Baseline(SECRET, (), SUITE)

    def test_an_error_only_states_reasons_of_the_store(self) -> None:
        for reason in GapReason:
            with self.subTest(reason=reason):
                if reason in STATE_REASONS:
                    self.assertIs(StateError(reason).reason, reason)
                else:
                    with self.assertRaises(ValueError):
                        StateError(reason)
