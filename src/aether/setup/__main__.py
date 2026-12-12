"""Start the developer setup or bootstrap the interactive wizard."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from . import requirements
from .arguments import build_parser
from .developer import setup_developer


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.dev:
        return setup_developer(args, parser=parser)

    if requirements.main(["--mode", "setup"]) != 0:
        directory = Path(os.environ.get("AETHER_SETUP_VENV") or "~/.aether-setup/venv").expanduser()
        if requirements.main(["--bootstrap", str(directory)]) != 0:
            return 1
        python = requirements.venv_python(directory)
        env = {**os.environ, "AETHER_SETUP_RUNTIME_PYTHON": sys.executable}
        # The wizard and updater use different interpreters when setup needed its own venv.
        return subprocess.call([str(python), "-m", "aether.setup", *sys.argv[1:]], env=env)

    from .cli import run_wizard

    return run_wizard(args, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
