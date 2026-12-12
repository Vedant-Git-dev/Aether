"""Prepare a source checkout for development without running instance setup."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Callable

from .panel import build_panel
from .requirements import python_ok, venv_python


def system_chromium() -> str | None:
    return shutil.which("chromium") or shutil.which("chromium-browser")


def setup_developer(
    args: argparse.Namespace, *, parser: argparse.ArgumentParser, out: Callable[[str], None] = print
) -> int:
    if args.answers:
        parser.error("--dev cannot be combined with --answers.")
    if not python_ok():
        out("Install Python 3.12 or newer and rerun the developer installer.")
        return 1

    from .catalogs import repo_root

    root = repo_root()
    if root is None or not (root / "webapp" / "package-lock.json").is_file():
        out("Run the installer from a full Aether source checkout to set up development.")
        return 1

    directory = root / ".venv"
    python = venv_python(directory)
    activate = r".\.venv\Scripts\Activate.ps1" if os.name == "nt" else "source .venv/bin/activate"
    chromium = system_chromium()
    if args.dry_run:
        out(f"Create or reuse {directory} and install Aether's development dependencies.")
        out("Install the panel dependencies and build the panel.")
        out(f"Use system Chromium at {chromium}." if chromium else "Install Playwright Chromium.")
        return 0

    if not shutil.which("node") or not shutil.which("npm"):
        out("Install Node.js 22.12 or newer with npm and rerun the developer installer.")
        return 1

    try:
        out(f"Preparing {directory}...")
        if not python.is_file():
            subprocess.run([sys.executable, "-m", "venv", str(directory)], cwd=root, check=True)
        subprocess.run([str(python), "-m", "pip", "install", "-e", ".[dev]"], cwd=root, check=True)
        if error := build_panel(root, refresh=True):
            out(error)
            return 1
        if chromium:
            out(f"Using system Chromium at {chromium}.")
        else:
            subprocess.run(
                [python, "-m", "playwright", "install", "chromium"], cwd=root, check=True
            )
    except subprocess.CalledProcessError as exc:
        out(
            f"Developer setup stopped with exit code {exc.returncode}. Fix the error above and rerun."
        )
        return 1
    except OSError as exc:
        out(f"Developer setup could not start a required command. {exc}")
        return 1
    except KeyboardInterrupt:
        out("Developer setup interrupted. Rerun the installer to finish.")
        return 130

    out("Development environment ready. Activate it from the checkout.")
    out(f"  {activate}")
    return 0
