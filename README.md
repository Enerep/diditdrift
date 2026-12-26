# diditdrift

**24 tests passed before. 24 tests passed after. Were they the same 24?**

diditdrift is a proposed local CLI that checks what changed during a coding agent's work. Pick the tests, files or data you want to preserve. Compare them again before you accept the changes.

**Design stage** · [MVP](docs/mvp.md) · [Architecture](docs/architecture.md) · [Research](docs/research.md) · [Benchmark plan](docs/benchmark.md) · [MIT](LICENSE)

> [!NOTE]
> The commands below preview the design. There is no release to install yet.

## The green run that lost an order

Imagine asking an agent to add a shipping column to an orders export. The suite passes. The export still has 120 rows. One original order has been replaced, and a test that used to pass is missing from the run.

This is the proposed terminal experience, using a fictional project.

```text
$ diditdrift before --pytest --csv data/orders.csv --key id
  Saved    24 passing tests  ·  120 rows

$ diditdrift after --pytest

  REGRESSED                          1 broken  ·  1 to review

  Tests      24 passed  →  24 passed
  REVIEW     missing test  ·  previously tests/test_orders.py:18
             1 new passing test

  CSV        120 rows   →  120 rows
  BROKEN     1 original ID missing  ·  1 new ID
             data/orders.csv  ·  removed row 17  ·  added row 64

  Next       Check the ID at row 64 against your source orders.
```

A renamed test could explain the missing result. The export breaks a stricter rule. It must contain exactly the original order IDs.

## What would you like to protect?

| Before the edit | What the comparison would check |
| --- | --- |
| `--keep config/pricing.json` | The file still exists with exactly the same bytes. |
| `--csv data/orders.csv --key id` | The ID set and original values stay the same. Reordering rows and adding columns are fine. |
| `--pytest` | Each previously passing test still runs and passes. Old failures stay visible. |

The plan is to work directly with the files on disk, including uncommitted edits. No account, telemetry, model calls or AI API bill. Only `--pytest` runs project code. Tests and their plugins can write files, access the network or incur costs of their own. See [privacy and trust](SECURITY.md).

A comparison can show that an ID appeared. It cannot tell whether that ID is genuine, who changed it or whether the rest of the project works.

## Help shape the first release

The most useful contribution right now is a small, synthetic example where a green run hides a real change, paired with a harmless edit that looks similar. [Show us both](CONTRIBUTING.md).
