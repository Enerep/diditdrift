"""Observe the selected checks of a project, first for a baseline and then for a comparison.

This connects the reader, the store and the comparator. What it returns is all that a renderer
needs, so none of them reads a project or decides a verdict.
"""

import os
from collections import Counter
from dataclasses import dataclass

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
)
from diditdrift.files import Project, read_file, read_projection, read_table
from diditdrift.store import Baseline, SavedInput

_KINDS = {SuiteRun: "pytest", FileSnapshot: "file", TableSnapshot: "csv"}


@dataclass(frozen=True)
class Scope:
    """What the user wants to preserve. Paths are plain and relative to the project."""

    files: tuple[str, ...]
    table: tuple[str, str] | None  # Its path and the header of its key column.


class CaptureError(Exception):
    """At least one selected check has no usable baseline, so there is nothing to save."""

    def __init__(self, problems: tuple[tuple[str, GapReason], ...]) -> None:
        super().__init__(", ".join(reason.value for _, reason in problems))
        self.problems = problems  # Each path with its reason.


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
    captures: list[tuple[str, FileSnapshot | TableSnapshot | GapReason]] = [
        (path, read_file(project, path, secret)) for path in scope.files
    ]
    if scope.table is not None:
        path, key_header = scope.table
        captures.append((path, read_table(project, path, key_header, secret)))
    problems = tuple((path, found) for path, found in captures if isinstance(found, GapReason))
    if problems:
        raise CaptureError(problems)
    return Baseline(secret, tuple(SavedInput(path, snapshot) for path, snapshot in captures))


def compare_with_baseline(project: Project, baseline: Baseline) -> Comparison:
    """Observe the same checks again. The baseline stays as it is."""
    checks = []
    reports = []
    numbers: Counter[str] = Counter()
    for saved in baseline.inputs:
        kind = _KINDS[type(saved.snapshot)]
        numbers[kind] += 1
        name = f"{kind}-{numbers[kind]}"
        if isinstance(saved.snapshot, FileSnapshot):
            current = read_file(project, saved.path, baseline.secret)
            reports.append(compare_file(name, saved.snapshot, current))
        else:
            current = read_projection(project, saved.path, saved.snapshot, baseline.secret)
            reports.append(compare_table(name, saved.snapshot, current))
        checks.append(Check(name, saved.path, saved.snapshot, current))
    return Comparison(tuple(checks), combine_reports(*reports))


def compare_nothing(reason: GapReason) -> Comparison:
    """Report why there is nothing to compare, which is never a clean result."""
    return Comparison((), Report((), (), (Gap(None, reason, None),)))
