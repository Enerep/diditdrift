# diditdrift

**24 tests passed before. 24 tests passed after. Were they the same 24?**

diditdrift is a local CLI that checks what changed during a coding agent's work. Pick the tests, files or data you want to preserve. Compare them again before you accept the changes.

**Release candidate** · [Examples](docs/examples.md) · [MVP](docs/mvp.md) · [Architecture](docs/architecture.md) · [Research](docs/research.md) · [Benchmark plan](docs/benchmark.md) · [MIT](LICENSE)

> [!NOTE]
> The v0.1.0 release candidate passed the [local checks](docs/mvp.md#release-gate) on macOS and in a Linux container. Until the first package is published, [install it from a checkout](#install-it-from-a-checkout).

## The green run that lost an order

Imagine asking an agent to add a shipping column to an orders export. The suite passes. The export still has 120 rows. One original order has been replaced, and a test that used to pass is missing from the run.

This is what a terminal shows for a fictional project like that.

```text
$ diditdrift before --pytest --csv data/orders.csv --key id
  Saved    24 passing tests  ·  120 rows
  Scope    all tests  ·  data/orders.csv
  Next     Make the edit, then run diditdrift after --pytest.

$ diditdrift after --pytest

  REGRESSED                          1 broken  ·  1 to review

  Tests      24 passed  →  24 passed
  REVIEW     missing test  ·  previously tests/test_orders.py:18
             1 new passing test

  CSV        120 rows   →  120 rows
  BROKEN     1 original ID missing  ·  1 new ID
             data/orders.csv  ·  removed row 17  ·  added row 64

  Next       Check the ID at row 64 against your source data.
```

A renamed test could explain the missing result. The export breaks a stricter rule. It must contain exactly the original order IDs.

> **10,000 orders. $500,000 in sales. All five tests pass.**
>
> In the [synthetic checkout demo](docs/examples.md), two orders disappear, two totals trade places and a 30-day refund window becomes 365 days. [Run it yourself](docs/examples.md#run-the-demo) to see what happens when the missing test comes back.

## What would you like to protect?

| Before the edit | What the comparison checks |
| --- | --- |
| `--keep config/pricing.json` | The file still exists with exactly the same bytes. |
| `--csv data/orders.csv --key id` | The ID set and original values stay the same. Reordering rows and adding columns are fine. |
| `--pytest` | Each previously passing test still runs and passes. Old failures stay visible. |

It works directly with the files on disk, including uncommitted edits. No account, telemetry, model calls or AI API bill. Only `--pytest` runs project code. Tests and their plugins can write files, access the network or incur costs of their own. See [privacy and trust](SECURITY.md).

A comparison can show that an ID appeared. It cannot tell whether that ID is genuine, who changed it or whether the rest of the project works.

### A Next.js redesign

The homepage can change. The login code, database schema, dependency lockfile and logo should stay exactly as they are. From the project root, choose the paths that exist in your app.

```bash
diditdrift before \
  --keep src/auth.ts \
  --keep prisma/schema.prisma \
  --keep package-lock.json \
  --keep public/logo.png
```

After the redesign, run `diditdrift after`. A changed or missing logo breaks the rule just as a changed TypeScript file would. This checks the selected files byte for byte without running Next.js or a test suite.

## Install it from a checkout

You need Python 3.11 or newer on macOS or Linux. Clone this repository next to your project. Then, in your project, install the clone into the virtual environment that runs your tests.

```bash
source .venv/bin/activate
python -m pip install ../diditdrift
diditdrift --version
```

Tests run with the same Python as diditdrift, so it belongs in their environment. It has been tried with pytest 7.4, 8.4 and 9.2. Files and tables need no pytest and work from any environment. pip fetches setuptools to build the package. diditdrift itself has no dependencies and makes no network connection.

**Upgrading from an earlier checkout?** A pytest baseline saved before the bytecode fix gives `INCOMPLETE` even with the same settings. Preserve your edits and return to the original project state before running `diditdrift forget` and repeating your original `before` command. Baselines without pytest still work.

## Everyday use

Run every command from the same project directory.

1. **`diditdrift before`** saves one private baseline. Combine the checks above as you like, with one `--csv` and any number of `--keep`. An existing baseline is never replaced.
2. Let the agent work, or make the edit yourself.
3. **`diditdrift after`** compares. Repeat it after every fix, always against the same baseline. If the baseline has tests, say `--pytest` again to allow another run.
4. **`diditdrift forget`** removes the baseline once you have accepted the edit.

| Result | Exit code | What it means |
| --- | ---: | --- |
| STABLE | 0 | Nothing is broken and nothing needs a review in the selected checks. |
| REGRESSED | 1 | A test that passed now fails, or a file or a table is no longer what you asked to keep. |
| INCOMPLETE | 2 | Something could not be compared, so there is no clean answer. Usage and storage errors end with 2 as well. |
| REVIEW | 3 | No clear regression, but a test disappeared, changed to another kind of result or fails without having passed before. |

For scripts, `diditdrift after --json` prints the same decision as one object. It has aliases such as `file-1` in place of paths and test names. This is the whole output for one changed file.

```json
{
  "schema_version": 1,
  "verdict": "regressed",
  "exit_code": 1,
  "checks": [
    {
      "id": "file-1",
      "kind": "file"
    }
  ],
  "findings": [
    {
      "check": "file-1",
      "rule": "file.changed",
      "severity": "broken"
    }
  ],
  "gaps": []
}
```

The [report contract](docs/architecture.md#one-report-two-views) describes every field.

## What it leaves behind

The baseline is outside of your project, in `~/Library/Application Support/diditdrift` on macOS or `~/.local/state/diditdrift` on Linux. Only your user account can read it. It holds paths, positions and keyed fingerprints [but no content](SECURITY.md#what-stays-on-the-machine). `forget` removes it together with its key. Do that before you move or delete a project. Otherwise its baseline stays until you delete that folder yourself, which forgets every project.

With `--pytest`, your tests leave their usual traces in the project, such as `.pytest_cache`. Python's bytecode is the exception. Each session compiles the current source again, in a private temporary folder that is removed at the end. Your own cache files stay as they are. This makes a session start a little later, about half a second in a measurement with pytest alone and more with every package that your tests import.

## Limits

- A table can have up to 100 MiB, 250,000 records and 10,000 columns. A kept file can have any size.
- A test session can take 30 minutes and have 250,000 tests. Parallel runs, reruns and filters such as `-k` are refused, because their results would not be comparable.
- Each comparison runs the tests once. A flaky test can look broken, or stable.
- A test that asserts less than before still counts as the same test. Use `--keep` for test files that must not change.

Beyond a limit the result is INCOMPLETE, never a guess. The [known failure modes](docs/mvp.md#known-failure-modes) have the details.

## Help shape the first release

The most useful contribution right now is a small, synthetic example where a green run hides a real change, paired with a harmless edit that looks similar. [Show us both](CONTRIBUTING.md).
