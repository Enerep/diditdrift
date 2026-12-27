"""Fixed expectations for what people and scripts get to see of a comparison (M3).

Run with the rest of the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import json
import re
import unittest
from dataclasses import replace
from itertools import product

from diditdrift.capture import capture_file, capture_projection, capture_table
from diditdrift.checks import Check, Comparison, compare_nothing
from diditdrift.comparator import (
    FileSnapshot,
    GapReason,
    ObservedTest,
    Outcome,
    RunConfiguration,
    SourceLocation,
    SuiteRun,
    TableSnapshot,
    combine_reports,
    compare_file,
    compare_table,
    compare_tests,
)
from diditdrift.json_report import render_json
from diditdrift.pytest_session import MAX_TESTS, TIME_LIMIT
from diditdrift.store import Baseline, SavedInput
from diditdrift.terminal import (
    Style,
    render_comparison,
    render_failure,
    render_forgotten,
    render_saved,
    render_usage_error,
)
from support import REPOSITORY

SECRET = b"synthetic comparison secret 0001"
CONFIGURATION = RunConfiguration("root", "3.14", "9.0", "settings", "1")

PLAIN = Style()
RICH = Style(unicode=True)
COLORED = Style(unicode=True, color=True)
NARROW = Style(width=40, unicode=True)

PASSED = Outcome.PASSED
FAILED = Outcome.FAILED
SKIPPED = Outcome.SKIPPED
XFAILED = Outcome.XFAILED
XPASSED = Outcome.XPASSED

COLOR_CODE = re.compile(r"\x1b\[[0-9;]*m")

# The combined demo, which README.md shows as well.
DEMO = """
  REGRESSED                          1 broken  \u00b7  1 to review

  Tests      24 passed  \u2192  24 passed
  REVIEW     missing test  \u00b7  previously tests/test_orders.py:18
             1 new passing test

  CSV        120 rows   \u2192  120 rows
  BROKEN     1 original ID missing  \u00b7  1 new ID
             data/orders.csv  \u00b7  removed row 17  \u00b7  added row 64

  Next       Check the ID at row 64 against your source data.
"""

NARROW_DEMO = """
  REGRESSED
  1 broken  \u00b7  1 to review

  Tests
    24 passed  \u2192  24 passed
  REVIEW
    missing test
    previously tests/test_orders.py:18
    1 new passing test

  CSV
    120 rows  \u2192  120 rows
  BROKEN
    1 original ID missing  \u00b7  1 new ID
    data/orders.csv  \u00b7  removed row 17
    added row 64

  Next
    Check the ID at row 64 against your
    source data.
