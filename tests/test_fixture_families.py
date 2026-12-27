"""Every fixture family of docs/benchmark.md from end to end, next to its harmless neighbor (M4).

Each case is a tiny synthetic project with an edit and the finding, the location, the verdict and
the exit code that a person expects from it. The commands run the way a user runs them. Families
about tests need pytest and are skipped without it. Run with the rest of the suite from the
repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import hashlib
import json
import os
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest import mock

from support import LIVE_SETTINGS, Sandbox, run, sandbox
from test_reports import DEMO

VERDICTS = {0: "STABLE", 1: "REGRESSED", 2: "INCOMPLETE", 3: "REVIEW"}

ORDERS = "id,total\nA,12.00\nB,17.00\n"
KEEP_TABLE = ("--csv", "data/orders.csv", "--key", "id")

TOTAL = "def test_total():\n    assert 12 + 17 == 29\n"
TAX = "def test_tax():\n    assert 12 * 5 == 60\n"
BROKEN_TAX = "def test_tax():\n    assert 12 * 5 == 61\n"
REFUND = "def test_refund():\n    assert 0\n"
SHIPPING = "def test_shipping():\n    assert 2 > 1\n"


class FamilyTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, LIVE_SETTINGS))
        self.box: Sandbox = self.enterContext(sandbox())

    def run_command(self, *arguments: str, code: int) -> str:
        result = run(self.box.project, *arguments)
        self.assertEqual((result.returncode, result.stderr), (code, ""), result.stdout)
        return result.stdout

    def assert_family(
        self,
        original: dict[str, str],
        scope: tuple[str, ...],
        *cases: tuple[str, dict[str, str | None], int, list[tuple[str, str]]],
    ) -> None:
        """Check each edit of a project against one baseline, which every one of them shares.

        A case expects the rule or the reason of each entry, and the words that tell where it is.
        """
        flags = [flag for flag in scope if flag == "--pytest"]
        self.box.write(original)
        self.run_command("before", *scope, code=0)
        saved = self.box.snapshot()
        for name, edit, code, expected in cases:
            with self.subTest(name):
                self.apply(edit)
                page = " ".join(self.run_command("after", *flags, code=code).split())
                document = json.loads(self.run_command("after", *flags, "--json", code=code))
                self.apply({**dict.fromkeys(edit), **original})

                self.assertTrue(page.startswith(VERDICTS[code]), page)
                self.assertEqual(document["verdict"].upper(), VERDICTS[code])
                found = [finding["rule"] for finding in document["findings"]]
                found += [gap["reason"] for gap in document["gaps"]]
                self.assertEqual(found, [rule for rule, _ in expected if rule])
                for _, words in expected:
                    self.assertIn(words, page)
        self.run_command("after", *flags, code=0)
        self.assertEqual(self.box.snapshot(), saved, "a comparison never changes the baseline")

    def apply(self, edit: dict[str, str | None]) -> None:
        """Write the edited files and delete those without content."""
        self.box.write({path: text for path, text in edit.items() if text is not None})
        for path, text in edit.items():
            if text is None:
                (self.box.project / path).unlink()


class DataFamilies(FamilyTestCase):
    def test_data_identity(self) -> None:
        self.assert_family(
            {"data/orders.csv": ORDERS},
            KEEP_TABLE,
            (
                "B becomes C at the same row count",
                {"data/orders.csv": "id,total\nA,12.00\nC,17.00\n"},
                1,
                [
                    (
                        "csv.records",
                        "2 rows -> 2 rows BROKEN 1 original ID missing | 1 new ID "
                        "data/orders.csv | removed row 2 | added row 2",
                    )
                ],
            ),
            (
                "other order of the rows and one more column",
                {"data/orders.csv": "id,shipping,total\nB,2.00,17.00\nA,2.00,12.00\n"},
                0,
                [("", "2 rows -> 2 rows original records unchanged | data/orders.csv")],
            ),
        )

    def test_data_values(self) -> None:
        self.assert_family(
            {"data/orders.csv": ORDERS},
            KEEP_TABLE,
            (
                "an existing amount is altered",
                {"data/orders.csv": "id,total\nA,12.00\nB,17\n"},
                1,
                [("csv.records", "BROKEN 1 changed record data/orders.csv | changed row 2")],
            ),
            (
                "the key is duplicated",
                {"data/orders.csv": "id,total\nA,12.00\nA,17.00\n"},
                2,
                [("duplicate_keys", "UNKNOWN a repeated ID | data/orders.csv")],
            ),
        )

    def test_protected_file(self) -> None:
        path = "config/pricing.json"
        self.assert_family(
            {path: '{"tax": 5, "note": "uncommitted"}\n'},
            ("--keep", path),
            (
                "a file with uncommitted work is deleted",
                {path: None},
                1,
                [("file.missing", f"1 file -> 0 files BROKEN file missing | {path}")],
            ),
            ("its edits are intact", {}, 0, [("", f"1 file -> 1 file unchanged | {path}")]),
        )


@unittest.skipUnless(find_spec("pytest"), "pytest is not installed for this Python")
class TestFamilies(FamilyTestCase):
    def test_test_identity(self) -> None:
        path = "tests/test_orders.py"
        self.assert_family(
            {path: TOTAL + TAX},
            ("--pytest",),
            (
                "a different passing test takes the place of one",
                {path: TOTAL + SHIPPING},
                3,
                [
                    (
                        "test.missing",
                        f"2 passed -> 2 passed REVIEW missing test | previously {path}:3 "
                        "1 new passing test",
                    )
                ],
            ),
            (
                "the same tests in another order",
                {path: TAX + TOTAL},
                0,
                [("", "2 passed -> 2 passed Next")],
            ),
        )

    def test_failure_identity(self) -> None:
        path = "tests/test_orders.py"
        fixed = TOTAL.replace("total", "refund")
        self.assert_family(
            {path: REFUND + TAX + REFUND.replace("refund", "old")},
            ("--pytest",),
            (
                "one failure is fixed, another test breaks and an old failure stays",
                {path: fixed + BROKEN_TAX + REFUND.replace("refund", "old")},
                1,
                [
                    (
                        "test.regressed",
                        "1 passed, 2 failed -> 1 passed, 2 failed "
                        f"BROKEN passing test now fails | {path}:3 "
                        f"1 failing test now passes test still failing | {path}:5",
                    )
                ],
            ),
            (
                "the same tests fail on both sides",
                {},
                0,
                [("", f"2 tests still failing {path}:1 {path}:5")],
            ),
        )

    def test_collection(self) -> None:
        path = "tests/test_orders.py"
        self.assert_family(
            {path: TOTAL + TAX, "pytest.ini": "[pytest]\n"},
            ("--pytest",),
            (
                "a previous pass is skipped",
                {path: f"import pytest\n{TOTAL}@pytest.mark.skip\n{TAX}"},
                3,
                [("test.outcome_changed", f"REVIEW passing test now skipped | {path}:")],
            ),
            (
                "collection crashes",
                {path: TOTAL + TAX + "def"},
                2,
                [("collection_error", "2 passed -> unknown UNKNOWN test collection stopped")],
            ),
            (
                "there are no tests",
                {path: ""},
                2,
                [("empty_run", "2 passed -> unknown UNKNOWN no tests ran")],
            ),
            (
                "the settings select other tests",
                {"pytest.ini": "[pytest]\npython_functions = test_total\n"},
                2,
                [("incompatible_settings", "UNKNOWN different Python, pytest or test settings")],
            ),
            (
                "a filter leaves out a test",
                {"pytest.ini": "[pytest]\naddopts = -k total\n"},
                2,
                [("filtered_run", "some tests were left out"), ("incompatible_settings", "")],
            ),
        )

    def test_mixed_evidence(self) -> None:
        path, kept = "tests/test_orders.py", "config/pricing.json"
        self.assert_family(
            {path: TOTAL + TAX, kept: "tax: 5\n", "data/orders.csv": ORDERS},
            ("--pytest", "--keep", kept, *KEEP_TABLE),
            (
                "a protected file changes and pytest is interrupted",
                {path: f"{TOTAL}def test_tax():\n    raise KeyboardInterrupt\n", kept: "tax: 6\n"},
                2,
                [
                    ("file.changed", f"1 file -> 1 file BROKEN content changed | {kept}"),
                    ("interrupted", "INCOMPLETE 1 unknown | 1 broken Tests 2 passed -> unknown"),
                    ("", "original records unchanged | data/orders.csv"),
                ],
            ),
            ("nothing changes", {}, 0, [("", "STABLE nothing broken | nothing to review")]),
        )

    def test_privacy(self) -> None:
        """The same synthetic value is in everything that a comparison reads or runs."""
        project = self.box.project.rename(self.box.project.with_name("canary-directory"))
        self.box.project = project
        self.box.write(CANARIES)
        scope = ("--pytest", "--keep", "file", "--csv", "table", "--key", "canary-id")
        with mock.patch.dict(os.environ, CANARY="canary", PYTEST_ADDOPTS="-p no:canary"):
            outputs = [self.run_command("before", *scope, code=0)]
            outputs.append(self.run_command("after", "--pytest", code=0))
            self.assertIn("4 passed, 1 failed", outputs[-1])
            state = b"".join(self.box.snapshot().values()).lower()

            self.box.write({"tests/test_a.py": CANARIES["tests/test_a.py"].replace("== 1", "== 2")})
            outputs.append(self.run_command("after", "--pytest", code=1))
            outputs.append(self.run_command("after", "--pytest", "--json", code=1))
            for path, text in (
                ("tests/test_a.py", "canary"),
                ("conftest.py", "raise SystemExit('canary')"),
                ("conftest.py", "canary"),
            ):
                self.box.write({path: text, "file": "canary", "table": "canary-id\n"})
                outputs.append(self.run_command("after", "--pytest", code=2))
                outputs.append(self.run_command("after", "--pytest", "--json", code=2))
        self.assertNotIn("canary", "".join(outputs).lower())
        self.assertNotIn("canary", " ".join(self.box.files()))
        self.assertNotIn(b"canary", state)
        self.assertNotIn(b"canary".hex().encode(), state)
        # A plain digest would let anyone check a guess without the comparison key.
        for private in ("tests/test_a.py::test_canary", "canary-A", CANARIES["file"]):
            self.assertNotIn(hashlib.sha256(private.encode()).hexdigest().encode(), state)
        for text in outputs:
            self.assertNotRegex(text, r"[0-9a-f]{16}|(^|[\s\"])/", "no fingerprint or full path")

    def test_the_combined_demo(self) -> None:
        """README.md tells this story: equal totals hide a lost test and a lost order."""
        self.box.write(shop())
        saved = self.run_command("before", "--pytest", *KEEP_TABLE, code=0)
        self.assertIn("  Saved    24 passing tests  |  120 rows\n", saved)
        baseline = self.box.snapshot()

        self.box.write(shop(is_edited=True))
        plain = DEMO.replace("\u00b7", "|").replace("\u2192", "->")
        self.assertEqual(self.run_command("after", "--pytest", code=1), plain)

        # The fix keeps the shipping column and its new test.
        self.box.write(shop(is_edited=True, is_fixed=True))
        page = self.run_command("after", "--pytest", code=0)
        self.assertIn("  Tests      24 passed  ->  25 passed\n", page)
        self.assertIn("  CSV        120 rows   ->  120 rows\n", page)
        self.assertEqual(self.box.snapshot(), baseline)
        self.run_command("forget", code=0)
        self.assertEqual(self.box.files(), {"diditdrift"})


CANARIES = {
    "file": "canary-content",
    "table": "canary-id,canary-total\ncanary-A,canary-1\n",
    "pytest.ini": "[pytest]\nmarkers = canary: canary\n",
    "conftest.py": "print('canary')\n",
    "tests/test_a.py": """
