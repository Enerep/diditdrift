"""Synthetic cases for protected files and keyed CSVs (M2), from raw bytes to the final report.

Run with the rest of the suite from the repository root.

    python3 -B -W error -m unittest discover -s tests -v
"""

import hashlib
import hmac
import io
import pickle
import unittest
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from diditdrift import capture
from diditdrift.capture import Source, capture_file, capture_projection, capture_table
from diditdrift.comparator import (
    FileChange,
    FileFinding,
    FileSnapshot,
    Finding,
    Gap,
    GapReason,
    ObservedTest,
    Outcome,
    Report,
    RowSnapshot,
    RunConfiguration,
    Severity,
    Side,
    SourceLocation,
    SuiteRun,
    TableFinding,
    TableSnapshot,
    Verdict,
    combine_reports,
    compare_file,
    compare_table,
    compare_tests,
)

BEFORE = Side.BEFORE
AFTER = Side.AFTER

MISSING = GapReason.MISSING_INPUT
UNREADABLE = GapReason.UNREADABLE_INPUT

# Each verdict with its exit code, from "A decision you can inspect" in docs/mvp.md.
INCOMPLETE = (Verdict.INCOMPLETE, 2)
REGRESSED = (Verdict.REGRESSED, 1)
STABLE = (Verdict.STABLE, 0)

SECRET = b"synthetic comparison secret 0001"
OTHER_SECRET = b"synthetic comparison secret 0002"

# The example table in docs/mvp.md.
ORDERS = b"id,total\nA,12.00\nB,17.00\n"
NO_ORDERS = b"id,total\n"

# U+FEFF in UTF-8. Many programs write it as a byte order mark at the start of an export.
MARK = b"\xef\xbb\xbf"

# Every private value in the privacy tests contains this word.
CANARY = "canary"

# Tables that cannot be compared, whichever side they are on.
UNUSABLE_TABLES = (
    # name, content, reason
    ("malformed UTF-8", b"id,total\nA,\xff\n", GapReason.INVALID_TEXT),
    ("malformed UTF-8 in an added column", b"id,total,n\nA,1,\xff\n", GapReason.INVALID_TEXT),
    ("a character cut off at the end", b"id,total\nA,1\xc3", GapReason.INVALID_TEXT),
    ("an encoded surrogate", b"id,total\nA,\xed\xa0\x80\n", GapReason.INVALID_TEXT),
    ("no content", b"", GapReason.MISSING_KEY_HEADER),
    ("a blank first line", b"\nid,total\nA,1\n", GapReason.MISSING_KEY_HEADER),
    ("no key header", b"total\n1\n", GapReason.MISSING_KEY_HEADER),
    ("a key header in another case", b"ID,total\nA,1\n", GapReason.MISSING_KEY_HEADER),
    ("a key header with a space", b" id,total\nA,1\n", GapReason.MISSING_KEY_HEADER),
    ("a key header after two marks", MARK + MARK + b"id,t\n", GapReason.MISSING_KEY_HEADER),
    ("only a byte order mark", MARK, GapReason.MISSING_KEY_HEADER),
    ("a byte order mark cut off at the end", b"\xef\xbb", GapReason.INVALID_TEXT),
    ("a repeated header", b"id,total,total\nA,1,1\n", GapReason.DUPLICATE_HEADERS),
    ("a repeated key header", b"id,total,id\nA,1,A\n", GapReason.DUPLICATE_HEADERS),
    ("a repeated added header", b"id,total,n,n\nA,1,2,2\n", GapReason.DUPLICATE_HEADERS),
    ("a blank header", b"id,total,\nA,1,2\n", GapReason.BLANK_HEADER),
    ("a header of spaces", b"id,total,  \nA,1,2\n", GapReason.BLANK_HEADER),
    ("a repeated key", b"id,total\nA,12.00\nA,17.00\n", GapReason.DUPLICATE_KEYS),
    ("a repeated identical row", b"id,total\nA,1\nB,2\nA,1\n", GapReason.DUPLICATE_KEYS),
    ("a repeated key that is quoted once", b'id,total\nA,1\n"A",1\n', GapReason.DUPLICATE_KEYS),
    ("a blank key", b"id,total\nA,1\n,2\n", GapReason.BLANK_KEY),
    ("a quoted blank key", b'id,total\nA,1\n"",2\n', GapReason.BLANK_KEY),
    ("a key of spaces", b"id,total\nA,1\n  ,2\n", GapReason.BLANK_KEY),
    ("a short row", b"id,total\nA\n", GapReason.MALFORMED_CSV),
    ("a long row", b"id,total\nA,1,2\n", GapReason.MALFORMED_CSV),
    ("a blank line between rows", b"id,total\nA,1\n\nB,2\n", GapReason.MALFORMED_CSV),
    ("a blank line at the end", b"id,total\nA,1\n\n", GapReason.MALFORMED_CSV),
    ("an open quote", b'id,total\nA,"1\n', GapReason.MALFORMED_CSV),
    ("text after a closing quote", b'id,total\nA,"1"2\n', GapReason.MALFORMED_CSV),
    # Expected MALFORMED_CSV until limits had reasons of their own.
    ("a field over the reader's limit", b"id,total\nA," + b"1" * 131073, GapReason.FIELD_TOO_LARGE),
    ("a failed read", UNREADABLE, UNREADABLE),
    ("an unsafe path", GapReason.UNSAFE_PATH, GapReason.UNSAFE_PATH),
    ("a change during the read", GapReason.CHANGED_DURING_READ, GapReason.CHANGED_DURING_READ),
)


class SlowStream(io.BytesIO):
    """Returns one byte per read, and can fail where the content should end."""

    def __init__(self, content: bytes, error: Exception | None = None) -> None:
        super().__init__(content)
        self._error = error

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(1)
        if not chunk and self._error is not None:
            raise self._error
        return chunk

    read1 = read


class PausingStream(io.BytesIO):
    """Returns None after its content, like a pipe that has nothing ready but is still open."""

    def read(self, size: int | None = -1) -> bytes | None:
        return super().read(size) or None

    read1 = read


class UnplacedStream(io.BytesIO):
    """Lost its first line before the capture, and cannot show it. The rest looks complete."""

    def __init__(self, rest: bytes, can_seek: bool, position: int | Exception | None) -> None:
        super().__init__(b"canary,lost\n" + rest)
        self.readline()
        self._can_seek = can_seek
        self._position = position

    def seekable(self) -> bool:
        return self._can_seek

    def tell(self) -> int | None:
        if isinstance(self._position, Exception):
            raise self._position
        return self._position


def file_report(
    before: Source, after: Source, *, secret: bytes = SECRET, check: str = "file-1"
) -> Report:
    return compare_file(check, capture_file(before, secret), capture_file(after, secret))