"""


def suite(*outcomes: tuple[str, Outcome], reason: GapReason | None = None) -> SuiteRun:
    """Build a run from pairs like ("orders:18", PASSED). A third part makes a parameter case."""
    tests = []
    for name, outcome in outcomes:
        module, line, *_ = name.split(":")
        tests.append(ObservedTest(name, outcome, SourceLocation(f"tests/{module}.py", int(line))))
    return SuiteRun(tuple(tests), CONFIGURATION, reason)


def orders(count: int) -> TableSnapshot:
    """Build a table of numbered orders."""
    lines = [f"A-{number},{number}.00\n" for number in range(1, count + 1)]
    return capture_table("".join(["id,total\n", *lines]).encode(), "id", SECRET)


def compare(*checks: tuple[object, ...]) -> Comparison:
    """Compare pairs of observations. Files and tables come with their path."""
    numbers = {"pytest": 0, "file": 0, "csv": 0}
    observed = []
    reports = []
    for before, after, *path in checks:
        kind, function = {
            SuiteRun: ("pytest", compare_tests),
            FileSnapshot: ("file", compare_file),
            TableSnapshot: ("csv", compare_table),
        }[type(before)]
        numbers[kind] += 1
        name = f"{kind}-{numbers[kind]}"
        observed.append(Check(name, *(path or [None]), before, after))
        reports.append(function(name, before, after))
    return Comparison(tuple(observed), combine_reports(*reports))


def demo() -> Comparison:
    """Recreate the story in README.md: equal totals hide a lost test and a lost order."""
    kept = [(f"totals:{line}", PASSED) for line in range(1, 24)]
    before = suite(("test_orders:18", PASSED), *kept)
    after = suite(*kept, ("test_shipping:5", PASSED))
    table = orders(120)
    lines = [f"A-{number},{number}.00,2.00\n" for number in range(1, 121) if number != 17]
    lines.insert(63, "B-900,17.00,2.00\n")
    edited = "".join(["id,total,shipping\n", *lines]).encode()
    current = capture_projection(edited, table, SECRET)
    return compare((before, after), (table, current, "data/orders.csv"))


def pricing(content: bytes = b"tax: 5\n") -> FileSnapshot:
    return capture_file(content, SECRET)


def every_kind_of_comparison() -> dict[str, Comparison]:
    """Give one comparison for each verdict and for each kind of evidence."""
    table = orders(9)
    missing_column = capture_projection(b"id\nA-1\nB-1\n", table, SECRET)
    collection = GapReason.COLLECTION_ERROR
    return {
        "demo": demo(),
        "stable": compare(
            (suite(("a:1", PASSED), ("b:2", FAILED)), suite(("a:1", PASSED), ("b:2", FAILED))),
            (pricing(), pricing(), "config/pricing.json"),
            (table, table, "data/orders.csv"),
        ),
        "review": compare((suite(("a:1", PASSED)), suite(("a:1", SKIPPED)))),
        "incomplete and broken": compare(
            (suite(("a:1", PASSED)), suite(reason=collection)),
            (pricing(), pricing(b"tax: 6\n"), "config/pricing.json"),
        ),
        "everything missing": compare(
            (suite(("a:1", PASSED)), suite(("b:1", XPASSED))),
            (pricing(), GapReason.MISSING_INPUT, "config/pricing.json"),
            (table, GapReason.MISSING_INPUT, "data/orders.csv"),
        ),
        "missing column": compare((table, missing_column, "data/orders.csv")),
        "unusable inputs": compare(
            (pricing(), GapReason.UNREADABLE_INPUT, "config/pricing.json"),
            (table, GapReason.DUPLICATE_KEYS, "data/orders.csv"),
        ),
        "no baseline": compare_nothing(GapReason.MISSING_BASELINE),
    }


def words(text: str) -> str:
    """Reduce a page to its words, to compare it however it is wrapped."""
    return " ".join(text.replace("|", " ").replace("\u00b7", " ").split())


class TerminalTests(unittest.TestCase):
    maxDiff = None

    def block(self, comparison: Comparison, label: str, style: Style = PLAIN) -> str:
        """Give the block of a page that starts with a label."""
        blocks = render_comparison(comparison, style).strip("\n").split("\n\n")
        return next(block for block in blocks if block.startswith(f"  {label} "))

    def test_the_demo_looks_as_designed(self) -> None:
        self.assertEqual(render_comparison(demo(), RICH), DEMO)

    def test_a_pipe_gets_plain_ascii(self) -> None:
        plain = DEMO.replace("\u00b7", "|").replace("\u2192", "->")
        self.assertEqual(render_comparison(demo(), PLAIN), plain)
        self.assertTrue(plain.isascii())

    def test_a_narrow_terminal_shows_the_same_words(self) -> None:
        self.assertEqual(render_comparison(demo(), NARROW), NARROW_DEMO)

    def test_every_page_fits_its_width_and_starts_with_the_verdict(self) -> None:
        for name, comparison in every_kind_of_comparison().items():
            expected = words(render_comparison(comparison, Style(width=100)))
            for width in (1, 20, 30, 40, 59, 60, 63, 64, 80, 100):
                with self.subTest(name, width=width):
                    page = render_comparison(comparison, Style(width=width))
                    self.assertEqual(words(page), expected)
                    self.assertEqual(
                        page.split()[0], comparison.report.verdict.value.upper(), "verdict first"
                    )
                    for line in page.splitlines():
                        # Only a single word can be longer. The terminal wraps that itself.
                        self.assertTrue(len(line) <= width or len(line.split()) == 1, line)
                        self.assertEqual(line, line.rstrip())

    def test_color_only_repeats_what_the_words_say(self) -> None:
        for name, comparison in every_kind_of_comparison().items():
            with self.subTest(name):
                colored = render_comparison(comparison, COLORED)
                self.assertIn("\x1b[1;", colored)
                self.assertTrue(colored.count("\x1b") % 2 == 0, "every color ends")
                self.assertEqual(
                    COLOR_CODE.sub("", colored), render_comparison(comparison, RICH)
                )
                for match in re.finditer(r"\x1b\[[0-9;]+m(.*?)\x1b\[0m", colored):
                    self.assertRegex(match[1], r"^[A-Z][A-Za-z ]+$", "only labels have a color")

    def test_every_test_transition_is_described(self) -> None:
        table = {
            # One test, and several of them.
            (PASSED, FAILED): ("passing test now fails", "2 passing tests now fail"),
            (PASSED, SKIPPED): ("passing test now skipped", "2 passing tests now skipped"),
            (PASSED, XFAILED): ("passing test now xfailed", "2 passing tests now xfailed"),
            (PASSED, XPASSED): ("passing test now xpassed", "2 passing tests now xpassed"),
            (PASSED, None): ("missing test", "2 missing tests"),
            (SKIPPED, None): ("missing test", "2 missing tests"),
            (SKIPPED, FAILED): ("skipped test now fails", "2 skipped tests now fail"),
            (XFAILED, FAILED): ("xfailed test now fails", "2 xfailed tests now fail"),
            (XPASSED, FAILED): ("xpassed test now fails", "2 xpassed tests now fail"),
            (FAILED, SKIPPED): ("failing test now skipped", "2 failing tests now skipped"),
            (FAILED, FAILED): ("test still failing", "2 tests still failing"),
            (FAILED, PASSED): ("1 failing test now passes", "2 failing tests now pass"),
            (SKIPPED, PASSED): ("1 skipped test now passes", "2 skipped tests now pass"),
            (None, FAILED): ("new failing test", "2 new failing tests"),
            (None, SKIPPED): ("new skipped test", "2 new skipped tests"),
            (None, PASSED): ("1 new passing test", "2 new passing tests"),
        }
        control = ("control:1", PASSED)
        for ((before, after), phrases), number in product(table.items(), (1, 2)):
            with self.subTest(before=before, after=after, number=number):
                names = [f"orders:{line}" for line in range(1, number + 1)]
                runs = [
                    suite(control, *((name, outcome) for name in names if outcome))
                    for outcome in (before, after)
                ]
                comparison = compare(tuple(runs))
                block = self.block(comparison, "Tests")
                self.assertIn(phrases[number - 1], words(block))
                label = next((f.severity.value.upper() for f in comparison.report.findings), None)
                if label:
                    self.assertRegex(block, rf"\n  {label} +{phrases[number - 1]}")
                    previously = "previously " if after is None else ""
                    for name in names:
                        line = name.split(":")[1]
                        self.assertIn(f"{previously}tests/orders.py:{line}", block)

    def test_unchanged_tests_need_no_words_but_old_failures_do(self) -> None:
        run = suite(("a:1", PASSED), ("a:2", SKIPPED), ("a:3", XFAILED), ("b:7", FAILED))
        comparison = compare((run, run))
        page = render_comparison(comparison, PLAIN)

        totals = "1 passed, 1 failed, 1 skipped, 1 xfailed"
        self.assertEqual(
            self.block(comparison, "Tests"),
            f"  Tests      {totals}\n"
            f"             ->  {totals}\n"
            "             test still failing  |  tests/b.py:7",
        )
        self.assertIn("STABLE", page)
        self.assertIn("Check the old failures and this scope", page)

    def test_a_large_change_stays_short(self) -> None:
        names = [f"module_{number}:{number}" for number in range(1, 1001)]
        before = suite(*((name, PASSED) for name in names))
        after = suite(*((name, FAILED) for name in names))
        table = orders(5000)
        emptied = capture_projection(b"id,total\n", table, SECRET)
        files = [
            (pricing(), pricing(b""), f"config/{number}.json") for number in range(1, 101)
        ]
        comparison = compare((before, after), *files, (table, emptied, "data/orders.csv"))
        page = render_comparison(comparison, PLAIN)

        self.assertLess(len(page.splitlines()), 35)
        self.assertIn("1,000 passed  ->  1,000 failed", page)
        self.assertIn("1,000 passing tests now fail", page)
        self.assertIn("             tests/module_1.py:1\n", page)
        self.assertIn("             and 995 more\n", page)
        self.assertIn("100 files changed\n             config/1.json\n", page)
        self.assertIn("             and 95 more\n", page)
        self.assertIn("5,000 original IDs missing", page)
        self.assertIn("removed rows 1-5000", page)

    def test_a_list_only_ends_early_if_that_saves_room(self) -> None:
        for number, shown, last in ((5, 5, "a.py:5"), (6, 6, "a.py:6"), (7, 5, "and 2 more")):
            names = [f"a:{line}" for line in range(1, number + 1)]
            tests = [suite(*((name, outcome) for name in names)) for outcome in (PASSED, FAILED)]
            unchanged = [(pricing(), pricing(), f"a.py:{index + 1}") for index in range(number)]
            with self.subTest(number=number):
                block = self.block(compare(tuple(tests)), "Tests")
                self.assertEqual(block.count("tests/a.py"), shown)
                self.assertTrue(block.endswith(last), block)
                block = self.block(compare(*unchanged), "Files")
                self.assertEqual(block.count("a.py"), shown)
                self.assertTrue(block.endswith(last), block)

    def test_totals_line_up_where_they_fit(self) -> None:
        outcomes = [("a:1", PASSED), ("a:2", SKIPPED), ("a:3", XFAILED), ("a:4", XPASSED)]
        long_run = suite(*outcomes, ("a:5", FAILED))
        table = orders(3)
        checks = (long_run, long_run), (pricing(), pricing(), "a"), (table, table, "b")
        page = render_comparison(compare(*checks), PLAIN)
        long_totals = "1 passed, 1 failed, 1 skipped, 1 xfailed, 1 xpassed"
        self.assertIn(f"  Tests      {long_totals}\n             ->  {long_totals}\n", page)
        self.assertIn("  Files      1 file  ->  1 file\n", page)
        self.assertIn("  CSV        3 rows  ->  3 rows\n", page)

        # A short total next to a long one is not padded at the end of its line.
        short_run = suite(("a:1", PASSED))
        many_rows = orders(1000)
        checks = (short_run, long_run), (many_rows, many_rows, "b")
        page = render_comparison(compare(*checks), Style(width=70))
        self.assertIn(f"  Tests      1 passed\n             ->  {long_totals}\n", page)
        self.assertIn("  CSV        1,000 rows  ->  1,000 rows\n", page)

    def test_a_path_is_never_broken(self) -> None:
        path = "a-directory-with-a-long-name/and-a-file-with-a-long-name.json"
        for width in (20, 60, 80):
            with self.subTest(width=width):
                page = render_comparison(
                    compare((pricing(), pricing(b""), path)), Style(width=width)
                )
                self.assertRegex(page, rf"BROKEN\s+content\s+changed[\s|]+{path}\n")

    def test_parameter_cases_of_one_test_share_a_line(self) -> None:
        cases = [f"orders:18:{number}" for number in range(12)]
        one_place = compare(
            (suite(*((c, PASSED) for c in cases)), suite(*((c, FAILED) for c in cases)))
        )
        self.assertIn(
            "  BROKEN     12 passing tests now fail  |  tests/orders.py:18\n",
            render_comparison(one_place, PLAIN),
        )
        names = [*cases, "orders:40"]
        two_places = compare(
            (suite(*((c, PASSED) for c in names)), suite(*((c, FAILED) for c in names)))
        )
        self.assertIn(
            "  BROKEN     13 passing tests now fail\n"
            "             tests/orders.py:18  |  12 tests\n"
            "             tests/orders.py:40\n",
            render_comparison(two_places, PLAIN),
        )

    def test_row_numbers_are_exact_and_short(self) -> None:
        table = orders(40)
        cases = (
            # Removed original rows and how they are written.
            ({3}, "removed row 3"),
            ({3, 4}, "removed rows 3-4"),
            ({3, 8, 9, 10, 40}, "removed rows 3, 8-10, 40"),
            ({1, 3, 5, 7, 9}, "removed rows 1, 3, 5, 7, 9"),
            ({1, 3, 5, 7, 9, 11, 12, 20}, "removed rows 1, 3, 5, 7, 9 and 3 more"),
            (set(range(1, 41)), "removed rows 1-40"),
        )
        for removed, expected in cases:
            with self.subTest(expected):
                kept = [f"A-{n},{n}.00\n" for n in range(1, 41) if n not in removed]
                current = capture_projection("".join(["id,total\n", *kept]).encode(), table, SECRET)
                page = render_comparison(compare((table, current, "a.csv")), PLAIN)
                self.assertIn(f"a.csv  |  {expected}\n", page)

    def test_all_changes_to_a_table_are_in_one_finding(self) -> None:
        table = capture_table(b"id,total,note\nA,1,x\nB,2,x\nC,3,x\n", "id", SECRET)
        edited = capture_projection(b"id,total,note\nA,9,x\nC,3,y\nD,2,x\nE,2,x\n", table, SECRET)
        narrowed = capture_projection(b"id,note\nA,x\nB,x\n", table, SECRET)
        cases = (
            (
                edited,
                "  CSV        3 rows  ->  4 rows\n"
                "  BROKEN     1 original ID missing  |  2 new IDs  |  2 changed records\n"
                "             a.csv  |  removed row 2  |  added rows 3-4  |  changed rows 1-2",
            ),
            (
                narrowed,
                "  CSV        3 rows  ->  2 rows\n"
                "  BROKEN     1 original column missing  |  1 original ID missing\n"
                "             a.csv  |  missing column 2  |  removed row 3\n"
                "             values were not compared",
            ),
            (
                GapReason.MISSING_INPUT,
                "  CSV        3 rows  ->  no file\n  BROKEN     file missing  |  a.csv",
            ),
            (
                GapReason.DUPLICATE_KEYS,
                "  CSV        3 rows  ->  unknown\n  UNKNOWN    a repeated ID  |  a.csv",
            ),
        )
        for current, expected in cases:
            with self.subTest(expected):
                self.assertEqual(self.block(compare((table, current, "a.csv")), "CSV"), expected)

    def test_files_share_a_block_that_keeps_every_result(self) -> None:
        comparison = compare(
            (pricing(), pricing(), "same.json"),
            (pricing(), pricing(b""), "changed.json"),
            (pricing(), GapReason.MISSING_INPUT, "missing.json"),
            (pricing(), pricing(b"x"), "other.json"),
            (pricing(), GapReason.UNREADABLE_INPUT, "locked.json"),
        )
        self.assertEqual(
            self.block(comparison, "Files"),
            "  Files      5 files  ->  unknown\n"
            "  UNKNOWN    could not be read  |  locked.json\n"
            "  BROKEN     2 files changed\n"
            "             changed.json\n"
            "             other.json\n"
            "  BROKEN     file missing  |  missing.json\n"
            "             unchanged  |  same.json",
        )

    def test_an_incomplete_check_does_not_hide_the_others(self) -> None:
        page = render_comparison(every_kind_of_comparison()["incomplete and broken"], PLAIN)

        self.assertEqual(
            page,
            "\n"
            "  INCOMPLETE                         1 unknown  |  1 broken\n"
            "\n"
            "  Tests      1 passed  ->  unknown\n"
            "  UNKNOWN    test collection stopped\n"
            "\n"
            "  Files      1 file    ->  1 file\n"
            "  BROKEN     content changed  |  config/pricing.json\n"
            "\n"
            "  Next       Resolve the collection error and rerun diditdrift after --pytest.\n",
        )

    def test_the_next_step_is_about_the_most_important_entry(self) -> None:
        table = capture_table(b"id,total\nA,1\nB,2\n", "id", SECRET)

        def edit(content: bytes) -> tuple[object, ...]:
            return table, capture_projection(content, table, SECRET), "a.csv"

        passing = suite(("a:3", PASSED))
        missing = GapReason.MISSING_INPUT
        rerun = "then rerun diditdrift after."
        cases = (
            (
                (passing, suite(("a:3", FAILED))),
                "Inspect tests/a.py:3 and rerun diditdrift after --pytest. "
                "One failed run may be flaky.",
            ),
            (
                (passing, suite(("b:4", PASSED))),
                "Check whether tests/a.py:3 was renamed or removed.",
            ),
            ((passing, suite(("a:3", XFAILED))), "Check why tests/a.py:3 is now xfailed."),
            ((pricing(), pricing(b""), "a b.json"), f"Review or restore a b.json, {rerun}"),
            ((pricing(), missing, "{0}.json"), f"Restore {{0}}.json, {rerun}"),
            ((table, missing, "a.csv"), f"Restore a.csv, {rerun}"),
            (edit(b"id\nA\nB\n"), f"Restore original column 2 of a.csv, {rerun}"),
            (edit(b"id,total\nA,1\nC,2\n"), "Check the ID at row 2 against your source data."),
            (edit(b"id,total\nB,2\n"), "Look for the ID of original row 1 in your source data."),
            (edit(b"id,total\nA,1\nB,3\n"), "Check the values at row 2 against your source data."),
            ((table, GapReason.INVALID_TEXT, "{path}"), f"Save {{path}} as UTF-8, {rerun}"),
            (
                (table, table, "a.csv"),
                "Check that this scope is enough, then accept the edit and run diditdrift forget.",
            ),
        )
        for check, expected in cases:
            with self.subTest(expected):
                page = render_comparison(compare(check), PLAIN)
                self.assertTrue(words(page).endswith(f" Next {expected}"), page)

        # A gap comes first, then a broken rule, whatever the order of the checks.
        broken = pricing(), pricing(b""), "a.json"
        unknown = table, GapReason.BLANK_KEY, "a.csv"
        moved = passing, suite(("b:4", PASSED))
        for checks, expected in (
            ((broken, unknown), "Give every record in a.csv an ID"),
            ((moved, broken), "Review or restore a.json"),
        ):
            with self.subTest(expected):
                self.assertIn(expected, render_comparison(compare(*checks), PLAIN))

    def test_every_reason_is_explained(self) -> None:
        seen = set()
        for reason in GapReason:
            with self.subTest(reason.value):
                page = render_failure("NOT SAVED", [("a.csv", reason)], "diditdrift before", PLAIN)
                self.assertRegex(page, r"^  NOT SAVED  [^\n]+  \|  a\.csv\n  Next       [A-Z]")
                self.assertTrue(page.rstrip().endswith("."))
                self.assertNotRegex(page, r"[{}_]")
                self.assertIn("nothing compared", render_comparison(compare_nothing(reason), PLAIN))
                seen.add(page.split("  |  ")[0])
        self.assertEqual(len(seen), len(GapReason), "two reasons read the same")

    def test_limits_are_stated_as_documented(self) -> None:
        # From docs/architecture.md.
        limits = {
            GapReason.FILE_TOO_LARGE: "more than 100 MiB",
            GapReason.TOO_MANY_RECORDS: "more than 250,000 records",
            GapReason.TOO_MANY_COLUMNS: "more than 10,000 columns",
            GapReason.FIELD_TOO_LARGE: "a field with more than 131,072 characters",
            GapReason.BASELINE_TOO_LARGE: "a baseline of more than 64 MiB",
            GapReason.TIMED_OUT: "the tests ran for more than 30 minutes",
            GapReason.TOO_MANY_TESTS: "more than 250,000 tests",
        }
        self.assertEqual((TIME_LIMIT, MAX_TESTS), (30 * 60, 250_000))
        for reason, text in limits.items():
            with self.subTest(text):
                page = render_failure("NOT SAVED", [(None, reason)], "diditdrift before", PLAIN)
                self.assertTrue(page.startswith(f"  NOT SAVED  {text}\n"), page)

    def test_a_check_without_a_result_counts_once(self) -> None:
        stopped = suite(reason=GapReason.COLLECTION_ERROR)
        stopped = replace(stopped, configuration=replace(CONFIGURATION, pytest_version="8"))
        page = render_comparison(compare((suite(("a:1", PASSED)), stopped)), PLAIN)
        self.assertRegex(page, r"INCOMPLETE +1 unknown\n")
        self.assertIn("  UNKNOWN    test collection stopped\n", page)
        self.assertIn("             different Python, pytest or test settings\n", page)

    def test_several_failures_are_listed_up_to_a_limit(self) -> None:
        missing = GapReason.MISSING_INPUT
        for number, lines, last in ((1, 1, "0.json"), (6, 6, "5.json"), (7, 6, "and 2 more")):
            with self.subTest(number=number):
                problems = [(f"{index}.json", missing) for index in range(number)]
                page = render_failure("NOT SAVED", problems, "diditdrift before", PLAIN)
                *problem_lines, next_step = page.splitlines()
                self.assertEqual(len(problem_lines), lines)
                self.assertTrue(problem_lines[-1].endswith(last), page)
                self.assertIn("Check the path 0.json", next_step)

    def test_the_short_answers_look_as_designed(self) -> None:
        table = SavedInput("data/orders.csv", orders(120))
        files = tuple(SavedInput(f"{number}.json", pricing()) for number in range(8))
        passing = [(f"orders:{line}", PASSED) for line in range(1, 25)]
        failing = [(f"tax:{line}", FAILED) for line in range(1, 9)]
        others = [("a:1", SKIPPED), ("a:2", XFAILED), ("a:3", XPASSED)]
        cases = (
            (
                # From README.md, with the two lines that it leaves out there.
                render_saved(Baseline(SECRET, (table,), suite(*passing)), RICH),
                "  Saved    24 passing tests  \u00b7  120 rows\n"
                "  Scope    all tests  \u00b7  data/orders.csv\n"
                "  Next     Make the edit, then run diditdrift after --pytest.\n",
            ),
            (
                render_saved(Baseline(SECRET, (files[0],), suite(passing[0], failing[0])), PLAIN),
                "  Saved    1 passing test  |  1 failing  |  1 file\n"
                "  Failing  tests/tax.py:1\n"
                "  Scope    all tests  |  0.json\n"
                "  Next     Make the edit, then run diditdrift after --pytest.\n",
            ),
            (
                render_saved(Baseline(SECRET, (), suite(*failing, *others)), PLAIN),
                "  Saved    8 failing tests  |  1 skipped  |  1 xfailed  |  1 xpassed\n"
                "  Failing  tests/tax.py:1  |  tests/tax.py:2  |  tests/tax.py:3\n"
                "           tests/tax.py:4  |  tests/tax.py:5  |  and 3 more\n"
                "  Scope    all tests\n"
                "  Next     Make the edit, then run diditdrift after --pytest.\n",
            ),
            (
                render_saved(Baseline(SECRET, (files[0], table)), RICH),
                "  Saved    1 file  \u00b7  120 rows\n"
                "  Scope    0.json  \u00b7  data/orders.csv\n"
                "  Next     Make the edit, then run diditdrift after.\n",
            ),
            (
                render_saved(Baseline(SECRET, files), PLAIN),
                "  Saved    8 files\n"
                "  Scope    0.json  |  1.json  |  2.json  |  3.json  |  4.json  |  and 3 more\n"
                "  Next     Make the edit, then run diditdrift after.\n",
            ),
            (
                render_forgotten(True, PLAIN),
                "  Forgot   the baseline of this directory and its key\n",
            ),
            (
                render_forgotten(False, PLAIN),
                "  Forgot   nothing  |  this directory has no baseline\n",
            ),
            (
                render_usage_error("--csv and --key belong together", "diditdrift before", PLAIN),
                "  ERROR      --csv and --key belong together\n"
                "  Next       See diditdrift before --help.\n",
            ),
        )
        for page, expected in cases:
            with self.subTest(expected.split("\n")[0]):
                self.assertEqual(page, expected)

    def test_untrusted_text_cannot_steer_the_terminal(self) -> None:
        cases = (
            # A path, how a pipe shows it and how a capable terminal shows it.
            ("a\x1b[2J\x1b[31m.csv", r"a\x1b[2J\x1b[31m.csv", r"a\x1b[2J\x1b[31m.csv"),
            ("a\n  STABLE\r\t\x07\x7f", r"a\n  STABLE\r\t\x07\x7f", r"a\n  STABLE\r\t\x07\x7f"),
            ("\u202egnp.csv\u2066", r"\u202egnp.csv\u2066", r"\u202egnp.csv\u2066"),
            ("a\x9b31m\u2028\u200b", r"a\x9b31m\u2028\u200b", r"a\x9b31m\u2028\u200b"),
            ("back\\slash\\x1b", r"back\\slash\\x1b", r"back\\slash\\x1b"),
            ("not-\udcff-text", r"not-\udcff-text", r"not-\udcff-text"),
            ("\u65e5/caf\u00e9.csv", r"\u65e5/caf\xe9.csv", "\u65e5/caf\u00e9.csv"),
        )
        for path, plain, rich in cases:
            changed = compare((pricing(), pricing(b""), path))
            moved = (ObservedTest("a", PASSED, SourceLocation(path, 3)),)
            gone = compare(
                (SuiteRun(moved, CONFIGURATION, None), suite(("b:1", PASSED))),
                (pricing(), GapReason.UNREADABLE_INPUT, path),
            )
            saved = Baseline(SECRET, (SavedInput("a", pricing()),))
            saved = replace(saved, inputs=(replace(saved.inputs[0], path=path),))
            for style, expected in ((PLAIN, plain), (COLORED, rich), (NARROW, rich)):
                pages = (
                    render_comparison(changed, style),
                    render_comparison(gone, style),
                    render_saved(saved, style),
                    render_failure("ERROR", [(path, GapReason.UNSAFE_PATH)], "x", style),
                    render_usage_error(f"unrecognized arguments: {path}", "x", style),
                )
                for page in pages:
                    with self.subTest(path=path, style=style):
                        text = COLOR_CODE.sub("", page)
                        self.assertIn("".join(expected.split()), "".join(text.split()))
                        self.assertTrue(text.replace("\n", "").isprintable())
                        self.assertTrue(style.unicode or page.isascii())


class DocumentationTests(unittest.TestCase):
    """The examples in the docs are real output, so they have to change together."""

    maxDiff = None

    def assert_shown(self, page: str, example: str) -> None:
        text = (REPOSITORY / page).read_text(encoding="utf-8")
        blocks = re.findall(r"^```\w+\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)
        self.assertIn(example, blocks)

    def test_the_readme_tells_the_story_of_the_demo(self) -> None:
        tests, table = demo().checks
        baseline = Baseline(SECRET, (SavedInput(table.path, table.before),), tests.before)
        self.assert_shown(
            "README.md",
            "$ diditdrift before --pytest --csv data/orders.csv --key id\n"
            f"{render_saved(baseline, RICH)}\n$ diditdrift after --pytest\n{DEMO}",
        )

    def test_the_readme_shows_the_json_of_a_changed_file(self) -> None:
        changed = compare((pricing(), pricing(b"tax: 6\n"), "config/pricing.json"))
        self.assert_shown("README.md", render_json(changed))

    def test_the_contract_shows_an_incomplete_comparison(self) -> None:
        page = render_comparison(every_kind_of_comparison()["incomplete and broken"], RICH)
        self.assert_shown("docs/mvp.md", page.removeprefix("\n"))


class JsonTests(unittest.TestCase):
    maxDiff = None

    def test_the_documented_example_is_exact(self) -> None:
        # From "One report, two views" in docs/architecture.md.
        table = capture_table(b"id,total\nA,12.00\nB,17.00\n", "id", SECRET)
        edited = capture_projection(b"id,total\nA,12.00\nC,17.00\n", table, SECRET)
        self.assertEqual(
            json.loads(render_json(compare((table, edited, "data/orders.csv")))),
            {
                "schema_version": 1,
                "verdict": "regressed",
                "exit_code": 1,
                "checks": [{"id": "csv-1", "kind": "csv", "before_rows": 2, "after_rows": 2}],
                "findings": [
                    {
                        "check": "csv-1",
                        "rule": "csv.records",
                        "severity": "broken",
                        "removed": 1,
                        "added": 1,
                        "changed": 0,
                    }
                ],
                "gaps": [],
            },
        )

    def test_every_kind_of_evidence_has_a_redacted_form(self) -> None:
        counts = {"passed": 0, "failed": 0, "skipped": 0, "xfailed": 0, "xpassed": 0}
        table = {"id": "csv-1", "kind": "csv"}
        cases = {
            "demo": (
                [
                    {
                        "id": "pytest-1",
                        "kind": "pytest",
                        "before_tests": {**counts, "passed": 24},
                        "after_tests": {**counts, "passed": 24},
                    },
                    {**table, "before_rows": 120, "after_rows": 120},
                ],
                [
                    {
                        "check": "csv-1",
                        "rule": "csv.records",
                        "severity": "broken",
                        "removed": 1,
                        "added": 1,
                        "changed": 0,
                    },
                    {
                        "check": "pytest-1",
                        "rule": "test.missing",
                        "severity": "review",
                        "test": "test-1",
                        "before": "passed",
                        "after": None,
                    },
                ],
                [],
            ),
            "incomplete and broken": (
                [
                    {
                        "id": "pytest-1",
                        "kind": "pytest",
                        "before_tests": {**counts, "passed": 1},
                        "after_tests": None,
                    },
                    {"id": "file-1", "kind": "file"},
                ],
                [{"check": "file-1", "rule": "file.changed", "severity": "broken"}],
                [{"check": "pytest-1", "side": "after", "reason": "collection_error"}],
            ),
            "missing column": (
                [{**table, "before_rows": 9, "after_rows": 2}],
                [
                    {
                        "check": "csv-1",
                        "rule": "csv.schema",
                        "severity": "broken",
                        "missing_columns": 1,
                        "removed": 8,
                        "added": 1,
                        "changed": None,
                    }
                ],
                [],
            ),
            "unusable inputs": (
                [{"id": "file-1", "kind": "file"}, {**table, "before_rows": 9, "after_rows": None}],
                [],
                [
                    {"check": "file-1", "side": "after", "reason": "unreadable_input"},
                    {"check": "csv-1", "side": "after", "reason": "duplicate_keys"},
                ],
            ),
            "no baseline": (
                [],
                [],
                [{"check": None, "side": None, "reason": "missing_baseline"}],
            ),
        }
        comparisons = every_kind_of_comparison()
        for name, (checks, findings, gaps) in cases.items():
            with self.subTest(name):
                document = json.loads(render_json(comparisons[name]))
                self.assertEqual(document["checks"], checks)
                self.assertEqual(document["findings"], findings)
                self.assertEqual(document["gaps"], gaps)

    def test_aliases_number_checks_and_tests_in_report_order(self) -> None:
        before = suite(("a:1", PASSED), ("a:2", PASSED), ("a:3", PASSED))
        after = suite(("a:1", SKIPPED), ("a:2", FAILED))
        document = json.loads(
            render_json(
                compare(
                    (before, after),
                    (pricing(), pricing(b""), "a"),
                    (pricing(), pricing(), "b"),
                    (pricing(), pricing(b""), "c"),
                )
            )
        )
        self.assertEqual(
            [check["id"] for check in document["checks"]],
            ["pytest-1", "file-1", "file-2", "file-3"],
        )
        self.assertEqual(
            [(f["check"], f["rule"], f.get("test")) for f in document["findings"]],
            [
                ("pytest-1", "test.regressed", "test-1"),
                ("file-1", "file.changed", None),
                ("file-3", "file.changed", None),
                ("pytest-1", "test.outcome_changed", "test-2"),
                ("pytest-1", "test.missing", "test-3"),
            ],
        )

    def test_both_views_state_the_same_decision(self) -> None:
        for name, comparison in every_kind_of_comparison().items():
            with self.subTest(name):
                text = render_json(comparison)
                document = json.loads(text)
                self.assertEqual(document["verdict"], comparison.report.verdict.value)
                self.assertEqual(document["exit_code"], comparison.report.exit_code)
                self.assertEqual(
                    render_comparison(comparison, PLAIN).split()[0], document["verdict"].upper()
                )
                self.assertEqual(text, render_json(comparison), "always the same text")
                self.assertTrue(text.isascii() and text.endswith("}\n"))

    def test_nothing_from_the_project_is_in_the_document(self) -> None:
        location = SourceLocation("tests/canary.py", 4711)
        before = SuiteRun((ObservedTest("canary-id", PASSED, location),), CONFIGURATION, None)
        after = SuiteRun((ObservedTest("canary-new", FAILED, location),), CONFIGURATION, None)
        table = capture_table(b"canary-id,canary-total\ncanary-A,1\n", "canary-id", SECRET)
        edited = capture_projection(b"canary-id,canary-total\ncanary-B,1\n", table, SECRET)
        comparison = compare(
            (before, after),
            (pricing(b"canary"), pricing(b"canary-2"), "config/canary.json"),
            (table, edited, "data/canary.csv"),
        )
        text = render_json(comparison)
        self.assertNotIn("canary", text)
        self.assertNotIn("4711", text)
        self.assertNotRegex(text, r"[0-9a-f]{16}|/|\\", "no fingerprint, path or escape")
