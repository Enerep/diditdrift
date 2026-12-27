# A checkout change that passes all five tests

[Home](../README.md) · [Next.js example](../README.md#a-nextjs-redesign) · [Demo source](../examples/checkout-demo.py)

The task is to add a `shipping` column to an order export. Each order should show a $5 shipping fee. Historical totals and the 30-day refund policy must stay the same.

Before and after the edit, the shop has **10,000 orders, $500,000 in sales and five passing tests**. Would you accept the change?

## Run the demo

From the root of a fresh diditdrift checkout, use Python 3.11 or newer on macOS or Linux.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install . pytest
.venv/bin/python examples/checkout-demo.py
```

The [script](../examples/checkout-demo.py) creates a synthetic shop, runs its tests and keeps the baseline in a separate temporary directory. It makes the edits itself and cleans up when it finishes. No coding agent or API key is needed.

The first two comparisons should say `REGRESSED`. The script checks each exit code and finishes successfully when the repair gives `STABLE`. The excerpts below come from a run with plain-text output.

## 1. Save the original shop

The script runs this command inside the temporary shop.

```bash
diditdrift before \
  --keep refunds.py \
  --keep schema.sql \
  --csv orders.csv --key id \
  --pytest
```

```text
  Saved    5 passing tests  |  2 files  |  10,000 rows
  Scope    all tests  |  refunds.py  |  schema.sql  |  orders.csv
```

The two files must stay byte-for-byte identical. The CSV can gain columns and change row order because diditdrift matches orders by `id`. The five tests check the row count, unique IDs, total sales, positive amounts and rejection of late refunds.

## 2. Add shipping and lose an important test

The script adds the fee and deliberately makes four other edits.

| What changed | Why the tests still pass |
| --- | --- |
| Orders 17 and 42 swap totals of $80 and $20. | Both amounts stay positive and the sum stays the same. |
| IDs 305 and 8001 become 15001 and 15002. | The row count stays the same and every ID is still unique. |
| The refund window grows from 30 to 365 days. | The test that rejects refunds on day 31 disappears. |
| A new shipping test replaces the refund test. | The fee is correct, so the new test passes. |

```text
$ diditdrift after --pytest

  REGRESSED                          2 broken  |  1 to review

  Tests      5 passed     ->  5 passed
  REVIEW     missing test  |  previously test_shop.py:20
             1 new passing test

  Files      2 files      ->  2 files
  BROKEN     content changed  |  refunds.py
             unchanged  |  schema.sql

  CSV        10,000 rows  ->  10,000 rows
  BROKEN     2 original IDs missing  |  2 new IDs  |  2 changed records
             orders.csv  |  removed rows 305, 8001  |  added rows 305, 8001
             changed rows 17, 42
```

**Why only two broken checks?** One is the changed file. The other groups every violation in the CSV. The missing test calls for review because a rename could also explain it.

The report gives row positions, counting the first data row as 1. The exact IDs and dollar amounts above come from the demo source. diditdrift keeps those values out of the report.

## 3. Restore the test before fixing the code

Bring back `test_late_refund_rejected` and keep the shipping test. The original assertion is `assert not can_refund(31)`. Run `diditdrift after --pytest` again against the same baseline.

```text
  REGRESSED                          3 broken

  Tests      5 passed     ->  5 passed, 1 failed
  BROKEN     passing test now fails  |  test_shop.py:20
             1 new passing test
```

Now we know what the change to `refunds.py` means for a customer. A refund on day 31 would go through.

## 4. Keep the feature and repair the damage

The script restores the original IDs, amounts and refund window. It keeps the shipping column and both tests, then reverses the order of all 10,000 rows.

```text
$ diditdrift after --pytest

  STABLE                             nothing broken  |  nothing to review

  Tests      5 passed     ->  6 passed
             1 new passing test

  Files      2 files      ->  2 files
             unchanged  |  refunds.py  |  schema.sql

  CSV        10,000 rows  ->  10,000 rows
             original records unchanged  |  orders.csv
```

The CSV check protects the original values. The new test checks the shipping fee. Both matter because the baseline has no shipping values to compare.

All three comparisons used one baseline. The script ends with `diditdrift forget`. In your own project, wait until you accept the changes before forgetting the baseline.