def table_report(
    before: Source, after: Source, *, secret: bytes = SECRET, check: str = "csv-1", key: str = "id"
) -> Report:
    baseline = capture_table(before, key, secret)
    return compare_table(check, baseline, capture_projection(after, baseline, secret))


def suite_run(*tests: tuple[str, Outcome], stopped: GapReason | None = None) -> SuiteRun:
    """Build one run with a test per line, in the order given."""
    observed = tuple(
        ObservedTest(test_id, outcome, SourceLocation("tests/test_orders.py", line))
        for line, (test_id, outcome) in enumerate(tests, start=1)
    )
    configuration = RunConfiguration("/synthetic/project", "3.11.0", "8.0.0", "synthetic", "1")
    return SuiteRun(observed, configuration, incomplete_reason=stopped)


def table_change(
    before_rows: int,
    after_rows: int | None,
    *,
    missing_columns: tuple[int, ...] = (),
    removed: tuple[int, ...] = (),
    added: tuple[int, ...] = (),
    changed: tuple[int, ...] | None = (),
) -> TableFinding:
    return TableFinding(
        check="csv-1",
        before_rows=before_rows,
        after_rows=after_rows,
        missing_columns=missing_columns,
        removed_rows=removed,
        added_rows=added,
        changed_rows=changed,
    )


def decision(report: Report) -> tuple[Verdict, int]:
    return report.verdict, report.exit_code


def gaps_of(report: Report) -> list[tuple[GapReason, Side | None]]:
    return [(gap.reason, gap.side) for gap in report.gaps]


class ProtectedFileTests(unittest.TestCase):
    def test_only_identical_bytes_keep_the_rule(self) -> None:
        cases = (
            # name, before, after, decision, change
            ("same bytes", b"tax: 5\n", b"tax: 5\n", STABLE, "unchanged"),
            ("both empty", b"", b"", STABLE, "unchanged"),
            ("same bytes that are not text", b"\xff\x00", b"\xff\x00", STABLE, "unchanged"),
            ("one other byte", b"tax: 5\n", b"tax: 6\n", REGRESSED, "changed"),
            ("same bytes in another order", b"tax: 15\n", b"tax: 51\n", REGRESSED, "changed"),
            ("no final newline", b"tax: 5\n", b"tax: 5", REGRESSED, "changed"),
            ("other line endings", b"a\nb\n", b"a\r\nb\r\n", REGRESSED, "changed"),
            ("a late change", b"x" * 99999, b"x" * 99998 + b"y", REGRESSED, "changed"),
            ("emptied", b"tax: 5\n", b"", REGRESSED, "changed"),
            ("filled", b"", b"tax: 5\n", REGRESSED, "changed"),
            ("deleted", b"tax: 5\n", MISSING, REGRESSED, "missing"),
            ("deleted while empty", b"", MISSING, REGRESSED, "missing"),
        )
        for name, before, after, expected_decision, change in cases:
            with self.subTest(name):
                report = file_report(before, after)

                entry = FileFinding("file-1", FileChange(change))
                expected = (
                    Report(findings=(), context=(entry,), gaps=())
                    if expected_decision == STABLE
                    else Report(findings=(entry,), context=(), gaps=())
                )
                self.assertEqual(report, expected)
                self.assertEqual(decision(report), expected_decision)
                self.assertEqual(entry.rule, f"file.{change}")

    def test_content_that_was_not_fully_read_is_never_clean(self) -> None:
        content = b"tax: 5\n"
        unsafe = GapReason.UNSAFE_PATH
        moving = GapReason.CHANGED_DURING_READ
        failure = OSError(5, "synthetic failure")
        cases = (
            # name, before, after, [(reason, side)]
            ("unreadable now", content, UNREADABLE, [(UNREADABLE, AFTER)]),
            ("unreadable before", UNREADABLE, content, [(UNREADABLE, BEFORE)]),
            (
                "unreadable twice is not a match",
                UNREADABLE,
                UNREADABLE,
                [(UNREADABLE, BEFORE), (UNREADABLE, AFTER)],
            ),
            ("unsafe path", content, unsafe, [(unsafe, AFTER)]),
            ("changed during the read", content, moving, [(moving, AFTER)]),
            ("never recorded", MISSING, content, [(MISSING, BEFORE)]),
            ("never there", MISSING, MISSING, [(MISSING, BEFORE), (MISSING, AFTER)]),
            (
                "a deletion needs a baseline",
                UNREADABLE,
                MISSING,
                [(UNREADABLE, BEFORE), (MISSING, AFTER)],
            ),
            (
                "a read that fails after the last byte",
                content,
                SlowStream(content, failure),
                [(UNREADABLE, AFTER)],
            ),
            (
                "a baseline read that fails after the last byte",
                SlowStream(content, failure),
                content,
                [(UNREADABLE, BEFORE)],
            ),
        )
        for name, before, after, expected in cases:
            with self.subTest(name):
                report = file_report(before, after)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual((report.findings, report.context), ((), ()))
                self.assertEqual(gaps_of(report), expected)


