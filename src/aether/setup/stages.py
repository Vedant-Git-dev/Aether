"""The ordered question flow.

Each question is a :class:`Stage`: it knows how to run interactively, how to
fill itself in non-interactive mode, when it applies, and how to clear itself
when the user goes back. The wizard walks the list and calls a stage only when
it applies, so dependent questions (fork URL, uptime email)
appear exactly when the earlier answers make them relevant.

Copy rule: a question carries a prompt and at most a one-line hint. Results
and errors say what happened and what to do; nothing announces a decision or
explains why a feature exists.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..config_validation import is_missing, is_placeholder
from . import catalogs
from .links import open_hint
from .plan import BOT_CHANNELS, SetupPlan, bot_owner_ids, configured_bot_channels
from .prompts import UI, ask_secret, ask_text, select_many, select_one
from .validation import (
    database_error,
    discord_token_error,
    render_api_key_error,
    render_service_name_error,
    telegram_token_error,
)


@dataclass
class SetupContext:
    plan: SetupPlan
    secrets: dict[str, str]
    ui: UI
    root: Path | None = None
    existing_render_name: str = ""
    locked_secrets: set[str] = field(default_factory=set)
    problems: list[str] = field(default_factory=list)

    def say(self, text: str = "") -> None:
        self.ui.console.print(text)

    def has_service(self, needle: str) -> bool:
        lowered = needle.lower()
        return any(lowered in item.lower() for item in self.plan.services)

    def has_app(self, key: str) -> bool:
        return key in self.plan.apps

    def has_channel(self, key: str) -> bool:
        return key in self.plan.channels

    def secret(self, key: str) -> str:
        return self.secrets.get(key, "")


@dataclass
class Stage:
    key: str
    run: Callable[[SetupContext], None]
    autofill: Callable[[SetupContext], None]
    visible: Callable[[SetupContext], bool] = lambda ctx: True
    reset: Callable[[SetupContext], None] = lambda ctx: None


def _noop(ctx: SetupContext) -> None:
    return None


def _always(ctx: SetupContext) -> bool:
    return True


def _index_of(keys: list[str], value: str) -> int | None:
    try:
        return keys.index(value)
    except ValueError:
        return None


def choice_stage(
    name: str,
    question: str,
    choices: list[catalogs.Choice],
    *,
    attribute: str,
    default: int = 0,
    hint: str = "",
    visible: Callable[[SetupContext], bool] = _always,
) -> Stage:
    keys = [choice.key for choice in choices]
    labels = [choice.label for choice in choices]

    def run(ctx: SetupContext) -> None:
        if hint:
            ctx.say(hint)
        current = getattr(ctx.plan, attribute)
        found = _index_of(keys, current)
        picked = select_one(
            ctx.ui, question, labels, default_index=found if found is not None else default
        )
        setattr(ctx.plan, attribute, keys[picked])

    def autofill(ctx: SetupContext) -> None:
        if getattr(ctx.plan, attribute) not in keys:
            setattr(ctx.plan, attribute, keys[default])

    return Stage(name, run, autofill, visible)


def multi_stage(
    name: str,
    question: str,
    choices: list[catalogs.Choice],
    *,
    attribute: str,
    store: str = "key",
    min_selected: int = 0,
    hint: str = "",
) -> Stage:
    labels = [choice.label for choice in choices]
    values = [(choice.label if store == "label" else choice.key) for choice in choices]

    def run(ctx: SetupContext) -> None:
        if hint:
            ctx.say(hint)
        current = set(getattr(ctx.plan, attribute))
        selected = {index for index, value in enumerate(values) if value in current}
        while True:
            picked = select_many(ctx.ui, question, labels, default_selected=selected)
            chosen = [values[index] for index in picked]
            if len(chosen) >= min_selected:
                setattr(ctx.plan, attribute, chosen)
                return
            noun = "one" if min_selected == 1 else str(min_selected)
            ctx.say(f"  choose at least {noun}.")

    def autofill(ctx: SetupContext) -> None:
        # Keep whatever the answers file or the defaults set.
        current = getattr(ctx.plan, attribute)
        setattr(ctx.plan, attribute, [value for value in current if value in values])

    return Stage(name, run, autofill)


def text_stage(
    name: str,
    question: str,
    *,
    attribute: str,
    default: Callable[[SetupContext], str] | str = "",
    required: bool = False,
    validate: Callable[[str], str | None] | None = None,
    visible: Callable[[SetupContext], bool] = _always,
) -> Stage:
    def default_value(ctx: SetupContext) -> str:
        return default(ctx) if callable(default) else default

    def run(ctx: SetupContext) -> None:
        while True:
            current = getattr(ctx.plan, attribute) or default_value(ctx)
            value = ask_text(ctx.ui, question, default=current)
            if is_missing(value):
                if not required:
                    setattr(ctx.plan, attribute, "")
                    return
                ctx.say("  this value is required.")
                continue
            if is_placeholder(value):
                ctx.say("  that looks like a placeholder — enter the real value.")
                continue
            if validate is not None:
                error = validate(value)
                if error:
                    ctx.say(f"  {error}")
                    continue
            setattr(ctx.plan, attribute, value)
            return

    def autofill(ctx: SetupContext) -> None:
        if not getattr(ctx.plan, attribute):
            setattr(ctx.plan, attribute, default_value(ctx))

    return Stage(name, run, autofill, visible)


def secret_stage(
    name: str,
    secret_key: str,
    question: str,
    *,
    visible: Callable[[SetupContext], bool] = _always,
    hint: str = "",
    required: bool = False,
    validate: Callable[[str], str | None] | None = None,
) -> Stage:
    def applies(ctx: SetupContext) -> bool:
        if secret_key in ctx.locked_secrets:
            return False
        return visible(ctx)

    def run(ctx: SetupContext) -> None:
        if hint:
            ctx.say(hint)
            open_hint(hint)
            ctx.say("")
        while True:
            value = ask_secret(ctx.ui, question).strip()
            if not value:
                if not required:
                    ctx.say(f"  skipped {secret_key}")
                    return
                ctx.say(f"  {secret_key} is required — paste it, or Ctrl+C to stop.")
                continue
            if is_placeholder(value):
                ctx.say("  that looks like a placeholder — paste the real value.")
                continue
            if validate is not None:
                error = validate(value)
                if error:
                    ctx.say(f"  {error}")
                    continue
            ctx.secrets[secret_key] = value
            ctx.say(f"  stored {secret_key} (masked)")
            return

    def autofill(ctx: SetupContext) -> None:
        if required and is_missing(ctx.secret(secret_key)):
            ctx.problems.append(f"{secret_key} is required")

    return Stage(name, run, autofill, applies)


def _state_choices(items: list[tuple[str, str]]) -> list[catalogs.Choice]:
    return [catalogs.Choice(key, label) for key, label in items]


def _uptime_stage() -> Stage:
    """On/off for the deployed instance's keep-awake monitor, plus its email."""

    def run(ctx: SetupContext) -> None:
        on = select_one(
            ctx.ui,
            "Keep the deployed instance awake with uptime monitoring?",
            ["No", "Yes"],
            default_index=0,
        )
        ctx.plan.uptime_mode = "email" if on == 1 else "skip"
        if on == 0:
            ctx.plan.alert_email = ""

    def autofill(ctx: SetupContext) -> None:
        if ctx.plan.uptime_mode not in {"email", "skip"}:
            ctx.plan.uptime_mode = "skip"

    return Stage("uptime", run, autofill, visible=lambda c: c.plan.setup_target == "render")


