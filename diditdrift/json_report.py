"""Render a comparison as one JSON object for scripts.

The contract is in docs/architecture.md. It holds aliases, counts, transitions, rule names and
reason codes. Paths, test names, locations and row numbers are left to the terminal.
"""

import json
from collections import Counter
from itertools import count

from diditdrift.checks import Check, Comparison
from diditdrift.comparator import (
    Evidence,
    Finding,
    Gap,
    GapReason,
    Outcome,
    SuiteRun,
    TableFinding,
    TableSnapshot,
)

SCHEMA_VERSION = 1


def render_json(comparison: Comparison) -> str:
    """Give the same text for the same comparison, on every machine."""
    report = comparison.report
    test_numbers = count(1)
    document = {
        "schema_version": SCHEMA_VERSION,
        "verdict": report.verdict.value,
        "exit_code": report.exit_code,
        "checks": [_describe_check(check) for check in comparison.checks],
        "findings": [_describe_finding(finding, test_numbers) for finding in report.findings],
        "gaps": [_describe_gap(gap) for gap in report.gaps],
    }
    return json.dumps(document, indent=2) + "\n"


def _describe_check(check: Check) -> dict[str, object]:
    entry: dict[str, object] = {"id": check.name, "kind": check.kind}
    if isinstance(check.before, SuiteRun):
        entry["before_tests"] = _count_outcomes(check.before)
        entry["after_tests"] = _count_outcomes(check.after)
    elif isinstance(check.before, TableSnapshot):
        entry["before_rows"] = _count_rows(check.before)
        entry["after_rows"] = _count_rows(check.after)
    return entry


def _count_outcomes(run: object) -> dict[str, int] | None:
    """Count every outcome, or none of them if the run does not cover the whole suite."""
    if not isinstance(run, SuiteRun) or run.incomplete_reason is not None:
        return None
    outcomes = Counter(test.outcome for test in run.tests)
    return {outcome.value: outcomes[outcome] for outcome in Outcome}


def _count_rows(table: TableSnapshot | GapReason) -> int | None:
    return len(table.rows) if isinstance(table, TableSnapshot) else None


def _describe_finding(finding: Evidence, test_numbers: "count[int]") -> dict[str, object]:
    entry: dict[str, object] = {
        "check": finding.check,
        "rule": finding.rule,
        "severity": finding.severity.value,
    }
    match finding:
        case Finding():
            entry["test"] = f"test-{next(test_numbers)}"
            entry["before"] = finding.before and finding.before.value
            entry["after"] = finding.after and finding.after.value
        case TableFinding():
            if finding.missing_columns:
                entry["missing_columns"] = len(finding.missing_columns)
            entry["removed"] = len(finding.removed_rows)
            entry["added"] = len(finding.added_rows)
            # Unknown values are not unchanged ones.
            entry["changed"] = None if finding.changed_rows is None else len(finding.changed_rows)
    return entry


def _describe_gap(gap: Gap) -> dict[str, object]:
    return {
        "check": gap.check,
        "side": gap.side and gap.side.value,
        "reason": gap.reason.value,
    }
