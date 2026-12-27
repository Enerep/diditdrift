"""Keep one private baseline per project directory in the user's local state.

The design comes from docs/architecture.md. A project gets a directory with an opaque name that
only its owner can use. Whoever holds the lock in it may read, save or forget its one baseline. A
baseline appears in full or not at all, and is never overwritten. Every failure is reduced to a
bounded reason, because system errors quote paths and parsers quote what they read.
"""

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from functools import wraps
from typing import ParamSpec, TypeVar

from diditdrift.capture import identify_secret
from diditdrift.comparator import (
    STATE_REASONS,
    FileSnapshot,
    GapReason,
    ObservedTest,
    Outcome,
    RowSnapshot,
    RunConfiguration,
    SourceLocation,
    SuiteRun,
    TableSnapshot,
    find_unusable_reason,
)
from diditdrift.files import DirectoryIdentity, Project, normalize_path

# Enough for the largest table that a capture accepts, together with a large test suite.
MAX_BASELINE_BYTES = 64 * 1024 * 1024

_FORMAT = b"diditdrift-baseline"
_VERSION = b"1"
_DIGEST = re.compile("[0-9a-f]{64}")

_APPLICATION = "diditdrift"
_BASELINE = "baseline"
_PARTIAL = "baseline.partial"
_LOCK = "lock"

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

_Parameters = ParamSpec("_Parameters")
_Result = TypeVar("_Result")


class StateError(Exception):
    """The saved state cannot be used. Only the reason is kept."""

    def __init__(self, reason: GapReason) -> None:
        if reason not in STATE_REASONS:
            raise ValueError("the store cannot state this reason")
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class SavedInput:
    """One protected file or table with the project-relative path that it was read from."""

    path: str
    snapshot: FileSnapshot | TableSnapshot


@dataclass(frozen=True)
class Baseline:
    """The frozen scope of a comparison and everything observed in it before the edit."""

    secret: bytes = field(repr=False)
    inputs: tuple[SavedInput, ...]
    suite: SuiteRun | None = None  # None if the tests are not part of the scope.

    def __post_init__(self) -> None:
        if self.suite is None:
            if not self.inputs:
                raise ValueError("a baseline needs at least one check")
        elif find_unusable_reason(self.suite) is not None:
            raise ValueError("a saved run must be complete")
        elif not all(_is_below_project(test.location) for test in self.suite.tests):
            raise ValueError("a saved test must have a place below the project")
        secret_id = identify_secret(self.secret)
        for saved in self.inputs:
            if normalize_path(saved.path) != saved.path:
                raise ValueError("a saved path must stay below the project")
            if saved.snapshot.secret_id != secret_id:
                raise ValueError("a snapshot must belong to the secret of its baseline")
        if len({(saved.path, type(saved.snapshot)) for saved in self.inputs}) != len(self.inputs):
            raise ValueError("a check must not be repeated")


def _is_below_project(place: SourceLocation) -> bool:
    is_line = type(place.line) is int and place.line >= 1
    return is_line and normalize_path(place.path) == place.path


