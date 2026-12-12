from __future__ import annotations

import argparse
import subprocess

import pytest

from aether.setup import catalogs, developer
from aether.setup.requirements import venv_python


@pytest.mark.parametrize("chromium", [None, "/usr/bin/chromium"])
def test_dev_setup_prepares_editable_checkout_and_browser(tmp_path, monkeypatch, chromium):
    panel = tmp_path / "webapp"
    panel.mkdir()
    (panel / "package-lock.json").touch()
    monkeypatch.setattr(catalogs, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(developer, "system_chromium", lambda: chromium)
    monkeypatch.setattr(developer.shutil, "which", lambda name: name)
    builds = []
    monkeypatch.setattr(
        developer, "build_panel", lambda root, *, refresh: builds.append((root, refresh))
    )
    commands = []

    def run(command, *, cwd, check):
        assert cwd == tmp_path
        assert check
        commands.append(command[1:])
        if command[1:3] == ["-m", "venv"]:
            python = venv_python(tmp_path / ".venv")
            python.parent.mkdir(parents=True)
            python.touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(developer.subprocess, "run", run)
    args = argparse.Namespace(answers=None, dry_run=True)
    parser = argparse.ArgumentParser()

    assert developer.setup_developer(args, parser=parser, out=lambda line: None) == 0
    assert not (tmp_path / ".venv").exists()
    assert commands == builds == []

    args.dry_run = False
    assert developer.setup_developer(args, parser=parser, out=lambda line: None) == 0
    assert commands[:2] == [
        ["-m", "venv", str(tmp_path / ".venv")],
        ["-m", "pip", "install", "-e", ".[dev]"],
    ]
    assert commands[2:] == ([] if chromium else [["-m", "playwright", "install", "chromium"]])
    assert builds == [(tmp_path, True)]

    commands.clear()
    assert developer.setup_developer(args, parser=parser, out=lambda line: None) == 0
    assert commands[0] == ["-m", "pip", "install", "-e", ".[dev]"]


def test_developer_setup_reports_an_unsupported_python(monkeypatch):
    monkeypatch.setattr(developer, "python_ok", lambda: False)
    messages = []
    args = argparse.Namespace(answers=None, dry_run=False)
    assert (
        developer.setup_developer(args, parser=argparse.ArgumentParser(), out=messages.append) == 1
    )
    assert "Python 3.12 or newer" in messages[0]
