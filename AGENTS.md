# Working in this repository

Read [the product contract](docs/mvp.md), [architecture](docs/architecture.md) and [privacy boundaries](SECURITY.md) before implementation. Until a maintainer requests an implementation step, keep changes at the design stage.

- Keep each patch to the requested step. Preserve unrelated local edits.
- When a test or expectation appears wrong, explain the conflict. Keep the original case visible and add a minimal reproduction.
- Use synthetic inputs. Keep the comparison logic deterministic and independent of storage, terminal output and project execution.
- Exercise the changed behavior, an unchanged control and missing evidence. Report commands, outcomes, skipped checks and remaining uncertainty. Clearly label examples and estimates.
- Do not introduce network calls, AI dependencies, telemetry or automatic project execution. Keep local state, logs and personal prompts out of the repository.
