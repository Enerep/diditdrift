"""Synthetic, table-driven cases for the in-memory test comparison (M1).

Run from the repository root. No credentials, network or third-party packages are needed.

    python3 -B -W error -m unittest discover -s tests -v
"""

import unittest
from collections import Counter
from collections.abc import Iterable
from dataclasses import fields, replace
from itertools import permutations, product

from diditdrift.comparator import (
    Finding,
    Gap,
    GapReason,
    ObservedTest,
    Outcome,
    Report,
    RunConfiguration,
    Severity,
    Side,
    SourceLocation,
    SuiteRun,
    Verdict,
    combine_reports,
    compare_tests,
)

PASSED = Outcome.PASSED
FAILED = Outcome.FAILED
SKIPPED = Outcome.SKIPPED
XFAILED = Outcome.XFAILED
XPASSED = Outcome.XPASSED
ABSENT = None

BROKEN = Severity.BROKEN
REVIEW = Severity.REVIEW
CONTEXT = Severity.CONTEXT

# Each verdict with its exit code, from "A decision you can inspect" in docs/mvp.md.
INCOMPLETE = (Verdict.INCOMPLETE, 2)
REGRESSED = (Verdict.REGRESSED, 1)
NEEDS_REVIEW = (Verdict.REVIEW, 3)
STABLE = (Verdict.STABLE, 0)

# The test table in docs/mvp.md, written out by hand for every possible pair.
TRANSITIONS = (
    # before, after, severity, rule
    (PASSED, PASSED, CONTEXT, "test.unchanged"),
    (PASSED, FAILED, BROKEN, "test.regressed"),
    (PASSED, SKIPPED, REVIEW, "test.outcome_changed"),
    (PASSED, XFAILED, REVIEW, "test.outcome_changed"),
    (PASSED, XPASSED, REVIEW, "test.outcome_changed"),
    (PASSED, ABSENT, REVIEW, "test.missing"),
    (FAILED, PASSED, CONTEXT, "test.now_passing"),
    (FAILED, FAILED, CONTEXT, "test.still_failing"),
    (FAILED, SKIPPED, REVIEW, "test.failure_status_changed"),
    (FAILED, XFAILED, REVIEW, "test.failure_status_changed"),
    (FAILED, XPASSED, REVIEW, "test.outcome_changed"),
    (FAILED, ABSENT, REVIEW, "test.missing"),
    (SKIPPED, PASSED, CONTEXT, "test.now_passing"),
    (SKIPPED, FAILED, REVIEW, "test.failing_without_previous_pass"),
    (SKIPPED, SKIPPED, CONTEXT, "test.unchanged"),
    (SKIPPED, XFAILED, REVIEW, "test.outcome_changed"),
    (SKIPPED, XPASSED, REVIEW, "test.outcome_changed"),
    (SKIPPED, ABSENT, REVIEW, "test.missing"),
    (XFAILED, PASSED, CONTEXT, "test.now_passing"),
    (XFAILED, FAILED, REVIEW, "test.failing_without_previous_pass"),
    (XFAILED, SKIPPED, REVIEW, "test.outcome_changed"),
    (XFAILED, XFAILED, CONTEXT, "test.unchanged"),
    (XFAILED, XPASSED, REVIEW, "test.outcome_changed"),
    (XFAILED, ABSENT, REVIEW, "test.missing"),
    (XPASSED, PASSED, CONTEXT, "test.now_passing"),
    (XPASSED, FAILED, REVIEW, "test.outcome_changed"),
    (XPASSED, SKIPPED, REVIEW, "test.outcome_changed"),
    (XPASSED, XFAILED, REVIEW, "test.outcome_changed"),
    (XPASSED, XPASSED, CONTEXT, "test.unchanged"),
    (XPASSED, ABSENT, REVIEW, "test.missing"),
    (ABSENT, PASSED, CONTEXT, "test.added"),
    (ABSENT, FAILED, REVIEW, "test.failing_without_previous_pass"),
    (ABSENT, SKIPPED, REVIEW, "test.added_non_pass"),
    (ABSENT, XFAILED, REVIEW, "test.added_non_pass"),
    (ABSENT, XPASSED, REVIEW, "test.added_non_pass"),
)