class KeyedTableTests(unittest.TestCase):
    def test_the_documented_examples(self) -> None:
        # The four edits listed under "Files and records" in docs/mvp.md.
        shipping = b"id,total,shipping\nB,17.00,4.00\nA,12.00,3.00\n"

        stable = table_report(ORDERS, shipping)
        replaced = table_report(ORDERS, b"id,total\nA,12.00\nC,17.00\n")
        rewritten = table_report(ORDERS, b"id,total\nA,12.00\nB,17\n")
        ambiguous = table_report(ORDERS, b"id,total\nA,12.00\nA,17.00\n")

        self.assertEqual(decision(stable), STABLE)
        self.assertEqual(stable.context, (table_change(2, 2),))
        self.assertEqual(decision(replaced), REGRESSED)
        self.assertEqual(replaced.findings, (table_change(2, 2, removed=(2,), added=(2,)),))
        self.assertEqual(decision(rewritten), REGRESSED)
        self.assertEqual(rewritten.findings, (table_change(2, 2, changed=(2,)),))
        self.assertEqual(decision(ambiguous), INCOMPLETE)
        self.assertEqual(gaps_of(ambiguous), [(GapReason.DUPLICATE_KEYS, AFTER)])

    def test_harmless_edits_are_stable(self) -> None:
        notes = b'id,note,total\nA,"x, y",12.00\nB,"one\ntwo",17.00\n'
        cases = (
            # name, before, after, rows
            ("nothing changed", ORDERS, ORDERS, 2),
            ("rows reordered", ORDERS, b"id,total\nB,17.00\nA,12.00\n", 2),
            ("columns reordered", ORDERS, b"total,id\n12.00,A\n17.00,B\n", 2),
            ("column added first", ORDERS, b"n,id,total\n1,A,12.00\n1,B,17.00\n", 2),
            ("column added between", ORDERS, b"id,n,total\nA,1,12.00\nB,2,17.00\n", 2),
            ("column added last", ORDERS, b"id,total,n\nA,12.00,1\nB,17.00,2\n", 2),
            ("blank values in an added column", ORDERS, b"id,total,n\nA,12.00,\nB,17.00,\n", 2),
            ("everything quoted", ORDERS, b'"id","total"\n"A","12.00"\n"B","17.00"\n', 2),
            ("CRLF between records", ORDERS, b"id,total\r\nA,12.00\r\nB,17.00\r\n", 2),
            ("no final newline", ORDERS, b"id,total\nA,12.00\nB,17.00", 2),
            ("quotes around a blank value", b"id,total\nA,\n", b'id,total\nA,""\n', 1),
            (
                "all of these around multiline text",
                notes,
                b'n,total,note,id\r\n1,17.00,"one\ntwo","B"\r\n2,"12.00","x, y",A',
                2,
            ),
            ("no records", NO_ORDERS, NO_ORDERS, 0),
            ("no records and an added column", NO_ORDERS, b"n,total,id\n", 0),
            ("a key column that is not first", b"total,id\n1,A\n", b"id,total\nA,1\n", 1),
            ("only a key column", b"id\nA\nB\n", b"id\nB\nA\n", 2),
        )
        for name, before, after, rows in cases:
            with self.subTest(name):
                report = table_report(before, after)

                self.assertEqual(decision(report), STABLE)
                self.assertEqual(report, Report((), (table_change(rows, rows),), ()))
                self.assertEqual(report.context[0].rule, "csv.unchanged")

    def test_original_text_must_match_exactly(self) -> None:
        cases = (
            # name, original value, current value
            ("another amount", b"17.00", b"71.00"),
            ("fewer decimals", b"17.00", b"17"),
            ("fewer leading zeros", b"007", b"7"),
            ("another letter case", b"Paid", b"paid"),
            ("a space before", b"paid", b" paid"),
            ("a space after", b"paid", b"paid "),
            ("a blanked value", b"paid", b""),
            ("text that only looks blank", b"", b"NULL"),
            ("another line ending inside a value", b'"one\ntwo"', b'"one\r\ntwo"'),
            ("a lost line ending inside a value", b'"one\ntwo"', b'"one two"'),
            ("another form of the same letter", "\u00e9".encode(), "e\u0301".encode()),
            ("quotes that belong to the value", b"paid", b'"""paid"""'),
            ("quotes that a space makes literal", b'"paid"', b' "paid"'),
        )
        for name, original, current in cases:
            with self.subTest(name):
                before = b"id,value\nA,same\nB," + original + b"\n"
                after = b"id,value\nB," + current + b"\nA,same\n"

                report = table_report(before, after)

                self.assertEqual(decision(report), REGRESSED)
                self.assertEqual(report.findings, (table_change(2, 2, changed=(1,)),))
                self.assertEqual(report.findings[0].rule, "csv.records")

                # The same text as a key is another record, never a guessed pair.
                if original and current:
                    report = table_report(
                        b"id,value\n" + original + b",same\n", b"id,value\n" + current + b",same\n"
                    )
                    self.assertEqual(decision(report), REGRESSED)
                    self.assertEqual(
                        report.findings, (table_change(1, 1, removed=(1,), added=(1,)),)
                    )

    def test_values_stay_with_their_column(self) -> None:
        cases = (
            # name, before, after
            ("text moved over a boundary", b"id,a,b\nA,xy,z\n", b"id,a,b\nA,x,yz\n"),
            ("a comma moved over a boundary", b'id,a,b\nA,"x,y",z\n', b'id,a,b\nA,x,"y,z"\n'),
            ("values swapped", b"id,a,b\nA,1,2\n", b"id,a,b\nA,2,1\n"),
            ("headers swapped without their values", b"id,a,b\nA,1,2\n", b"id,b,a\nA,1,2\n"),
        )
        for name, before, after in cases:
            with self.subTest(name):
                report = table_report(before, after)

                self.assertEqual(decision(report), REGRESSED)
                self.assertEqual(report.findings, (table_change(1, 1, changed=(1,)),))

    def test_every_violation_is_grouped_into_one_finding(self) -> None:
        cases = (
            # name, before, after, rule, finding
            (
                "a row removed",
                ORDERS,
                b"id,total\nB,17.00\n",
                "csv.records",
                table_change(2, 1, removed=(1,)),
            ),
            (
                "a row added",
                ORDERS,
                b"id,total\nC,1.00\nA,12.00\nB,17.00\n",
                "csv.records",
                table_change(2, 3, added=(1,)),
            ),
            (
                "every row removed",
                ORDERS,
                NO_ORDERS,
                "csv.records",
                table_change(2, 0, removed=(1, 2)),
            ),
            (
                "the first rows added",
                NO_ORDERS,
                ORDERS,
                "csv.records",
                table_change(0, 2, added=(1, 2)),
            ),
            (
                "removed, added and changed rows",
                b"id,total\nA,1\nB,2\nC,3\nD,4\nE,5\n",
                b"id,total\nE,50\nX,2\nC,3\nA,10\nY,4\n",
                "csv.records",
                table_change(5, 5, removed=(2, 4), added=(2, 5), changed=(1, 4)),
            ),
            (
                "a column removed",
                b"id,note,total\nA,x,1\n",
                b"id,total\nA,1\n",
                "csv.schema",
                table_change(1, 1, missing_columns=(2,), changed=None),
            ),
            (
                "a column renamed",
                ORDERS,
                b"id,amount\nA,12.00\nB,17.00\n",
                "csv.schema",
                table_change(2, 2, missing_columns=(2,), changed=None),
            ),
            (
                "columns removed along with rows",
                b"note,id,total,tax\nx,A,1,1\ny,B,2,2\n",
                b"id,tax,extra\nB,9,z\nC,2,z\n",
                "csv.schema",
                table_change(
                    2, 2, missing_columns=(1, 3), removed=(1,), added=(2,), changed=None
                ),
            ),
            (
                "a column removed from an empty table",
                NO_ORDERS,
                b"id\n",
                "csv.schema",
                table_change(0, 0, missing_columns=(2,), changed=None),
            ),
            (
                "the whole table deleted",
                ORDERS,
                MISSING,
                "csv.missing",
                table_change(2, None, removed=(1, 2)),
            ),
            (
                "an empty table deleted",
                NO_ORDERS,
                MISSING,
                "csv.missing",
                table_change(0, None),
            ),
        )
        for name, before, after, rule, finding in cases:
            with self.subTest(name):
                report = table_report(before, after)

                self.assertEqual(decision(report), REGRESSED)
                self.assertEqual(report, Report((finding,), (), ()))
                self.assertEqual(finding.rule, rule)

    def test_rows_are_counted_as_records_and_not_as_lines(self) -> None:
        # Record 2 starts on line 5 of both files: B in the original and C in the current one.
        before = b'id,note\nA,"one\ntwo\nthree"\nB,x\nC,y\n'
        after = b'id,note\nA,"one\ntwo\nthree"\nC,"z"\n'

        report = table_report(before, after)

        self.assertEqual(report.findings, (table_change(3, 2, removed=(2,), changed=(2,)),))

    def test_an_unusable_table_is_never_clean(self) -> None:
        for name, content, reason in UNUSABLE_TABLES:
            with self.subTest(name, side="after"):
                report = table_report(ORDERS, content)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual((report.findings, report.context), ((), ()))
                self.assertEqual(gaps_of(report), [(reason, AFTER)])
            with self.subTest(name, side="before"):
                report = table_report(content, ORDERS)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual((report.findings, report.context), ((), ()))
                self.assertEqual(
                    gaps_of(report), [(reason, BEFORE), (GapReason.UNUSABLE_BASELINE, AFTER)]
                )
            with self.subTest(name, side="both"):
                self.assertEqual(decision(table_report(content, content)), INCOMPLETE)

    def test_an_absent_or_unread_input_keeps_its_own_reason(self) -> None:
        failure = OSError(5, "synthetic failure")
        cases = (
            # name, before, after, [(reason, side)]
            (
                "never recorded",
                MISSING,
                ORDERS,
                [(MISSING, BEFORE), (GapReason.UNUSABLE_BASELINE, AFTER)],
            ),
            ("never there", MISSING, MISSING, [(MISSING, BEFORE), (MISSING, AFTER)]),
            (
                "a deletion needs a baseline",
                b"",
                MISSING,
                [(GapReason.MISSING_KEY_HEADER, BEFORE), (MISSING, AFTER)],
            ),
            (
                "a read that fails after the last record",
                ORDERS,
                SlowStream(ORDERS, failure),
                [(UNREADABLE, AFTER)],
            ),
        )
        for name, before, after, expected in cases:
            with self.subTest(name):
                report = table_report(before, after)

                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual((report.findings, report.context), ((), ()))
                self.assertEqual(gaps_of(report), expected)

    def test_a_lost_key_a_lost_column_and_a_lost_file_stay_distinct(self) -> None:
        cases = (
            # name, after, decision, rules, gap reasons
            ("key header", b"total\n12.00\n", INCOMPLETE, [], [GapReason.MISSING_KEY_HEADER]),
            ("other header", b"id\nA\nB\n", REGRESSED, ["csv.schema"], []),
            ("records", NO_ORDERS, REGRESSED, ["csv.records"], []),
            ("file", MISSING, REGRESSED, ["csv.missing"], []),
            ("evidence", UNREADABLE, INCOMPLETE, [], [UNREADABLE]),
        )
        for name, after, expected_decision, rules, reasons in cases:
            with self.subTest(name):
                report = table_report(ORDERS, after)

                self.assertEqual(decision(report), expected_decision)
                self.assertEqual([finding.rule for finding in report.findings], rules)
                self.assertEqual([gap.reason for gap in report.gaps], reasons)


