"""Reduce protected files and keyed CSVs to keyed fingerprints in memory.

The design comes from docs/architecture.md. Content arrives as bytes or as an open binary stream,
and a collector that has none states the reason. Nothing here opens a path. Results and error
messages never contain content, headers, row keys or the secret.
"""

import csv
import hmac
import io
from collections.abc import Iterable
from functools import partial
from typing import BinaryIO

from diditdrift.comparator import (
    INPUT_REASONS,
    FileSnapshot,
    GapReason,
    RowSnapshot,
    TableSnapshot,
)

# The whole content of an input, or the collector's reason for having none.
Source = bytes | BinaryIO | GapReason

_CHUNK_SIZE = 64 * 1024
_MIN_SECRET_SIZE = 32  # The length of a SHA-256 digest. Fewer bytes are easier to guess.


def capture_file(source: Source, secret: bytes) -> FileSnapshot | GapReason:
    """Fingerprint the exact bytes of one file."""
    if isinstance(source, GapReason):
        return _stated_reason(source)
    stream = _as_stream(source)
    digest = _start_fingerprint(secret, "file")
    try:
        # Only b"" ends the content. A read that gives None raises instead of looking complete.
        for chunk in iter(partial(stream.read, _CHUNK_SIZE), b""):
            digest.update(chunk)
    except OSError:
        return GapReason.UNREADABLE_INPUT
    return FileSnapshot(_identify(secret), digest.hexdigest())


def capture_table(source: Source, key_header: str, secret: bytes) -> TableSnapshot | GapReason:
    """Fingerprint an original table. All of its columns are protected from then on."""
    if isinstance(source, GapReason):
        return _stated_reason(source)
    return _capture_rows(source, secret, _fingerprint(secret, "header", key_header), None)


def capture_projection(
    source: Source, baseline: TableSnapshot | GapReason, secret: bytes
) -> TableSnapshot | GapReason:
    """Fingerprint a current table through the columns of its baseline, leaving out added ones."""
    if isinstance(source, GapReason):
        return _stated_reason(source)
    if isinstance(baseline, GapReason):
        return GapReason.UNUSABLE_BASELINE
    if baseline.secret_id != _identify(secret):
        return GapReason.INCOMPATIBLE_CAPTURES
    return _capture_rows(source, secret, baseline.key_column, baseline.columns)


def _stated_reason(reason: GapReason) -> GapReason:
    if reason not in INPUT_REASONS:
        raise ValueError("a file collector cannot state this reason")
    return reason


def _as_stream(source: bytes | BinaryIO) -> BinaryIO:
    """Wrap bytes, and refuse a used stream because its rest could look like a whole file."""
    stream = io.BytesIO(source) if isinstance(source, bytes) else source
    if stream.seekable() and stream.tell() != 0:
        raise ValueError("a stream must be at its start")
    return stream


def _capture_rows(
    source: bytes | BinaryIO, secret: bytes, key_column: str, scope: tuple[str, ...] | None
) -> TableSnapshot | GapReason:
    text = io.TextIOWrapper(_as_stream(source), encoding="utf-8", newline="")
    try:
        table = _read_rows(text, secret, key_column, scope)
        # Read to the end, so that invalid text is found however a stream splits its content.
        for _ in text:
            pass
    except UnicodeDecodeError:
        return GapReason.INVALID_TEXT
    except OSError:
        return GapReason.UNREADABLE_INPUT
    finally:
        text.detach()  # The stream belongs to the caller and stays open.
    return table


def _read_rows(
    lines: Iterable[str], secret: bytes, key_column: str, scope: tuple[str, ...] | None
) -> TableSnapshot | GapReason:
    """Fingerprint each record through the columns in scope, or through all without a scope."""
    records = csv.reader(lines, strict=True)
    rows = []
    try:
        headers = next(records, [])
        if not all(header.strip() for header in headers):
            return GapReason.BLANK_HEADER
        if len(set(headers)) != len(headers):
            return GapReason.DUPLICATE_HEADERS
        found = {_fingerprint(secret, "header", header): at for at, header in enumerate(headers)}
        if key_column not in found:
            return GapReason.MISSING_KEY_HEADER
        columns = tuple(column for column in scope or found if column in found)
        for record in records:
            if len(record) != len(headers):
                return GapReason.MALFORMED_CSV
            key = record[found[key_column]]
            if not key.strip():
                return GapReason.BLANK_KEY
            values = [record[found[column]] for column in columns]
            rows.append(
                RowSnapshot(
                    key=_fingerprint(secret, "row key", key),
                    values=_fingerprint(secret, "row", *values),
                )
            )
    except csv.Error:
        return GapReason.MALFORMED_CSV
    if len({row.key for row in rows}) != len(rows):
        return GapReason.DUPLICATE_KEYS
    return TableSnapshot(_identify(secret), columns, key_column, tuple(rows))


def _identify(secret: bytes) -> str:
    return _fingerprint(secret, "secret")


def _fingerprint(secret: bytes, label: str, *parts: str) -> str:
    """Fingerprint text so that it only matches the same parts under the same secret and label."""
    return _start_fingerprint(secret, label, *parts).hexdigest()


def _start_fingerprint(secret: bytes, *parts: str) -> hmac.HMAC:
    """Start HMAC-SHA-256. Each part follows its length, so ("ab", "c") is not ("a", "bc")."""
    if len(secret) < _MIN_SECRET_SIZE:
        raise ValueError(f"secret must have at least {_MIN_SECRET_SIZE} bytes")
    # A key header from the command line can hold lone surrogates. Strict encoding would quote it.
    encoded = [part.encode("utf-8", "surrogatepass") for part in parts]
    message = b"".join(len(data).to_bytes(8, "big") + data for data in encoded)
    return hmac.new(secret, message, "sha256")