# Values that identify nothing, with the error each one raises.
INVALID_TEXT = (
    (None, TypeError),
    (7, TypeError),
    (b"text", TypeError),
    ("", ValueError),
    ("   ", ValueError),
    ("\t\n", ValueError),
)

# Valid opaque text. Some of it looks like a placeholder, which is not ours to guess.
OPAQUE_TEXT = ("text", "Text", " text", "text ", "te xt", "None", "unknown", "0")

# Text that must never reach a report or an error message.
RAW_ERROR = "PermissionError: /synthetic/private/orders.csv"

CHECK = "pytest-1"
ORDERS = "tests/test_orders.py"
CONFIGURATION = RunConfiguration(
    root="/synthetic/project",
    interpreter_version="3.11.0",
    pytest_version="8.0.0",
    settings_fingerprint="synthetic-settings",
    adapter_version="1",
)


def observed(test_id: str, outcome: Outcome, path: str = ORDERS, line: int = 1) -> ObservedTest:
    return ObservedTest(test_id, outcome, SourceLocation(path, line))


def suite_run(*tests: ObservedTest) -> SuiteRun:
    return SuiteRun(tests=tests, configuration=CONFIGURATION, incomplete_reason=None)


def run_of(outcomes: dict[str, Outcome]) -> SuiteRun:
    """Build a complete run with one test per line, in the order given."""
    return suite_run(
        *(
            observed(test_id, outcome, line=line)
            for line, (test_id, outcome) in enumerate(outcomes.items(), start=1)
        )
    )


def interrupted(run: SuiteRun) -> SuiteRun:
    return replace(run, incomplete_reason=GapReason.INTERRUPTED)


def with_repeated_test(run: SuiteRun) -> SuiteRun:
    return replace(run, tests=(*run.tests, run.tests[0]))


def with_other_settings(run: SuiteRun) -> SuiteRun:
    return replace(run, configuration=replace(CONFIGURATION, settings_fingerprint="other"))


def count(run: SuiteRun, outcome: Outcome) -> int:
    return sum(test.outcome is outcome for test in run.tests)


def decision(report: Report) -> tuple[Verdict, int]:
    return report.verdict, report.exit_code


def summary(entries: Iterable[Finding]) -> list[tuple[str, str]]:
    return [(entry.rule, entry.test_id) for entry in entries]


# Without a gap, CLEAN to CLEAN is stable and CLEAN to FAILING is a regression.
CLEAN = run_of({"test_a": PASSED, "test_b": PASSED})
FAILING = run_of({"test_a": FAILED, "test_b": PASSED})
EMPTY = suite_run()


class TransitionTableTests(unittest.TestCase):
    def test_table_lists_every_possible_pair_exactly_once(self) -> None:
        listed = [(before, after) for before, after, _, _ in TRANSITIONS]
        possible = set(product((ABSENT, *Outcome), repeat=2)) - {(ABSENT, ABSENT)}

        self.assertEqual(len(listed), len(possible))
        self.assertEqual(set(listed), possible)

    def test_each_pair_has_its_documented_result(self) -> None:
        decisions = {BROKEN: REGRESSED, REVIEW: NEEDS_REVIEW, CONTEXT: STABLE}
        subject = f"{ORDERS}::test_subject"
        # The companion keeps both runs nonempty when the subject is new or missing.
        companion = observed(f"{ORDERS}::test_companion", PASSED, line=1)
        companion_entry = Finding(
            check=CHECK,
            rule="test.unchanged",
            severity=CONTEXT,
            test_id=companion.test_id,
            before=PASSED,
            after=PASSED,
            location=companion.location,
        )

        for before, after, severity, rule in TRANSITIONS:
            with self.subTest(before=before, after=after):
                recorded = [] if before is ABSENT else [observed(subject, before, line=10)]
                current = [] if after is ABSENT else [observed(subject, after, line=20)]
                entry = Finding(
                    check=CHECK,
                    rule=rule,
                    severity=severity,
                    test_id=subject,
                    before=before,
                    after=after,
                    # A missing test can only be found where it used to be.
                    location=SourceLocation(ORDERS, 10 if after is ABSENT else 20),
                )
                if severity is CONTEXT:
                    expected = Report(findings=(), context=(companion_entry, entry), gaps=())
                else:
                    expected = Report(findings=(entry,), context=(companion_entry,), gaps=())

                report = compare_tests(
                    CHECK, suite_run(companion, *recorded), suite_run(companion, *current)
                )

                self.assertEqual(report, expected)
                self.assertEqual(decision(report), decisions[severity])


