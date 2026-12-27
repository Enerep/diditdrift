"""Render results for a person, after the design in README.md and docs/mvp.md.

Every status is a word, and color only repeats it. Paths and arguments are untrusted text, so
anything in them that could steer a terminal is written as an escape.
"""

import textwrap
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import groupby

from diditdrift.capture import MAX_COLUMNS, MAX_FIELD_LENGTH, MAX_RECORDS
from diditdrift.checks import Check, Comparison
from diditdrift.comparator import (
    Evidence,
    FileChange,
    FileFinding,
    FileSnapshot,
    Finding,
    GapReason,
    ObservedTest,
    Outcome,
    Report,
    Severity,
    SourceLocation,
    SuiteRun,
    TableFinding,
    TableSnapshot,
)
from diditdrift.files import MAX_TABLE_BYTES
from diditdrift.store import MAX_BASELINE_BYTES, Baseline

# Parts of a line stay whole and are joined by a separator.
Line = tuple[str, ...]

_NARROW = 60  # Below this width, labels move above their text.
_SUMMARY_COLUMN = 37
_MAX_LISTED = 5  # A longer list says how many entries it leaves out.

_COLORS = {
    "INCOMPLETE": "1;35",
    "UNKNOWN": "1;35",
    "REGRESSED": "1;31",
    "BROKEN": "1;31",
    "ERROR": "1;31",
    "NOT SAVED": "1;31",
    "REVIEW": "1;33",
    "STABLE": "1;32",
}

_REDUCE = "Bring {path} below the limit, then rerun {command}."
_START_OVER = "Run diditdrift forget, then capture a new baseline."

