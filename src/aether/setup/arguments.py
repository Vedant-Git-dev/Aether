"""Arguments shared by the installer and its wizard."""

from __future__ import annotations

import argparse
import os

_PROG = "aether-setup"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="Install Aether or update an existing installation to the latest stable release.",
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Prepare this checkout for development and testing.",
    )
    parser.add_argument(
        "--answers",
        metavar="FILE",
        help="Read answers from FILE (answers.toml or the legacy KEY=value file). "
        "Implies non-interactive.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Accept every default that has one and never prompt. Required values "
        "still have to come from the environment or an answers file.",
    )
    parser.add_argument(
        "--no-animation",
        action="store_true",
        help="Skip the intro animation.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("AETHER_SETUP_DIR") or os.path.expanduser("~/.aether-setup"),
        help="Where answers, secrets and the generated config are written (default ~/.aether-setup).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview setup, development setup, or release updates without making changes.",
    )
    return parser