class IdentityTests(unittest.TestCase):
    def test_equal_passing_counts_do_not_hide_a_replaced_test(self) -> None:
        # The README example: 24 passed before and after, but not the same 24.
        original = [f"{ORDERS}::test_order_{number}" for number in range(1, 25)]
        lost = original[17]
        current = [test_id for test_id in original if test_id != lost]
        before = run_of({test_id: PASSED for test_id in original})
        after = run_of({test_id: PASSED for test_id in [*current, f"{ORDERS}::test_shipping"]})
        self.assertEqual((count(before, PASSED), count(after, PASSED)), (24, 24))

        report = compare_tests(CHECK, before, after)

        self.assertEqual(decision(report), NEEDS_REVIEW)
        self.assertEqual(summary(report.findings), [("test.missing", lost)])
        self.assertEqual(report.findings[0].location, SourceLocation(ORDERS, 18))
        self.assertEqual(
            Counter(entry.rule for entry in report.context),
            {"test.unchanged": 23, "test.added": 1},
        )

    def test_equal_failure_counts_do_not_hide_a_different_failure(self) -> None:
        before = run_of({"test_discount": FAILED, "test_tax": PASSED})
        after = run_of({"test_discount": PASSED, "test_tax": FAILED})
        self.assertEqual((count(before, FAILED), count(after, FAILED)), (1, 1))

        report = compare_tests(CHECK, before, after)

        self.assertEqual(decision(report), REGRESSED)
        self.assertEqual(summary(report.findings), [("test.regressed", "test_tax")])
        self.assertEqual(summary(report.context), [("test.now_passing", "test_discount")])

    def test_tests_are_matched_by_their_exact_id(self) -> None:
        cases = (
            # name, before, after, decision, findings, context
            (
                "a failure on both sides stays visible without changing the verdict",
                {"test_a": FAILED, "test_b": PASSED},
                {"test_a": FAILED, "test_b": PASSED},
                STABLE,
                [],
                [("test.still_failing", "test_a"), ("test.unchanged", "test_b")],
            ),
            (
                "a rename is one missing and one added test",
                {"test_old_name": PASSED},
                {"test_new_name": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "test_old_name")],
                [("test.added", "test_new_name")],
            ),
            (
                "several new passes do not cancel a lost one",
                {"test_a": PASSED, "test_b": PASSED},
                {"test_a": PASSED, "test_c": PASSED, "test_d": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "test_b")],
                [("test.unchanged", "test_a"), ("test.added", "test_c"), ("test.added", "test_d")],
            ),
            (
                "one parameter case breaks",
                {"test_total[1]": PASSED, "test_total[2]": PASSED},
                {"test_total[1]": PASSED, "test_total[2]": FAILED},
                REGRESSED,
                [("test.regressed", "test_total[2]")],
                [("test.unchanged", "test_total[1]")],
            ),
            (
                "one parameter case disappears",
                {"test_total[1]": PASSED, "test_total[2]": PASSED},
                {"test_total[1]": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "test_total[2]")],
                [("test.unchanged", "test_total[1]")],
            ),
            (
                "a similar parameter is a different case",
                {"test_total[1]": PASSED},
                {"test_total[01]": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "test_total[1]")],
                [("test.added", "test_total[01]")],
            ),
            (
                "the same function name in another file is a different test",
                {"tests/test_a.py::test_total": PASSED},
                {"tests/test_b.py::test_total": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "tests/test_a.py::test_total")],
                [("test.added", "tests/test_b.py::test_total")],
            ),
            (
                "letter case is significant",
                {"test_total": PASSED},
                {"test_Total": PASSED},
                NEEDS_REVIEW,
                [("test.missing", "test_total")],
                [("test.added", "test_Total")],
            ),
        )
        for name, before, after, expected_decision, findings, context in cases:
            with self.subTest(name):
                report = compare_tests(CHECK, run_of(before), run_of(after))

                self.assertEqual(decision(report), expected_decision)
                self.assertEqual(summary(report.findings), findings)
                self.assertEqual(summary(report.context), context)
                self.assertEqual(report.gaps, ())