def _reduced_to_reason(
    function: Callable[_Parameters, _Result],
) -> Callable[_Parameters, _Result]:
    """Turn a system error into a StateError that keeps nothing of it."""

    @wraps(function)
    def call(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Result:
        try:
            return function(*args, **kwargs)
        except OSError as error:
            # Systems differ in which of the two they give for a link in place of a directory.
            linked = error.errno in (errno.ELOOP, errno.ENOTDIR)
        # Raised here and not in the handler, which would attach the original error.
        raise StateError(GapReason.UNSAFE_STATE if linked else GapReason.UNAVAILABLE_STATE)

    return call


@contextmanager
def open_state(project: Project, *, create: bool = False) -> Iterator["ProjectState | None"]:
    """Lock the state of one project. Without any, create it or give None.

    It only outlives this block with a baseline in it, so a failed capture leaves nothing behind.
    """
    state = _lock_state(project, create)
    try:
        yield state
    finally:
        if state is not None:
            state.close()


class ProjectState:
    """The private directory of one project, for as long as its lock is held."""

    def __init__(
        self, identity: DirectoryIdentity, shared: int, name: str, own: int, handles: ExitStack
    ) -> None:
        self._identity = identity
        self._shared = shared
        self._name = name
        self._own = own
        self._handles = handles

    @_reduced_to_reason
    def has_baseline(self) -> bool:
        return _BASELINE in os.listdir(self._own)

    @_reduced_to_reason
    def load(self) -> Baseline | None:
        """Read the baseline, or give None if there is none."""
        try:
            handle = os.open(
                _BASELINE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._own
            )
        except FileNotFoundError:
            return None
        try:
            status = _require_private(handle, stat.S_ISREG)
            if status.st_size > MAX_BASELINE_BYTES:
                raise StateError(GapReason.CORRUPT_BASELINE)
            with open(handle, "rb", closefd=False) as file:
                data = file.read(MAX_BASELINE_BYTES)
        finally:
            os.close(handle)
        baseline, identity = _decode(data)
        if not self._identity.is_still(identity):
            raise StateError(GapReason.REPLACED_DIRECTORY)
        return baseline

    @_reduced_to_reason
    def save(self, baseline: Baseline) -> None:
        """Publish a baseline in one step. If this raises, then nothing was saved."""
        if self.has_baseline():
            raise StateError(GapReason.EXISTING_BASELINE)
        data = _encode(baseline, self._identity)
        if len(data) > MAX_BASELINE_BYTES:
            raise StateError(GapReason.BASELINE_TOO_LARGE)
        # A baseline that cannot be read back would only be missed after the edit.
        if _decode(data) != (baseline, self._identity):
            raise StateError(GapReason.CORRUPT_BASELINE)
        try:
            self._remove(_PARTIAL)  # A process that was killed may have left one.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            handle = os.open(_PARTIAL, flags, 0o600, dir_fd=self._own)
            with open(handle, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(handle)
            os.rename(_PARTIAL, _BASELINE, src_dir_fd=self._own, dst_dir_fd=self._own)
            os.fsync(self._own)
        except BaseException:
            self._remove(_BASELINE)
            raise

    @_reduced_to_reason
    def forget(self) -> bool:
        """Remove the baseline together with its secret, and tell whether there was one."""
        found = self.has_baseline()
        self._remove(_BASELINE)
        self._remove(_PARTIAL)
        return found

    def close(self) -> None:
        """Release the lock, after removing a directory that holds no baseline."""
        with self._handles, suppress(OSError):
            if _BASELINE not in os.listdir(self._own):
                self._remove(_PARTIAL)
                self._remove(_LOCK)
                # This fails if anything else is in there, which is then not ours to remove.
                os.rmdir(self._name, dir_fd=self._shared)

    def _remove(self, name: str) -> None:
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=self._own)


@_reduced_to_reason
def _lock_state(project: Project, create: bool) -> ProjectState | None:
    name = hashlib.sha256(os.fsencode(project.path)).hexdigest()
    with ExitStack() as handles:
        shared = _open_shared_directory(project, create)
        if shared is None:
            return None
        handles.callback(os.close, shared)
        own = _open_private_directory(shared, name, create)
        if own is None:
            if create:  # Another command has just removed it again.
                raise StateError(GapReason.BASELINE_IN_USE)
            return None
        handles.callback(os.close, own)
        try:
            lock = os.open(_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=own)
            handles.callback(os.close, lock)
            _require_private(lock, stat.S_ISREG)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Its previous owner may have removed the file, and then others lock a new one.
            current = os.stat(f"{name}/{_LOCK}", dir_fd=shared, follow_symlinks=False)
            locked = os.path.samestat(current, os.fstat(lock))
        except OSError as error:
            # Another process has the lock (EAGAIN) or has just removed the directory. macOS has
            # two errors for creating a file in one that is being removed.
            if error.errno not in (errno.EAGAIN, errno.ENOENT, errno.EINVAL):
                raise
            locked = False
        if not locked:
            raise StateError(GapReason.BASELINE_IN_USE)
        return ProjectState(project.identity, shared, name, own, handles.pop_all())


def _open_shared_directory(project: Project, create: bool) -> int | None:
    """Open the directory that holds the state of every project."""
    home = os.path.realpath(_find_state_home())
    if create:
        # An edit to a project around its own baseline, like a home directory, could reach it.
        state = os.path.join(home, _APPLICATION)
        if os.path.commonpath([project.path, state]) == project.path:
            raise StateError(GapReason.STATE_INSIDE_PROJECT)
        os.makedirs(home, 0o700, exist_ok=True)
    try:
        parent = os.open(home, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        return None
    try:
        return _open_private_directory(parent, _APPLICATION, create)
    finally:
        os.close(parent)


def _find_state_home() -> str:
    """Follow the convention of the platform. XDG_STATE_HOME has to be absolute to count."""
    chosen = os.environ.get("XDG_STATE_HOME", "")
    if os.path.isabs(chosen):
        return chosen
    home = "~/Library/Application Support" if sys.platform == "darwin" else "~/.local/state"
    return os.path.expanduser(home)


def _open_private_directory(parent: int, name: str, create: bool) -> int | None:
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    try:
        handle = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        return None
    try:
        _require_private(handle, stat.S_ISDIR)
    except BaseException:
        os.close(handle)
        raise
    return handle


def _require_private(handle: int, is_expected_type: Callable[[int], bool]) -> os.stat_result:
    """Refuse state that another user owns or could have read or changed."""
    status = os.fstat(handle)
    shared = status.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
    if status.st_uid != os.geteuid() or shared or not is_expected_type(status.st_mode):
        raise StateError(GapReason.UNSAFE_STATE)
    return status


def _encode(baseline: Baseline, identity: DirectoryIdentity) -> bytes:
    """Write a version and a checksum, followed by a single form of the content."""
    document = {
        "directory": [identity.number, identity.created],
        "secret": baseline.secret.hex(),
        "inputs": [_encode_input(saved) for saved in baseline.inputs],
        "suite": _encode_suite(baseline.suite),
    }
    body = json.dumps(document, separators=(",", ":")).encode("ascii")
    return b" ".join((_FORMAT, _VERSION, _checksum(body))) + b"\n" + body


def _encode_input(saved: SavedInput) -> dict[str, object]:
    if isinstance(saved.snapshot, FileSnapshot):
        return {"kind": "file", "path": saved.path, "content": saved.snapshot.fingerprint}
    return {
        "kind": "csv",
        "path": saved.path,
        "columns": saved.snapshot.columns,
        "key_column": saved.snapshot.key_column,
        "rows": [(row.key, row.values) for row in saved.snapshot.rows],
    }


def _encode_suite(suite: SuiteRun | None) -> dict[str, object] | None:
    if suite is None:
        return None
    return {
        "configuration": asdict(suite.configuration),
        "tests": [
            (test.test_id, test.outcome.value, test.location.path, test.location.line)
            for test in suite.tests
        ],
    }


def _decode(data: bytes) -> tuple[Baseline, DirectoryIdentity]:
    """Rebuild a baseline, accepting nothing but what this version would write."""
    header, _, body = data.partition(b"\n")
    name, _, rest = header.partition(b" ")
    version, _, checksum = rest.partition(b" ")
    if name != _FORMAT or not version.isdigit():
        raise StateError(GapReason.CORRUPT_BASELINE)
    if version != _VERSION:
        raise StateError(GapReason.UNSUPPORTED_BASELINE)
    if checksum != _checksum(body):
        raise StateError(GapReason.CORRUPT_BASELINE)
    try:
        document = json.loads(body)
        number, created = document["directory"]
        if type(number) is not int or type(created) is not int:
            raise TypeError("a directory is identified by whole numbers")
        identity = DirectoryIdentity(number, created)
        secret = bytes.fromhex(document["secret"])
        secret_id = identify_secret(secret)
        inputs = tuple(_decode_input(entry, secret_id) for entry in document["inputs"])
        baseline = Baseline(secret, inputs, _decode_suite(document["suite"]))
        # Anything left out, added, repeated or of another type makes a difference here.
        faithful = _encode(baseline, identity) == data
    except (AttributeError, LookupError, RecursionError, TypeError, ValueError):
        faithful = False
    if not faithful:
        raise StateError(GapReason.CORRUPT_BASELINE)
    return baseline, identity


def _decode_input(entry: dict[str, object], secret_id: str) -> SavedInput:
    if entry["kind"] == "file":
        return SavedInput(entry["path"], FileSnapshot(secret_id, _digest(entry["content"])))
    table = TableSnapshot(
        secret_id=secret_id,
        columns=tuple(_digest(column) for column in entry["columns"]),
        key_column=_digest(entry["key_column"]),
        rows=tuple(RowSnapshot(_digest(key), _digest(values)) for key, values in entry["rows"]),
    )
    return SavedInput(entry["path"], table)


def _decode_suite(entry: dict[str, object] | None) -> SuiteRun | None:
    if entry is None:
        return None
    configuration = RunConfiguration(**entry["configuration"])
    _digest(configuration.root)
    _digest(configuration.settings_fingerprint)
    tests = tuple(
        ObservedTest(_digest(test_id), Outcome(outcome), SourceLocation(path, line))
        for test_id, outcome, path, line in entry["tests"]
    )
    return SuiteRun(tests, configuration, None)


def _digest(value: str) -> str:
    if not _DIGEST.fullmatch(value):
        raise ValueError("not a fingerprint")
    return value


def _checksum(body: bytes) -> bytes:
    """Find accidental damage. A flipped digit would otherwise look like a changed value."""
    return hashlib.sha256(body).hexdigest().encode("ascii")