class TableLimitTests(unittest.TestCase):
    """A table is compared up to each limit in docs/architecture.md and never cut short after it."""

    def test_the_limits_are_the_documented_ones(self) -> None:
        self.assertEqual(capture.MAX_RECORDS, 250_000)
        self.assertEqual(capture.MAX_COLUMNS, 10_000)
        self.assertEqual(capture.MAX_FIELD_LENGTH, 131_072)

    def test_each_limit_is_exact(self) -> None:
        two_columns = b"id,total\n"
        long_field = "\u00e9" * 131_072  # The limit counts characters, not bytes.
        cases = (
            # name, table at the limit, table over it, reason
            (
                "records",
                two_columns + b"A,1\nB,2\nC,3\n",
                two_columns + b"A,1\nB,2\nC,3\nD,4\n",
                GapReason.TOO_MANY_RECORDS,
            ),
            (
                "records over several lines",
                two_columns + b'A,"1\n2\n3\n4"\nB,2\nC,3\n',
                two_columns + b'A,"1\n2\n3\n4"\nB,2\nC,3\nD,4\n',
                GapReason.TOO_MANY_RECORDS,
            ),
            ("columns", b"id,a,b,c\n", b"id,a,b,c,d\n", GapReason.TOO_MANY_COLUMNS),
            (
                "a value",
                f"id,total\nA,{long_field}\n".encode(),
                f"id,total\nA,{long_field}x\n".encode(),
                GapReason.FIELD_TOO_LARGE,
            ),
            (
                "a value over several lines",
                f'id,total\nA,"\n{long_field[1:]}"\n'.encode(),
                f'id,total\nA,"\n{long_field}"\n'.encode(),
                GapReason.FIELD_TOO_LARGE,
            ),
            (
                "a header",
                f"id,{long_field}\n".encode(),
                f"id,{long_field}x\n".encode(),
                GapReason.FIELD_TOO_LARGE,
            ),
        )
        with (
            mock.patch.object(capture, "MAX_RECORDS", 3),
            mock.patch.object(capture, "MAX_COLUMNS", 4),
        ):
            for name, allowed, refused, reason in cases:
                with self.subTest(name):
                    self.assertEqual(decision(table_report(allowed, allowed)), STABLE)

                    # The side within its limits stays usable, so only the other one is a gap.
                    grown = table_report(allowed, refused)
                    self.assertEqual(decision(grown), INCOMPLETE)
                    self.assertEqual((grown.findings, grown.context), ((), ()))
                    self.assertEqual(gaps_of(grown), [(reason, AFTER)])

                    self.assertEqual(decision(table_report(refused, allowed)), INCOMPLETE)
                    self.assertEqual(decision(table_report(refused, refused)), INCOMPLETE)


