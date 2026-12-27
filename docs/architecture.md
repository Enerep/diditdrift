# Architecture

[Home](../README.md) · [Behavior and exit codes](mvp.md) · [Privacy](../SECURITY.md)

Use **Python 3.11+** for the first macOS and Linux version. The standard library covers the CLI, CSV parsing, local state and unit tests. A small adapter can read structured pytest events without guessing from colored text. Keep pytest optional and use the project's already-installed version. The package has no other dependency. It adds one command, and `python -m diditdrift` does the same.

## One path from observation to decision

```text
  before    explicit scope  →  collect  →  validate  →  save baseline
                                                            │
  after     saved scope     →  collect  →  validate         │
                                               │            │
                                               └─ compare ──┘
                                                     │
                                                 one report
                                                /          \
                                           terminal        JSON
```

| Part | Responsibility | Boundary |
| --- | --- | --- |
| CLI | Parse flags, resolve the current directory, authorize execution and set the exit code. | No commands or policy loaded from the repository. |
| Store | Lock one directory's state, validate its version, save once, read or forget. | Never refresh the baseline during comparison. |
| Collectors | Produce observations for one file, a table or a test session. | Supply an explicit reason when evidence is incomplete. |
| Comparator | Join identities, apply the [decision table](mvp.md#a-decision-you-can-inspect) and sort findings. | Pure function of two observations and the frozen scope. No I/O, clocks or model calls. |
| Renderers | Format the report for a person or a script. | No independent verdict logic. |

## Local state

Give each project a private directory in the user's local application state, outside the project. Derive its opaque name from the canonical working directory. Bind the baseline to that directory's filesystem identity so a replacement checkout at the same path cannot silently inherit it. Run `forget` before moving the project, then capture a fresh baseline.

Save a versioned manifest containing the selected checks, relative paths, compatibility metadata and normalized observations. Create a fresh random comparison key for each baseline. Use [standard HMAC-SHA-256](https://docs.python.org/3/library/hmac.html) for fingerprints with separate labels for file bytes, headers, row keys, rows, test IDs and pytest settings. Encode variable-length fields unambiguously. Keep the key in private local state and out of reports and test processes. This minimizes retained content. Anyone who can read both the key and manifest can check guesses about values.

Use owner-only permissions, an exclusive per-project lock and atomic publication of a validated baseline. Refuse symlinks in state paths. Reject corrupt, oversized, partial or unknown-version state. An interrupted capture must leave no usable partial baseline. A failed comparison leaves the original intact. See [security boundaries](../SECURITY.md).

- **Place.** `~/Library/Application Support/diditdrift` on macOS and `~/.local/state/diditdrift` on Linux. An absolute `XDG_STATE_HOME` replaces the parent directory on both. Links are only accepted on the way to this parent. Refuse a project that contains the state, such as a home directory.
- **Identity.** The inode number and the creation time of the working directory. A replacement can get the same number but is created later. The device number is left out, because it can change when a disk is mounted again. Where a file system keeps no creation time, only the number is compared.
- **Format.** One file of up to 64 MiB holds the whole baseline and its key. Its first line states the format version and a checksum against accidental damage. The rest is JSON in a single accepted form.
- **Lock.** A second command for the same project fails at once instead of waiting. A crash releases the lock. Without a baseline, the project's directory is removed again.

## Collection rules

Read every file and table from its first byte. The rest of a partly read stream can look complete. If a stream cannot show that it is at its start, as with a pipe, leave it unread and report `unverified_start`.

### Ordinary files

Limit reads to user-selected relative regular files below the working directory. Reject absolute paths, parent traversal, symlink components and special files. Open relative to a trusted directory handle, checking each component without following links. Stream bytes and check file identity and metadata for changes during the read. Distinguish a confirmed absence from a failed read. A missing input during capture invalidates the baseline.

The size of a kept file is not limited. A read ends at the size that the file had at its start, so one that keeps growing is incomplete instead of endless. Linux gives two changes within one tick of its clock the same time, so a file that has only just changed is read 20 ms later.

### Keyed CSV

Use the [standard CSV reader](https://docs.python.org/3/library/csv.html) with strict parsing, comma delimiter, double quotes, UTF-8, preserved embedded newlines and no type inference. Require distinct nonempty headers, an exact key header, rectangular rows and distinct nonempty keys. Reject malformed data and stop at documented size limits. Never silently sample.

A table may have up to 100 MiB, 250,000 records, 10,000 columns and 131,072 characters in one field, which is the limit of the CSV reader. At these limits a capture takes seconds and a few hundred megabytes of memory. Beyond any of them the table is incomplete, with a reason of its own.

Ignore one leading UTF-8 byte order mark, because equivalent exports may differ in it. Any other U+FEFF stays part of the text. Ordinary files still compare every byte, including a mark.

1. Save fingerprints of the original headers in order and mark the key column. For each record, keep its key fingerprint, its original logical row number and one fingerprint of the tuple of original field values.
2. At comparison, match headers by fingerprint. Reorder the current fields to the original projection before fingerprinting. Exclude newly added columns. Missing original non-key headers break the schema rule. Suppress value comparisons that need those headers.
3. Compare key sets, then row fingerprints for common keys. Report removed, added and changed counts separately. Keep original row locations for removals and current locations for additions or changes. Never infer which added record replaced which removed record.

Each observation costs one pass over the file and memory proportional to the record count. A header-only file is a valid empty table. Missing key headers or duplicate keys make the whole table incomparable.

### Optional pytest adapter

Run a fixed adapter in a fresh subprocess only with explicit `--pytest`. Use an argument vector, a trusted interpreter, no shell or downloads, a timeout and a bounded, dedicated event pipe. Keep the local comparison key in the parent. The child can still access anything available to the same OS user. [pytest loads project plugins](https://docs.pytest.org/en/stable/how-to/writing_plugins.html), so this is a trust decision.

- Observe collection, [setup, call and teardown reports](https://docs.pytest.org/en/stable/reference/reference.html#pytest.hookspec.pytest_runtest_logreport) and session finish. Keep the full [node ID](https://docs.pytest.org/en/stable/reference/customize.html#initialization-determining-rootdir-and-configfile) only long enough to fingerprint it. Record its relative source location for the terminal. Discard logs, tracebacks and parameter text.
- Normalize each test to ordinary pass, failure/error, skip, expected failure or unexpected pass. A failing teardown overrides a passing call. Treat strict XPASS failures as failures. Reject contradictory, duplicated or missing events. First support serial, full runs without rerun plugins, filters or fail-fast.
- Require matching root, interpreter and pytest versions, effective pytest settings and adapter version. Fingerprint settings without retaining values. These checks cannot prove identical dependencies or fixtures. Reject collection errors, an empty selection, premature stops or missing final events. Only accept [pytest exits 0 and 1](https://docs.pytest.org/en/stable/reference/exit-codes.html) consistent with the events.
- Read protected inputs before and after the subprocess. If they change during execution, flag the affected observation as incomplete. Never attribute a write to the agent from timing alone.

These choices fill in the rest.

- **Interpreter.** The Python that runs diditdrift also runs the tests, so install diditdrift in their environment. A session behaves like `python -m pytest` in the working directory. It loads pytest itself before anything from the project, and it has no terminal and no standard input.
- **Bytecode.** Python trusts a [cached `.pyc` file](https://docs.python.org/3/reference/import.html#cached-bytecode-invalidation) while the size and the whole second of its source still match, and some kinds it never checks. An edit can keep both. So each session gets an empty, owner-only cache folder through `PYTHONPYCACHEPREFIX`, in place of any that you have set. It also covers the test files that pytest rewrites and every Python that a test starts with the same environment. Existing cache files are neither read nor changed. In return, a session compiles everything it imports, including pytest and the standard library. That took 0.3 to 0.7 seconds in a measurement on one Mac. A test that expects `__pycache__` next to its source fails.
- **Scope.** What the project selects, such as `testpaths` or a path in `addopts`, is its full suite. A further filter (`-k`, `-m`, `--deselect`, `--lf`, `--sw`) or a hook that drops a collected test gives `filtered_run`, even if no test happens to be left out yet. `-x` has no effect. A plugin that skips whole files without collecting them cannot be noticed, so check the number of tests in a new baseline.
- **Repeats and workers.** Active pytest-xdist workers and anything that could run a failed test again give `unsupported_run`, already for a baseline whose tests all pass. After an edit it would be too late to choose another setup. `PYTEST_ADDOPTS` can turn them off, for instance with `-n0`, `--reruns 0` or `-p no:flaky`. Use the same value for both commands.
- **Settings.** Every value in pytest's configuration and the variables `PYTEST_ADDOPTS`, `PYTEST_PLUGINS` and `PYTEST_DISABLE_PLUGIN_AUTOLOAD` must match. This also refuses harmless differences, such as one more registered marker.
- **Outcomes.** The heaviest result of any phase or subtest describes a test, in the order pass, unexpected pass, skip, expected failure, failure. An exit code that contradicts the outcomes, as from a coverage threshold, gives `conflicting_results`. With pytest-cov, `--no-cov` in `PYTEST_ADDOPTS` turns that threshold off.
- **Limits.** A session may take 30 minutes and have 250,000 tests, and one event may have 64 KiB. Beyond any of them the run is incomplete.
- **Cleanup.** When a session ends for any reason, every process in its group is killed. If it is still running, it gets an interrupt first and up to 5 seconds for its fixtures. A process that has detached itself can survive.

## One report, two views

The internal report contains scope, counts, findings, evidence gaps and relative locations. Each finding carries a stable rule name and severity. The terminal shows locations. JSON substitutes per-comparison aliases for paths and test names. Number checks in capture order. Order findings by severity, check order and original location, with new items in current order. Never sort by randomized fingerprints.

This is `after --json` for the two-row replacement in the [MVP](mvp.md#files-and-records), on fewer lines than the real output.

```json
{
  "schema_version": 1,
  "verdict": "regressed",
  "exit_code": 1,
  "checks": [
    {"id": "csv-1", "kind": "csv", "before_rows": 2, "after_rows": 2}
  ],
  "findings": [
    {"check": "csv-1", "rule": "csv.records", "severity": "broken",
     "removed": 1, "added": 1, "changed": 0}
  ],
  "gaps": []
}
```

| Field | Content |
| --- | --- |
| `verdict`, `exit_code` | The decision in the [MVP](mvp.md#a-decision-you-can-inspect), in lowercase, and its code. |
| `checks` | One entry per selected check, with an alias and its kind. Tests add `before_tests` and `after_tests`, which count every outcome. Tables add `before_rows` and `after_rows`. The second one is null without a usable observation. |
| `findings` | Everything broken or to review, with its check, rule and severity. A test has an alias such as `test-1` and its outcome `before` and `after`, or null where it is absent. A table counts `removed`, `added` and `changed` records. If original columns are gone, it adds `missing_columns`, and `changed` is null because those values are unknown. |
| `gaps` | What could not be compared, with its check, the `side` of the unusable observation and the reason. Check and side are null if this concerns the whole comparison. |

| Kind | Rules |
| --- | --- |
| `pytest` | `test.regressed`, `test.missing`, `test.outcome_changed`, `test.failing_without_previous_pass`, `test.failure_status_changed`, `test.added_non_pass` |
| `file` | `file.changed`, `file.missing` |
| `csv` | `csv.records`, `csv.schema`, `csv.missing` |

Results that need no attention, such as an old failure, only show in the counts. Reasons are bounded codes such as `collection_error`, all listed in [`GapReason`](../diditdrift/comparator.py). For a missing baseline or a usage error, return an empty `checks` array and a report-level gap. Keep ANSI, timestamps, raw values, system error strings and child output out of JSON. Identical normalized inputs must give identical output. Bump the schema version when changing semantics or removing fields.

The exit code survives a reader that closes the pipe early, as `head` does. If the report cannot be written at all, for instance to a full disk, the exit code is 2. After an unexpected error the comparison is incomplete, and stderr names the type of the error and a line of diditdrift but never its message.

## Build in reviewable steps

All five steps are implemented. The [release gate](mvp.md#release-gate) lists the checks and the platforms they passed on.

1. **M1 · Test comparison.** Pure in-memory test outcomes, comparability flags, findings and verdict precedence. Exercise synthetic cases with the standard library. No live runner.
2. **M2 · Data comparison.** Add file and keyed CSV observations, projections and privacy checks. Verify the equal-count replacement and harmless reorder.
3. **M3 · Local CLI.** Connect the store, file collectors and both renderers. Test interrupted writes, permissions, paths, concurrent use and cleanup. Ship no placeholder flags.
4. **M4 · Live tests.** Add the opt-in pytest adapter, cross-check the combined demo, test on both target platforms and validate the [release gate](mvp.md#release-gate).
5. **M5 · Release candidate.** Package the command, use the wheel in clean environments with and without pytest, and run every check on both platforms.
