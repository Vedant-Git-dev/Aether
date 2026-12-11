"""Argument parsing and the wizard entry point."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import httpx
from rich.console import Console
from rich.markup import escape

from ..vault.errors import VaultProtocolError
from ..vault.schema import normalize_origin
from . import brand, catalogs, cloudflare, installation, upgrade, uptime
from .capabilities import color_enabled, glyphs, stdout_is_tty
from .deploy import deploy_engine, deploy_failure
from .panel import build_panel
from .plan import (
    VAULT_DELEGATE_KEYS,
    SetupPlan,
    configured_bot_channels,
    load_answers,
)
from .prompts import UI, Cancelled, GoBack, ask_text
from .theme import build_console
from .wizard import (
    SetupResult,
    collect,
    environment_secrets,
    persist,
    preload_state,
    write_deployment,
)

_PROG = "aether-setup"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="Interactive setup for Aether. Arrow keys move, Space toggles, Enter continues.",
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
        help="Accept defaults without prompting. Supply the database and any hosting "
        "credentials through the environment or an answers file.",
    )
    parser.add_argument(
        "--origin",
        help="The HTTPS address of a local Linux instance, such as https://aether.example.org.",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Save deployment settings without starting, deploying, or enrolling Aether.",
    )
    parser.add_argument(
        "--no-animation",
        action="store_true",
        help="Skip the intro animation.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.path.expanduser("~/.aether-setup"),
        help="Where answers and deployment artifacts are written (default ~/.aether-setup).",
    )
    parser.add_argument(
        "--upgrade",
        action="store_true",
        help="Upgrade the existing installation in --state-dir using this checkout.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run even when this machine already has setup state.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Collect the answers and print the plan, but write nothing.",
    )
    return parser


def _print_plan(console: Console, plan: SetupPlan) -> None:
    console.print()
    console.rule("Your Aether")
    console.print(f"  run:         {escape(plan.setup_target)}")
    console.print(f"  database:    {escape(plan.database_mode)}")
    console.print(
        f"  memory:      {escape(plan.effective_embedding_model or 'use existing setting')}"
    )
    if plan.setup_target == "render":
        console.print(f"  plan:        {escape(plan.plan)}")
        console.print(f"  service:     {escape(plan.service_name)} ({escape(plan.region)})")
        console.print(
            f"  deploy:      {escape(plan.deploy_source)} ({escape(plan.repo_url or 'upstream')})"
        )
        console.print(f"  uptime:      {escape(plan.uptime_mode)}")


def _print_summary(console: Console, result: SetupResult) -> None:
    console.print()
    console.rule("Deployment settings saved")
    if result.answers_path:
        console.print(f"  answers:  {escape(str(result.answers_path))}")
    if result.secrets_path:
        console.print(f"  secrets:  {escape(str(result.secrets_path))}  (owner-only)")
    if result.render_path:
        console.print(f"  blueprint: {escape(str(result.render_path))}")


def _launch(
    console: Console,
    result: SetupResult,
    root: Path,
    state_dir: Path,
    *,
    force: bool,
    interactive: bool,
) -> int:
    process = None
    pending_worker = cloudflare.pending_path(state_dir)
    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            if result.plan.setup_target == "local":
                if error := build_panel(root):
                    raise installation.InstallationError(error)
                process = installation.start_local(root, state_dir, result)
                installation.wait_local(client, process)
                origin = result.plan.public_origin
            else:
                if result.env_answers_path is None:
                    raise installation.InstallationError(
                        "The deployment settings could not be found."
                    )
                state = state_dir / "deployment-state.env"
                if not state.is_file() or (force and not pending_worker.is_file()):
                    console.print("Deploying to Render...")
                    code, error = deploy_engine(
                        root,
                        result.env_answers_path,
                        state_dir,
                        force=force,
                        existing_service=result.existing_service,
                    )
                    if error or code:
                        raise installation.InstallationError(error or deploy_failure(code))
                origin = installation.deployed_origin(state_dir)
            installation.guide_pairing(console, client, origin, result, interactive=interactive)
            configured = all(result.secrets.get(key) for key in VAULT_DELEGATE_KEYS)
            if pending_worker.is_file() or (interactive and not configured):
                settings = cloudflare.configure(console, root, state_dir, origin, result.secrets)
                if settings:
                    result.secrets.update(settings)
                    write_deployment(result, state_dir)
                    if process is not None:
                        process.terminate()
                        process.wait()
                        process = installation.start_local(root, state_dir, result)
                        installation.wait_local(client, process)
                    else:
                        console.print("Applying the Cloudflare settings to Render...")
                        code, error = deploy_engine(
                            root,
                            result.env_answers_path,
                            state_dir,
                            force=True,
                            existing_service=result.existing_service,
                        )
                        if error or code:
                            raise installation.InstallationError(error or deploy_failure(code))
                    pending_worker.unlink()
                    configured = True
            if result.plan.setup_target == "render" and result.plan.uptime_mode == "email":
                uptime.guide_activation(console, client, origin, result.plan.alert_email)
            if configured:
                if interactive:
                    cloudflare.print_fingerprint(console, result.secrets)
                if not installation.finish_model_setup(
                    console, result, process, interactive=interactive
                ):
                    return 3
            elif result.existing_service:
                console.print(
                    "Render upgrade deployed. Rerun setup to enable Cloudflare vault access."
                )
            else:
                console.print(
                    "Rerun setup in a terminal to configure Cloudflare and finish model setup."
                )
                if process is None:
                    return 3
            if process is not None:
                console.print(
                    "Leave this terminal open to keep Aether running. Press Ctrl+C to stop."
                )
                return process.wait()
    except installation.InstallationError as exc:
        console.print(f"[aether.stop]{escape(str(exc))}[/]")
        return 1
    except OSError:
        console.print(
            "Could not save or apply the setup settings. Check the setup state directory."
        )
        return 1
    except (Cancelled, KeyboardInterrupt):
        return 130
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait()
    return 0


def main(argv: Sequence[str] | None = None, *, stream: TextIO | None = None) -> int:
    args = build_parser().parse_args(argv)
    stream = stream if stream is not None else sys.stdout
    color = color_enabled(stream)
    console = build_console(stream, color=color)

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

    if args.upgrade and (args.answers or args.origin):
        console.print(
            "Upgrade uses the original saved answers and origin. Use --yes for unattended upgrades."
        )
        return 2

    if args.answers:
        loaded_plan, loaded_secrets = load_answers(args.answers)
        plan = loaded_plan
        secrets.update(loaded_secrets)
        locked |= set(loaded_secrets)

    state_dir = Path(args.state_dir).expanduser().resolve()
    existing_plan, existing_secrets = preload_state(state_dir)
    delegate_changed = any(
        key in secrets and secrets[key] != existing_secrets.get(key) for key in VAULT_DELEGATE_KEYS
    )
    if delegate_changed and not all(secrets.get(key, "").strip() for key in VAULT_DELEGATE_KEYS):
        console.print("Supply the Cloudflare Worker address and both public keys together.")
        return 2
    for key in ("DATABASE_URL", "AETHER_VAULT_REQUEST_SIGNING_KEY"):
        if key in existing_secrets and key in secrets and existing_secrets[key] != secrets[key]:
            console.print("Use a separate --state-dir for a different database or request signer.")
            return 2
    stages = None
    existing_service = ""
    if args.upgrade:
        try:
            stages = upgrade.upgrade_steps(state_dir, existing_plan, existing_secrets)
            if existing_plan.setup_target == "render":
                existing_service = upgrade.render_service_id(state_dir)
            elif sys.platform != "linux":
                raise ValueError("Local Aether hosting requires Linux.")
            if existing_plan.setup_target == "local" and not existing_plan.public_origin:
                raise ValueError("Restore the saved public origin before upgrading.")
        except (ValueError, OSError) as exc:
            console.print(escape(str(exc)))
            return 2
        if any(
            key in existing_secrets and existing_secrets[key] != value
            for key, value in secrets.items()
        ):
            console.print(
                "Upgrade uses saved credentials. Remove conflicting environment settings."
            )
            return 2
        console.print(
            "Upgrading the saved installation. Setup will reuse its database and phone pairing."
        )
    if existing_plan is not None:
        retry_render = existing_plan.setup_target == "render" and args.answers is None
        if (
            not args.upgrade
            and (not args.force or retry_render)
            and not delegate_changed
            and not args.dry_run
            and not args.prepare_only
            and root is not None
        ):
            if existing_plan.setup_target == "local" and sys.platform != "linux":
                console.print("Choose Render here. Local Aether hosting requires Linux.")
                return 2
            if (
                (existing_plan.setup_target == "render" or existing_plan.public_origin)
                and existing_secrets.get("DATABASE_URL")
                and existing_secrets.get("AETHER_VAULT_REQUEST_SIGNING_KEY")
                and existing_secrets.get("AETHER_VAULT_INGRESS_IDENTITY_KEY")
                and configured_bot_channels(existing_secrets)
            ):
                result = SetupResult(
                    existing_plan, existing_secrets, env_answers_path=state_dir / "answers.env"
                )
                return _launch(
                    console, result, root, state_dir, force=args.force, interactive=interactive
                )
        plan = plan or existing_plan
        secrets = {**existing_secrets, **secrets}
        locked |= set(existing_secrets)

    installation.ensure_signer(secrets)

    ui = UI(console=console, glyphs=marks, color=color)

    try:
        ctx = collect(
            ui=ui,
            root=root,
            existing_render_name=(
                existing_plan.service_name
                if existing_plan is not None
                and existing_plan.setup_target == "render"
                and (state_dir / "deployment-state.env").is_file()
                else ""
            ),
            plan=plan,
            secrets=secrets,
            interactive=interactive,
            locked_secrets=locked,
            stages=stages,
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

    delegate_changed = any(
        ctx.secrets.get(key) != existing_secrets.get(key) for key in VAULT_DELEGATE_KEYS
    )

    if not args.prepare_only and not args.dry_run and ctx.plan.setup_target == "local":
        try:
            origin = args.origin or ctx.plan.public_origin
            if not origin and interactive:
                console.print("Point a trusted HTTPS reverse proxy at 127.0.0.1:8000.")
                origin = ask_text(ui, "HTTPS address for your phone and browser")
            ctx.plan.public_origin = normalize_origin(origin)
        except (VaultProtocolError, Cancelled, GoBack, KeyboardInterrupt):
            console.print("Enter a trusted HTTPS origin without a path, or pass --origin.")
            return 2

    _print_plan(console, ctx.plan)

    if args.dry_run:
        console.print()
        console.print("Dry run: nothing was written.")
        return 0

    if not args.upgrade:
        installation.prepare_bots(ctx.secrets)
    result = persist(ctx, args.state_dir)
    result.existing_service = existing_service
    _print_summary(console, result)
    if args.prepare_only:
        return 0
    if root is None:
        console.print("Run the setup script from an Aether source checkout.")
        return 1
    bot_changed = any(
        existing_secrets.get(key) != result.secrets.get(key)
        for key in (
            "AETHER_VAULT_INGRESS_IDENTITY_KEY",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_INGRESS_OWNERS",
            "DISCORD_BOT_TOKEN",
            "DISCORD_INGRESS_OWNERS",
        )
    )
    return _launch(
        console,
        result,
        root,
        state_dir,
        force=args.upgrade
        or args.force
        or (existing_plan is not None and (bot_changed or delegate_changed)),
        interactive=interactive,
    )


def run() -> None:
    """Console-script wrapper."""
    raise SystemExit(main())