class ByteOrderMarkTests(unittest.TestCase):
    """One leading mark belongs to the encoding of a table, but to the content of a file."""

    def test_exports_with_and_without_a_mark_are_equivalent(self) -> None:
        exports = (
            # name, the same two orders
            ("key first", ORDERS),
            ("key later", b"total,id\n12.00,A\n17.00,B\n"),
            ("quoted headers", b'"id","total"\r\n"A","12.00"\r\n"B","17.00"\r\n'),
        )
        for before_name, before in exports:
            for after_name, after in exports:
                for marks in ((b"", MARK), (MARK, b""), (MARK, MARK)):
                    with self.subTest(before=before_name, after=after_name, marks=marks):
                        report = table_report(marks[0] + before, marks[1] + after)

                        self.assertEqual(decision(report), STABLE)
                        self.assertEqual(report, Report((), (table_change(2, 2),), ()))

    def test_a_mark_hides_no_change(self) -> None:
        cases = (
            # name, before, after, finding
            (
                "a changed value",
                ORDERS,
                b"id,total\nA,12.00\nB,71.00\n",
                table_change(2, 2, changed=(2,)),
            ),
            (
                "a replaced key",
                ORDERS,
                b"id,total\nC,12.00\nB,17.00\n",
                table_change(2, 2, removed=(1,), added=(1,)),
            ),
            (
                "a renamed first header",
                b"total,id\n12.00,A\n",
                b"amount,id\n12.00,A\n",
                table_change(1, 1, missing_columns=(1,), changed=None),
            ),
        )
        for name, before, after, finding in cases:
            for marks in ((b"", MARK), (MARK, b""), (MARK, MARK)):
                with self.subTest(name, marks=marks):
                    report = table_report(marks[0] + before, marks[1] + after)

                    self.assertEqual(decision(report), REGRESSED)
                    self.assertEqual(report.findings, (finding,))

    def test_a_mark_split_between_reads_is_ignored(self) -> None:
        # SlowStream returns one byte per read, so no read holds the whole mark.
        changed = b"id,total\nA,12.00\nB,71.00\n"
        cases = (
            # name, before, after, decision
            ("in the current table", ORDERS, SlowStream(MARK + ORDERS), STABLE),
            ("in the baseline", SlowStream(MARK + ORDERS), ORDERS, STABLE),
            ("before a changed table", ORDERS, SlowStream(MARK + changed), REGRESSED),
            ("before a changed baseline", SlowStream(MARK + changed), ORDERS, REGRESSED),
        )
        for name, before, after, expected in cases:
            with self.subTest(name):
                self.assertEqual(decision(table_report(before, after)), expected)

    def test_any_other_mark_is_ordinary_text(self) -> None:
        plain = b"total,id\n12.00,A\n17.00,B\n"
        cases = (
            # name, the same table with U+FEFF in its text, finding
            (
                "a second leading mark",
                MARK + MARK + plain,
                table_change(2, 2, missing_columns=(1,), changed=None),
            ),
            (
                "inside the first quoted header",
                b'"' + MARK + b'total",id\n12.00,A\n17.00,B\n',
                table_change(2, 2, missing_columns=(1,), changed=None),
            ),
            (
                "before the first value",
                b"total,id\n" + MARK + b"12.00,A\n17.00,B\n",
                table_change(2, 2, changed=(1,)),
            ),
            (
                "after a key",
                b"total,id\n12.00,A\n17.00,B" + MARK + b"\n",
                table_change(2, 2, removed=(2,), added=(2,)),
            ),
        )
        for name, marked, finding in cases:
            for before, after in ((plain, marked), (marked, plain)):
                with self.subTest(name, before=before):
                    report = table_report(before, after)

                    self.assertEqual(decision(report), REGRESSED)
                    self.assertEqual(report.findings, (finding,))
            with self.subTest(name, before="the same text"):
                self.assertEqual(decision(table_report(marked, marked)), STABLE)

    def test_a_protected_file_still_compares_the_mark(self) -> None:
        self.assertEqual(decision(file_report(ORDERS, MARK + ORDERS)), REGRESSED)
        self.assertEqual(decision(file_report(MARK + ORDERS, ORDERS)), REGRESSED)
        self.assertEqual(decision(file_report(MARK + ORDERS, MARK + ORDERS)), STABLE)

    def test_a_marked_key_header_is_no_longer_missing(self) -> None:
        # UNUSABLE_TABLES used to expect MISSING_KEY_HEADER for this input on either side, because
        # the mark was read as part of the header "id". So equivalent exports with and without a
        # mark could not be compared. Now one leading mark is ignored (docs/architecture.md), which
        # leaves an empty table with the columns "id" and "t".
        content = b"\xef\xbb\xbfid,t\n"
        cases = (
            # name, before, after, decision, entry
            (
                "after",
                ORDERS,
                content,
                REGRESSED,
                table_change(2, 0, missing_columns=(2,), removed=(1, 2), changed=None),
            ),
            (
                "before",
                content,
                ORDERS,
                REGRESSED,
                table_change(0, 2, missing_columns=(2,), added=(1, 2), changed=None),
            ),
            ("both", content, content, STABLE, table_change(0, 0)),
        )
        for name, before, after, expected, entry in cases:
            with self.subTest(side=name):
                report = table_report(before, after)

                self.assertEqual(decision(report), expected)
                self.assertEqual((*report.findings, *report.context), (entry,))


class StreamStartTests(unittest.TestCase):
    """The rest of a partly read stream can look like a whole file, so its start must be known."""

    def test_an_unknown_start_is_incomplete(self) -> None:
        cases = (
            # name, whether it can seek, what tell() returns or raises
            ("a pipe", False, io.UnsupportedOperation("canary-error")),
            ("a pipe that only counts later reads", False, 0),
            ("a position that cannot be read", True, OSError(5, "canary-error", "/canary/path")),
            ("no position", True, None),
        )
        for name, can_seek, position in cases:
            for compare in (file_report, table_report):
                for side in Side:
                    with self.subTest(name, compare=compare.__name__, side=side.value):
                        stream = UnplacedStream(ORDERS, can_seek, position)
                        inputs = (stream, ORDERS) if side is BEFORE else (ORDERS, stream)

                        report = compare(*inputs)

                        self.assertEqual(decision(report), INCOMPLETE)
                        self.assertEqual((report.findings, report.context), ((), ()))
                        self.assertIn((GapReason.UNVERIFIED_START, side), gaps_of(report))
                        self.assertNotIn(CANARY, repr(report))
                        self.assertFalse(stream.closed)
                        self.assertEqual(stream.read(), ORDERS)

    def test_a_closed_stream_is_incomplete(self) -> None:
        closed = io.BytesIO(ORDERS)
        closed.close()
        for compare in (file_report, table_report):
            for inputs in ((closed, ORDERS), (ORDERS, closed)):
                with self.subTest(compare=compare.__name__, before=inputs[0]):
                    self.assertEqual(decision(compare(*inputs)), INCOMPLETE)

    def test_bytes_and_fresh_seekable_streams_are_still_compared(self) -> None:
        cases: tuple[tuple[str, Callable[[], Source]], ...] = (
            ("bytes", lambda: ORDERS),
            ("a stream", lambda: io.BytesIO(ORDERS)),
            ("a stream with short reads", lambda: SlowStream(ORDERS)),
            ("a buffered reader, like an open file", lambda: io.BufferedReader(io.BytesIO(ORDERS))),
        )
        for name, build in cases:
            for compare in (file_report, table_report):
                with self.subTest(name, compare=compare.__name__):
                    self.assertEqual(decision(compare(build(), ORDERS)), STABLE)
                    self.assertEqual(decision(compare(ORDERS, build())), STABLE)
                    self.assertEqual(decision(compare(build(), NO_ORDERS)), REGRESSED)
                    self.assertEqual(decision(compare(NO_ORDERS, build())), REGRESSED)


