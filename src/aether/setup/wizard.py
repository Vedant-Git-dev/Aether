"""The wizard orchestrator: back-navigation, non-interactive mode, persistence.

Persistence happens once, at the end, atomically. Ctrl+C anywhere before that
leaves nothing half-written.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from ..config_validation import is_missing, is_placeholder
from . import artifacts, catalogs
from .plan import (
    BOOTSTRAP_KEYS,
    SECRET_KEYS,
    VAULT_DELEGATE_KEYS,
    SetupPlan,
    configured_bot_channels,
    load_answers,
    write_answers,
    write_env_answers,
    write_secrets,
)
from .prompts import UI, Cancelled, GoBack
from .stages import SetupContext, Stage, build_flow
from .validation import (
    database_error,
    render_api_key_error,
    render_service_name_error,
    vault_delegate_error,
)


@dataclass
class SetupResult:
    plan: SetupPlan
    secrets: dict[str, str] = field(default_factory=dict)
    answers_path: Path | None = None
    env_answers_path: Path | None = None
    secrets_path: Path | None = None
    render_path: Path | None = None
    existing_service: str = ""


def environment_secrets(environ: dict[str, str] | None = None) -> dict[str, str]:
    environ = environ if environ is not None else os.environ
    return {key: environ[key] for key in SECRET_KEYS if environ.get(key)}


def run_flow(
    ctx: SetupContext, *, interactive: bool, stages: list[Stage] | None = None
) -> SetupPlan:
    """Walk the stages. Interactive prompts; non-interactive fills defaults."""
    flow = stages if stages is not None else build_flow(ctx)
    if not interactive:
        for stage in flow:
            if stage.visible(ctx):
                stage.autofill(ctx)
        catalogs.apply_dependencies(ctx.plan)
        return ctx.plan

    index = 0
    try:
        while index < len(flow):
            stage = flow[index]
            if not stage.visible(ctx):
                index += 1
                continue
            try:
                stage.run(ctx)
                index += 1
            except GoBack:
                stage.reset(ctx)
                index -= 1
                while index >= 0 and not flow[index].visible(ctx):
                    flow[index].reset(ctx)
                    index -= 1
                if index < 0:
                    raise Cancelled("back from the first question") from None
    except KeyboardInterrupt as exc:
        raise Cancelled("interrupted") from exc
    catalogs.apply_dependencies(ctx.plan)
    return ctx.plan


def required_errors(ctx: SetupContext) -> list[str]:
    """Every missing or invalid required answer, in one list.

    Non-interactive installs run this before anything is written, so a
    script fails with every problem at once instead of discovering one at
    a time (or, worse, exiting 0 with a feature that would do nothing).
    """
    problems: list[str] = []

    def check(field: str, value: object, validator=None) -> None:
        text = str(value or "").strip()
        if is_missing(text):
            problems.append(f"{field} is required")
            return
        if is_placeholder(text):
            problems.append(f"{field} is a placeholder — enter the real value")
            return
        if validator is not None:
            error = validator(text)
            if error:
                problems.append(f"{field}: {error}")

    if ctx.plan.embedding_model and not ctx.plan.effective_embedding_model:
        problems.append("AETHER_SETUP_EMBEDDING_MODEL: choose an embedding model, custom, or off.")
    if ctx.plan.effective_embedding_model == "custom":
        from ..llm.embedding_models import valid_custom_embedding_model

        check(
            "AETHER_SETUP_EMBEDDING_CUSTOM_MODEL",
            ctx.plan.embedding_custom_model,
            lambda name: (
                None if valid_custom_embedding_model(name) else "enter the service's model name."
            ),
        )
    check("DATABASE_URL", ctx.secret("DATABASE_URL"), database_error)
    check("AETHER_VAULT_REQUEST_SIGNING_KEY", ctx.secret("AETHER_VAULT_REQUEST_SIGNING_KEY"))
    if any(ctx.secret(key) for key in VAULT_DELEGATE_KEYS):
        for key in VAULT_DELEGATE_KEYS:
            check(key, ctx.secret(key), partial(vault_delegate_error, key))
    if not configured_bot_channels(ctx.secrets):
        problems.append("Set up a Telegram or Discord bot with its token and numeric owner ID.")

    if ctx.plan.setup_target == "render":
        check("RENDER_API_KEY", ctx.secret("RENDER_API_KEY"), render_api_key_error)
        check(
            "SERVICE_NAME",
            ctx.plan.service_name,
            lambda value: (
                None
                if value == ctx.existing_render_name
                else render_service_name_error(value, ctx.secret("RENDER_API_KEY"))
            ),
        )
        if ctx.plan.deploy_source == "fork":
            url = (ctx.plan.repo_url or "").strip()
            if is_missing(url) or "CHANGE_ME" in url or not url.startswith("https://github.com/"):
                problems.append(
                    "REPO_URL must be your fork's https://github.com/<owner>/<repo> URL"
                )
        if ctx.plan.uptime_mode == "email":
            email = (ctx.plan.alert_email or "").strip()
            if is_missing(email) or "@" not in email:
                problems.append("ALERT_EMAIL is required when uptime monitoring is on")

    return problems


def collect(
    *,
    ui: UI,
    root: Path | None = None,
    existing_render_name: str = "",
    plan: SetupPlan | None = None,
    secrets: dict[str, str] | None = None,
    interactive: bool = True,
    locked_secrets: set[str] | None = None,
    stages: list[Stage] | None = None,
) -> SetupContext:
    ctx = SetupContext(
        plan=plan or catalogs.plan_defaults(root),
        secrets=dict(secrets or {}),
        ui=ui,
        root=root,
        existing_render_name=existing_render_name,
        locked_secrets=set(locked_secrets or ()),
    )
    run_flow(ctx, interactive=interactive, stages=stages)
    for key in VAULT_DELEGATE_KEYS:
        if key in ctx.secrets:
            ctx.secrets[key] = ctx.secrets[key].strip()
    ctx.problems = required_errors(ctx)
    return ctx


def persist(ctx: SetupContext, state_dir: str | Path) -> SetupResult:
    """Write answers.toml, the owner-only infrastructure credentials and blueprint."""
    directory = Path(state_dir).expanduser()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = SetupResult(
        plan=ctx.plan,
        secrets={
            **{
                key: value
                for key, value in artifacts.build_env(ctx.secrets).items()
                if key in BOOTSTRAP_KEYS
            },
            **{
                key: ctx.secrets[key]
                for key in ("RENDER_API_KEY", "UPTIME_API_KEY")
                if ctx.secrets.get(key)
            },
        },
    )
    result.answers_path = write_answers(directory / "answers.toml", ctx.plan)
    result.env_answers_path = write_env_answers(directory / "answers.env", ctx.plan)
    write_deployment(result, directory)
    return result


def write_deployment(result: SetupResult, directory: Path) -> None:
    result.secrets_path = write_secrets(directory / "deployment.env", result.secrets)
    result.render_path = _write_text(
        directory / "render.yaml",
        artifacts.render_yaml(
            result.plan,
            with_vault_delegate=all(result.secrets.get(key) for key in VAULT_DELEGATE_KEYS),
        ),
    )


def _write_text(path: Path, text: str) -> Path:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return path


def preload_state(state_dir: str | Path) -> tuple[SetupPlan | None, dict[str, str]]:
    """Read answers/secrets left by an earlier run, if any."""
    directory = Path(state_dir).expanduser()
    plan: SetupPlan | None = None
    secrets: dict[str, str] = {}
    answers = directory / "answers.toml"
    if answers.is_file():
        plan, _ = load_answers(answers)
    legacy = directory / "state.env"
    if plan is None and legacy.is_file():
        plan, _ = load_answers(legacy)
    secrets_file = directory / "deployment.env"
    if secrets_file.is_file():
        _, secrets = load_answers(secrets_file)
    return plan, secrets
