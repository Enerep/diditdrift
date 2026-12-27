"""Run the command line with `python -m diditdrift`."""

import sys

# Python puts the working directory first on the import path here. A project with a file such as
# csv.py would otherwise replace a standard module, and only --pytest may run project code.
if not sys.flags.safe_path:
    del sys.path[0]

from diditdrift.cli import main  # noqa: E402

sys.exit(main())