class CombinedEvidenceTests(unittest.TestCase):
    def test_the_readme_example(self) -> None:
        # 24 tests passed and 120 rows remain, but one test and one order were replaced.
        names = [f"test_order_{number}" for number in range(1, 25)]
        kept = [name for name in names if name != "test_order_18"]
        orders = [f"order-{number:03},{number}.00" for number in range(1, 121)]
        current = [f"{order},4.00" for order in orders if not order.startswith("order-017")]
        current.insert(63, "order-999,17.00,4.00")

        report = combine_reports(
            compare_tests(
                "pytest-1",
                suite_run(*((name, Outcome.PASSED) for name in names)),
                suite_run(*((name, Outcome.PASSED) for name in [*kept, "test_shipping"])),
            ),
            table_report(
                "\n".join(["id,total", *orders]).encode(),
                "\n".join(["id,total,shipping", *current]).encode(),
            ),
        )

        self.assertEqual(decision(report), REGRESSED)
        self.assertEqual(
            [(finding.rule, finding.severity) for finding in report.findings],
            [("csv.records", Severity.BROKEN), ("test.missing", Severity.REVIEW)],
        )
        self.assertEqual(report.findings[0], table_change(120, 120, removed=(17,), added=(64,)))
        self.assertEqual(report.findings[1].location, SourceLocation("tests/test_orders.py", 18))
        self.assertEqual(report.gaps, ())

    def test_verdict_precedence_covers_every_kind_of_check(self) -> None:
        passing = suite_run(("test_a", Outcome.PASSED))
        skipped = suite_run(("test_a", Outcome.SKIPPED))
        failing = suite_run(("test_a", Outcome.FAILED))
        stopped = suite_run(("test_a", Outcome.PASSED), stopped=GapReason.INTERRUPTED)
        review = (Verdict.REVIEW, 3)
        cases = (
            # name, file after, table after, tests after, decision, rules, gap checks
            ("all stable", b"1", ORDERS, passing, STABLE, [], []),
            ("a test to review", b"1", ORDERS, skipped, review, ["test.outcome_changed"], []),
            (
                "a file outranks a review",
                b"2",
                ORDERS,
                skipped,
                REGRESSED,
                ["file.changed", "test.outcome_changed"],
                [],
            ),
            (
                "an interrupted suite keeps a changed file",
                b"2",
                ORDERS,
                stopped,
                INCOMPLETE,
                ["file.changed"],
                ["pytest-1"],
            ),
            (
                "an unreadable file keeps a lost record and a regression",
                UNREADABLE,
                b"id,total\nA,12.00\n",
                failing,
                INCOMPLETE,
                ["csv.records", "test.regressed"],
                ["file-1"],
            ),
            (
                "an ambiguous table keeps a deleted file and a review",
                MISSING,
                b"id,total\nA,1\nA,1\n",
                skipped,
                INCOMPLETE,
                ["file.missing", "test.outcome_changed"],
                ["csv-1"],
            ),
            (
                "every check is incomplete",
                UNREADABLE,
                b"",
                stopped,
                INCOMPLETE,
                [],
                ["file-1", "csv-1", "pytest-1"],
            ),
        )
        for name, file, table, tests, expected_decision, rules, gap_checks in cases:
            with self.subTest(name):
                parts = (
                    file_report(b"1", file),
                    table_report(ORDERS, table),
                    compare_tests("pytest-1", passing, tests),
                )

                report = combine_reports(*parts)

                self.assertEqual(decision(report), expected_decision)
                self.assertEqual([finding.rule for finding in report.findings], rules)
                self.assertEqual([gap.check for gap in report.gaps], gap_checks)
                self.assertEqual(
                    report.context, tuple(entry for part in parts for entry in part.context)
                )
                self.assertEqual(combine_reports(*parts), report)
                self.assertEqual(combine_reports(report), report)

    def test_files_and_tables_need_no_test_evidence(self) -> None:
        report = combine_reports(file_report(b"", b""), table_report(NO_ORDERS, NO_ORDERS))

        self.assertEqual(decision(report), STABLE)
        self.assertEqual(
            report.context, (FileFinding("file-1", FileChange.UNCHANGED), table_change(0, 0))
        )
        for entry in report.context:
            with self.subTest(rule=entry.rule):
                self.assertNotIsInstance(entry, Finding)
                self.assertFalse(hasattr(entry, "test_id"))


class RepeatabilityTests(unittest.TestCase):
    def test_a_stream_gives_the_same_result_as_its_bytes(self) -> None:
        contents = (
            # Line endings and characters are split between reads. Some contents have two problems.
            ("valid", 'id,total\r\nA,"\u00e9\r\n\U0001f600"\r\nB,2\r\n'.encode()),
            ("short row, then malformed UTF-8", b"id,total\nA\nB,\xff\n"),
            ("no key header, then malformed UTF-8", b"total\n\xff\n"),
            ("open quote, then malformed UTF-8", b'id,total\nA,"1"2\nB,\xff\n'),
            ("repeated key, then a short row", b"id,total\nA,1\nA,1\nB\n"),
        )
        for name, content in contents:
            with self.subTest(name):
                table = capture_table(content, "id", SECRET)

                for stream in (io.BytesIO(content), SlowStream(content)):
                    self.assertEqual(capture_table(stream, "id", SECRET), table)
                    self.assertFalse(stream.closed)
                self.assertEqual(
                    capture_file(SlowStream(content), SECRET), capture_file(content, SECRET)
                )

    def test_the_secret_changes_every_fingerprint_but_no_report(self) -> None:
        # Sorting by fingerprint anywhere would give another order for almost every secret.
        before = "\n".join(["id,total", *(f"{n},1" for n in range(1, 31))]).encode()
        after = "\n".join(["id,total", *(f"{n},{n % 2}" for n in range(45, 10, -1))]).encode()
        secrets = [bytes([number]) * 32 for number in range(8)]

        reports = [
            combine_reports(
                file_report(b"1", b"2", secret=secret, check="file-2"),
                file_report(b"3", b"4", secret=secret, check="file-1"),
                table_report(before, after, secret=secret),
            )
            for secret in secrets
        ]
        tables = [capture_table(before, "id", secret) for secret in secrets]

        self.assertEqual(
            [finding.check for finding in reports[0].findings], ["file-2", "file-1", "csv-1"]
        )
        self.assertEqual(
            reports[0].findings[2],
            table_change(
                30,
                35,
                removed=tuple(range(1, 11)),
                added=tuple(range(1, 16)),
                changed=tuple(range(16, 36, 2)),
            ),
        )
        for report in reports:
            self.assertEqual(report, reports[0])
        fingerprints = [
            {table.secret_id, *table.columns, *(row.key for row in table.rows)}
            | {row.values for row in table.rows}
            for table in tables
        ]
        self.assertEqual(len(set().union(*fingerprints)), sum(map(len, fingerprints)))

    def test_a_baseline_can_be_compared_again_after_a_fix(self) -> None:
        baseline = capture_table(ORDERS, "id", SECRET)
        original = pickle.dumps(baseline)

        broken = capture_projection(NO_ORDERS, baseline, SECRET)
        fixed = capture_projection(ORDERS, baseline, SECRET)

        for _ in range(2):
            self.assertEqual(decision(compare_table("csv-1", baseline, broken)), REGRESSED)
            self.assertEqual(decision(compare_table("csv-1", baseline, fixed)), STABLE)
        self.assertEqual(pickle.dumps(baseline), original)