class EvidenceGapTests(unittest.TestCase):
    def test_the_same_runs_give_definite_results_without_a_gap(self) -> None:
        self.assertEqual(decision(compare_tests(CHECK, CLEAN, CLEAN)), STABLE)
        self.assertEqual(decision(compare_tests(CHECK, CLEAN, FAILING)), REGRESSED)

    def test_a_gap_suppresses_every_transition(self) -> None:
        uncollected = replace(EMPTY, incomplete_reason=GapReason.COLLECTION_ERROR)
        contradictory = replace(CLEAN, tests=(*CLEAN.tests, FAILING.tests[0]))
        cases = (
            # name, before, after, [(reason, side)]
            (
                "interrupted baseline",
                interrupted(CLEAN),
                FAILING,
                [(GapReason.INTERRUPTED, Side.BEFORE)],
            ),
            (
                "interrupted current run that looks clean",
                CLEAN,
                interrupted(CLEAN),
                [(GapReason.INTERRUPTED, Side.AFTER)],
            ),
            (
                "interrupted current run that looks broken",
                CLEAN,
                interrupted(FAILING),
                [(GapReason.INTERRUPTED, Side.AFTER)],
            ),
            (
                "a stopped collection is not reported as an empty suite",
                CLEAN,
                uncollected,
                [(GapReason.COLLECTION_ERROR, Side.AFTER)],
            ),
            (
                "empty baseline",
                EMPTY,
                FAILING,
                [(GapReason.EMPTY_RUN, Side.BEFORE)],
            ),
            (
                "empty current run",
                CLEAN,
                EMPTY,
                [(GapReason.EMPTY_RUN, Side.AFTER)],
            ),
            (
                "two empty runs are not a match",
                EMPTY,
                EMPTY,
                [(GapReason.EMPTY_RUN, Side.BEFORE), (GapReason.EMPTY_RUN, Side.AFTER)],
            ),
            (
                "repeated ID in the baseline",
                with_repeated_test(CLEAN),
                FAILING,
                [(GapReason.DUPLICATE_TEST_IDS, Side.BEFORE)],
            ),
            (
                "repeated ID in the current run",
                CLEAN,
                with_repeated_test(FAILING),
                [(GapReason.DUPLICATE_TEST_IDS, Side.AFTER)],
            ),
            (
                "repeated ID with contradictory outcomes",
                CLEAN,
                contradictory,
                [(GapReason.DUPLICATE_TEST_IDS, Side.AFTER)],
            ),
            (
                "the same repeated ID on both sides",
                with_repeated_test(CLEAN),
                with_repeated_test(CLEAN),
                [
                    (GapReason.DUPLICATE_TEST_IDS, Side.BEFORE),
                    (GapReason.DUPLICATE_TEST_IDS, Side.AFTER),
                ],
            ),
            (
                "different settings that look clean",
                CLEAN,
                with_other_settings(CLEAN),
                [(GapReason.INCOMPATIBLE_SETTINGS, None)],
            ),
            (
                "different settings that look broken",
                CLEAN,
                with_other_settings(FAILING),
                [(GapReason.INCOMPATIBLE_SETTINGS, None)],
            ),
            (
                "unrelated problems are all reported",
                with_repeated_test(CLEAN),
                with_other_settings(interrupted(FAILING)),
                [
                    (GapReason.DUPLICATE_TEST_IDS, Side.BEFORE),
                    (GapReason.INTERRUPTED, Side.AFTER),
                    (GapReason.INCOMPATIBLE_SETTINGS, None),
                ],
            ),
        )
        for name, before, after, expected in cases:
            with self.subTest(name):
                report = compare_tests(CHECK, before, after)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual(report.findings, ())
                self.assertEqual(report.context, ())
                self.assertEqual(
                    report.gaps, tuple(Gap(CHECK, reason, side) for reason, side in expected)
                )

    def test_every_documented_setting_must_match(self) -> None:
        settings = (
            "root",
            "interpreter_version",
            "pytest_version",
            "settings_fingerprint",
            "adapter_version",
        )
        for setting in settings:
            with self.subTest(setting):
                changed = replace(CONFIGURATION, **{setting: "changed"})

                report = compare_tests(CHECK, CLEAN, replace(CLEAN, configuration=changed))

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual(
                    report.gaps, (Gap(CHECK, GapReason.INCOMPATIBLE_SETTINGS, None),)
                )

    def test_a_stop_before_settings_are_known_is_not_a_mismatch(self) -> None:
        crashed = replace(EMPTY, configuration=None, incomplete_reason=GapReason.COLLECTION_ERROR)
        stopped = replace(FAILING, configuration=None, incomplete_reason=GapReason.INTERRUPTED)
        cases = (
            # name, before, after, [(reason, side)]
            (
                "current run",
                CLEAN,
                crashed,
                [(GapReason.COLLECTION_ERROR, Side.AFTER)],
            ),
            (
                "current run with partial results",
                CLEAN,
                stopped,
                [(GapReason.INTERRUPTED, Side.AFTER)],
            ),
            (
                "baseline",
                crashed,
                FAILING,
                [(GapReason.COLLECTION_ERROR, Side.BEFORE)],
            ),
            (
                "both runs",
                crashed,
                stopped,
                [(GapReason.COLLECTION_ERROR, Side.BEFORE), (GapReason.INTERRUPTED, Side.AFTER)],
            ),
            (
                "a different problem in the other run",
                with_repeated_test(CLEAN),
                crashed,
                [
                    (GapReason.DUPLICATE_TEST_IDS, Side.BEFORE),
                    (GapReason.COLLECTION_ERROR, Side.AFTER),
                ],
            ),
        )
        for name, before, after, expected in cases:
            with self.subTest(name):
                report = compare_tests(CHECK, before, after)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual(report.findings, ())
                self.assertEqual(report.context, ())
                self.assertEqual(
                    report.gaps, tuple(Gap(CHECK, reason, side) for reason, side in expected)
                )

    def test_a_run_must_state_whether_it_finished(self) -> None:
        with self.assertRaises(TypeError):
            SuiteRun(tests=CLEAN.tests, configuration=CONFIGURATION)  # type: ignore[call-arg]

    def test_an_outcome_must_be_normalized(self) -> None:
        # Two equal raw values would otherwise look like an unchanged, stable test.
        for raw in ("failed", "error", None):
            with self.subTest(raw=raw), self.assertRaises(TypeError):
                observed("test_a", raw)  # type: ignore[arg-type]