# What each reason means and what to do about it. The two limits of a test session are written out,
# because their module can start programs and is only loaded for that.
_REASONS = {
    GapReason.COLLECTION_ERROR: (
        "test collection stopped",
        "Resolve the collection error and rerun {command}.",
    ),
    GapReason.INTERRUPTED: ("stopped before the end", "Let it finish: rerun {command}."),
    GapReason.TIMED_OUT: (
        "the tests ran for more than 30 minutes",
        "Look for a test that hangs, then rerun {command}.",
    ),
    GapReason.PYTEST_UNAVAILABLE: (
        "no pytest next to diditdrift",
        "Install diditdrift where your tests run, then rerun {command}.",
    ),
    GapReason.PYTEST_ERROR: (
        "pytest itself failed",
        "Run python -m pytest here to see why, then rerun {command}.",
    ),
    GapReason.FILTERED_RUN: (
        "some tests were left out",
        "Select all tests, without -k, -m or --lf, then rerun {command}.",
    ),
    GapReason.UNSUPPORTED_RUN: (
        "tests ran in parallel or more than once",
        "Turn that off in the pytest settings, then rerun {command}.",
    ),
    GapReason.CONFLICTING_RESULTS: (
        "the results of pytest contradict each other",
        "Run python -m pytest here and compare its summary, then rerun {command}.",
    ),
    GapReason.TOO_MANY_TESTS: (
        "more than 250,000 tests",
        "Run it in a subdirectory with fewer tests.",
    ),
    GapReason.MISSING_INPUT: ("no such file", "Check the path {path}, then rerun {command}."),
    GapReason.UNREADABLE_INPUT: (
        "could not be read",
        "Check the permissions of {path}, then rerun {command}.",
    ),
    GapReason.UNSAFE_PATH: (
        "a link, a directory or a special file",
        "Use a regular file with no links in its path, then rerun {command}.",
    ),
    GapReason.CHANGED_DURING_READ: (
        "changed while it was read",
        "Wait until nothing writes to {path}, then rerun {command}.",
    ),
    GapReason.CHANGED_DURING_TESTS: (
        "changed while the tests ran",
        "Keep the tests from writing to {path}, then rerun {command}.",
    ),
    GapReason.FILE_TOO_LARGE: (f"more than {MAX_TABLE_BYTES // 2**20} MiB", _REDUCE),
    GapReason.UNVERIFIED_START: ("not read from its first byte", "Rerun {command}."),
    GapReason.TOO_MANY_RECORDS: (f"more than {MAX_RECORDS:,} records", _REDUCE),
    GapReason.TOO_MANY_COLUMNS: (f"more than {MAX_COLUMNS:,} columns", _REDUCE),
    GapReason.FIELD_TOO_LARGE: (
        f"a field with more than {MAX_FIELD_LENGTH:,} characters",
        _REDUCE,
    ),
    GapReason.INVALID_TEXT: ("not valid UTF-8", "Save {path} as UTF-8, then rerun {command}."),
    GapReason.MALFORMED_CSV: (
        "not a well-formed CSV",
        "Check the quotes and the number of fields in {path}, then rerun {command}.",
    ),
    GapReason.BLANK_HEADER: (
        "a column without a name",
        "Name every column in {path}, then rerun {command}.",
    ),
    GapReason.DUPLICATE_HEADERS: (
        "a repeated column name",
        "Give every column in {path} its own name, then rerun {command}.",
    ),
    GapReason.MISSING_KEY_HEADER: (
        "no key column",
        "Check the header row of {path}, then rerun {command}.",
    ),
    GapReason.BLANK_KEY: (
        "a record without an ID",
        "Give every record in {path} an ID, then rerun {command}.",
    ),
    GapReason.DUPLICATE_KEYS: (
        "a repeated ID",
        "Give every record in {path} its own ID, then rerun {command}.",
    ),
    GapReason.UNUSABLE_BASELINE: ("nothing to compare with", _START_OVER),
    GapReason.EMPTY_RUN: ("no tests ran", "Check why the suite is empty, then rerun {command}."),
    GapReason.DUPLICATE_TEST_IDS: (
        "a repeated test ID",
        "Give every test its own ID, then rerun {command}.",
    ),
    GapReason.INCOMPATIBLE_SETTINGS: (
        "different Python, pytest or test settings",
        "Restore the original settings, then rerun {command}.",
    ),
    GapReason.INCOMPATIBLE_CAPTURES: ("captured under another key", _START_OVER),
    GapReason.MISSING_BASELINE: (
        "no baseline for this directory",
        "Run diditdrift before here, then make the edit.",
    ),
    GapReason.EXISTING_BASELINE: (
        "this directory already has a baseline",
        "Compare with diditdrift after, or run diditdrift forget first.",
    ),
    GapReason.CORRUPT_BASELINE: ("the saved baseline is damaged", _START_OVER),
    GapReason.UNSUPPORTED_BASELINE: (
        "the baseline is from another version of diditdrift",
        "Compare with that version, or run diditdrift forget.",
    ),
    GapReason.REPLACED_DIRECTORY: (
        "the baseline is from an earlier directory at this path",
        _START_OVER,
    ),
    GapReason.BASELINE_IN_USE: (
        "another command is using the baseline of this directory",
        "Wait until it has finished, then rerun {command}.",
    ),
    GapReason.UNSAFE_STATE: (
        "the private state is a link or open to other users",
        "Check the owner and permissions of the state directory.",
    ),
    GapReason.STATE_INSIDE_PROJECT: (
        "this directory contains the private state",
        "Run it in the directory of one project.",
    ),
    GapReason.BASELINE_TOO_LARGE: (
        f"a baseline of more than {MAX_BASELINE_BYTES // 2**20} MiB",
        "Select less, then rerun {command}.",
    ),
    GapReason.UNAVAILABLE_STATE: (
        "the private state could not be used",
        "Check its permissions and the free space, then rerun {command}.",
    ),
    GapReason.INVALID_USAGE: ("invalid command", "See diditdrift --help."),
    GapReason.PYTEST_REQUIRED: (
        "the baseline includes tests",
        "Allow them to run with diditdrift after --pytest.",
    ),
    GapReason.PYTEST_NOT_IN_BASELINE: (
        "the baseline has no tests",
        "Rerun diditdrift after without --pytest.",
    ),
    GapReason.UNAVAILABLE_DIRECTORY: (
        "the working directory could not be opened",
        "Change to a directory that exists and that you can read.",
    ),
    GapReason.INTERNAL_ERROR: (
        "an error in diditdrift",
        "Report it with a synthetic example and the line on stderr.",
    ),
}

_ADJECTIVES = {
    Outcome.PASSED: "passing",
    Outcome.FAILED: "failing",
    Outcome.SKIPPED: "skipped",
    Outcome.XFAILED: "xfailed",
    Outcome.XPASSED: "xpassed",
}
_VERBS = {Outcome.PASSED: ("passes", "pass"), Outcome.FAILED: ("fails", "fail")}

