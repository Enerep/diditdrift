"""Observe the selected checks of a project, first for a baseline and then for a comparison.

This connects the reader, the test session, the store and the comparator. What it returns is all
that a renderer needs, so none of them reads a project or decides a verdict.
"""

import os
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import partial

from diditdrift.comparator import (
    FileSnapshot,
    Gap,
    GapReason,
    Report,
    SuiteRun,
    TableSnapshot,
    combine_reports,
    compare_file,
    compare_table,
    compare_tests,
    find_unusable_reason,
)
from diditdrift.files import Project, read_file, read_projection, read_table
from diditdrift.store import Baseline, SavedInput

_KINDS = {SuiteRun: "pytest", FileSnapshot: "file", TableSnapshot: "csv"}

_Capture = FileSnapshot | TableSnapshot | GapReason
_Read = Callable[[], _Capture]


@dataclass(frozen=True)
class Scope:
    """What the user wants to preserve. Paths are plain and relative to the project."""

    files: tuple[str, ...]
    table: tuple[str, str] | None  # Its path and the header of its key column.
    tests: bool  # True allows the capture to run them.


class CaptureError(Exception):
    """At least one selected check has no usable baseline, so there is nothing to save."""

    def __init__(self, problems: tuple[tuple[str | None, GapReason], ...]) -> None:
        super().__init__(", ".join(reason.value for _, reason in problems))
        self.problems = problems  # Each reason with its path. The tests have none.


@dataclass(frozen=True)
class Check:
    """One check with both of its observations."""

    name: str  # An alias like "csv-1", which is all that JSON shows of it.
    path: str | None  # None for a test suite.
    before: SuiteRun | FileSnapshot | TableSnapshot
    after: SuiteRun | FileSnapshot | TableSnapshot | GapReason

    @property
    def kind(self) -> str:
        return _KINDS[type(self.before)]


@dataclass(frozen=True)
class Comparison:
    """A report together with the checks that it is about, in capture order."""

    checks: tuple[Check, ...]
    report: Report


def capture_baseline(project: Project, scope: Scope) -> Baseline:
    """Record the current state of every selected check under a fresh secret."""
    secret = os.urandom(32)
    paths = [*scope.files]
    reads: list[_Read] = [partial(read_file, project, path, secret) for path in scope.files]
    if scope.table is not None:
        path, key_header = scope.table
        paths.append(path)
        reads.append(partial(read_table, project, path, key_header, secret))
    captures = [read() for read in reads]
    _require_usable(zip(paths, captures, strict=True))  # Or the tests would run for nothing.
    suite = None
    if scope.tests:
        suite, captures = _run_tests(project, secret, reads, captures)
        _require_usable([(None, find_unusable_reason(suite)), *zip(paths, captures, strict=True)])
    inputs = tuple(SavedInput(*saved) for saved in zip(paths, captures, strict=True))
    return Baseline(secret, inputs, suite)


def compare_with_baseline(project: Project, baseline: Baseline) -> Comparison:
    """Observe the same checks again, which runs the tests if they are among them.

    The baseline stays as it is.
    """
    reads: list[_Read] = [
        partial(read_file, project, saved.path, baseline.secret)
        if isinstance(saved.snapshot, FileSnapshot)
        else partial(read_projection, project, saved.path, saved.snapshot, baseline.secret)
        for saved in baseline.inputs
    ]
    captures = [read() for read in reads]
    checks = []
    reports = []
    if baseline.suite is not None:
        suite, captures = _run_tests(project, baseline.secret, reads, captures)
        checks.append(Check("pytest-1", None, baseline.suite, suite))
        reports.append(compare_tests("pytest-1", baseline.suite, suite))
    numbers: Counter[str] = Counter()
    for saved, current in zip(baseline.inputs, captures, strict=True):
        kind = _KINDS[type(saved.snapshot)]
        numbers[kind] += 1
        name = f"{kind}-{numbers[kind]}"
        compare = compare_file if isinstance(saved.snapshot, FileSnapshot) else compare_table
        checks.append(Check(name, saved.path, saved.snapshot, current))
        reports.append(compare(name, saved.snapshot, current))
    return Comparison(tuple(checks), combine_reports(*reports))


def compare_nothing(reason: GapReason) -> Comparison:
    """Report why there is nothing to compare, which is never a clean result."""
    return Comparison((), Report((), (), (Gap(None, reason, None),)))


def _require_usable(observed: Iterable[tuple[str | None, object]]) -> None:
    """Refuse a baseline with a gap in it, and name every one of them."""
    problems = tuple((path, found) for path, found in observed if isinstance(found, GapReason))
    if problems:
        raise CaptureError(problems)


def _run_tests(
    project: Project, secret: bytes, reads: Sequence[_Read], captures: Sequence[_Capture]
) -> tuple[SuiteRun, list[_Capture]]:
    """Run the tests, then read every input again, because the tests can write to it."""
    # Only this can start a program. Loading it here keeps that out of every other command.
    from diditdrift.pytest_session import run_suite

    suite = run_suite(project, secret)
    changed = GapReason.CHANGED_DURING_TESTS
    return suite, [
        capture if read() == capture else changed
        for read, capture in zip(reads, captures, strict=True)
    ]