class InvalidEvidenceTests(unittest.TestCase):
    """Evidence that identifies nothing is refused, since two blanks would look like a match."""

    def test_a_test_needs_an_id(self) -> None:
        for test_id, error in INVALID_TEXT:
            with self.subTest(test_id=test_id), self.assertRaises(error):
                observed(test_id, PASSED)  # type: ignore[arg-type]

    def test_every_setting_needs_a_value(self) -> None:
        for setting, (value, error) in product(fields(RunConfiguration), INVALID_TEXT):
            with self.subTest(setting=setting.name, value=value), self.assertRaises(error):
                replace(CONFIGURATION, **{setting.name: value})  # type: ignore[arg-type]

    def test_settings_may_only_be_missing_from_an_incomplete_run(self) -> None:
        cases = (
            # name, run, configuration, error
            ("finished without settings", CLEAN, None, ValueError),
            ("finished with an empty mapping", CLEAN, {}, TypeError),
            ("finished with empty text", CLEAN, "", TypeError),
            ("incomplete with an empty mapping", interrupted(CLEAN), {}, TypeError),
        )
        for name, run, configuration, error in cases:
            with self.subTest(name), self.assertRaises(error):
                replace(run, configuration=configuration)  # type: ignore[arg-type]

    def test_opaque_text_is_accepted_and_compared_exactly(self) -> None:
        for first, second in product(OPAQUE_TEXT, repeat=2):
            with self.subTest(first=first, second=second):
                by_id = compare_tests(CHECK, run_of({first: PASSED}), run_of({second: PASSED}))
                by_setting = compare_tests(
                    CHECK,
                    replace(CLEAN, configuration=replace(CONFIGURATION, root=first)),
                    replace(CLEAN, configuration=replace(CONFIGURATION, root=second)),
                )

                self.assertEqual(decision(by_id), STABLE if first == second else NEEDS_REVIEW)
                self.assertEqual(decision(by_setting), STABLE if first == second else INCOMPLETE)


