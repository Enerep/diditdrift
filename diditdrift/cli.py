"""The command line: read the flags, run one command and set the exit code.

The contract is in docs/mvp.md. Only `after` gives a verdict. Every other failure, expected or not,
ends with exit code 2, because Python's own 1 would mean REGRESSED.
"""

import argparse
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import NoReturn, TextIO

from diditdrift import __version__
from diditdrift.checks import (
    CaptureError,
    Comparison,
    Scope,
    capture_baseline,
    compare_nothing,
    compare_with_baseline,
)
from diditdrift.comparator import GapReason
from diditdrift.files import normalize_path, open_project
from diditdrift.json_report import render_json
from diditdrift.store import StateError, open_state
from diditdrift.terminal import (
    Style,
    render_comparison,
    render_failure,
    render_forgotten,
    render_saved,
    render_usage_error,
)

_FAILURE = 2
_MAX_WIDTH = 100  # Longer lines are harder to read.


class _UsageError(Exception):
    """The arguments make no sense together."""

    def __init__(self, message: str, command: str) -> None:
        super().__init__(message)
        self.command = command  # Whose help explains it.


class _Parser(argparse.ArgumentParser):
    """An argument parser that leaves the output and the exit code to this module."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.color = False  # Python 3.14 would add its own colors to the help.

    def error(self, message: str) -> NoReturn:
        raise _UsageError(message, self.prog)


def main(arguments: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    wants_json = arguments[:1] == ["after"] and "--json" in arguments
    try:
        options = _build_parser().parse_args(arguments)
        return options.run(options)
    except _UsageError as error:
        _write(render_usage_error(str(error), error.command, _choose_style(sys.stderr)), sys.stderr)
        reason = GapReason.INVALID_USAGE
    except Exception as error:  # The commands handle their own, so a result could not be shown.
        reason = _explain(error)
    if wants_json:
        _write(render_json(compare_nothing(reason)), sys.stdout)
    return _FAILURE


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="diditdrift",
        description="Check what changed during a coding agent's work.",
        epilog="Run every command from the same project directory.",
    )
    parser.add_argument("--version", action="version", version=f"diditdrift {__version__}")
    commands = parser.add_subparsers(
        title="commands", metavar="COMMAND", prog="diditdrift", required=True
    )

    before = commands.add_parser(
        "before",
        help="save a baseline of what you want to preserve",
        description="Save one private baseline for this directory. Select at least one check.",
    )
    before.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="FILE",
        help="keep this file byte for byte (can be repeated)",
    )
    before.add_argument(
        "--csv", action="append", metavar="FILE", help="keep the original records of this table"
    )
    before.add_argument(
        "--key", action="append", metavar="COLUMN", help="the column that identifies its records"
    )
    before.add_argument(
        "--pytest", action="store_true", help="run all tests now, which executes project code"
    )
    before.set_defaults(run=_run_before)

    after = commands.add_parser(
        "after",
        help="compare with the baseline, which stays as it is",
        description="Compare the same checks with the baseline of this directory.",
        epilog="Exit codes: 0 stable, 1 regressed, 2 incomplete, 3 review.",
    )
    after.add_argument(
        "--pytest", action="store_true", help="run all tests again, if the baseline has them"
    )
    after.add_argument("--json", action="store_true", help="print one redacted JSON object")
    after.set_defaults(run=_run_after)

    forget = commands.add_parser(
        "forget",
        help="remove the baseline and its key",
        description="Remove the baseline of this directory. Without one, nothing happens.",
    )
    forget.set_defaults(run=_run_forget)
    return parser


def _run_before(options: argparse.Namespace) -> int:
    scope = _read_scope(options)
    command = "diditdrift before --pytest" if scope.tests else "diditdrift before"
    try:
        with open_project() as project, open_state(project, create=True) as state:
            if state.has_baseline():
                raise StateError(GapReason.EXISTING_BASELINE)
            with _announce_tests(scope.tests):
                baseline = capture_baseline(project, scope)
            state.save(baseline)
    except CaptureError as error:
        return _fail("NOT SAVED", error.problems, command)
    except (Exception, KeyboardInterrupt) as error:
        return _fail("NOT SAVED", [(None, _explain(error))], command)
    _write(render_saved(baseline, _choose_style(sys.stdout)), sys.stdout)
    return 0


def _run_after(options: argparse.Namespace) -> int:
    try:
        comparison = _compare(options.pytest)
    except (Exception, KeyboardInterrupt) as error:
        comparison = compare_nothing(_explain(error))
    if options.json:
        text = render_json(comparison)
    else:
        text = render_comparison(comparison, _choose_style(sys.stdout))
    return comparison.report.exit_code if _write(text, sys.stdout) else _FAILURE


def _run_forget(options: argparse.Namespace) -> int:
    try:
        with open_project() as project, open_state(project) as state:
            found = state is not None and state.forget()
    except (Exception, KeyboardInterrupt) as error:
        return _fail("ERROR", [(None, _explain(error))], "diditdrift forget")
    _write(render_forgotten(found, _choose_style(sys.stdout)), sys.stdout)
    return 0


def _read_scope(options: argparse.Namespace) -> Scope:
    """Check the flags that only make sense together, before touching anything."""

    def refuse(message: str) -> NoReturn:
        raise _UsageError(message, "diditdrift before")

    tables, keys = options.csv or [], options.key or []
    if len(tables) > 1 or len(keys) > 1:
        refuse("only one --csv with one --key is supported")
    if len(tables) != len(keys):
        refuse("--csv and --key belong together")
    if not options.keep and not tables and not options.pytest:
        refuse("select at least one check: --keep, --csv with --key, or --pytest")
    if keys and not keys[0].strip():
        refuse("--key needs the name of a column")
    paths = [normalize_path(path) for path in (*options.keep, *tables)]
    if None in paths:
        refuse("paths must be relative and stay below this directory")
    files = tuple(dict.fromkeys(paths[: len(options.keep)]))
    return Scope(files, (paths[-1], keys[0]) if tables else None, options.pytest)


def _compare(may_run_tests: bool) -> Comparison:
    """Compare everything in the baseline, or nothing if that needs another decision first."""
    with open_project() as project, open_state(project) as state:
        baseline = None if state is None else state.load()
        if baseline is None:
            return compare_nothing(GapReason.MISSING_BASELINE)
        if may_run_tests and baseline.suite is None:
            return compare_nothing(GapReason.PYTEST_NOT_IN_BASELINE)
        if baseline.suite is not None and not may_run_tests:
            return compare_nothing(GapReason.PYTEST_REQUIRED)
        with _announce_tests(may_run_tests):
            return compare_with_baseline(project, baseline)


@contextmanager
def _announce_tests(are_running: bool) -> Iterator[None]:
    """Tell a waiting person what is going on. Only a terminal can take that back afterwards."""
    if not are_running or not _is_capable(sys.stderr):
        yield
        return
    _write("  Running the tests ...", sys.stderr)
    try:
        yield
    finally:
        _write("\r\x1b[K", sys.stderr)


def _explain(error: BaseException) -> GapReason:
    """Reduce an error to a reason. For an unexpected one, name its type and our own last line."""
    if isinstance(error, StateError):
        return error.reason
    if isinstance(error, KeyboardInterrupt):
        return GapReason.INTERRUPTED
    if isinstance(error, OSError):  # The reader and the store already reduce their own.
        return GapReason.UNAVAILABLE_DIRECTORY
    place = ""
    trace = error.__traceback__
    while trace is not None:
        directory, name = os.path.split(trace.tb_frame.f_code.co_filename)
        if directory == os.path.dirname(__file__):
            place = f"{name}:{trace.tb_lineno}"
        trace = trace.tb_next
    # Its message stays out, because that could quote a value.
    _write(f"diditdrift {__version__}: {type(error).__name__} at {place}\n", sys.stderr)
    return GapReason.INTERNAL_ERROR


def _fail(label: str, problems: Sequence[tuple[str | None, GapReason]], command: str) -> int:
    _write(render_failure(label, problems, command, _choose_style(sys.stderr)), sys.stderr)
    return _FAILURE


def _choose_style(stream: TextIO | None) -> Style:
    """Use color and Unicode on a capable terminal only, and plain ASCII everywhere else."""
    capable = _is_capable(stream)
    return Style(
        width=min(_measure_width(stream), _MAX_WIDTH),
        color=capable and not os.environ.get("NO_COLOR"),
        unicode=capable and stream.encoding.lower() in ("utf-8", "utf8"),
    )


def _is_capable(stream: TextIO | None) -> bool:
    if stream is None or not stream.isatty():
        return False
    return os.environ.get("TERM", "dumb") not in ("", "dumb")


def _measure_width(stream: TextIO | None) -> int:
    """Prefer COLUMNS, as other programs do. Without a terminal, assume the usual 80."""
    try:
        chosen = int(os.environ.get("COLUMNS", ""))
    except ValueError:  # Not a number, or one with more digits than Python accepts.
        chosen = 0
    if chosen > 0:
        return chosen
    try:
        return os.get_terminal_size(stream.fileno()).columns or Style.width
    except (AttributeError, OSError):
        return Style.width


def _write(text: str, stream: TextIO | None) -> bool:
    """Print a result, and tell whether anyone who wants to read it can do so."""
    if stream is None:  # It was closed on purpose, for instance with >&- in a shell.
        return True
    try:
        stream.write(text)
        stream.flush()
    except OSError as error:
        # Python would write the rest again at exit, and that failure changes the exit code.
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        if isinstance(error, BrokenPipeError):  # The reader has seen enough, like head.
            return True
        if stream is not sys.stderr:
            _write("diditdrift: the output could not be written\n", sys.stderr)
        return False
    return True