_FILE_CHANGES = {
    FileChange.CHANGED: ("content changed", "files changed"),
    FileChange.MISSING: ("file missing", "files missing"),
}


@dataclass(frozen=True)
class Style:
    """What the output can show. The defaults suit a pipe or a log."""

    width: int = 80
    color: bool = False
    unicode: bool = False


@dataclass(frozen=True)
class _Block:
    """Everything about one kind of check, with its old and new totals."""

    label: str
    before: str
    after: str
    rows: list[tuple[str, list[Line]]]  # Each label with its lines.


def render_comparison(comparison: Comparison, style: Style) -> str:
    """Lead with the verdict, then show each check and one next step."""
    report = comparison.report
    page = _Page(style)
    page.skip()
    page.add_verdict(report.verdict.value.upper(), _summarize(report))
    groups = groupby(comparison.checks, key=lambda check: check.kind)
    blocks = [_describe_checks(kind, list(checks), report) for kind, checks in groups]
    page.add_blocks(blocks)
    general = [(None, gap.reason) for gap in report.gaps if gap.check is None]
    if general:
        page.skip()
        page.add("UNKNOWN", _list_problems(general))
    page.skip()
    page.add("Next", [(_choose_next_step(comparison),)])
    return page.text()


def render_saved(baseline: Baseline, style: Style) -> str:
    """Confirm what a baseline holds and what to do next."""
    tests = () if baseline.suite is None else baseline.suite.tests
    files = [saved for saved in baseline.inputs if isinstance(saved.snapshot, FileSnapshot)]
    tables = [saved.snapshot for saved in baseline.inputs if saved not in files]
    counts = _count_tests(tests)
    counts += [_count(len(files), "file")] if files else []
    counts += [_count(len(table.rows), "row") for table in tables]
    failing = [_name_place(test.location) for test in tests if test.outcome is Outcome.FAILED]
    scope = _list_briefly([saved.path for saved in baseline.inputs])
    command = "diditdrift after --pytest" if tests else "diditdrift after"
    page = _Page(style, column=11)
    page.add("Saved", [tuple(counts)])
    if failing:
        page.add("Failing", [_list_briefly(failing)])
    page.add("Scope", [("all tests", *scope) if tests else scope])
    page.add("Next", [(f"Make the edit, then run {command}.",)])
    return page.text()


def render_forgotten(found: bool, style: Style) -> str:
    """Confirm a removal, or that there was nothing to remove."""
    page = _Page(style, column=11)
    nothing = ("nothing", "this directory has no baseline")
    page.add("Forgot", [("the baseline of this directory and its key",) if found else nothing])
    return page.text()


def render_failure(
    label: str, problems: Sequence[tuple[str | None, GapReason]], command: str, style: Style
) -> str:
    """Explain why a command had no result. Each problem may have a path."""
    page = _Page(style)
    page.add(label, _list_problems(problems))
    path, reason = problems[0]
    page.add("Next", [(_explain_next_step(reason, path, command),)])
    return page.text()


def render_usage_error(message: str, command: str, style: Style) -> str:
    """Explain a mistake in the arguments."""
    page = _Page(style)
    page.add("ERROR", [(message,)])
    page.add("Next", [(f"See {command} --help.",)])
    return page.text()


