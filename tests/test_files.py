"""Synthetic projects on disk for safe, complete reads of selected files (M3).

Run with the rest of the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import dataclasses
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import chdir, contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest import mock

from diditdrift import files
from diditdrift.capture import capture_file, capture_projection, capture_table
from diditdrift.comparator import FileSnapshot, GapReason, TableSnapshot
from diditdrift.files import (
    DirectoryIdentity,
    Project,
    normalize_path,
    open_project,
    read_file,
    read_projection,
    read_table,
)
from support import recreate

SECRET = b"synthetic comparison secret 0001"
PRICES = b"tax: 5\n" * 40_000  # Several reads long.
ORDERS = b"id,total\nA,12.00\nB,17.00\n"

MISSING = GapReason.MISSING_INPUT
UNREADABLE = GapReason.UNREADABLE_INPUT
UNSAFE = GapReason.UNSAFE_PATH
CHANGED = GapReason.CHANGED_DURING_READ

REAL_OPEN = os.open  # For tests that replace os.open.


@contextmanager
def synthetic_project() -> Iterator[tuple[Path, Project]]:
    """Create a project next to a private file that no path may reach."""
    with tempfile.TemporaryDirectory() as directory:
        top = Path(directory).resolve()
        root = top / "project"
        (root / "config").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "config/pricing.json").write_bytes(PRICES)
        (root / "data/orders.csv").write_bytes(ORDERS)
        (top / "private.csv").write_bytes(ORDERS)
        with open_project(str(root)) as project:
            yield root, project


class CompleteReadTests(unittest.TestCase):
    def test_a_file_on_disk_gives_the_snapshot_of_its_content(self) -> None:
        with synthetic_project() as (root, project):
            baseline = capture_table(ORDERS, "id", SECRET)
            (root / "empty").touch()
            shutil.copy(root / "data/orders.csv", root / "caf\u00e9 \n.csv")

            self.assertEqual(
                read_file(project, "config/pricing.json", SECRET), capture_file(PRICES, SECRET)
            )
            self.assertEqual(read_file(project, "empty", SECRET), capture_file(b"", SECRET))
            for path in ("data/orders.csv", "caf\u00e9 \n.csv"):
                self.assertEqual(read_table(project, path, "id", SECRET), baseline)
                self.assertEqual(
                    read_projection(project, path, baseline, SECRET),
                    capture_projection(ORDERS, baseline, SECRET),
                )

    def test_uncommitted_edits_are_read_as_they_are_now(self) -> None:
        with synthetic_project() as (root, project):
            original = read_file(project, "config/pricing.json", SECRET)
            (root / "config/pricing.json").write_bytes(b"tax: 6\n")

            self.assertEqual(
                read_file(project, "config/pricing.json", SECRET), capture_file(b"tax: 6\n", SECRET)
            )
            self.assertNotEqual(read_file(project, "config/pricing.json", SECRET), original)

    def test_the_size_limit_only_concerns_tables(self) -> None:
        with synthetic_project() as (root, project):
            size = len(ORDERS)
            with mock.patch.object(files, "MAX_TABLE_BYTES", size):
                allowed = read_table(project, "data/orders.csv", "id", SECRET)
                self.assertIsInstance(allowed, TableSnapshot)

                (root / "data/orders.csv").write_bytes(ORDERS + b"\n")
                for refused in (
                    read_table(project, "data/orders.csv", "id", SECRET),
                    read_projection(project, "data/orders.csv", allowed, SECRET),
                ):
                    self.assertIs(refused, GapReason.FILE_TOO_LARGE)
                self.assertIsInstance(read_file(project, "data/orders.csv", SECRET), FileSnapshot)

    def test_a_table_over_the_real_limit_is_refused_unread(self) -> None:
        self.assertEqual(files.MAX_TABLE_BYTES, 100 * 1024 * 1024)
        with synthetic_project() as (root, project):
            os.truncate(root / "data/orders.csv", files.MAX_TABLE_BYTES + 1)  # Takes no space.

            with mock.patch.object(files.os, "open", side_effect=self.open_only_directories):
                table = read_table(project, "data/orders.csv", "id", SECRET)

            self.assertIs(table, GapReason.FILE_TOO_LARGE)

    def open_only_directories(self, path: str, flags: int, **options: int) -> int:
        self.assertTrue(flags & os.O_DIRECTORY, "a file was opened")
        return REAL_OPEN(path, flags, **options)


class UnsafePathTests(unittest.TestCase):
    def test_a_plain_path_stays_below_the_project(self) -> None:
        cases = (
            # path, plain form
            ("a", "a"),
            ("./a", "a"),
            ("a//b/./c/", "a/b/c"),
            ("..a/b..", "..a/b.."),
            (" a ", " a "),
            ("-", "-"),
            ("", None),
            (".", None),
            ("./", None),
            ("/", None),
            ("/a", None),
            ("//a", None),
            ("..", None),
            ("../a", None),
            ("a/../b", None),
            ("a/..", None),
            ("./../a", None),
            ("a\0b", None),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(normalize_path(path), expected)

    def test_a_path_out_of_the_project_is_never_opened(self) -> None:
        with synthetic_project() as (root, project):
            outside = str(root.parent / "private.csv")
            for path in ("../private.csv", "data/../../private.csv", outside, "", ".", "./data"):
                with self.subTest(path=path), mock.patch.object(files.os, "open") as opened:
                    self.assertIs(read_file(project, path, SECRET), UNSAFE)
                    self.assertIs(read_table(project, path, "id", SECRET), UNSAFE)
                    opened.assert_not_called()

    def test_links_are_never_followed(self) -> None:
        with synthetic_project() as (root, project):
            outside = root.parent
            links = (
                # link, target, path to read
                ("file", outside / "private.csv", "file"),
                ("inside", root / "data/orders.csv", "inside"),
                ("relative", Path("data/orders.csv"), "relative"),
                ("broken", Path("nowhere"), "broken"),
                ("itself", Path("itself"), "itself"),
                ("up", outside, "up/private.csv"),
                ("down", Path("data"), "down/orders.csv"),
                ("data/deep", outside, "data/deep/private.csv"),
                ("config/lost", Path("nowhere"), "config/lost/orders.csv"),
            )
            for link, target, path in links:
                with self.subTest(link):
                    (root / link).symlink_to(target)

                    self.assertIs(read_file(project, path, SECRET), UNSAFE)
                    self.assertIs(read_table(project, path, "id", SECRET), UNSAFE)

    def test_a_link_inside_a_moved_project_directory_is_harmless(self) -> None:
        # Reads start from the open directory. A link that takes its place leads nowhere.
        with synthetic_project() as (root, project):
            root.rename(root.with_name("moved"))
            decoy = root.with_name("decoy")
            (decoy / "config").mkdir(parents=True)
            (decoy / "config/pricing.json").write_bytes(b"decoy")
            root.symlink_to(decoy)

            self.assertEqual(
                read_file(project, "config/pricing.json", SECRET), capture_file(PRICES, SECRET)
            )

    def test_only_regular_files_are_opened(self) -> None:
        with synthetic_project() as (root, project):
            os.mkfifo(root / "pipe")
            # The path of a socket has to be short, so create it from inside the project.
            with chdir(root), socket.socket(socket.AF_UNIX) as listener:
                listener.bind("socket")
            for path in ("pipe", "socket", "data", "data/orders.csv/more"):
                with self.subTest(path):
                    self.assertIs(read_file(project, path, SECRET), UNSAFE)
        with open_project("/dev") as devices:
            for path in ("null", "zero"):
                with self.subTest(path):
                    self.assertIs(read_file(devices, path, SECRET), UNSAFE)


class MissingEvidenceTests(unittest.TestCase):
    def test_a_deletion_is_told_apart_from_a_failed_read(self) -> None:
        with synthetic_project() as (root, project):
            (root / "data/orders.csv").unlink()
            shutil.rmtree(root / "config")

            for path in ("data/orders.csv", "config/pricing.json", "never/there"):
                with self.subTest(path):
                    self.assertIs(read_file(project, path, SECRET), MISSING)
                    self.assertIs(read_table(project, path, "id", SECRET), MISSING)

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_a_file_without_permission_is_not_a_deletion(self) -> None:
        with synthetic_project() as (root, project):
            for path, locked in (("config/pricing.json", "config"), ("data/orders.csv",) * 2):
                with self.subTest(locked=locked):
                    mode = (root / locked).stat().st_mode
                    (root / locked).chmod(0)
                    try:
                        self.assertIs(read_file(project, path, SECRET), UNREADABLE)
                    finally:
                        (root / locked).chmod(mode)
                    self.assertIsInstance(read_file(project, path, SECRET), FileSnapshot)

    def test_a_failed_read_gives_a_reason_without_its_text(self) -> None:
        with synthetic_project() as (_, project):
            failure = OSError(5, "canary-error", "/canary/path")
            with mock.patch.object(files.os, "open", side_effect=failure):
                self.assertIs(read_file(project, "config/pricing.json", SECRET), UNREADABLE)

    def test_no_handle_is_left_open(self) -> None:
        with synthetic_project() as (root, project):
            (root / "link").symlink_to("data")
            before = open_handles()
            for path in ("config/pricing.json", "gone", "gone/deep", "link/x", "data", "../x"):
                for _ in range(3):
                    read_file(project, path, SECRET)
                    read_table(project, path, "id", SECRET)
            self.assertEqual(open_handles(), before)


def open_handles() -> int:
    """Count the open file descriptors of this process, on either platform."""
    return len(os.listdir("/dev/fd"))


class ChangeDuringReadTests(unittest.TestCase):
    """Edit a file halfway through its read. What was read then belongs to no single version."""

    def read_with(self, root: Path, project: Project, edit: Callable[[], object]) -> object:
        def capture(stream: BinaryIO) -> FileSnapshot | GapReason:
            first = stream.read(1000)
            edit()
            rest = b"".join(iter(lambda: stream.read(1000), b""))
            return capture_file(first + rest, SECRET)

        return files._read_input(project, "config/pricing.json", capture)

    def test_an_edit_during_the_read_is_incomplete(self) -> None:
        def write(root: Path, content: bytes, mode: str = "wb") -> None:
            with open(root / "config/pricing.json", mode) as file:
                file.write(content)

        def replace(root: Path, content: bytes) -> None:
            (root / "config/new").write_bytes(content)
            (root / "config/new").replace(root / "config/pricing.json")

        def swap_directory(root: Path) -> None:
            (root / "config").rename(root / "old")
            shutil.copytree(root / "old", root / "config")

        def link_directory(root: Path) -> None:
            (root / "config").rename(root / "old")
            (root / "config").symlink_to("old")

        def restore_times(root: Path) -> None:
            path = root / "config/pricing.json"
            status = path.stat()
            write(root, PRICES.replace(b"5", b"6"))
            os.utime(path, ns=(status.st_atime_ns, status.st_mtime_ns))

        edits: tuple[tuple[str, Callable[[Path], object]], ...] = (
            ("grown", lambda root: write(root, b"more", "ab")),
            ("shortened", lambda root: write(root, PRICES[:5000])),
            ("emptied", lambda root: write(root, b"")),
            ("rewritten at the same size", lambda root: write(root, PRICES.replace(b"5", b"6"))),
            ("rewritten with its old times restored", restore_times),
            ("replaced", lambda root: replace(root, b"tax: 6\n")),
            ("replaced by equal content", lambda root: replace(root, PRICES)),
            ("deleted", lambda root: (root / "config/pricing.json").unlink()),
            ("directory replaced by a copy", swap_directory),
            ("directory replaced by a link to itself", link_directory),
        )
        for name, edit in edits:
            with self.subTest(name), synthetic_project() as (root, project):
                self.assertIs(self.read_with(root, project, lambda: edit(root)), CHANGED)

    def test_an_edit_within_one_tick_of_the_clock_is_noticed(self) -> None:
        """Linux dates a change back to its last tick. This gives every system such a clock."""
        tick = 10_000_000
        exact = files._State.of

        def round_down(status: os.stat_result) -> files._State:
            state = exact(status)
            times = {name: getattr(state, name) // tick * tick for name in ("modified", "changed")}
            return dataclasses.replace(state, **times)

        with synthetic_project() as (root, project):
            path = root / "config/pricing.json"
            with mock.patch.object(files._State, "of", round_down):
                while time.time_ns() % tick > tick // 10:
                    pass  # Both edits have to fit into the same tick.
                path.write_bytes(PRICES)
                edit = partial(path.write_bytes, PRICES.replace(b"5", b"6"))
                self.assertIs(self.read_with(root, project, edit), CHANGED)

    def test_only_a_file_that_has_just_changed_is_waited_for(self) -> None:
        with synthetic_project() as (root, project):
            changed = (root / "config/pricing.json").stat().st_ctime_ns
            for age, waits in ((0, 1), (19_999_999, 1), (20_000_000, 0)):
                with (
                    self.subTest(age=age),
                    mock.patch.object(files.time, "time_ns", return_value=changed + age),
                    mock.patch.object(files.time, "sleep") as sleep,
                ):
                    self.assertIsInstance(
                        read_file(project, "config/pricing.json", SECRET), FileSnapshot
                    )
                    self.assertEqual(sleep.call_count, waits)

    def test_an_edit_elsewhere_is_no_change(self) -> None:
        with synthetic_project() as (root, project):
            expected = capture_file(PRICES, SECRET)

            self.assertEqual(self.read_with(root, project, lambda: None), expected)
            self.assertEqual(
                self.read_with(root, project, lambda: (root / "config/other").write_bytes(b"1")),
                expected,
            )

    def test_a_file_that_keeps_growing_is_not_read_forever(self) -> None:
        with synthetic_project() as (root, project):
            path = root / "config/pricing.json"
            chunks = []

            def capture(stream: BinaryIO) -> FileSnapshot | GapReason:
                class Growing:
                    seekable, tell = stream.seekable, stream.tell

                    def read(self, size: int) -> bytes:
                        if sum(map(len, chunks)) > len(PRICES):
                            raise AssertionError("read past the original size")
                        with open(path, "ab") as file:
                            file.write(b"x" * size)
                        chunks.append(stream.read(size))
                        return chunks[-1]

                return capture_file(Growing(), SECRET)

            self.assertIs(files._read_input(project, "config/pricing.json", capture), CHANGED)

    def test_a_file_that_is_swapped_before_it_is_opened_is_incomplete(self) -> None:
        swaps: tuple[tuple[str, Callable[[Path], object], GapReason], ...] = (
            ("a pipe", lambda path: os.mkfifo(path), CHANGED),
            ("a link", lambda path: path.symlink_to("../../private.csv"), UNSAFE),
            ("another file", lambda path: path.write_bytes(PRICES), CHANGED),
            ("nothing", lambda path: None, MISSING),
        )
        for name, put, expected in swaps:
            with self.subTest(name), synthetic_project() as (root, project):

                def swap_then_open(path: str, flags: int, **options: int) -> int:
                    if path == "pricing.json":
                        (root / "config/pricing.json").unlink()
                        put(root / "config/pricing.json")
                        # Otherwise opening a pipe would wait for a writer.
                        self.assertTrue(flags & os.O_NONBLOCK)
                    return REAL_OPEN(path, flags, **options)

                with mock.patch.object(files.os, "open", side_effect=swap_then_open):
                    self.assertIs(read_file(project, "config/pricing.json", SECRET), expected)

    def test_another_file_is_never_read_in_place_of_the_original(self) -> None:
        # Even if the original is back at its path, untouched, by the time the read has ended.
        with synthetic_project() as (root, project):
            decoy = root / "decoy"
            decoy.write_bytes(PRICES.replace(b"5", b"6"))

            def open_decoy(path: str, flags: int, **options: int) -> int:
                if path == "pricing.json":
                    return REAL_OPEN(decoy, flags)
                return REAL_OPEN(path, flags, **options)

            with mock.patch.object(files.os, "open", side_effect=open_decoy):
                self.assertIs(read_file(project, "config/pricing.json", SECRET), CHANGED)

    def test_any_difference_in_identity_or_metadata_counts(self) -> None:
        status = {
            "st_dev": 1,
            "st_ino": 2,
            "st_mode": 0o100600,
            "st_size": 4,
            "st_mtime_ns": 5,
            "st_ctime_ns": 6,
        }
        original = files._State.of(SimpleNamespace(**status))
        for name, value in status.items():
            with self.subTest(name):
                other = SimpleNamespace(**{**status, name: value + 1})
                self.assertNotEqual(files._State.of(other), original)

    def test_content_that_contradicts_its_size_is_unreadable(self) -> None:
        # Some virtual files state no size, or one that they do not fill.
        with synthetic_project() as (root, _):
            handle = os.open(root / "config/pricing.json", os.O_RDONLY)
            try:
                for size in (0, len(PRICES) - 1, len(PRICES) + 1):
                    with self.subTest(size=size):
                        os.lseek(handle, 0, os.SEEK_SET)
                        source = files._ExactFile(handle, size)
                        self.assertIs(capture_file(source, SECRET), UNREADABLE)
            finally:
                os.close(handle)


class DirectoryIdentityTests(unittest.TestCase):
    def test_a_replacement_at_the_same_path_is_another_directory(self) -> None:
        with synthetic_project() as (root, project):
            recreate(root)

            with open_project(str(root)) as replacement:
                self.assertEqual(replacement.path, project.path)
                self.assertFalse(replacement.identity.is_still(project.identity))

    def test_edits_and_moves_keep_the_directory(self) -> None:
        with synthetic_project() as (root, project):
            shutil.rmtree(root / "config")
            (root / "new").mkdir()
            os.utime(root, (1_000_000_000, 1_000_000_000))  # As when restoring an old copy.
            root.rename(root.with_name("away"))
            root.with_name("away").rename(root)

            with open_project(str(root)) as current:
                self.assertTrue(current.identity.is_still(project.identity))

    def test_a_reused_number_needs_a_creation_time_that_is_not_later(self) -> None:
        recorded = DirectoryIdentity(number=7, created=1000)
        cases = (
            # number, created, whether it is still the same directory
            (7, 1000, True),
            (7, 999, True),
            (7, 1001, False),
            (8, 1000, False),
        )
        for number, created, expected in cases:
            with self.subTest(number=number, created=created):
                self.assertIs(DirectoryIdentity(number, created).is_still(recorded), expected)

    def test_the_system_tells_when_a_directory_was_created(self) -> None:
        with synthetic_project() as (root, project):
            command = ["stat", "-f", "%B"] if sys.platform == "darwin" else ["stat", "-c", "%W"]
            stated = subprocess.run([*command, root], capture_output=True, text=True, check=True)
            if stated.stdout.strip() in ("0", "-"):
                self.skipTest("this file system keeps no creation times")

            self.assertEqual(project.identity.created // 1_000_000_000, int(stated.stdout))

    def test_a_link_to_the_project_gives_the_same_project(self) -> None:
        with synthetic_project() as (root, project):
            link = root.with_name("link")
            link.symlink_to(root)

            with open_project(str(link)) as linked:
                self.assertEqual((linked.path, linked.identity), (project.path, project.identity))

    def test_the_private_path_stays_out_of_the_repr(self) -> None:
        with synthetic_project() as (root, project):
            self.assertNotIn(root.name, repr(project))
