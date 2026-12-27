"""Compare recorded tests, files and tables in memory.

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
    """Which of the two observations a gap belongs to."""

    BEFORE = "before"
    AFTER = "after"


class GapReason(Enum):
    """Why the evidence cannot support a comparison."""

    # Stated by the test collector.
    COLLECTION_ERROR = "collection_error"
    INTERRUPTED = "interrupted"
    TIMED_OUT = "timed_out"
    PYTEST_UNAVAILABLE = "pytest_unavailable"
    PYTEST_ERROR = "pytest_error"
    FILTERED_RUN = "filtered_run"
    UNSUPPORTED_RUN = "unsupported_run"
    CONFLICTING_RESULTS = "conflicting_results"
    TOO_MANY_TESTS = "too_many_tests"
    DUPLICATE_TEST_IDS = "duplicate_test_ids"
    # Stated by a file collector. Only MISSING_INPUT confirms that there is no file.
    MISSING_INPUT = "missing_input"
    UNREADABLE_INPUT = "unreadable_input"
    UNSAFE_PATH = "unsafe_path"
    CHANGED_DURING_READ = "changed_during_read"
    FILE_TOO_LARGE = "file_too_large"
    # Detected by reading an input once more after the tests.
    CHANGED_DURING_TESTS = "changed_during_tests"
    # Detected before reading a file or a table.
    UNVERIFIED_START = "unverified_start"  # The stream may already have lost its first bytes.
    # Detected while capturing a table.
    TOO_MANY_RECORDS = "too_many_records"
    TOO_MANY_COLUMNS = "too_many_columns"
    FIELD_TOO_LARGE = "field_too_large"
    INVALID_TEXT = "invalid_text"
    MALFORMED_CSV = "malformed_csv"
    BLANK_HEADER = "blank_header"
    DUPLICATE_HEADERS = "duplicate_headers"
    MISSING_KEY_HEADER = "missing_key_header"
    BLANK_KEY = "blank_key"
    DUPLICATE_KEYS = "duplicate_keys"
    UNUSABLE_BASELINE = "unusable_baseline"
    # Detected by the comparator.
    EMPTY_RUN = "empty_run"
    INCOMPATIBLE_SETTINGS = "incompatible_settings"
    INCOMPATIBLE_CAPTURES = "incompatible_captures"
    # Stated by the store. There is no usable baseline, so none of the checks can be compared.
    MISSING_BASELINE = "missing_baseline"
    EXISTING_BASELINE = "existing_baseline"
    CORRUPT_BASELINE = "corrupt_baseline"
    UNSUPPORTED_BASELINE = "unsupported_baseline"
    REPLACED_DIRECTORY = "replaced_directory"
    BASELINE_IN_USE = "baseline_in_use"
    UNSAFE_STATE = "unsafe_state"
    STATE_INSIDE_PROJECT = "state_inside_project"
    BASELINE_TOO_LARGE = "baseline_too_large"
    UNAVAILABLE_STATE = "unavailable_state"
    # Stated by the command line. The command ended before it could compare anything.
    INVALID_USAGE = "invalid_usage"
    PYTEST_REQUIRED = "pytest_required"  # Both commands need --pytest, or neither of them.
    PYTEST_NOT_IN_BASELINE = "pytest_not_in_baseline"
    UNAVAILABLE_DIRECTORY = "unavailable_directory"
    INTERNAL_ERROR = "internal_error"


# A collector can only state these. Every other reason is worked out from the evidence.
SESSION_REASONS = frozenset(
    {
        GapReason.COLLECTION_ERROR,
        GapReason.INTERRUPTED,
        GapReason.TIMED_OUT,
        GapReason.PYTEST_UNAVAILABLE,
        GapReason.PYTEST_ERROR,
        GapReason.FILTERED_RUN,
        GapReason.UNSUPPORTED_RUN,
        GapReason.CONFLICTING_RESULTS,
        GapReason.TOO_MANY_TESTS,
        GapReason.DUPLICATE_TEST_IDS,
    }
)
INPUT_REASONS = frozenset(
    {
        GapReason.MISSING_INPUT,
        GapReason.UNREADABLE_INPUT,
        GapReason.UNSAFE_PATH,
        GapReason.CHANGED_DURING_READ,
        GapReason.FILE_TOO_LARGE,
    }
)
STATE_REASONS = frozenset(
    {
        GapReason.MISSING_BASELINE,
        GapReason.EXISTING_BASELINE,
        GapReason.CORRUPT_BASELINE,
        GapReason.UNSUPPORTED_BASELINE,
        GapReason.REPLACED_DIRECTORY,
        GapReason.BASELINE_IN_USE,
        GapReason.UNSAFE_STATE,
        GapReason.STATE_INSIDE_PROJECT,
        GapReason.BASELINE_TOO_LARGE,
        GapReason.UNAVAILABLE_STATE,
    }
)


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
        if self.incomplete_reason is not None and self.incomplete_reason not in SESSION_REASONS:
            raise ValueError("incomplete_reason must be None or a reason from a test collector")


@dataclass(frozen=True)
class FileSnapshot:
    """One completely read file, reduced to a keyed fingerprint of its bytes."""

    secret_id: str  # A fingerprint that tells two secrets apart and reveals neither.
    fingerprint: str

    def __post_init__(self) -> None:
        _require_text("secret_id", self.secret_id)
        _require_text("fingerprint", self.fingerprint)


@dataclass(frozen=True)
class RowSnapshot:
    """One record, reduced to keyed fingerprints of its key and of its original values."""

    key: str
    values: str

    def __post_init__(self) -> None:
        _require_text("key", self.key)
        _require_text("values", self.values)


@dataclass(frozen=True)
class TableSnapshot:
    """One completely read table. Rows keep their order, so a position is a row number."""

    secret_id: str
    columns: tuple[str, ...]  # Fingerprints of the original headers still present, in order.
    key_column: str  # The one of these columns that identifies a row.
    rows: tuple[RowSnapshot, ...]

    def __post_init__(self) -> None:
        _require_text("secret_id", self.secret_id)
        if not isinstance(self.columns, tuple) or not isinstance(self.rows, tuple):
            raise TypeError("columns and rows must be tuples")
        for column in self.columns:
            _require_text("column", column)
        if self.key_column not in self.columns or len(set(self.columns)) != len(self.columns):
            raise ValueError("columns must be distinct and include the key column")
        if len({row.key for row in self.rows}) != len(self.rows):
            raise ValueError("rows must have distinct keys")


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

    def __post_init__(self) -> None:
        if not all(isinstance(outcome, Outcome | None) for outcome in (self.before, self.after)):
            raise TypeError("before and after must each be an Outcome or None")
        if self.before is None and self.after is None:
            raise ValueError("a test must be present in at least one run")
        # Both labels come from the test table, so a regression cannot be passed off as context.
        if (self.severity, self.rule) != _classify(self.before, self.after):
            raise ValueError("severity and rule must match the test transition")


class FileChange(Enum):
    """What happened to a protected file. Any change breaks its rule."""

    UNCHANGED = "unchanged"
    CHANGED = "changed"
    MISSING = "missing"


@dataclass(frozen=True)
class FileFinding:
    """The state of one protected file, which decides its rule and severity."""

    check: str
    change: FileChange

    def __post_init__(self) -> None:
        if not isinstance(self.change, FileChange):
            raise TypeError("change must be a FileChange")

    @property
    def rule(self) -> str:
        return f"file.{self.change.value}"

    @property
    def severity(self) -> Severity:
        return Severity.CONTEXT if self.change is FileChange.UNCHANGED else Severity.BROKEN


@dataclass(frozen=True)
class TableFinding:
    """Every difference in one table, which together decide its rule and severity.

    Rows and columns are given as positions that start at 1. A changed key is one removed and one
    added row, because nothing shows that they belong together.
    """

    check: str
    before_rows: int
    after_rows: int | None  # None when the whole table is missing.
    missing_columns: tuple[int, ...]  # Original positions.
    removed_rows: tuple[int, ...]  # Original positions.
    added_rows: tuple[int, ...]  # Current positions.
    changed_rows: tuple[int, ...] | None  # Current positions. None if a column is missing.

    def __post_init__(self) -> None:
        positions = (self.missing_columns, self.removed_rows, self.added_rows, self.changed_rows)
        for group in positions:
            if group is not None and not _are_positions(group):
                raise TypeError("positions must be tuples of whole numbers")
        if (self.changed_rows is None) != bool(self.missing_columns):
            raise ValueError("changed rows are unknown only when a column is missing")
        kept_rows = self.before_rows - len(self.removed_rows)
        if (self.after_rows or 0) != kept_rows + len(self.added_rows):
            raise ValueError("row totals must match the removed and added rows")

    @property
    def rule(self) -> str:
        if self.after_rows is None:
            return "csv.missing"
        if self.missing_columns:
            return "csv.schema"
        if self.removed_rows or self.added_rows or self.changed_rows:
            return "csv.records"
        return "csv.unchanged"

    @property
    def severity(self) -> Severity:
        return Severity.CONTEXT if self.rule == "csv.unchanged" else Severity.BROKEN


# What a report can hold besides gaps. Each has a check, a rule and a severity.
Evidence = Finding | FileFinding | TableFinding


@dataclass(frozen=True)
class Gap:
    """Evidence that is missing, invalid or incomparable for one check or for the whole report."""

    check: str | None  # None when there is nothing to compare at all.
    reason: GapReason
    side: Side | None  # None when it is not about one of the two sides.

    def __post_init__(self) -> None:
        if not isinstance(self.reason, GapReason):
            raise TypeError("reason must be a GapReason")
        if not isinstance(self.side, Side | None):
            raise TypeError("side must be a Side or None")


@dataclass(frozen=True)
class Report:
    """Evidence from one or more checks. The verdict is derived from it, never stored."""

    findings: tuple[Evidence, ...]
    context: tuple[Evidence, ...]
    gaps: tuple[Gap, ...]

    def __post_init__(self) -> None:
        # An iterator would hold its gaps for one merge and then look like a clean report.
        if not isinstance(self.gaps, tuple) or not all(isinstance(gap, Gap) for gap in self.gaps):
            raise TypeError("gaps must be a tuple of Gap entries")
        if not (self.findings or self.context or self.gaps):
            raise ValueError("a report needs evidence from at least one check")
        entries = (*self.findings, *self.context)
        if not all(isinstance(entry, Evidence) for entry in entries):
            raise TypeError("findings and context must hold test, file or table evidence")
        # Regrouping a valid report changes nothing, so context cannot hide a finding.
        if (self.findings, self.context) != _group_by_severity(entries):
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


def compare_file(
    check: str, before: FileSnapshot | GapReason, after: FileSnapshot | GapReason
) -> Report:
    """Compare two captures of one protected file. Only identical bytes keep its rule."""
    match before, after:
        case FileSnapshot(), FileSnapshot() if before == after:
            change = FileChange.UNCHANGED
        case FileSnapshot(), FileSnapshot() if before.secret_id == after.secret_id:
            change = FileChange.CHANGED
        case FileSnapshot(), GapReason.MISSING_INPUT:
            change = FileChange.MISSING
        case _:
            return _build_report([], _find_capture_gaps(check, before, after))
    return _build_report([FileFinding(check, change)], [])


def compare_table(
    check: str, before: TableSnapshot | GapReason, after: TableSnapshot | GapReason
) -> Report:
    """Compare two captures of one keyed table and group its violations into one finding."""
    match before, after:
        case TableSnapshot(), TableSnapshot() if _is_projected_onto(before, after):
            finding = _compare_records(check, before, after)
        case TableSnapshot(), GapReason.MISSING_INPUT:
            finding = TableFinding(
                check=check,
                before_rows=len(before.rows),
                after_rows=None,
                missing_columns=(),
                removed_rows=tuple(range(1, len(before.rows) + 1)),
                added_rows=(),
                changed_rows=(),
            )
        case _:
            return _build_report([], _find_capture_gaps(check, before, after))
    return _build_report([finding], [])


def find_unusable_reason(run: SuiteRun) -> GapReason | None:
    """Tell why a run cannot be compared, or give None if it can.

    The collector's reason comes first: a partial run cannot show that a suite is empty.
    """
    if run.incomplete_reason is not None:
        return run.incomplete_reason
    if not run.tests:
        return GapReason.EMPTY_RUN
    if len({test.test_id for test in run.tests}) != len(run.tests):
        return GapReason.DUPLICATE_TEST_IDS
    return None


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


def _are_positions(value: object) -> bool:
    """Accept fixed numbers only, never an iterator or the raw text that a number stands for."""
    return isinstance(value, tuple) and all(isinstance(number, int) for number in value)


def _build_report(entries: Iterable[Evidence], gaps: Iterable[Gap]) -> Report:
    findings, context = _group_by_severity(entries)
    return Report(findings=findings, context=context, gaps=tuple(gaps))


def _group_by_severity(
    entries: Iterable[Evidence],
) -> tuple[tuple[Evidence, ...], tuple[Evidence, ...]]:
    """Split entries into findings, broken before review, and context. Order is kept within each."""
    groups: dict[Severity, list[Evidence]] = {severity: [] for severity in Severity}
    for entry in entries:
        groups[entry.severity].append(entry)
    findings = (*groups[Severity.BROKEN], *groups[Severity.REVIEW])
    return findings, tuple(groups[Severity.CONTEXT])


def _find_capture_gaps(check: str, before: object, after: object) -> list[Gap]:
    """Explain why two captures give no result. Two usable ones do not belong together."""
    gaps = [
        Gap(check, capture, side)
        for side, capture in ((Side.BEFORE, before), (Side.AFTER, after))
        if isinstance(capture, GapReason)
    ]
    return gaps or [Gap(check, GapReason.INCOMPATIBLE_CAPTURES, None)]


def _is_projected_onto(before: TableSnapshot, after: TableSnapshot) -> bool:
    """Check that the current rows cover original columns only, in their original order."""
    projection = tuple(column for column in before.columns if column in after.columns)
    expected = (before.secret_id, before.key_column, projection)
    return (after.secret_id, after.key_column, after.columns) == expected


def _compare_records(check: str, before: TableSnapshot, after: TableSnapshot) -> TableFinding:
    """Match rows by key. Values are only comparable when every original column is present."""
    original = {row.key: row.values for row in before.rows}
    current = {row.key for row in after.rows}
    missing_columns = [column not in after.columns for column in before.columns]
    changed_rows = [row.key in original and row.values != original[row.key] for row in after.rows]
    return TableFinding(
        check=check,
        before_rows=len(before.rows),
        after_rows=len(after.rows),
        missing_columns=_positions(missing_columns),
        removed_rows=_positions(row.key not in current for row in before.rows),
        added_rows=_positions(row.key not in original for row in after.rows),
        changed_rows=None if any(missing_columns) else _positions(changed_rows),
    )


def _positions(matches: Iterable[bool]) -> tuple[int, ...]:
    return tuple(position for position, match in enumerate(matches, start=1) if match)


def _find_gaps(check: str, before: SuiteRun, after: SuiteRun) -> list[Gap]:
    gaps = []
    for side, run in ((Side.BEFORE, before), (Side.AFTER, after)):
        reason = find_unusable_reason(run)
        if reason is not None:
            gaps.append(Gap(check, reason, side))
    settings_known = before.configuration is not None and after.configuration is not None
    if settings_known and before.configuration != after.configuration:
        gaps.append(Gap(check, GapReason.INCOMPATIBLE_SETTINGS, None))
    return gaps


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
