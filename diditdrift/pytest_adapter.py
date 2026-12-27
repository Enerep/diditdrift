"""Run pytest once and pass on what happens, as the child process of `diditdrift --pytest`.

The design comes from docs/architecture.md. Python runs this file by its path in the environment
of the project, so it uses nothing else of diditdrift. It judges nothing: every event is one JSON
array on a pipe of its own, and the parent decides what they add up to. Test IDs and settings
leave this process as digests. Logs, tracebacks and parameter values never do.
"""

import os
import platform
import signal
import sys
import warnings

# A test may replace functions of a module for as long as it runs. These names keep the originals.
from hashlib import sha256
from importlib.util import find_spec
from json import dumps

# Options that leave out tests, even if none happens to match yet.
_FILTERS = ("keyword", "markexpr", "deselect", "lf", "stepwise")
_RERUN_OPTIONS = ("force_reruns", "reruns")  # pytest-retry marks its tests instead.
_VARIABLES = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD")


class _Reporter:
    """A pytest plugin that watches a session and changes nothing about it."""

    def __init__(self, events) -> None:
        self._events = events
        self._directory = os.getcwd()
        self._collected = set()

    def send(self, *event) -> None:
        self._events.write(dumps(event) + "\n")
        self._events.flush()

    def pytest_sessionstart(self, session) -> None:
        config = session.config
        with warnings.catch_warnings():
            # pytest 9 prefers a question for each name, but any setting can matter.
            warnings.simplefilter("ignore")
            settings = dict(config.inicfg)
        settings = [settings, {name: os.environ.get(name, "") for name in _VARIABLES}]
        self.send(
            "configured",
            _digest(os.path.relpath(config.rootpath, self._directory)),
            f"{sys.implementation.name} {platform.python_version()}",
            sys.modules["pytest"].__version__,
            _digest(dumps(settings, sort_keys=True, default=repr)),
        )
        if config.pluginmanager.hasplugin("dsession"):  # pytest-xdist with at least one worker.
            self.send("refused", "unsupported_run")

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            self.send("refused", "collection_error")

    def pytest_itemcollected(self, item) -> None:
        self._collected.add(item.nodeid)

    def pytest_collection_finish(self, session) -> None:
        config, items = session.config, session.items
        filtered = any(config.getoption(name, None) for name in _FILTERS)
        if filtered or not self._collected <= {item.nodeid for item in items}:
            self.send("refused", "filtered_run")
        if _may_rerun(config, items):
            self.send("refused", "unsupported_run")
        for item in items:
            self.send("test", _digest(item.nodeid), *self._locate(item))

    def pytest_runtest_logreport(self, report) -> None:
        # A subtest is one more report about the same test. The type is not in every pytest.
        is_subtest = type(report).__name__.lower() == "subtestreport"
        phase = "subtest" if is_subtest else report.when
        expected = hasattr(report, "wasxfail")
        self.send("phase", _digest(report.nodeid), phase, report.outcome, expected)

    def _locate(self, item) -> tuple[str, int]:
        """Find the function of a test, or else the nearest class or file in the project.

        A test can come from an installed package, whose place says nothing about the project.
        """
        for node in reversed(item.listchain()):
            if hasattr(node, "reportinfo"):
                path, line, _ = node.reportinfo()
                place = os.path.relpath(path, self._directory) if os.path.isfile(path) else ".."
                if place.split(os.sep)[0] != "..":
                    return place, max(line or 0, 0) + 1
        return os.path.basename(item.path), 1


def _may_rerun(config, items) -> bool:
    """Tell whether a failed test would run again, while there is still time to turn that off."""
    is_active = config.pluginmanager.hasplugin
    if is_active("flaky"):  # It does not report what it runs again.
        return True
    if not is_active("rerunfailures") and not is_active("pytest-retry"):
        return False
    chosen = any(_read_option(config, name) for name in _RERUN_OPTIONS)
    return chosen or any(item.get_closest_marker("flaky") for item in items)


def _read_option(config, name) -> bool:
    """Tell whether an option of a plugin is on. A flag takes precedence over a setting."""
    value = config.getoption(name, None)
    if value is None:
        try:
            value = config.getini(name)
        except (KeyError, ValueError):  # This plugin has no such setting.
            return False
    # Without a value, there can be nothing, an empty text or, in pytest 7, an empty list.
    return bool(value) and str(value) != "0"


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def main() -> int:
    channel = int(sys.argv[1])
    os.set_inheritable(channel, False)  # A program that a test starts must not hold it open.
    # The parent ends a session with this signal, which a shell can have ignored for both of them.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    with open(channel, "w", encoding="ascii") as events:
        reporter = _Reporter(events)
        try:
            import pytest
        except ImportError:
            reporter.send("refused", "pytest_unavailable")
            return 1
        # From here on this looks like `python -m pytest`. Otherwise multiprocessing would import
        # this file again in each new process, and find modules of the project instead of these.
        main_module = sys.modules["__main__"]
        main_module.__spec__ = find_spec("pytest.__main__")
        sys.argv[:] = [main_module.__spec__.origin]
        sys.path.insert(0, os.getcwd())
        # The last flag wins, so a failure never ends the session early.
        exit_code = int(pytest.main(["--maxfail=0"], plugins=[reporter]))
        reporter.send("finished", exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
