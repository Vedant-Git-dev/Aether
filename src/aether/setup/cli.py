"""Argument parsing and the wizard entry point."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from rich.console import Console
from rich.markup import escape

from . import brand, catalogs
from .capabilities import color_enabled, glyphs, stdout_is_tty
from .deploy import deploy_engine, deploy_failure
from .panel import build_panel
from .plan import SetupPlan, load_answers, parse_env
from .prompts import UI, Cancelled
from .theme import build_console
from .update import UpdateError, update_local, update_render
from .wizard import (
    SetupResult,
    collect,
    environment_secrets,
    persist,
    preload_state,
)

_PROG = "aether-setup"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="Install Aether or update an existing installation to the latest stable release.",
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
        help="Preview setup or check for updates without making changes.",
    )
    return parser


def _print_plan(console: Console, plan: SetupPlan) -> None:
    console.print()
    console.rule("Your Aether")
    console.print(f"  run:         {escape(plan.setup_target)}")
    console.print(f"  database:    {escape(plan.database_mode)}")
    console.print(f"  model:       {escape(plan.llm_provider)} / {escape(plan.llm_model)}")
    console.print(f"  memory:      {'on' if plan.semantic_memory else 'off'}")
    console.print(f"  services:    {escape(', '.join(plan.services) or '(none)')}")
    console.print(f"  direct apps: {escape(', '.join(plan.apps) or '(none)')}")
    console.print(f"  channels:    {escape(', '.join(plan.channels) or '(none)')}")
    if plan.setup_target == "render":
        console.print(f"  plan:        {escape(plan.plan)}")
        console.print(f"  service:     {escape(plan.service_name)} ({escape(plan.region)})")
        console.print(
            f"  deploy:      {escape(plan.deploy_source)} ({escape(plan.repo_url or 'upstream')})"
        )
        console.print(f"  uptime:      {escape(plan.uptime_mode)}")


def _print_summary(console: Console, result: SetupResult) -> None:
    console.print()
    console.rule("Done")
    if result.answers_path:
        console.print(f"  answers:  {escape(str(result.answers_path))}")
    if result.secrets_path:
        console.print(f"  secrets:  {escape(str(result.secrets_path))}  (owner-only)")
    if result.config_path:
        console.print(f"  config:   {escape(str(result.config_path))}")
    if result.render_path:
        console.print(f"  blueprint: {escape(str(result.render_path))}")
    token = result.secrets.get("AETHER_TOKEN", "")
    if token:
        console.print()
        console.print(f"  AETHER_TOKEN (panel access): {escape(token)}")
        console.print(
            "  Paste it under Settings > Access. Store it securely; it is not shown again."
        )
    if result.plan.setup_target == "local":
        console.print()
        console.print("  To run locally:")
        if os.name == "nt":
            console.print(
                f'    for /f "usebackq tokens=1,* delims==" %a in '
                f'("{escape(str(result.secrets_path))}") do @set "%a=%b"'
            )
            console.print(f"    set AETHER_CONFIG={escape(str(result.config_path))}")
            console.print("    aether")
        else:
            console.print(f"    set -a; . {escape(str(result.secrets_path))}; set +a")
            console.print(f"    AETHER_CONFIG={escape(str(result.config_path))} aether")


def _deploy(console: Console, root: Path | None, answers: Path | None, state: Path) -> int:
    if root is None or answers is None or not answers.is_file():
        console.print("[aether.stop]The deploy engine or its saved answers could not be found.[/]")
        return 1
    console.print("Deploying to Render...")
    code, error = deploy_engine(root, answers, state)
    if error or code != 0:
        console.print(f"[aether.stop]{escape(error or deploy_failure(code))}[/]")
    return code or int(bool(error))


def _update_existing(console: Console, args: argparse.Namespace, state: Path) -> int | None:
    try:
        plan, saved_secrets = preload_state(state)
    except OSError as exc:
        console.print(f"[aether.stop]{escape(str(exc))}[/]")
        return 1
    if plan is None:
        return None
    root = catalogs.repo_root()
    if root is None:
        console.print("[aether.stop]Run setup from an Aether Git checkout to check for updates.[/]")
        return 1

    def out(message: str) -> None:
        console.print(escape(message))

    try:
        if plan.setup_target == "render":
            key = os.environ.get("RENDER_API_KEY") or saved_secrets.get("RENDER_API_KEY", "")
            if args.answers:
                _, provided = load_answers(args.answers)
                key = provided.get("RENDER_API_KEY") or key
            deploy_state = state / "state.env"
            values = (
                parse_env(deploy_state.read_text(encoding="utf-8"))
                if deploy_state.is_file()
                else {}
            )
            if not update_render(
                root,
                key,
                plan.service_name,
                values.get("SERVICE_ID", ""),
                dry_run=args.dry_run,
                out=out,
            ):
                if args.dry_run:
                    out("Dry run. Setup would resume the initial Render deployment.")
                else:
                    return _deploy(console, root, state / "answers.env", state)
        else:
            python = os.environ.get("AETHER_SETUP_RUNTIME_PYTHON", sys.executable)
            update_local(root, state, python, dry_run=args.dry_run, out=out)
    except (UpdateError, OSError) as exc:
        console.print(f"[aether.stop]{escape(str(exc))}[/]")
        return 1
    except KeyboardInterrupt:
        console.print("Update interrupted. Rerun setup to check its status.")
        return 130
    return 0


def main(argv: Sequence[str] | None = None, *, stream: TextIO | None = None) -> int:
    args = build_parser().parse_args(argv)
    stream = stream if stream is not None else sys.stdout
    color = color_enabled(stream)
    console = build_console(stream, color=color)

    state = Path(args.state_dir).expanduser()
    updated = _update_existing(console, args, state)
    if updated is not None:
        return updated

    non_interactive = args.yes or bool(args.answers)
    if not non_interactive and not stdout_is_tty(stream):
        console.print("[aether.stop]No terminal was found and no answers were given.[/]")
        console.print("For a scripted install run:")
        console.print(f"  {_PROG} --answers answers.toml")
        console.print(f"  {_PROG} --yes")
        return 2
    interactive = not non_interactive

    root = catalogs.repo_root()
    marks = glyphs(stream)

    animate = interactive and not args.no_animation and color
    try:
        brand.render_intro(console, animate=animate, unicode=marks.unicode)
    except KeyboardInterrupt:
        console.print()
        console.print("Setup interrupted; nothing was written.")
        return 130
    if interactive and not marks.unicode:
        console.print(
            "[aether.muted]This terminal cannot show the circle marks; "
            "using (*) and ( ) instead.[/]"
        )

    secrets = environment_secrets()
    locked = set(secrets)
    plan: SetupPlan | None = None

    if args.answers:
        loaded_plan, loaded_secrets = load_answers(args.answers)
        plan = loaded_plan
        secrets.update(loaded_secrets)
        locked |= set(loaded_secrets)

    ui = UI(console=console, glyphs=marks, color=color)

    try:
        ctx = collect(
            ui=ui,
            root=root,
            plan=plan,
            secrets=secrets,
            interactive=interactive,
            locked_secrets=locked,
        )
    except Cancelled:
        console.print()
        console.print("Setup cancelled; nothing was written.")
        return 1
    except KeyboardInterrupt:
        console.print()
        console.print("Setup interrupted; nothing was written.")
        return 130

    if ctx.problems:
        console.print()
        console.print("[aether.stop]Setup cannot continue; fix these values:[/]")
        for problem in ctx.problems:
            console.print(f"  - {escape(problem)}")
        console.print()
        console.print("Nothing was written.")
        return 2

    _print_plan(console, ctx.plan)

    if args.dry_run:
        console.print()
        console.print("Dry run: nothing was written.")
        return 0

    result = persist(ctx, state)
    if ctx.plan.setup_target == "local" and root is not None:
        panel_error = build_panel(root)
        if panel_error:
            console.print()
            console.print(f"[aether.stop]{escape(panel_error)}[/]")
            return 1
    _print_summary(console, result)
    if ctx.plan.setup_target == "render":
        console.print()
        return _deploy(console, root, result.env_answers_path, state)
    return 0


def run() -> None:
    """Console-script wrapper."""
    raise SystemExit(main())