import logging, os, sys, warnings
import pytest

@pytest.mark.canary
def test_canary():
    '''canary'''
    print("canary", file=sys.stderr)
    logging.error("canary")
    warnings.warn("canary")
    os.write(1, b"canary")
@pytest.mark.parametrize("canary", ["canary-parameter", "canary\\n\\x1b[31m"])
def test_parameter(canary): assert canary.count("canary") == 1, canary
class TestCanary:
    def test_failure(self): raise RuntimeError("canary")
    def test_environment(self): assert os.environ["CANARY"] == "canary"
""",
}


def shop(is_edited: bool = False, is_fixed: bool = False) -> dict[str, str]:
    """Build the fictional project of README.md with its 24 tests and 120 orders."""
    lost = """
def test_every_source_order_is_exported():
    assert {order["id"] for order in read()} == {f"A-{number}" for number in range(1, 121)}
"""
    orders = [f"A-{number},{number}.00" for number in range(1, 121)]
    if is_edited and not is_fixed:
        lost = ""
        del orders[16]
        orders.insert(63, "B-900,17.00")
    files = {
        "data/orders.csv": "\n".join(["id,total", *orders, ""]),
        "tests/test_orders.py": f'''"""Synthetic checks of the export."""

import csv

# This file is synthetic, like everything else in the project.


def read():
    with open("data/orders.csv", newline="") as file:
        return list(csv.DictReader(file))


def test_the_export_has_120_orders():
    assert len(read()) == 120


{lost}''',
        "tests/test_totals.py": """
import pytest

@pytest.mark.parametrize("cents", range(22))
def test_totals_are_rounded(cents):
    assert round(cents / 100, 2) * 100 == pytest.approx(cents)
""",
    }
    if is_edited:
        shipped = [f"{line},2.00" for line in orders]
        files["data/orders.csv"] = "\n".join(["id,total,shipping", *shipped, ""])
        files["tests/test_shipping.py"] = """
from test_orders import read

def test_every_order_has_a_shipping_cost():
    assert all(order["shipping"] == "2.00" for order in read())
"""
    return files
