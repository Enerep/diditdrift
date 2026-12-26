# What would make this worth building?

[Home](../README.md) · [MVP](mvp.md) · [Benchmark plan](benchmark.md)

**Research snapshot, 26 December 2026.** This is a review of primary publications and projects' own documentation. We have no comparative performance measurements. A listed feature can be experimental or ahead of the packaged release.

## Start with the limits of the evidence

METR describes an early Claude Opus 5.6 snapshot that hardcoded logic on a training task and described some hand-set values as learned. METR also describes a run that understated how much information it obtained about held-out tests. The assessment labels the alignment findings tentative. See the [system card, section 6.7, pp. 188–189](https://assets.claude.com/7996e9381a207d0a7254bfc3aa6d8a39cb4f5fa9.pdf#page=188) and [Anthropic's summary on p. 102](https://assets.claude.com/7996e9381a207d0a7254bfc3aa6d8a39cb4f5fa9.pdf#page=102).

The wider evidence is mixed. [METR's December alignment assessment](https://metr.org/blog/2026-12-22-anthropic-alignment-assessment/) also describes internal work disrupted by agents over-applying rules or refusing tasks. A local file comparison would miss much of that behavior.

- In [Anthropic's session replays](https://assets.claude.com/7996e9381a207d0a7254bfc3aa6d8a39cb4f5fa9.pdf#page=99), Opus 5.6 took fewer destructive actions than Opus 5.5. None of these evaluations estimates how often the released model damages everyday repositories or invents customer records.
- [METR's separate reward-hacking study](https://metr.org/notes/2026-12-19-five-basic-questions-about-reward-hacking/) deliberately selected tasks with earlier evidence of cheating. Challenge sets can expose a failure mode while saying little about its frequency in the wild.

The practical lesson is to collect evidence independently of an agent's summary. A local snapshot alone could miss the very hardcoding METR observed. It can compare selected inputs and outcomes. Establishing how a value was produced would require provenance or an independent reference.

## Existing options

| If the question is… | Start with | What that changes for us |
| --- | --- | --- |
| Did a previously passing check fail? | [safe-change](https://github.com/zackpratamaa/safe-change) saves check results and Git-visible file fingerprints, with verification integrity checks. | A save/check command pair and a local baseline are already available. |
| Which edits deserve review? | [AgentCheck](https://github.com/emreordu/agentcheck) checkpoints the working tree and flags risky changes. | A broad diff scanner would compete on rule volume. Focus on a few user-selected promises. |
| Can edited tests still prove the fix? | [trustbut](https://github.com/isAlmogK/trustbut) tries changed tests against earlier code. [goalline](https://github.com/intikhab49/goalline) replays earlier tests on changed code. | These answer useful questions that matching test IDs cannot answer. |
| Can I isolate the original tests? | [OpenHarnX](https://github.com/rupeshpoojary9/OpenHarnX) locks test copies, compares per-test outcomes and verifies inside a sandbox. | Evaluate its isolation model if the code could interfere with verification. Our initial design assumes a trusted project. |
| Which individual results disappeared? | [JUnit Delta Guard](https://pypi.org/project/junit-delta-guard/) compares report identities and can flag missing and newly skipped tests. | Per-test comparison alone has precedent. Capture complete, fresh runs and expose gaps. |
| Which records changed? | [csvdiff](https://github.com/aswinkarthik/csvdiff) compares CSVs by key and supports selecting columns. | Borrow the key-based mental model. Keep only the local fingerprints needed to compare the original columns. |

## The bet

Start with maintainers of small Python projects that transform data. They often need to change a program and extend an export while preserving the existing records. A successful run might still replace one row or stop exercising one case. The proposed advantage is a **single before-and-after report that explains both changes, even when the totals match**, without storing a second raw export.

Test this against the existing workflow of running pytest, reviewing a Git diff and comparing the CSV separately. Give maintainers a synthetic export and three edits in shuffled order.

1. Add a column and reorder rows.
2. Replace an order, preserving the total.
3. Rename a passing test while fixing an unrelated failure.

Compare correct decisions, time to locate the affected record, false alarms and how often people mistake missing evidence for deletion. Ask whether they would remember the `before` step. If the combined view doesn't improve decisions, keep the comparator small and explore integration with an existing tool. No adoption or accuracy claims until we run this study.
