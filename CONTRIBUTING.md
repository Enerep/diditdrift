# Contributing to diditdrift

The first release is a candidate now. Start with the [demo](README.md#the-green-run-that-lost-an-order) and the [comparison rules](docs/mvp.md). Good contributions at this stage make a rule clearer, expose a false alarm or show a failure that the comparison misses.

## Bring a pair of examples

Open a [GitHub issue](https://github.com/Enerep/diditdrift/issues) with a minimal synthetic case. Include what you asked the agent to do, what you needed to preserve, the starting state, the edit and the result you expected. Then show a similar edit that should be allowed.

For example, suppose an agent adds a tax column to a table. It sorts the rows into a different order. That should be fine. If it also rewrites a subtotal on an existing order, the comparison should point to the affected row. A small pair like this can become a [permanent test case](docs/benchmark.md#first-test-the-detector).

Keep private repositories, transcripts, real datasets and raw logs out of public issues. Follow the [security policy](SECURITY.md) for sensitive reports.

## Propose a change

1. Pick one behavior or one [implementation step](docs/architecture.md#build-in-reviewable-steps). Explain any change to scope, retained data or exit codes before implementing it.
2. Include a failing case and a nearby harmless case. Check how missing evidence is reported. Use temporary directories for filesystem tests.
3. Update the relevant document with the patch. Label mock output and link primary sources for research claims.
4. In the pull request, describe what changed, which checks you ran, the actual results and what remains untested. Include plain-text output for terminal changes.

## Run the checks

Use Python 3.11 or newer from the repository root. The regular tests need no credentials, network connection or third-party packages.

```bash
python3 -B -W error -m unittest discover -s tests -v
```

Without pytest, this skips the real test sessions. Run it again from an environment that has pytest. The two plugins only matter for the tests about parallel runs and reruns.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pytest pytest-xdist pytest-rerunfailures
.venv/bin/python -B -W error -m unittest discover -s tests -v
```

Before a release, build the wheel and use it in clean temporary environments. pip fetches setuptools and pytest for that.

```bash
python3 -B -W error -m unittest discover -s tests -p check_wheel.py -v
```

A [workflow](.github/workflows/checks.yml) is set up to run all of this on macOS and Linux with Python 3.11 to 3.15. It has not run yet. Report the platforms and versions that you have really tried.
