"""Compare two recorded test runs in memory.

The rules come from docs/mvp.md and the report shape from docs/architecture.md. Every result
depends only on the arguments, with no I/O, clocks or randomness.
"""

from collections.abc import Iterable
from dataclasses import dataclass, fields
from enum import Enum


class Outcome(Enum):
    """The normalized result of one test."""

    PASSED = "passed"
    FAILED = "failed"  # Also covers test errors and strict XPASS failures.
    SKIPPED = "skipped"
    XFAILED = "xfailed"
    XPASSED = "xpassed"


class Severity(Enum):
    """How much a finding matters. Context never affects the verdict."""

    BROKEN = "broken"
    REVIEW = "review"
    CONTEXT = "context"


class Verdict(Enum):
    """The decision for a whole report, highest precedence first."""

    INCOMPLETE = "incomplete"
    REGRESSED = "regressed"
    REVIEW = "review"
    STABLE = "stable"


EXIT_CODES = {
    Verdict.INCOMPLETE: 2,
    Verdict.REGRESSED: 1,
    Verdict.REVIEW: 3,
    Verdict.STABLE: 0,
}


class Side(Enum):
    """Which of the two runs a gap belongs to."""

    BEFORE = "before"
    AFTER = "after"


class GapReason(Enum):
    """Why the evidence cannot support a comparison."""

    # Stated by the collector.
    COLLECTION_ERROR = "collection_error"
    INTERRUPTED = "interrupted"
    # Detected by the comparator.
    EMPTY_RUN = "empty_run"
    DUPLICATE_TEST_IDS = "duplicate_test_ids"
    INCOMPATIBLE_SETTINGS = "incompatible_settings"


@dataclass(frozen=True, order=True)
class SourceLocation:
    """A project-relative path and line number, sorted by path and then by line."""

    path: str
    line: int


@dataclass(frozen=True)
class ObservedTest:
    """One test in one run. Its ID is opaque: matched exactly and never used for sorting."""

    test_id: str
    outcome: Outcome
    location: SourceLocation

    def __post_init__(self) -> None:
        _require_text("test_id", self.test_id)
        # Two equal raw values would otherwise look like an unchanged, stable test.
        if not isinstance(self.outcome, Outcome):
            raise TypeError("outcome must be an Outcome")


@dataclass(frozen=True)
class RunConfiguration:
    """Everything that must be equal before two runs are comparable."""

    root: str
    interpreter_version: str
    pytest_version: str
    settings_fingerprint: str
    adapter_version: str

    def __post_init__(self) -> None:
        for field in fields(self):
            _require_text(field.name, getattr(self, field.name))


@dataclass(frozen=True)
class SuiteRun:
    """One test session. Nothing has a default, so completeness must be stated."""

    tests: tuple[ObservedTest, ...]
    configuration: RunConfiguration | None  # None is only allowed for an incomplete run.
    incomplete_reason: GapReason | None  # None states that the session finished.

    def __post_init__(self) -> None:
        if self.configuration is None:
            if self.incomplete_reason is None:
                raise ValueError("a finished run must have a configuration")
        elif not isinstance(self.configuration, RunConfiguration):
            raise TypeError("configuration must be a RunConfiguration or None")


@dataclass(frozen=True)
class Finding:
    """One test transition. An outcome of None means the test is absent from that run."""

    check: str
    rule: str
    severity: Severity
    test_id: str
    before: Outcome | None
    after: Outcome | None
    location: SourceLocation  # Current location, or the original one of a missing test.


@dataclass(frozen=True)
class Gap:
    """Evidence that is missing, invalid or incomparable for one check."""

    check: str
    reason: GapReason
    side: Side | None  # None when the runs conflict with each other.


@dataclass(frozen=True)
class Report:
    """Evidence from one or more checks. The verdict is derived from it, never stored."""

    findings: tuple[Finding, ...]
    context: tuple[Finding, ...]
    gaps: tuple[Gap, ...]

    def __post_init__(self) -> None:
        if not (self.findings or self.context or self.gaps):
            raise ValueError("a report needs evidence from at least one check")
        # Regrouping a valid report changes nothing, so context cannot hide a finding.
        if (self.findings, self.context) != _group_by_severity((*self.findings, *self.context)):
            raise ValueError("findings and context must be tuples grouped by severity")

    @property
    def verdict(self) -> Verdict:
        if self.gaps:
            return Verdict.INCOMPLETE
        if any(finding.severity is Severity.BROKEN for finding in self.findings):
            return Verdict.REGRESSED
        if self.findings:
            return Verdict.REVIEW
        return Verdict.STABLE

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.verdict]


