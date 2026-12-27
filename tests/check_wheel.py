"""Build the wheel and use it like a new user would, outside of this checkout (M5).

The regular tests leave this out, because pip has to find setuptools and pytest for it. Both only
go into temporary environments. Run it from the repository root before a release.

    python3 -B -W error -m unittest discover -s tests -p check_wheel.py -v
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from email import message_from_bytes
from pathlib import Path

from diditdrift import __version__
from support import LIVE_SETTINGS, REPOSITORY, sandbox
from test_fixture_families import KEEP_TABLE, shop
from test_reports import DEMO


class WheelTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.place = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        # A build needs nothing else, and in a copy it leaves no files in this checkout.
        source = cls.place / "source"
        unused = shutil.ignore_patterns("__pycache__")
        shutil.copytree(REPOSITORY / "diditdrift", source / "diditdrift", ignore=unused)
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copy(REPOSITORY / name, source)
        cls.plain = cls.create_environment("plain")
        cls.run_pip(cls.plain, "wheel", "--no-deps", "--wheel-dir", cls.place / "dist", source)
        [cls.wheel] = (cls.place / "dist").iterdir()

    @classmethod
    def create_environment(cls, name: str) -> Path:
        """Create an environment and give the directory of its programs."""
        subprocess.run([sys.executable, "-m", "venv", cls.place / name], check=True)
        return cls.place / name / "bin"

    @staticmethod
    def run_pip(programs: Path, *arguments: str | Path) -> None:
        quietly = ("--quiet", "--disable-pip-version-check")
        subprocess.run([programs / "python", "-m", "pip", *quietly, *arguments], check=True)

    def setUp(self) -> None:
        self.box = self.enterContext(sandbox())

    def run_installed(self, programs: Path, *arguments: str, code: int) -> str:
        """Run the command from the project, where nothing leads to this checkout."""
        inherited = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
        result = subprocess.run(
            [programs / "diditdrift", *arguments],
            cwd=self.box.project,
            env={**inherited, **LIVE_SETTINGS},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, code, result.stdout)
        return result.stdout

    def test_the_wheel_holds_the_package_and_nothing_else(self) -> None:
        with zipfile.ZipFile(self.wheel) as archive:
            names = archive.namelist()
            [metadata] = [name for name in names if name.endswith(".dist-info/METADATA")]
            about = message_from_bytes(archive.read(metadata))
        modules = {f"diditdrift/{path.name}" for path in (REPOSITORY / "diditdrift").glob("*.py")}
        self.assertEqual({name for name in names if ".dist-info/" not in name}, modules)
        self.assertEqual((about["Name"], about["Version"]), ("diditdrift", __version__))
        self.assertEqual(about["Requires-Python"], ">=3.11")
        self.assertIsNone(about["Requires-Dist"])

    def test_files_and_tables_need_no_other_package(self) -> None:
        # Without an index, this fails if anything else is needed.
        self.run_pip(self.plain, "install", "--no-index", self.wheel)
        self.box.write(
            {
                "config.json": "{}\n",
                "data/orders.csv": "id,total\nA,12.00\nB,17.00\n",
                # The project's own modules never replace the installed ones.
                "diditdrift/__init__.py": "raise RuntimeError('canary')\n",
                "json.py": "raise RuntimeError('canary')\n",
            }
        )

        version = self.run_installed(self.plain, "--version", code=0)
        self.assertEqual(version, f"diditdrift {__version__}\n")
        page = self.run_installed(self.plain, "before", "--pytest", code=2)
        self.assertIn("NOT SAVED  no pytest next to diditdrift\n", page)
        select = ("--keep", "config.json", *KEEP_TABLE)
        page = self.run_installed(self.plain, "before", *select, code=0)
        self.assertIn("  Saved    1 file  |  2 rows\n", page)
        self.assertIn("STABLE", self.run_installed(self.plain, "after", code=0))

        self.box.write({"data/orders.csv": "id,total\nA,12.00\nC,17.00\n"})
        self.assertIn("REGRESSED", self.run_installed(self.plain, "after", code=1))
        document = json.loads(self.run_installed(self.plain, "after", "--json", code=1))
        self.assertEqual(document["verdict"], "regressed")
        self.run_installed(self.plain, "forget", code=0)
        self.assertEqual(self.box.files(), {"diditdrift"})

    def test_the_readme_demo_runs_with_pytest(self) -> None:
        programs = self.create_environment("with-pytest")
        self.run_pip(programs, "install", self.wheel, "pytest")
        self.box.write(shop())
        page = self.run_installed(programs, "before", "--pytest", *KEEP_TABLE, code=0)
        self.assertIn("  Saved    24 passing tests  |  120 rows\n", page)

        self.box.write(shop(is_edited=True))
        page = self.run_installed(programs, "after", "--pytest", code=1)
        self.assertEqual(page, DEMO.replace("\u00b7", "|").replace("\u2192", "->"))
        self.assertIn("UNKNOWN", self.run_installed(programs, "after", code=2))

        self.box.write(shop(is_edited=True, is_fixed=True))
        self.assertIn("STABLE", self.run_installed(programs, "after", "--pytest", code=0))
        self.run_installed(programs, "forget", code=0)
        self.assertEqual(self.box.files(), {"diditdrift"})

    def test_checkout_demo_matches_the_walkthrough(self) -> None:
        programs = self.create_environment("checkout-demo")
        self.run_pip(programs, "install", self.wheel, "pytest")
        result = subprocess.run(
            [programs / "python", "-I", REPOSITORY / "examples" / "checkout-demo.py"],
            cwd=self.box.project,
            env={**os.environ, "HOME": str(self.box.other)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(list(self.box.project.iterdir()), [])
        self.assertEqual(self.box.files(), set())

        guide = (REPOSITORY / "docs" / "examples.md").read_text(encoding="utf-8")
        excerpts = re.findall(r"^```text\n(.*?)^```$", guide, re.MULTILINE | re.DOTALL)
        self.assertTrue(excerpts)
        for excerpt in excerpts:
            self.assertIn(excerpt, result.stdout)