class OrderingTests(unittest.TestCase):
    def test_reordering_either_run_gives_the_same_report(self) -> None:
        before = run_of({"test_a": PASSED, "test_b": PASSED, "test_c": FAILED, "test_d": SKIPPED})
        after = run_of({"test_a": PASSED, "test_b": FAILED, "test_c": XFAILED})
        expected = compare_tests(CHECK, before, after)
        self.assertEqual(decision(expected), REGRESSED)

        for tests in permutations(before.tests):
            with self.subTest(before=[test.test_id for test in tests]):
                self.assertEqual(compare_tests(CHECK, suite_run(*tests), after), expected)
        for tests in permutations(after.tests):
            with self.subTest(after=[test.test_id for test in tests]):
                self.assertEqual(compare_tests(CHECK, before, suite_run(*tests)), expected)

    def test_entries_follow_severity_then_original_location_then_current_order(self) -> None:
        # Sorting by ID, recorded order, current location or line text would all differ.
        before = suite_run(
            observed("id-1", PASSED, "tests/test_b.py", 2),
            observed("id-2", PASSED, "tests/test_a.py", 10),
            observed("id-3", PASSED, "tests/test_a.py", 9),
            observed("id-4", PASSED, "tests/test_b.py", 1),
            observed("id-5", PASSED, "tests/test_a.py", 1),
            observed("id-6", PASSED, "tests/test_b.py", 7),
            observed("id-7", PASSED, "tests/test_a.py", 70),
        )
        after = suite_run(
            observed("id-13", PASSED, "tests/test_b.py", 60),
            observed("id-11", FAILED, "tests/test_b.py", 50),
            observed("id-6", PASSED, "tests/test_a.py", 4),
            observed("id-2", FAILED, "tests/test_a.py", 3),
            observed("id-10", FAILED, "tests/test_a.py", 40),
            observed("id-1", FAILED, "tests/test_b.py", 2),
            observed("id-3", FAILED, "tests/test_a.py", 30),
            observed("id-12", PASSED, "tests/test_a.py", 1),
            observed("id-5", SKIPPED, "tests/test_b.py", 90),
            observed("id-7", PASSED, "tests/test_b.py", 80),
        )

        report = compare_tests(CHECK, before, after)

        self.assertEqual(
            summary(report.findings),
            [
                ("test.regressed", "id-3"),
                ("test.regressed", "id-2"),
                ("test.regressed", "id-1"),
                ("test.outcome_changed", "id-5"),
                ("test.missing", "id-4"),
                ("test.failing_without_previous_pass", "id-11"),
                ("test.failing_without_previous_pass", "id-10"),
            ],
        )
        self.assertEqual(
            summary(report.context),
            [
                ("test.unchanged", "id-7"),
                ("test.unchanged", "id-6"),
                ("test.added", "id-13"),
                ("test.added", "id-12"),
            ],
        )

    def test_parameter_cases_on_one_line_keep_their_recorded_order(self) -> None:
        before = suite_run(observed("test_total[b]", PASSED), observed("test_total[a]", PASSED))
        after = suite_run(observed("test_total[a]", FAILED), observed("test_total[b]", FAILED))

        report = compare_tests(CHECK, before, after)

        self.assertEqual(
            summary(report.findings),
            [("test.regressed", "test_total[b]"), ("test.regressed", "test_total[a]")],
        )