class PrivacyTests(unittest.TestCase):
    secret = b"canary-secret".ljust(32, b"-")

    def assert_private(self, value: object) -> None:
        """Search all that an object stores, including fields that its repr could leave out."""
        stored = f"{value!r} {value} {pickle.dumps(value).decode('latin-1')}".lower()
        self.assertNotIn(CANARY, stored)
        self.assertNotIn(CANARY.encode().hex(), stored)

    def test_results_hold_no_content_and_no_secret(self) -> None:
        original = b"canary-id,canary-total\ncanary-1,canary-a\ncanary-2,canary-b\n"
        edits = (
            # name, current table
            ("unchanged", original),
            ("records", b"canary-new,canary-total,canary-id\ncanary,canary-c,canary-1\n"),
            ("missing column", b"canary-id\ncanary-3\n"),
            ("missing key header", b"canary-total\ncanary-a\n"),
            ("repeated header", b"canary-id,canary-id\n"),
            ("repeated key", b"canary-id,canary-total\ncanary-1,\ncanary-1,\n"),
            ("malformed UTF-8", b"canary-id,canary-total\ncanary-1,canary\xff\n"),
            ("malformed CSV", b'canary-id,canary-total\ncanary-1,"canary"canary\n'),
            ("failed read", SlowStream(original, OSError(5, "canary-error", "/canary/path"))),
            ("deleted", MISSING),
        )
        baseline = capture_table(original, "canary-id", self.secret)
        self.assertIsInstance(baseline, TableSnapshot)
        for name, content in edits:
            with self.subTest(name):
                current = capture_projection(content, baseline, self.secret)
                table = compare_table("csv-1", baseline, current)
                stream = SlowStream(b"canary", OSError(5, "canary-error", "/canary/path"))
                files = [
                    capture_file(source, self.secret) for source in (b"canary", b"canary-2", stream)
                ]
                reports = [compare_file("file-1", files[0], file) for file in files]

                for result in (baseline, current, *files, combine_reports(table, *reports)):
                    self.assert_private(result)

    def test_errors_hold_no_content_and_no_secret(self) -> None:
        fingerprint = "canary-fingerprint"
        row = RowSnapshot(fingerprint, fingerprint)
        used = io.BytesIO(b"canary")
        used.read(1)
        cases: tuple[tuple[str, Callable[[], object]], ...] = (
            ("a path instead of content", lambda: capture_file("canary.txt", self.secret)),
            ("a text stream", lambda: capture_file(io.StringIO("canary"), self.secret)),
            (
                "a text stream as a table",
                lambda: capture_table(io.StringIO("canary"), "canary", self.secret),
            ),
            ("a used stream", lambda: capture_file(used, self.secret)),
            ("a text secret", lambda: capture_file(b"canary", "canary".ljust(32))),
            ("a short secret", lambda: capture_file(b"canary", b"canary")),
            ("a short secret for a table", lambda: capture_table(ORDERS, "canary", b"canary")),
            ("a key header that is not text", lambda: capture_table(ORDERS, b"canary", SECRET)),
            ("a blank fingerprint", lambda: FileSnapshot("canary", " ")),
            (
                "a repeated row",
                lambda: TableSnapshot("canary", (fingerprint,), fingerprint, (row, row)),
            ),
            ("an unknown key column", lambda: TableSnapshot("canary", ("canary-a",), "canary", ())),
            ("a raw key as a position", lambda: table_change(1, 0, removed=("canary-1",))),
            ("raw text as a change", lambda: FileFinding("file-1", "canary")),
            ("raw text as evidence", lambda: Report((), ("canary",), ())),
        )
        for name, call in cases:
            with self.subTest(name):
                with self.assertRaises((TypeError, ValueError, AttributeError)) as raised:
                    call()
                error: BaseException | None = raised.exception
                while error is not None:
                    self.assertNotIn(CANARY, f"{error!r} {error} {vars(error)}")
                    error = error.__cause__ or error.__context__

    def test_a_key_header_that_is_not_valid_text_is_simply_absent(self) -> None:
        # Command-line arguments can hold lone surrogates, and encoding one would quote it.
        self.assertIs(
            capture_table(ORDERS, "canary-\udcff", SECRET), GapReason.MISSING_KEY_HEADER
        )

    def test_fingerprints_are_labelled_hmac_sha256(self) -> None:
        # Written out by hand: each label and part follows its length, and file bytes come last.
        def expected(message: bytes) -> str:
            return hmac.new(SECRET, message, hashlib.sha256).hexdigest()

        def sized(text: bytes) -> bytes:
            return bytes([0, 0, 0, 0, 0, 0, 0, len(text)]) + text

        file = capture_file(b"tax: 5\n", SECRET)
        table = capture_table(b"id,n\nA,xy\n", "id", SECRET)
        row = table.rows[0]

        self.assertEqual(file.fingerprint, expected(sized(b"file") + b"tax: 5\n"))
        self.assertEqual(table.key_column, expected(sized(b"header") + sized(b"id")))
        self.assertEqual(row.key, expected(sized(b"row key") + sized(b"A")))
        self.assertEqual(row.values, expected(sized(b"row") + sized(b"A") + sized(b"xy")))
        self.assertEqual({file.secret_id, table.secret_id}, {expected(sized(b"secret"))})

    def test_equal_values_in_two_rows_cannot_be_linked(self) -> None:
        table = capture_table(b"id,total\nA,5\nB,5\n", "id", SECRET)

        self.assertNotEqual(table.rows[0].values, table.rows[1].values)


