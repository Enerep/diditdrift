# Security and privacy

There is no supported release yet. v0.1.0 is a candidate, and this is how it treats your data.

## What stays on the machine

| Surface | Contents |
| --- | --- |
| Local baseline | Selected paths, relative test locations, version metadata, outcomes, row positions, keyed fingerprints, a per-baseline comparison key, and the inode number and creation time of the project directory |
| Terminal | Relative paths, locations, counts, reasons and suggested next steps |
| JSON | Check aliases, counts, transitions, rule names, reason codes and the verdict |

diditdrift retains no agent transcript, source copy, raw data row, column name, full test ID, pytest setting, test log, environment dump or credentials. It has no telemetry, background uploads, update checks or AI service calls. A private baseline can still reveal sensitive filenames, project structure or guessed values. Do not attach it to an issue.

The baseline lives [outside the project](docs/architecture.md#local-state) with owner-only permissions until you run `diditdrift forget` from the same directory. Forgetting removes local state for that project. Backups, shell history and redirected terminal output may persist. Do not put sensitive values in command arguments.

## What requires trust

File and CSV checks read only explicitly selected inputs and run nothing from the project. **`--pytest` runs code with your permissions**, including [plugins and project configuration](https://docs.pytest.org/en/stable/how-to/writing_plugins.html). Use it only with a trusted checkout and interpreter. Tests can access credentials, modify files, reach external services or incur charges. Review agent changes before allowing execution again.

The tests run with the Python that runs diditdrift. If that is a virtual environment inside the checkout, you trust that as well. diditdrift does not hand them the comparison key and discards their output. When a session ends, all of its processes are ended, unless one has detached itself. Python keeps the compiled code of a session in an owner-only temporary folder, which is removed at the end. It can stay behind if diditdrift itself is killed, or come back if a detached process still writes there.

Python itself can load project files even without `--pytest`. That happens if a `PYTHONPATH` leads into the project, also through an empty entry such as the one at the end of `/other/path:`. It happens with `python -m diditdrift`, too, in a project that has a folder called `diditdrift`. Use the installed `diditdrift` command without such a path.

An agent running as the same user could rewrite local state, forge test events or change files between reads. The tool cannot contain such an agent, recover lost files or prove authorship. Keep independent backups and use an isolated environment for untrusted work.

## Reporting a problem

For a suspected privacy leak, unsafe file access or unexpected code execution, use **Security → Report a vulnerability** on [this repository](https://github.com/Enerep/diditdrift/security) if available. If the button is missing, open an issue requesting a private contact and leave out the details. [GitHub explains how private reporting works](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).

Share a minimal synthetic reproduction privately with the affected revision, platform, expected behavior and observed result. Never send real credentials, private project data or unsanitized logs.