class VerdictPrecedenceTests(unittest.TestCase):
    """Separate test checks stand in for other kinds, which test_data.py combines for real."""

    def test_one_comparison_keeps_every_kind_of_result(self) -> None:
        before = run_of(
            {"test_broken": PASSED, "test_lost": PASSED, "test_known": FAILED, "test_same": PASSED}
        )
        after = run_of(
            {"test_broken": FAILED, "test_known": FAILED, "test_same": PASSED, "test_new": FAILED}
        )

        report = compare_tests(CHECK, before, after)

        self.assertEqual(decision(report), REGRESSED)
        self.assertEqual(
            summary(report.findings),
            [
                ("test.regressed", "test_broken"),
                ("test.missing", "test_lost"),
                ("test.failing_without_previous_pass", "test_new"),
            ],
        )
        self.assertEqual(
            summary(report.context),
            [("test.still_failing", "test_known"), ("test.unchanged", "test_same")],
        )

    def test_an_interrupted_check_keeps_a_broken_finding_from_another(self) -> None:
        combined = combine_reports(
            compare_tests("check-1", CLEAN, interrupted(CLEAN)),
            compare_tests("check-2", CLEAN, FAILING),
        )

        self.assertEqual(decision(combined), INCOMPLETE)
        self.assertEqual(combined.gaps, (Gap("check-1", GapReason.INTERRUPTED, Side.AFTER),))
        self.assertEqual(
            [(finding.check, finding.rule, finding.test_id) for finding in combined.findings],
            [("check-2", "test.regressed", "test_a")],
        )

    def test_precedence_never_drops_evidence_from_another_check(self) -> None:
        skipping = run_of({"test_a": SKIPPED, "test_b": PASSED})
        reports = {
            "stable": compare_tests("stable", CLEAN, CLEAN),
            "review": compare_tests("review", CLEAN, skipping),
            "broken": compare_tests("broken", CLEAN, FAILING),
            "gap": compare_tests("gap", CLEAN, interrupted(CLEAN)),
        }
        cases = (
            # checks combined, decision
            (["stable"], STABLE),
            (["stable", "review"], NEEDS_REVIEW),
            (["stable", "broken"], REGRESSED),
            (["stable", "broken", "review"], REGRESSED),
            (["stable", "gap"], INCOMPLETE),
            (["stable", "gap", "review"], INCOMPLETE),
            (["stable", "gap", "broken"], INCOMPLETE),
            (["stable", "gap", "broken", "review"], INCOMPLETE),
        )
        for checks, expected_decision in cases:
            for ordered in permutations(checks):
                with self.subTest(checks=ordered):
                    parts = [reports[check] for check in ordered]

                    combined = combine_reports(*parts)

                    self.assertEqual(decision(combined), expected_decision)
                    self.assertCountEqual(
                        combined.findings, [entry for part in parts for entry in part.findings]
                    )
                    self.assertEqual(
                        combined.context, tuple(entry for part in parts for entry in part.context)
                    )
                    self.assertEqual(
                        combined.gaps, tuple(gap for part in parts for gap in part.gaps)
                    )

    def test_combined_findings_follow_severity_then_check_order(self) -> None:
        mixed = run_of({"test_a": SKIPPED, "test_b": FAILED})
        first = compare_tests("check-2", CLEAN, mixed)
        second = compare_tests("check-1", CLEAN, mixed)

        combined = combine_reports(first, second)

        self.assertEqual(
            [(finding.severity, finding.check) for finding in combined.findings],
            [(BROKEN, "check-2"), (BROKEN, "check-1"), (REVIEW, "check-2"), (REVIEW, "check-1")],
        )

    def test_comparing_nothing_is_an_error_rather_than_stable(self) -> None:
        with self.assertRaises(ValueError):
            combine_reports()
        with self.assertRaises(ValueError):
            Report(findings=(), context=(), gaps=())

    def test_a_report_refuses_entries_in_the_wrong_group(self) -> None:
        broken = compare_tests("broken", CLEAN, FAILING)
        review = compare_tests("review", CLEAN, run_of({"test_a": SKIPPED, "test_b": PASSED}))
        gap = compare_tests("gap", CLEAN, interrupted(CLEAN))
        cases = (
            # name, findings, context, gaps
            ("broken finding as context", (), broken.findings, ()),
            ("review finding as context", (), review.findings, ()),
            ("broken finding among context", (), (*broken.context, *broken.findings), ()),
            ("context as a finding", broken.context, (), ()),
            ("context among findings", (*broken.findings, *broken.context), (), ()),
            ("a gap is no excuse", (), broken.findings, gap.gaps),
            ("review ahead of broken", (*review.findings, *broken.findings), (), ()),
            ("an empty iterator is still an empty report", (), iter(()), ()),
        )
        for name, findings, context, gaps in cases:
            with self.subTest(name), self.assertRaises(ValueError):
                Report(findings=findings, context=context, gaps=gaps)  # type: ignore[arg-type]

    def test_combining_a_single_report_changes_nothing(self) -> None:
        recorded, current = {}, {}
        for number, (before, after, _, _) in enumerate(TRANSITIONS):
            if before is not ABSENT:
                recorded[f"test_{number}"] = before
            if after is not ABSENT:
                current[f"test_{number}"] = after
        every_transition = compare_tests(CHECK, run_of(recorded), run_of(current))
        entries = (*every_transition.findings, *every_transition.context)
        self.assertEqual(len(entries), len(TRANSITIONS))
        gap = compare_tests("gap", CLEAN, interrupted(CLEAN))
        cases = (
            ("stable", compare_tests(CHECK, CLEAN, CLEAN)),
            ("broken", compare_tests(CHECK, CLEAN, FAILING)),
            ("gap", gap),
            ("every transition", every_transition),
            ("already combined", combine_reports(every_transition, gap)),
        )
        for name, report in cases:
            with self.subTest(name):
                self.assertEqual(combine_reports(report), report)