def compare_tests(check: str, before: SuiteRun, after: SuiteRun) -> Report:
    """Compare two runs of one test check. Any gap suppresses all of its transitions."""
    gaps = _find_gaps(check, before, after)
    transitions = [] if gaps else _find_transitions(check, before, after)
    return _build_report(transitions, gaps)


def combine_reports(*reports: Report) -> Report:
    """Merge independent checks, given in check order, without dropping any evidence."""
    entries = [entry for report in reports for entry in (*report.findings, *report.context)]
    gaps = [gap for report in reports for gap in report.gaps]
    return _build_report(entries, gaps)


def _require_text(name: str, value: object) -> None:
    """Refuse a value that identifies nothing, since two of them would look like a match."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must not be blank")


def _build_report(entries: Iterable[Finding], gaps: Iterable[Gap]) -> Report:
    findings, context = _group_by_severity(entries)
    return Report(findings=findings, context=context, gaps=tuple(gaps))


def _group_by_severity(
    entries: Iterable[Finding],
) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """Split entries into findings, broken before review, and context. Order is kept within each."""
    groups: dict[Severity, list[Finding]] = {severity: [] for severity in Severity}
    for entry in entries:
        groups[entry.severity].append(entry)
    findings = (*groups[Severity.BROKEN], *groups[Severity.REVIEW])
    return findings, tuple(groups[Severity.CONTEXT])


def _find_gaps(check: str, before: SuiteRun, after: SuiteRun) -> list[Gap]:
    gaps = []
    for side, run in ((Side.BEFORE, before), (Side.AFTER, after)):
        reason = _find_unusable_reason(run)
        if reason is not None:
            gaps.append(Gap(check, reason, side))
    settings_known = before.configuration is not None and after.configuration is not None
    if settings_known and before.configuration != after.configuration:
        gaps.append(Gap(check, GapReason.INCOMPATIBLE_SETTINGS, None))
    return gaps


def _find_unusable_reason(run: SuiteRun) -> GapReason | None:
    """Prefer the collector's reason: a partial run cannot show that a suite is empty."""
    if run.incomplete_reason is not None:
        return run.incomplete_reason
    if not run.tests:
        return GapReason.EMPTY_RUN
    if len({test.test_id for test in run.tests}) != len(run.tests):
        return GapReason.DUPLICATE_TEST_IDS
    return None


def _find_transitions(check: str, before: SuiteRun, after: SuiteRun) -> list[Finding]:
    """List recorded tests by original location, then new tests in their current order."""
    unmatched = {test.test_id: test for test in after.tests}
    transitions = []
    for recorded in sorted(before.tests, key=lambda test: test.location):
        current = unmatched.pop(recorded.test_id, None)
        if current is None:
            transitions.append(_build_finding(check, recorded, recorded.outcome, None))
        else:
            transitions.append(_build_finding(check, current, recorded.outcome, current.outcome))
    for new in unmatched.values():
        transitions.append(_build_finding(check, new, None, new.outcome))
    return transitions


def _build_finding(
    check: str, test: ObservedTest, before: Outcome | None, after: Outcome | None
) -> Finding:
    severity, rule = _classify(before, after)
    return Finding(
        check=check,
        rule=rule,
        severity=severity,
        test_id=test.test_id,
        before=before,
        after=after,
        location=test.location,
    )


def _classify(before: Outcome | None, after: Outcome | None) -> tuple[Severity, str]:
    """Apply the test table in docs/mvp.md, with its rows in the same order."""
    match before, after:
        case Outcome.PASSED, Outcome.FAILED:
            return Severity.BROKEN, "test.regressed"
        case Outcome.PASSED, Outcome.SKIPPED | Outcome.XFAILED | Outcome.XPASSED:
            return Severity.REVIEW, "test.outcome_changed"
        case _, None:
            return Severity.REVIEW, "test.missing"
        case None | Outcome.SKIPPED | Outcome.XFAILED, Outcome.FAILED:
            return Severity.REVIEW, "test.failing_without_previous_pass"
        case Outcome.FAILED, Outcome.SKIPPED | Outcome.XFAILED:
            return Severity.REVIEW, "test.failure_status_changed"
        case Outcome.FAILED, Outcome.FAILED:
            return Severity.CONTEXT, "test.still_failing"
        case Outcome.FAILED | Outcome.SKIPPED | Outcome.XFAILED | Outcome.XPASSED, Outcome.PASSED:
            return Severity.CONTEXT, "test.now_passing"
        case None, Outcome.PASSED:
            return Severity.CONTEXT, "test.added"
        case _ if before is after:
            return Severity.CONTEXT, "test.unchanged"
        # Below the table: any remaining new or changed non-pass outcome needs review.
        case None, _:
            return Severity.REVIEW, "test.added_non_pass"
        case _:
            return Severity.REVIEW, "test.outcome_changed"
