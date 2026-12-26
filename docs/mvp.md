# The first useful comparison

[Home](../README.md) · [Research](research.md) · [Architecture](architecture.md) · [Benchmark plan](benchmark.md)

**Proposed v0.1.** A developer asks an agent to extend a Python export. Before accepting the patch, they want to know whether passing tests still pass and the original records survived. A useful report points to the first thing to inspect, even when the totals are unchanged.

## Three commands

Run these from the same project directory. Each example assumes a fresh baseline.

| Goal | Capture | Compare |
| --- | --- | --- |
| Freeze a file in any project | `diditdrift before --keep config/pricing.json` | `diditdrift after` |
| Preserve a table | `diditdrift before --csv data/orders.csv --key id` | `diditdrift after` |
| Track test outcomes | `diditdrift before --pytest` | `diditdrift after --pytest` |

Combine checks in one `before` call as in the [demo](../README.md#the-green-run-that-lost-an-order). Require at least one check. Allow repeated `--keep` paths and one keyed CSV. Check the current disk contents, including uncommitted work. Git history and the staging area are outside this comparison.

- **`before`** records one local baseline for this directory. Show counts, existing failures and scope. Refuse to overwrite an existing baseline.
- **`after`** reuses that scope without advancing it. Run it again after a fix. Require `--pytest` on both invocations to authorize executing the suite. A mismatch stops the command before any test runs.
- **`forget`** removes only this directory's saved baseline and its comparison key. An absent baseline is a harmless no-op. Start a new comparison with `before`.

## A decision you can inspect

Evaluate the rows from the top down. Retain findings from independent checks even if a higher-priority condition determines the exit code.

| Result | Exit | What the developer should do |
| --- | ---: | --- |
| **INCOMPLETE** | 2 | Resolve a missing, invalid or incomparable observation, then retry. Never infer a result for the affected check. |
| **REGRESSED** | 1 | Inspect a previously passing test that failed, or a file or data rule that was violated. |
| **REVIEW** | 3 | Explain a lost test result or a new failure without a previous pass. |
| **STABLE** | 0 | No regression or review item was found in the selected checks. Read the existing failures and scope before accepting the edit. |

Only `after` returns a comparison verdict. Successful capture and removal return 0. Usage, storage and capture failures return 2. A completed test suite with existing failures can still be a useful baseline.

### Tests

Match by the full pytest node ID within the same run configuration. Parameter cases count separately. If either run is incomplete, empty, contains duplicate IDs or has incompatible settings, return a test evidence gap and suppress all test transitions. Otherwise compare individual outcomes.

| Before | After | Finding |
| --- | --- | --- |
| Pass | Failure or test error | **Broken** — observed regression, cause unknown |
| Pass | Skipped, expected failure or unexpected pass under an xfail marker | **Review** — outcome changed |
| Any recorded test | Missing from a complete comparable run | **Review** — old ID absent, possibly renamed |
| New, skipped or expected failure | Failure or test error | **Review** — failing now, no previous pass |
| Failure or test error | Skipped or expected failure | **Review** — previous failure has a different status |
| Failure or test error | Failure or test error | Context — still failing |
| Any other non-pass | Ordinary pass | Context — now passing |
| New | Ordinary pass | Context — added |
| Other | Same outcome | Context — unchanged |

Treat any remaining changed or new non-pass outcome as **Review**. A new pass cannot cancel a lost one. A single failed run may be flaky. Show the observed transition and suggest rerunning `after --pytest` against the same baseline. Never silently retry until green.

A matching ID says nothing about whether an assertion was weakened. Use `--keep` on a test file that must stay byte-identical.

### Files and records

- **Keep** means byte equality at a specified regular-file path. A confirmed missing file or changed content breaks the rule. A permission error or unsafe path leaves it incomplete.
- **CSV** means one row per nonempty key and exact text equality for all original columns. A missing or added ID, missing non-key column, modified original value or confirmed file deletion breaks the rule. Group all violations for one table into one finding with separate counts. A changed key appears as one removal and one addition.
- Adding columns, reordering columns or rows, and equivalent CSV quoting are fine. A new column's values are outside the promise. `001` and `1` are distinct. Invalid text, duplicate keys, an absent key header or ambiguous parsing leave the comparison incomplete.

For example, start with the synthetic records below.

```csv
id,total
A,12.00
B,17.00
```

| After the edit | Result for this table |
| --- | --- |
| B comes first and both orders gained a shipping column | Stable |
| B becomes C and both totals are unchanged | Regressed, one removed and one added |
| B's total becomes `17` | Regressed, one changed record |
| Both rows use A | Incomplete, ambiguous key |

## Terminal and automation

Lead with the decision, then the change, its location and one useful next action. Display both old and new totals. In a narrow terminal, wrap findings and keep the verdict visible. Show the baseline location for something that disappeared. Data row numbers start at 1 after the header and count logical records.

```text
  INCOMPLETE   Test collection stopped
               1 protected file changed
               Resolve the collection error and rerun after --pytest.
```

Use restrained color only on a capable terminal. Keep every status in words. Honor [NO_COLOR](https://no-color.org/) and use plain ASCII for pipes and limited terminals. No spinner in logs. Escape untrusted control characters. `after --json` returns the same decision and exit code as the terminal with one redacted object on stdout. See the [report contract](architecture.md#one-report-two-views).

## Release gate

Require every [fixture family](benchmark.md#first-test-the-detector) to pass locally on macOS and Linux. Include the combined demo, a no-change control, incomplete plus broken checks, a second comparison against the same baseline, private-state cleanup and output tests at narrow widths. Record failure modes before making accuracy claims.

Defer other runners, JSON data matching, anomaly scores, test replay, automated rollback, agent hooks, dashboards and rankings. Revisit scope after the [maintainer exercise](research.md#the-bet).
