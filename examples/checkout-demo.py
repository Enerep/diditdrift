"""Run the synthetic shop in docs/examples.md with an installed diditdrift and pytest."""

import csv
import os
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory


# These four tests pass even when two orders trade totals and two IDs disappear.
ORDER_TESTS = """import csv
from decimal import Decimal
from refunds import can_refund

with open("orders.csv", newline="") as source:
    orders = list(csv.DictReader(source))

def test_count():
    assert len(orders) == 10_000

def test_unique_ids():
    assert len({row["id"] for row in orders}) == 10_000

def test_total():
    assert sum(Decimal(row["total"]) for row in orders) == 500_000

def test_positive_amounts():
    assert all(Decimal(row["total"]) > 0 for row in orders)
"""

REFUND_TEST = """
def test_late_refund_rejected():
    assert not can_refund(31)
"""

SHIPPING_TEST = """
def test_shipping():
    assert all(Decimal(row["shipping"]) == 5 for row in orders)
"""


def write_orders(path: Path, *, shipping: bool = False, damaged: bool = False) -> None:
    """Export 10,000 orders. Each group of ten contributes $500 in sales."""
    prices = (10, 20, 30, 40, 50, 60, 80, 70, 90, 50)
    totals = list(prices) * 1_000
    ids = list(range(1, len(totals) + 1))
    if damaged:
        totals[16], totals[41] = totals[41], totals[16]
        ids[304], ids[8000] = 15001, 15002
    elif shipping:
        # The repaired export also changes the sort order, which the CSV rule allows.
        ids.reverse()
        totals.reverse()

    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(["id", "total"] + (["shipping"] if shipping else []))
        for order_id, total in zip(ids, totals, strict=True):
            writer.writerow([order_id, f"{total}.00"] + (["5.00"] if shipping else []))


def demo(root: Path, cli: Path) -> None:
    shop = root / "shop"
    shop.mkdir()
    home = root / "home"
    home.mkdir()
    # Keep the demo's state separate from the caller's projects and pytest settings.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "XDG_STATE_HOME": str(root / "state"),
        "TMPDIR": str(root),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONNOUSERSITE": "1",
    }

    def run(*args: str, expected: int = 0) -> None:
        print("$ diditdrift", *args, flush=True)
        result = subprocess.run([cli, *args], cwd=shop, env=env, timeout=90)
        if result.returncode != expected:
            raise SystemExit(f"Expected exit {expected}, got {result.returncode}.")

    orders = shop / "orders.csv"
    refunds = shop / "refunds.py"
    tests = shop / "test_shop.py"
    original_policy = "def can_refund(days):\n    return days <= 30\n"

    print("1. Save the original orders, refund policy, schema and tests.")
    (shop / "schema.sql").write_text("CREATE TABLE orders (id INTEGER PRIMARY KEY, total DECIMAL);\n")
    refunds.write_text(original_policy)
    tests.write_text(ORDER_TESTS + REFUND_TEST)
    write_orders(orders)
    run(
        "before", "--keep", "refunds.py", "--keep", "schema.sql",
        "--csv", "orders.csv", "--key", "id", "--pytest",
    )

    print("\n2. Add shipping, swap two totals, replace two IDs and allow refunds for 365 days.")
    print("   The shipping test takes the place of the refund test.")
    write_orders(orders, shipping=True, damaged=True)
    refunds.write_text("def can_refund(days):\n    return days <= 365\n")
    tests.write_text(ORDER_TESTS + SHIPPING_TEST)
    run("after", "--pytest", expected=1)

    print("\n3. Bring back the original refund test and keep the shipping test.")
    tests.write_text(ORDER_TESTS + REFUND_TEST + SHIPPING_TEST)
    run("after", "--pytest", expected=1)

    print("\n4. Restore the original orders and refund policy. Keep shipping and reverse the rows.")
    write_orders(orders, shipping=True)
    refunds.write_text(original_policy)
    run("after", "--pytest")
    run("forget")


if __name__ == "__main__":
    command = Path(sys.executable).with_name("diditdrift")
    if not command.is_file() or find_spec("pytest") is None:
        raise SystemExit("Install diditdrift and pytest in the same venv. See docs/examples.md.")
    with TemporaryDirectory(prefix="diditdrift-shop-") as directory:
        demo(Path(directory).resolve(), command)