def _render_name_validator(ctx: SetupContext):
    """Say the check is running, then run it on the entered name."""

    def validate(value: str) -> str | None:
        if value == ctx.existing_render_name:
            return None
        ctx.say(f"  Checking {value} on Render...")
        return render_service_name_error(value, ctx.secret("RENDER_API_KEY"))

    return validate


def _alert_email_stage() -> Stage:
    return text_stage(
        "alert_email",
        "Email address for the UptimeRobot activation link",
        attribute="alert_email",
        required=True,
        visible=lambda c: c.plan.setup_target == "render" and c.plan.uptime_mode == "email",
    )


def _bot_stages() -> list[Stage]:
    def choose(ctx: SetupContext) -> None:
        current = ctx.plan.channels
        index = select_one(
            ctx.ui,
            "Which chat channel should Aether use?",
            ["Telegram", "Discord"],
            default_index=1 if current == ["discord"] else 0,
        )
        ctx.plan.channels = [BOT_CHANNELS[index]]

    flow = [
        Stage(
            "chat_channel",
            choose,
            _noop,
            visible=lambda ctx: not configured_bot_channels(ctx.secrets),
        )
    ]
    for channel, validate in zip(
        BOT_CHANNELS, (telegram_token_error, discord_token_error), strict=True
    ):
        prefix = channel.upper()
        selected = lambda ctx, key=channel: ctx.has_channel(key)  # noqa: E731
        flow.extend(
            [
                secret_stage(
                    f"{channel}_bot_token",
                    f"{prefix}_BOT_TOKEN",
                    f"{channel.title()} bot token",
                    visible=selected,
                    required=True,
                    validate=validate,
                ),
                secret_stage(
                    f"{channel}_owner",
                    f"{prefix}_INGRESS_OWNERS",
                    f"{channel.title()} numeric user ID",
                    visible=selected,
                    required=True,
                    validate=lambda value: (
                        None if bot_owner_ids(value) else "Enter your numeric user ID."
                    ),
                ),
            ]
        )
    return flow