class HandBuiltEvidenceTests(unittest.TestCase):
    """Evidence built without the comparator cannot claim a better result than it shows."""

    def test_gaps_must_be_a_tuple_of_gaps(self) -> None:
        gap = Gap(CHECK, GapReason.INTERRUPTED, Side.AFTER)
        context = compare_tests(CHECK, CLEAN, CLEAN).context
        cases = (
            # name, gaps
            ("an iterator is empty after the first merge", iter([gap])),
            ("a list can change after the verdict", [gap]),
            ("no gaps is an empty tuple", None),
            ("raw text", RAW_ERROR),
            ("raw text inside a tuple", (gap, RAW_ERROR)),
        )
        for name, gaps in cases:
            with self.subTest(name):
                with self.assertRaises(TypeError) as raised:
                    Report(findings=(), context=context, gaps=gaps)  # type: ignore[arg-type]
                self.assertNotIn(RAW_ERROR, str(raised.exception))

    def test_merging_the_same_reports_again_gives_the_same_result(self) -> None:
        parts = (
            compare_tests("check-1", CLEAN, interrupted(CLEAN)),
            compare_tests("check-2", CLEAN, FAILING),
        )
        first = combine_reports(*parts)
        self.assertEqual(decision(first), INCOMPLETE)

        for attempt in range(3):
            with self.subTest(attempt=attempt):
                self.assertEqual(combine_reports(*parts), first)
                self.assertEqual(combine_reports(first), first)

    def test_a_gap_needs_a_known_reason_and_side(self) -> None:
        cases = (
            # name, reason, side
            ("raw exception text", RAW_ERROR, Side.AFTER),
            ("an exception", OSError(RAW_ERROR), Side.AFTER),
            ("a code as plain text", "interrupted", Side.AFTER),
            ("no reason", None, Side.AFTER),
            ("raw text as a side", GapReason.INTERRUPTED, RAW_ERROR),
        )
        for name, reason, side in cases:
            with self.subTest(name):
                with self.assertRaises(TypeError) as raised:
                    Gap(CHECK, reason, side)  # type: ignore[arg-type]
                self.assertNotIn(RAW_ERROR, str(raised.exception))

    def test_a_run_only_stops_for_a_reason_its_collector_can_state(self) -> None:
        stated = (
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
        )
        for reason in stated:
            with self.subTest(reason=reason):
                report = compare_tests(CHECK, CLEAN, replace(CLEAN, incomplete_reason=reason))
                self.assertEqual(report.gaps, (Gap(CHECK, reason, Side.AFTER),))

        inferred = [reason for reason in GapReason if reason not in stated]
        for reason in (RAW_ERROR, "interrupted", "", False, *inferred):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError) as raised:
                    replace(CLEAN, incomplete_reason=reason)  # type: ignore[arg-type]
                self.assertNotIn(RAW_ERROR, str(raised.exception))

    def test_a_test_finding_cannot_be_relabelled(self) -> None:
        location = SourceLocation(ORDERS, 1)
        for before, after, severity, rule in TRANSITIONS:
            entry = Finding(CHECK, rule, severity, "test_a", before, after, location)
            relabelled = [{"severity": other} for other in Severity if other is not severity]
            for change in (*relabelled, {"rule": "test.other"}):
                with self.subTest(before=before, after=after, change=change):
                    with self.assertRaises(ValueError):
                        replace(entry, **change)

    def test_a_test_finding_needs_a_real_transition(self) -> None:
        cases = (
            # name, before, after, error
            ("raw text that looks unchanged", "failed", "failed", TypeError),
            ("raw text in the current run", PASSED, "passed", TypeError),
            ("absent from both runs", ABSENT, ABSENT, ValueError),
        )
        location = SourceLocation(ORDERS, 1)
        for name, before, after, error in cases:
            for severity, rule in ((CONTEXT, "test.unchanged"), (REVIEW, "test.missing")):
                with self.subTest(name, rule=rule), self.assertRaises(error):
                    Finding(CHECK, rule, severity, "test_a", before, after, location)
