"""Read selected files below the project directory without trusting their paths.

The rules come from docs/architecture.md. Every path component is opened relative to a directory
that is already open, and links are never followed, so a read cannot leave the project. A file that
cannot be read safely and completely gives a bounded reason. No path or system text gets out.
"""

import errno
import io
import os
import stat
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import BinaryIO, TypeVar

from diditdrift.capture import capture_file, capture_projection, capture_table
from diditdrift.comparator import FileSnapshot, GapReason, TableSnapshot

MAX_TABLE_BYTES = 100 * 1024 * 1024

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Without O_NONBLOCK, a pipe that replaces a file after the check could block forever.
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

# Linux dates every change back to the last tick of its clock, which is up to 10 ms ago.
_TWO_TICKS = 20_000_000  # Nanoseconds.

_Snapshot = TypeVar("_Snapshot", FileSnapshot, TableSnapshot)


@dataclass(frozen=True)
class DirectoryIdentity:
    """What tells a directory apart from another one at the same path."""

    number: int
    created: int  # Nanoseconds, or 0 where the system does not say.

    def is_still(self, earlier: "DirectoryIdentity") -> bool:
        """Accept the same directory, whose creation time only ever moves back.

        A system can give the number of a deleted directory to a new one, which is then younger.
        Restoring an old modification time on macOS makes the original look older than it was.
        """
        return self.number == earlier.number and self.created <= earlier.created


@dataclass(frozen=True)
class Project:
    """The directory that a command works in, held open so that every read stays below it."""

    handle: int
    path: str = field(repr=False)  # Canonical and absolute, so it never belongs in a report.
    identity: DirectoryIdentity


@contextmanager
def open_project(path: str = ".") -> Iterator[Project]:
    """Open a project directory. Raise OSError if that is not possible."""
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield Project(handle, os.path.realpath(path), _identify_directory(handle))
    finally:
        os.close(handle)


def normalize_path(path: str) -> str | None:
    """Give a relative path its plain form, or None if it could lead out of the project."""
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if path.startswith("/") or not parts or ".." in parts or "\0" in path:
        return None
    return "/".join(parts)


def read_file(project: Project, path: str, secret: bytes) -> FileSnapshot | GapReason:
    """Capture the exact bytes of one file. Its size is not limited."""
    return _read_input(project, path, partial(capture_file, secret=secret))


def read_table(
    project: Project, path: str, key_header: str, secret: bytes
) -> TableSnapshot | GapReason:
    """Capture an original table."""
    capture = partial(capture_table, key_header=key_header, secret=secret)
    return _read_input(project, path, capture, MAX_TABLE_BYTES)


def read_projection(
    project: Project, path: str, baseline: TableSnapshot, secret: bytes
) -> TableSnapshot | GapReason:
    """Capture a current table through the columns of its baseline."""
    capture = partial(capture_projection, baseline=baseline, secret=secret)
    return _read_input(project, path, capture, MAX_TABLE_BYTES)


def _read_input(
    project: Project,
    path: str,
    capture: Callable[[BinaryIO], _Snapshot | GapReason],
    max_bytes: int | None = None,
) -> _Snapshot | GapReason:
    """Capture one regular file, unless it changes or moves before the read has ended."""
    if normalize_path(path) != path:
        return GapReason.UNSAFE_PATH
    try:
        with _open_parent(project, path) as (parent, name):
            # Look first, because opening a device can already have an effect.
            original = _State.of(os.stat(name, dir_fd=parent, follow_symlinks=False))
            if not stat.S_ISREG(original.mode):
                return GapReason.UNSAFE_PATH
            if max_bytes is not None and original.size > max_bytes:
                return GapReason.FILE_TOO_LARGE
            if time.time_ns() - original.changed < _TWO_TICKS:
                # A further change within the same tick would look like this one.
                time.sleep(_TWO_TICKS / 1_000_000_000)
            handle = os.open(name, _FILE_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        return GapReason.MISSING_INPUT
    except OSError as error:
        return _explain(error)
    try:
        # Something else may have taken the place of the file before it was opened.
        if _State.of(os.fstat(handle)) != original:
            return GapReason.CHANGED_DURING_READ
        snapshot = capture(_ExactFile(handle, original.size))
        # The path still has to lead to the same file, and nothing about that may have changed.
        with _open_parent(project, path) as (parent, name):
            current = _State.of(os.stat(name, dir_fd=parent, follow_symlinks=False))
    except OSError:
        return GapReason.CHANGED_DURING_READ
    finally:
        os.close(handle)
    return snapshot if current == original else GapReason.CHANGED_DURING_READ


@contextmanager
def _open_parent(project: Project, path: str) -> Iterator[tuple[int, str]]:
    """Open the directory that holds an input, one component at a time, and name the input."""
    *directories, name = path.split("/")
    parent = os.dup(project.handle)
    try:
        for directory in directories:
            child = os.open(directory, _DIRECTORY_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent, name
    finally:
        os.close(parent)


def _explain(error: OSError) -> GapReason:
    """Tell a path that must not be followed from one that cannot be read right now."""
    # Systems differ in which of the two they give for a link in place of a directory.
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
        return GapReason.UNSAFE_PATH
    return GapReason.UNREADABLE_INPUT


@dataclass(frozen=True)
class _State:
    """The identity and metadata of a file. Any write or replacement changes at least one."""

    device: int
    number: int
    mode: int
    size: int
    modified: int
    changed: int

    @classmethod
    def of(cls, status: os.stat_result) -> "_State":
        return cls(
            device=status.st_dev,
            number=status.st_ino,
            mode=status.st_mode,
            size=status.st_size,
            modified=status.st_mtime_ns,
            changed=status.st_ctime_ns,
        )


class _ExactFile(io.FileIO):
    """An open file that has to end at its original size, so a growing one is not read forever."""

    def __init__(self, handle: int, size: int) -> None:
        super().__init__(handle, closefd=False)
        self._unread = size

    def read(self, size: int = -1) -> bytes:
        chunk = super().read(size) or b""
        if len(chunk) > self._unread or (self._unread and not chunk):
            raise OSError("an input changed its size")
        self._unread -= len(chunk)
        return chunk


def _identify_directory(handle: int) -> DirectoryIdentity:
    status = os.fstat(handle)
    if sys.platform == "linux":
        return DirectoryIdentity(status.st_ino, _read_linux_creation_time(handle, status.st_ino))
    return DirectoryIdentity(status.st_ino, int(getattr(status, "st_birthtime", 0) * 1_000_000_000))


def _read_linux_creation_time(handle: int, number: int) -> int:
    """Ask Linux for a creation time in nanoseconds, which Python 3.14 still leaves out of stat."""
    try:
        import ctypes  # Only needed here, and missing from some builds of Python.

        statx = ctypes.CDLL(None).statx
    except (ImportError, AttributeError, OSError):
        return 0
    empty_path, creation_time = 0x1000, 0x800  # AT_EMPTY_PATH and STATX_BTIME
    result = ctypes.create_string_buffer(256)
    if statx(handle, b"", empty_path, creation_time, result) != 0:
        return 0
    # The kernel fixes the layout of struct statx. The inode number shows that it was read right.
    known, inode, seconds, nanoseconds = struct.unpack_from("=I28xQ40xqI", result.raw)
    if inode != number or not known & creation_time:
        return 0
    return seconds * 1_000_000_000 + nanoseconds