class _Page:
    """Labelled lines that fit into the width of a terminal."""

    def __init__(self, style: Style, column: int = 13) -> None:
        self._style = style
        self._stacked = style.width < _NARROW
        self._indent = 4 if self._stacked else column
        self._separator = "  \u00b7  " if style.unicode else "  |  "
        self._arrow = "\u2192" if style.unicode else "->"
        self._lines: list[str] = []

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self._lines) + "\n"

    def skip(self) -> None:
        self._lines.append("")

    def add_verdict(self, verdict: str, summary: Line) -> None:
        text = self._separator.join(summary)
        if _SUMMARY_COLUMN + len(text) <= self._style.width:
            space = " " * (_SUMMARY_COLUMN - 2 - len(verdict))
            self._lines.append(f"  {self._paint(verdict)}{space}{text}")
        else:
            self._lines.append(f"  {self._paint(verdict)}")
            self._lines += [f"  {line}" for line in self._wrap(summary, self._separator, 2)]

    def add_blocks(self, blocks: Sequence[_Block]) -> None:
        """Line up the arrows between all totals that fit on one line."""
        room = self._style.width - self._indent - len(f"  {self._arrow}  ")
        fitting = [len(b.before) for b in blocks if len(b.before) + len(b.after) <= room]
        width = 0 if self._stacked else max(fitting, default=0)
        for block in blocks:
            totals = (block.before.ljust(width), f"{self._arrow}  {block.after}")
            self.skip()
            self._add_texts(block.label, self._wrap(totals, "  ", self._indent))
            for label, lines in block.rows:
                self.add(label, lines)

    def add(self, label: str, lines: Iterable[Line]) -> None:
        """Put a label in front of the first line, or above it on a narrow page."""
        texts = [text for line in lines for text in self._wrap(line, self._separator, self._indent)]
        self._add_texts(label, texts)

    def _add_texts(self, label: str, texts: list[str]) -> None:
        indented = [" " * self._indent + text for text in texts]
        if label and self._stacked:
            self._lines.append(f"  {self._paint(label)}")
        elif label:
            indented[0] = f"  {self._paint(label)}{indented[0][2 + len(label) :]}"
        self._lines += indented

    def _wrap(self, parts: Line, separator: str, indent: int) -> list[str]:
        """Break a line between its parts, and within one only if that is too long on its own.

        A single word is never split, so a path can still be copied when a terminal wraps it.
        """
        width = max(self._style.width - indent, 1)
        lines: list[str] = []
        for part in map(self._escape, parts):
            if lines and len(lines[-1]) + len(separator) + len(part) <= width:
                lines[-1] += separator + part
            elif len(part) <= width:
                lines.append(part)
            else:
                lines += textwrap.wrap(part, width, break_long_words=False, break_on_hyphens=False)
        return lines

    def _escape(self, text: str) -> str:
        """Escape what a terminal could act on or not show. A backslash keeps that unambiguous."""
        return "".join(
            character
            if character.isprintable()
            and character != "\\"
            and (character.isascii() or self._style.unicode)
            else character.encode("unicode_escape").decode("ascii")
            for character in text
        )

    def _paint(self, label: str) -> str:
        return f"\x1b[{_COLORS.get(label, '1')}m{label}\x1b[0m" if self._style.color else label


def _summarize(report: Report) -> Line:
    """Count checks without a result and findings by severity."""
    if any(gap.check is None for gap in report.gaps):
        return ("nothing compared",)
    severities = Counter(finding.severity for finding in report.findings)
    counts = (
        (len({gap.check for gap in report.gaps}), "unknown"),
        (severities[Severity.BROKEN], "broken"),
        (severities[Severity.REVIEW], "to review"),
    )
    parts = tuple(f"{number:,} {word}" for number, word in counts if number)
    return parts or ("nothing broken", "nothing to review")


def _describe_checks(kind: str, checks: Sequence[Check], report: Report) -> _Block:
    """Describe all checks of one kind: what is unknown, then findings, then context."""
    paths = {check.name: check.path for check in checks}
    entries = [entry for entry in (*report.findings, *report.context) if entry.check in paths]
    gaps = [(paths[gap.check], gap.reason) for gap in report.gaps if gap.check in paths]
    rows = [("UNKNOWN", _list_problems(gaps))] if gaps else []
    if kind == "pytest":
        label, before, after = "Tests", *(_total_tests(run) for run in _sides(checks[0]))
        rows += _describe_tests(entries)
    elif kind == "file":
        label, before = "Files", _count(len(checks), "file")
        missing = sum(entry.change is FileChange.MISSING for entry in entries)
        after = _count(len(checks) - missing, "file")
        rows += _describe_files(entries, paths)
    else:
        label, before, after = "CSV", *(_total_rows(table) for table in _sides(checks[0]))
        rows += [_describe_table(entry, paths[entry.check]) for entry in entries]
    return _Block(label, before, "unknown" if gaps else after, rows)


def _sides(check: Check) -> tuple[object, object]:
    return check.before, check.after


