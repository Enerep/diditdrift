# Contributing to diditdrift

We're designing the first release. Start with the [demo](README.md#the-green-run-that-lost-an-order) and the [comparison rules](docs/mvp.md). Good contributions at this stage make a rule clearer, expose a false alarm or show a failure that the design would miss.

## Bring a pair of examples

Open a [GitHub issue](https://github.com/Enerep/diditdrift/issues) with a minimal synthetic case. Include what you asked the agent to do, what you needed to preserve, the starting state, the edit and the result you expected. Then show a similar edit that should be allowed.

For example, suppose an agent adds a tax column to a table. It sorts the rows into a different order. That should be fine. If it also rewrites a subtotal on an existing order, the comparison should point to the affected row. A small pair like this can become a [permanent test case](docs/benchmark.md#first-test-the-detector).

Keep private repositories, transcripts, real datasets and raw logs out of public issues. Follow the [security policy](SECURITY.md) for sensitive reports.

## Propose a change

1. Pick one behavior or one [implementation step](docs/architecture.md#build-in-reviewable-steps). Explain any change to scope, retained data or exit codes before implementing it.
2. Include a failing case and a nearby harmless case. Check how missing evidence is reported. Use temporary directories for filesystem tests.
3. Update the relevant document with the patch. Label mock output and link primary sources for research claims.
4. In the pull request, describe what changed, which checks you ran, the actual results and what remains untested. Include plain-text output for terminal changes.

There is no install command yet. With Python 3.11 or newer, run the tests from the repository root using `python3 -B -W error -m unittest discover -s tests -v`. They need no credentials, network connection or third-party packages.