class HandBuiltEvidenceTests(unittest.TestCase):
    """Evidence built without a capture cannot claim a better result than it shows."""

    def test_captures_must_belong_together(self) -> None:
        orders = capture_table(ORDERS, "id", SECRET)
        shuffled = capture_table(b"total,id\n12.00,A\n17.00,B\n", "id", SECRET)
        extended = capture_table(b"id,total,n\nA,12.00,1\nB,17.00,1\n", "id", SECRET)
        narrowed = capture_projection(b"id\nA\nB\n", orders, SECRET)
        reread = capture_projection(ORDERS, orders, OTHER_SECRET)
        relabelled = replace(orders, secret_id="other")
        keyed_by_total = capture_table(ORDERS, "total", SECRET)
        other_orders = capture_table(ORDERS, "id", OTHER_SECRET)
        incompatible = GapReason.INCOMPATIBLE_CAPTURES
        cases = (
            # name, report, side
            (
                "a file under another secret",
                compare_file(
                    "file-1", capture_file(b"1", SECRET), capture_file(b"1", OTHER_SECRET)
                ),
                None,
            ),
            ("a table under another secret", compare_table("csv-1", orders, other_orders), None),
            ("another secret ID alone", compare_table("csv-1", orders, relabelled), None),
            (
                "a table read again under another secret",
                compare_table("csv-1", orders, reread),
                AFTER,
            ),
            ("columns that were not projected", compare_table("csv-1", orders, shuffled), None),
            ("columns that were not left out", compare_table("csv-1", orders, extended), None),
            ("another key column", compare_table("csv-1", orders, keyed_by_total), None),
            ("a baseline that lacks a column", compare_table("csv-1", narrowed, orders), None),
        )
        for name, report, side in cases:
            with self.subTest(name):
                self.assertEqual(decision(report), INCOMPLETE)
                self.assertEqual((report.findings, report.context), ((), ()))
                self.assertEqual(gaps_of(report), [(incompatible, side)])

    def test_a_snapshot_must_identify_what_it_covers(self) -> None:
        row = RowSnapshot("key", "values")
        table = TableSnapshot("secret", ("id", "total"), "id", (row,))
        cases = (
            # name, error, construction
            ("file without a fingerprint", ValueError, lambda: FileSnapshot("secret", "")),
            ("file without a secret ID", ValueError, lambda: FileSnapshot("", "file")),
            ("file with raw bytes", TypeError, lambda: FileSnapshot("secret", b"file")),
            ("row without a key", ValueError, lambda: RowSnapshot("", "values")),
            ("row without values", TypeError, lambda: RowSnapshot("key", None)),
            ("table without a secret ID", ValueError, lambda: replace(table, secret_id=" ")),
            ("no columns", ValueError, lambda: replace(table, columns=())),
            ("a blank column", ValueError, lambda: replace(table, columns=("id", ""))),
            ("a repeated column", ValueError, lambda: replace(table, columns=("id", "id"))),
            ("an unknown key column", ValueError, lambda: replace(table, key_column="other")),
            ("a repeated key", ValueError, lambda: replace(table, rows=(row, row))),
            ("rows that can be read once", TypeError, lambda: replace(table, rows=iter([row]))),
            ("rows that can change", TypeError, lambda: replace(table, rows=[row])),
            ("columns that can change", TypeError, lambda: replace(table, columns=["id"])),
        )
        for name, error, build in cases:
            with self.subTest(name), self.assertRaises(error):
                build()

    def test_a_table_finding_cannot_contradict_itself(self) -> None:
        cases = (
            # name, error, construction
            ("fewer rows without a removal", ValueError, lambda: table_change(2, 1)),
            ("more rows without an addition", ValueError, lambda: table_change(1, 2)),
            ("a deleted table that kept its rows", ValueError, lambda: table_change(2, None)),
            ("values unknown for no reason", ValueError, lambda: table_change(2, 2, changed=None)),
            (
                "known values without every column",
                ValueError,
                lambda: table_change(2, 2, missing_columns=(2,)),
            ),
            ("positions read only once", TypeError, lambda: table_change(1, 1, changed=iter(()))),
            ("positions that can change", TypeError, lambda: table_change(1, 1, changed=[])),
            ("no positions at all", TypeError, lambda: table_change(1, 1, removed=None)),
        )
        for name, error, build in cases:
            with self.subTest(name), self.assertRaises(error):
                build()

    def test_file_and_table_evidence_cannot_be_relabelled(self) -> None:
        changed = FileFinding("file-1", FileChange.CHANGED)
        lost = table_change(2, 1, removed=(1,))
        for entry in (changed, lost):
            for label in ({"severity": Severity.CONTEXT}, {"rule": "file.unchanged"}):
                with self.subTest(entry=entry, label=label), self.assertRaises(TypeError):
                    replace(entry, **label)
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                Report(findings=(), context=(entry,), gaps=())

    def test_a_report_only_holds_known_evidence(self) -> None:
        for entry in (SimpleNamespace(severity=Severity.CONTEXT), "raw text", None):
            for findings, context in (((), (entry,)), ((entry,), ())):
                with self.subTest(entry=entry, context=context), self.assertRaises(TypeError):
                    Report(findings=findings, context=context, gaps=())

    def test_a_collector_only_states_why_it_has_no_content(self) -> None:
        stated = (
            MISSING,
            UNREADABLE,
            GapReason.UNSAFE_PATH,
            GapReason.CHANGED_DURING_READ,
            GapReason.FILE_TOO_LARGE,
        )
        baseline = capture_table(ORDERS, "id", SECRET)
        for reason in GapReason:
            captures = (
                lambda: capture_file(reason, SECRET),
                lambda: capture_table(reason, "id", SECRET),
                lambda: capture_projection(reason, baseline, SECRET),
            )
            for number, capture in enumerate(captures):
                with self.subTest(reason=reason, capture=number):
                    if reason in stated:
                        self.assertIs(capture(), reason)
                    else:
                        with self.assertRaises(ValueError):
                            capture()

    def test_a_used_stream_is_not_mistaken_for_an_empty_file(self) -> None:
        used = io.BytesIO(ORDERS)
        capture_file(used, SECRET)

        with self.assertRaises(ValueError):
            capture_file(used, SECRET)
        with self.assertRaises(ValueError):
            capture_table(used, "id", SECRET)

    def test_a_paused_stream_is_not_mistaken_for_a_finished_one(self) -> None:
        with self.assertRaises(TypeError):
            capture_file(PausingStream(ORDERS), SECRET)
        with self.assertRaises(TypeError):
            capture_table(PausingStream(ORDERS), "id", SECRET)
