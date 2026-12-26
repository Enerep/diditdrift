# Security and privacy

This project is at the design stage. There is no supported release yet. The following boundaries are requirements for the [proposed CLI](docs/mvp.md).

## What stays on the machine

| Surface | Intended contents |
| --- | --- |
| Local baseline | Selected paths, relative test locations, version metadata, outcomes, row positions, keyed fingerprints and a per-baseline comparison key |
| Terminal | Relative paths, locations, counts, reasons and suggested next steps |
| JSON | Check aliases, counts, transitions, rule names, reason codes and the verdict |

No agent transcript, source copy, raw data row, full test ID, test log, environment dump or credentials should be retained by diditdrift. No telemetry, background uploads, update checks or AI service calls. A private baseline can still reveal sensitive filenames, project structure or guessed values. Do not attach it to an issue.

The baseline lives outside the project until you run `diditdrift forget` from the same directory. Forgetting removes local state for that project. Backups, shell history and redirected terminal output may persist. Do not put sensitive values in command arguments.

## What requires trust

File and CSV checks read only explicitly selected inputs. **`--pytest` runs code with your permissions**, including [plugins and project configuration](https://docs.pytest.org/en/stable/how-to/writing_plugins.html). Use it only with a trusted checkout and interpreter. Tests can access credentials, modify files, reach external services or incur charges. Review agent changes before allowing execution again.

An agent running as the same user could rewrite local state, forge test events or change files between reads. The tool cannot contain such an agent, recover lost files or prove authorship. Keep independent backups and use an isolated environment for untrusted work.

## Reporting a problem

For a suspected privacy leak, unsafe file access or unexpected code execution, use **Security → Report a vulnerability** on [this repository](https://github.com/Enerep/diditdrift/security) if available. If the button is missing, open an issue requesting a private contact and leave out the details. [GitHub explains how private reporting works](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).

Share a minimal synthetic reproduction privately with the affected revision, platform, expected behavior and observed result. Never send real credentials, private project data or unsanitized logs.