def _total_tests(run: SuiteRun) -> str:
    outcomes = Counter(test.outcome for test in run.tests)
    counts = [f"{outcomes[outcome]:,} {outcome.value}" for outcome in Outcome if outcomes[outcome]]
    return ", ".join(counts) or "no tests"


def _count_tests(tests: Iterable[ObservedTest]) -> list[str]:
    """Count the outcomes of a new baseline, such as "24 passing tests" and "1 failing"."""
    outcomes = Counter(test.outcome for test in tests)
    found = [(outcomes[outcome], _ADJECTIVES[outcome]) for outcome in Outcome if outcomes[outcome]]
    return [
        f"{number:,} {adjective}" if position else _count(number, f"{adjective} test")
        for position, (number, adjective) in enumerate(found)
    ]


def _total_rows(table: TableSnapshot | GapReason) -> str:
    return _count(len(table.rows), "row") if isinstance(table, TableSnapshot) else "no file"


def _describe_tests(entries: Iterable[Evidence]) -> list[tuple[str, list[Line]]]:
    """Group tests with the same transition. Only an old failure needs its place as context."""
    groups: dict[tuple[Severity, Outcome | None, Outcome | None], list[Finding]] = {}
    for entry in entries:
        groups.setdefault((entry.severity, entry.before, entry.after), []).append(entry)
    rows: list[tuple[str, list[Line]]] = []
    for (severity, before, after), tests in groups.items():
        change = _describe_transition(before, after, len(tests))
        places = [_describe_place(test) for test in tests]
        if severity is not Severity.CONTEXT:
            rows.append((severity.value.upper(), _list_places(change, places)))
        elif before is not after:
            rows.append(("", [(f"{len(tests):,} {change}",)]))
        elif after is Outcome.FAILED:
            rows.append(("", _list_places(change, places)))
    return rows


def _describe_transition(before: Outcome | None, after: Outcome | None, number: int) -> str:
    """Name a transition, such as "passing test now fails"."""
    noun = "test" if number == 1 else "tests"
    if after is None:
        return f"missing {noun}"
    if before is None:
        return f"new {_ADJECTIVES[after]} {noun}"
    if before is after:
        return f"{noun} still {_ADJECTIVES[after]}"
    singular, plural = _VERBS.get(after, (after.value, after.value))
    return f"{_ADJECTIVES[before]} {noun} now {singular if number == 1 else plural}"


def _describe_place(test: Finding) -> str:
    place = _name_place(test.location)
    return f"previously {place}" if test.after is None else place


def _name_place(location: SourceLocation) -> str:
    return f"{location.path}:{location.line}"


def _describe_files(
    entries: Sequence[Evidence], paths: dict[str, str | None]
) -> list[tuple[str, list[Line]]]:
    rows = []
    for change, (singular, plural) in _FILE_CHANGES.items():
        changed = [paths[entry.check] for entry in entries if entry.change is change]
        if changed:
            title = singular if len(changed) == 1 else plural
            rows.append(("BROKEN", _list_places(title, changed)))
    unchanged = [paths[entry.check] for entry in entries if entry.change is FileChange.UNCHANGED]
    if unchanged:
        rows.append(("", [("unchanged", *_list_briefly(unchanged))]))
    return rows


def _describe_table(entry: TableFinding, path: str) -> tuple[str, list[Line]]:
    """Give the counts of each kind of change, followed by where to find them."""
    if entry.after_rows is None:
        return "BROKEN", [("file missing", path)]
    if entry.severity is Severity.CONTEXT:
        return "", [("original records unchanged", path)]
    changes = (
        (entry.missing_columns, "original column", " missing", "missing column"),
        (entry.removed_rows, "original ID", " missing", "removed row"),
        (entry.added_rows, "new ID", "", "added row"),
        (entry.changed_rows or (), "changed record", "", "changed row"),
    )
    found = [change for change in changes if change[0]]
    lines: list[Line] = [
        tuple(_count(len(numbers), noun) + ending for numbers, noun, ending, _ in found),
        (path, *(_list_numbers(place, numbers) for numbers, _, _, place in found)),
    ]
    if entry.changed_rows is None:
        lines.append(("values were not compared",))
    return "BROKEN", lines