def build_flow(ctx: SetupContext) -> list[Stage]:
    """The whole ordered flow, with dependent stages included."""
    render = lambda c: c.plan.setup_target == "render"  # noqa: E731

    flow: list[Stage] = [
        choice_stage(
            "setup_target",
            "Where should Aether run?",
            _state_choices(
                catalogs.SETUP_TARGETS if sys.platform == "linux" else catalogs.SETUP_TARGETS[1:]
            ),
            attribute="setup_target",
        ),
        choice_stage(
            "database",
            "Database",
            _state_choices(catalogs.DATABASES),
            attribute="database_mode",
            hint="  Neon or any Postgres; keep sslmode=require.",
        ),
        choice_stage(
            "plan",
            "Render plan",
            _state_choices(catalogs.PLANS),
            attribute="plan",
            visible=render,
        ),
        secret_stage(
            "render_api_key",
            "RENDER_API_KEY",
            "Render API key",
            visible=render,
            hint="  https://dashboard.render.com/u/settings#api-keys",
            required=True,
            validate=render_api_key_error,
        ),
        text_stage(
            "service_name",
            "Render service name",
            attribute="service_name",
            default="aether",
            visible=render,
            required=True,
            validate=_render_name_validator(ctx),
        ),
        choice_stage(
            "region",
            "Render region",
            _state_choices([(region, region) for region in catalogs.REGIONS]),
            attribute="region",
            visible=render,
        ),
        choice_stage(
            "deploy_source",
            "Deploy source",
            _state_choices(catalogs.DEPLOY_SOURCES),
            attribute="deploy_source",
            visible=render,
        ),
        text_stage(
            "repo_url",
            "Your fork URL",
            attribute="repo_url",
            visible=lambda c: render(c) and c.plan.deploy_source == "fork",
            required=True,
            validate=lambda value: (
                None
                if value.startswith("https://github.com/") and "CHANGE_ME" not in value
                else "use your fork's https://github.com/<owner>/<repo> URL."
            ),
        ),
        _uptime_stage(),
        _alert_email_stage(),
        secret_stage(
            "database_url",
            "DATABASE_URL",
            "Postgres connection string (keep sslmode=require)",
            hint="  Paste the connection string from Neon, Render, or your own server.",
            required=True,
            validate=database_error,
        ),
        *_bot_stages(),
    ]
    return flow + memory_stages()


def memory_stages() -> list[Stage]:
    from ..llm.embedding_models import EMBEDDING_MODELS, embedding_model

    def choose_memory(context):
        context.say("  The selected provider receives eligible bot messages and recall queries.")
        current = context.plan.effective_embedding_model
        models = ("off", *(embedding_model(name) for name in EMBEDDING_MODELS), "custom")
        index = select_one(
            context.ui,
            "Search memory by meaning?",
            ["Off · Keep keyword search", *EMBEDDING_MODELS, "Other provider"],
            default_index=models.index(current) if current in models else 0,
        )
        context.plan.embedding_model = models[index]
        context.plan.semantic_memory = index != 0

    return [
        Stage("embedding_model", choose_memory, _noop),
        text_stage(
            "embedding_custom_model",
            "Other embedding model name",
            attribute="embedding_custom_model",
            required=True,
            visible=lambda context: context.plan.effective_embedding_model == "custom",
        ),
    ]