def _choose_next_step(comparison: Comparison) -> str:
    """Suggest what to do about the most important entry."""
    report = comparison.report
    paths = {check.name: check.path for check in comparison.checks}
    runs_tests = any(check.kind == "pytest" for check in comparison.checks)
    command = "diditdrift after --pytest" if runs_tests else "diditdrift after"
    if report.gaps:
        gap = report.gaps[0]
        return _explain_next_step(gap.reason, paths.get(gap.check), command)
    match next(iter(report.findings), None):
        case None:
            failing = any(entry.rule == "test.still_failing" for entry in report.context)
            subject = "the old failures and this scope" if failing else "that this scope is enough"
            return f"Check {subject}, then accept the edit and run diditdrift forget."
        case Finding(after=Outcome.FAILED, location=place):
            advice = "One failed run may be flaky."
            return f"Inspect {_name_place(place)} and rerun {command}. {advice}"
        case Finding(after=None, location=place):
            return f"Check whether {_name_place(place)} was renamed or removed."
        case Finding(after=after, location=place):
            return f"Check why {_name_place(place)} is now {after.value}."
        case FileFinding(check=check, change=FileChange.CHANGED):
            return f"Review or restore {paths[check]}, then rerun {command}."
        case FileFinding(check=check) | TableFinding(check=check, after_rows=None):
            return f"Restore {paths[check]}, then rerun {command}."
        case TableFinding(missing_columns=(column, *_), check=check):
            return f"Restore original column {column} of {paths[check]}, then rerun {command}."
        case TableFinding(added_rows=(row, *_)):
            return f"Check the ID at row {row} against your source data."
        case TableFinding(removed_rows=(row, *_)):
            return f"Look for the ID of original row {row} in your source data."
        case TableFinding(changed_rows=changed):
            return f"Check the values at row {changed[0]} against your source data."


def _explain_next_step(reason: GapReason, path: str | None, command: str) -> str:
    return _REASONS[reason][1].format(path=path or "this directory", command=command)


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}" if number == 1 else f"{number:,} {noun}s"


def _list_problems(problems: Sequence[tuple[str | None, GapReason]]) -> list[Line]:
    """Explain each reason, together with its path if there is one, up to a limit."""
    lines = [
        (_REASONS[reason][0],) if path is None else (_REASONS[reason][0], path)
        for path, reason in problems
    ]
    if len(lines) > _MAX_LISTED + 1:
        lines[_MAX_LISTED:] = [(f"and {len(lines) - _MAX_LISTED:,} more",)]
    return lines


def _list_places(title: str, places: Sequence[str]) -> list[Line]:
    """Put one place next to its title and several below it, up to a limit."""
    counts = Counter(places)  # Parameter cases of one test share a place.
    title = title if len(places) == 1 else f"{len(places):,} {title}"
    if len(counts) == 1:
        return [(title, places[0])]
    # Saying that one more was left out would take as much room as that one.
    shown = list(counts)[: _MAX_LISTED if len(counts) > _MAX_LISTED + 1 else None]
    lines = [(p,) if counts[p] == 1 else (p, f"{counts[p]:,} tests") for p in shown]
    hidden = len(places) - sum(counts[place] for place in shown)
    return [(title,), *lines, *([(f"and {hidden:,} more",)] if hidden else [])]


def _list_briefly(paths: Sequence[str]) -> Line:
    """List paths as parts of one line, up to a limit."""
    distinct = tuple(dict.fromkeys(paths))
    if len(distinct) <= _MAX_LISTED + 1:
        return distinct
    return (*distinct[:_MAX_LISTED], f"and {len(distinct) - _MAX_LISTED:,} more")


def _list_numbers(noun: str, numbers: Sequence[int]) -> str:
    """Write positions as ranges, such as "changed rows 3, 8-12 and 40 more"."""
    if len(numbers) == 1:
        return f"{noun} {numbers[0]}"
    ranges = []
    hidden = len(numbers)
    for _, run in groupby(enumerate(numbers), key=lambda pair: pair[1] - pair[0]):
        first, *others = (number for _, number in run)
        ranges.append(f"{first}-{others[-1]}" if others else str(first))
        hidden -= 1 + len(others)
        if len(ranges) == _MAX_LISTED:
            break
    return f"{noun}s {', '.join(ranges)}" + (f" and {hidden:,} more" if hidden else "")
