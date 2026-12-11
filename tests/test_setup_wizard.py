"""The interactive setup wizard.

Two layers: the pure helpers (glyphs, catalogs, answers I/O, artifacts) and
the real prompt_toolkit applications driven headlessly with a pipe. The E2E
tests send only arrow keys, Space and Enter — never a typed y/n — and check
that Ctrl+C and Backspace leave nothing half-written.
"""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput
from rich.console import Console

from aether.setup import artifacts, brand, catalogs
from aether.setup.capabilities import Glyphs, color_enabled, glyphs, stdout_is_tty
from aether.setup.cli import main
from aether.setup.deploy import windows_command
from aether.setup.panel import build_panel, needs_build
from aether.setup.plan import (
    VAULT_DELEGATE_KEYS,
    SetupPlan,
    load_answers,
    write_answers,
    write_secrets,
)
from aether.setup.prompts import (
    UI,
    Cancelled,
    ChoiceList,
    GoBack,
    ask_secret,
    ask_text,
    hint_line,
    select_many,
    select_one,
)
from aether.setup.stages import SetupContext, Stage, build_flow, secret_stage
from aether.setup.wizard import collect, persist, preload_state, run_flow
from aether.vault.schema import b64u_encode

UNICODE = Glyphs(selected="●", unselected="○", pointer="❯", unicode=True)
ASCII = Glyphs(selected="(*)", unselected="( )", pointer=">", unicode=False)


def make_ui(pipe=None, *, color: bool = False, marks: Glyphs = UNICODE, output=None) -> UI:
    return UI(
        console=Console(record=True, no_color=True),
        glyphs=marks,
        color=color,
        input=pipe,
        output=output if output is not None else DummyOutput(),
    )


def record_ui() -> UI:
    return UI(console=Console(record=True), glyphs=UNICODE, color=False)


def ctx_for(plan: SetupPlan | None = None, secrets: dict[str, str] | None = None) -> SetupContext:
    return SetupContext(
        plan=plan or SetupPlan(),
        secrets=dict(secrets or {}),
        ui=record_ui(),
        root=catalogs.repo_root(),
    )


# -- capabilities ----------------------------------------------------------------


def test_stringio_is_not_a_tty() -> None:
    assert stdout_is_tty(io.StringIO()) is False


def test_no_color_disables_color_even_on_a_tty() -> None:
    class FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    assert color_enabled(FakeTTY(), env={"NO_COLOR": "1"}) is False
    assert color_enabled(FakeTTY(), env={}) is True


def test_glyphs_fall_back_to_ascii_when_requested(monkeypatch) -> None:
    class FakeTTY(io.StringIO):
        encoding = "utf-8"

        def isatty(self) -> bool:
            return True

    assert glyphs(FakeTTY(), env={}).unicode is True
    assert glyphs(FakeTTY(), env={"AETHER_ASCII": "1"}).unicode is False
    assert glyphs(io.StringIO(), env={}).unicode is False


# -- brand -----------------------------------------------------------------------


def test_logo_for_unicode_and_ascii() -> None:
    assert brand.logo_for(True) == brand.UNICODE_LOGO
    assert brand.logo_for(False) == brand.ASCII_LOGO


def test_gradient_logo_reveals_the_requested_rows() -> None:
    one = brand.gradient_logo(brand.UNICODE_LOGO, reveal=1)
    full = brand.gradient_logo(brand.UNICODE_LOGO)
    assert one.plain.count("\n") == 1
    assert full.plain.count("\n") == len(brand.UNICODE_LOGO)


def test_intro_frames_end_on_the_tagline() -> None:
    frames = list(brand.intro_frames(brand.UNICODE_LOGO))
    assert len(frames) == len(brand.UNICODE_LOGO) + 2
    buffer = io.StringIO()
    Console(file=buffer, no_color=True).print(frames[-1])
    assert brand.TAGLINE in buffer.getvalue()


def test_static_intro_does_not_sleep() -> None:
    buffer = io.StringIO()
    slept: list[float] = []
    brand.render_intro(
        Console(file=buffer, no_color=True),
        animate=False,
        unicode=True,
        sleep=slept.append,
    )
    assert slept == []
    assert "AETHER" in buffer.getvalue() or "▄▀█" in buffer.getvalue()


def test_animated_intro_sleeps_and_stays_under_budget() -> None:
    slept: list[float] = []
    brand.render_intro(
        Console(file=io.StringIO(), no_color=True),
        animate=True,
        unicode=True,
        sleep=slept.append,
    )
    assert len(slept) == len(brand.UNICODE_LOGO) + 2
    assert 0 < sum(slept) < 2.5


# -- prompts ---------------------------------------------------------------------


def test_single_choice_draws_circles_and_a_cursor() -> None:
    ui = make_ui(color=True)
    prompt = ChoiceList(ui, "Database", ["neon", "existing"], multi=False)
    text = "".join(fragment for _style, fragment in prompt._fragments())
    assert "●" in text and "○" in text  # the cursor row is selected
    styles = [style for style, _ in prompt._fragments()]
    assert "class:cursor" in styles
    assert "class:cursor class:circle-on" in styles
    assert "class:pointer" in styles


def test_choice_prompt_has_readable_spacing() -> None:
    prompt = ChoiceList(make_ui(), "Database", ["neon", "existing"], multi=False)
    text = "".join(fragment for _style, fragment in prompt._fragments())
    assert text.startswith("\n")  # a breath before the question
    assert "Database\n\n" in text  # and after it
    assert text.endswith("\n\n")  # room before the next output


def test_cursor_style_is_not_reverse_video() -> None:
    from aether.setup.theme import prompt_style

    rules = dict(getattr(prompt_style(True), "style_rules", []))
    assert "reverse" not in rules["cursor"]
    assert "underline" in rules["cursor"]


def test_multi_choice_can_show_several_selected() -> None:
    ui = make_ui()
    prompt = ChoiceList(ui, "Services", ["a", "b", "c"], multi=True, default_selected={0, 2})
    text = "".join(fragment for _style, fragment in prompt._fragments())
    assert text.count("●") == 2
    assert text.count("○") == 1
    assert "2 selected" in text


def test_ascii_fallback_marks() -> None:
    ui = make_ui(marks=ASCII)
    prompt = ChoiceList(ui, "q", ["a", "b"], multi=False)
    text = "".join(fragment for _style, fragment in prompt._fragments())
    assert "(*)" in text and "( )" in text


def test_hint_line_reads_plainly() -> None:
    assert hint_line(multi=False, unicode=True).startswith("↑↓ move")
    assert "space toggle" in hint_line(multi=True, unicode=True)
    assert "up/down" in hint_line(multi=True, unicode=False)


def test_select_one_moves_with_arrows_and_confirms_with_enter() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x1b[B\x1b[B\r")  # down, down, enter
        assert select_one(make_ui(pipe), "q", ["a", "b", "c"]) == 2


def test_select_one_space_confirms_the_highlighted_option() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x1b[B ")
        assert select_one(make_ui(pipe), "q", ["a", "b", "c"]) == 1


def test_select_many_toggles_with_space() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text(" \x1b[B \r")  # toggle a, down, toggle b, enter
        assert select_many(make_ui(pipe), "q", ["a", "b", "c"]) == [0, 1]


def test_backspace_goes_back() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x08")
        with pytest.raises(GoBack):
            select_one(make_ui(pipe), "q", ["a", "b"])


def test_ctrl_c_is_a_clean_keyboard_interrupt() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x03")
        with pytest.raises(KeyboardInterrupt):
            select_one(make_ui(pipe), "q", ["a", "b"])


def test_text_takes_the_default_on_enter() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r")
        assert ask_text(make_ui(pipe), "name", default="aether") == "aether"


def test_text_ctrl_c_is_a_clean_interrupt() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x03")
        with pytest.raises(KeyboardInterrupt):
            ask_text(make_ui(pipe), "name")


def test_secret_is_masked_in_the_rendered_prompt() -> None:
    stdout = io.StringIO()
    with create_pipe_input() as pipe:
        pipe.send_text("s3cr3t-value\r")
        value = ask_secret(make_ui(pipe, output=PlainTextOutput(stdout=stdout)), "API key")
    assert value == "s3cr3t-value"
    assert "s3cr3t-value" not in stdout.getvalue()  # the prompt never echoes it


# -- answers I/O -----------------------------------------------------------------


def test_toml_round_trip(tmp_path: Path) -> None:
    plan = SetupPlan(
        database_mode="neon",
        llm_provider="openai",
        llm_model="openai/gpt-5.1",
        services=["Web search"],
        apps=["gmail"],
        channels=["telegram"],
        plan="starter",
        local_copy=True,
    )
    path = write_answers(tmp_path / "answers.toml", plan)
    loaded, secrets = load_answers(path)
    assert loaded == SetupPlan(database_mode=plan.database_mode, plan=plan.plan, local_copy=True)
    assert plan.llm_model not in path.read_text()
    assert secrets == {}


def test_legacy_env_answers_still_load(tmp_path: Path) -> None:
    path = tmp_path / "answers.env"
    path.write_text(
        "DATABASE_MODE=existing\n"
        "LLM_PROVIDER=gemini\n"
        "SERVICES=Web search,Voice-note transcription\n"
        "APPS=gmail,calendar\n"
        "LOCAL_COPY=yes\n"
        "DATABASE_URL=postgresql://user:pass@host/db?sslmode=require\n"
    )
    plan, secrets = load_answers(path)
    assert plan.database_mode == "existing"
    assert plan.llm_provider == "gemini"
    assert plan.services == ["Web search", "Voice-note transcription"]
    assert plan.apps == ["gmail", "calendar"]
    assert plan.local_copy is True
    assert secrets["DATABASE_URL"].startswith("postgresql://")


def test_secrets_file_is_owner_only(tmp_path: Path) -> None:
    path = write_secrets(tmp_path / "secrets.env", {"AETHER_TOKEN": "abc"})
    assert path.read_text() == "AETHER_TOKEN=abc\n"
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600


# -- catalogs --------------------------------------------------------------------


def test_providers_come_from_the_config() -> None:
    assert "anthropic" in catalogs.providers()


def test_services_make_choices_but_never_screen_capture_or_semantic_memory() -> None:
    services = [choice.label for choice in catalogs.optional_services(catalogs.repo_root())]
    assert any(label == "Web search" for label in services)
    assert not any("Screen capture" in label for label in services)
    assert not any("Semantic memory" in label for label in services)


def test_direct_apps_and_channels() -> None:
    app_keys = {choice.key for choice in catalogs.direct_apps()}
    assert {"gmail", "calendar", "github"}.issubset(app_keys)
    channel_keys = {choice.key for choice in catalogs.chat_channels()}
    assert {"telegram", "discord"}.issubset(channel_keys)


def test_apply_dependencies_clears_unselected_services() -> None:
    plan = SetupPlan(services=[], image_provider="gemini", workbench_provider="modal")
    catalogs.apply_dependencies(plan)
    assert plan.image_provider == "none"
    assert plan.workbench_provider == "none"


# -- artifacts -------------------------------------------------------------------


def test_build_env_only_exports_bootstrap_inputs() -> None:
    env = artifacts.build_env(
        {
            "DATABASE_URL": "postgresql://example/scratch",
            "AETHER_VAULT_REQUEST_SIGNING_KEY": "request-signer",
            "ANTHROPIC_KEY": "private-model-credential",
            "AETHER_TOKEN": "retired-panel-credential",
            "AETHER_CONFIG_B64": "private-config",
        },
    )
    assert env == {
        "DATABASE_URL": "postgresql://example/scratch",
        "AETHER_VAULT_REQUEST_SIGNING_KEY": "request-signer",
    }


def test_render_yaml_uses_docker_and_prompts_for_secrets() -> None:
    free = artifacts.render_yaml(SetupPlan(plan="free"))
    paid = artifacts.render_yaml(SetupPlan(plan="starter", service_name="my-aether"))
    assert "runtime: docker" in free
    assert "dockerfilePath: ./Dockerfile" in free
    assert "buildCommand:" not in free
    assert "startCommand:" not in free
    assert "sync: false" in free
    assert "disk:" not in free
    assert "disk:" not in paid
    assert "name: my-aether" in paid


# -- the flow --------------------------------------------------------------------


def test_flow_collects_hosting_and_bot_configuration() -> None:
    keys = [stage.key for stage in build_flow(ctx_for())]
    assert keys[0:2] == ["setup_target", "database"]
    assert keys.index("database_url") < keys.index("chat_channel")
    assert "telegram_bot_token" in keys and "discord_bot_token" in keys
    assert set(keys).isdisjoint({"model", "provider_key", "gemini_key", "apps"})


def test_render_api_key_is_asked_before_the_service_name() -> None:
    keys = [stage.key for stage in build_flow(ctx_for())]
    assert keys.index("render_api_key") < keys.index("service_name")


def test_windows_deploy_command_quotes_every_space(monkeypatch) -> None:
    monkeypatch.setenv("COMSPEC", r"C:\Windows\system32\cmd.exe")
    command = windows_command(
        Path(r"D:\My Projects\Aether\scripts\deploy.bat"),
        [
            "--answers",
            r"C:\Users\Vedant Pardeshi\.aether-setup\answers.env",
            "--non-interactive",
        ],
    )
    # the call goes through `call` so cmd does not stop at the first space
    assert command[1:3] == ["/c", "call"]
    line = subprocess.list2cmdline(command)
    assert 'call "D:\\My Projects\\Aether\\scripts\\deploy.bat"' in line
    assert '"C:\\Users\\Vedant Pardeshi\\.aether-setup\\answers.env"' in line


def test_windows_engine_reads_itself_before_parsing_args() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "deploy.bat").read_text(encoding="utf-8")
    # the helper path is captured before SHIFT moves %0; the read uses it
    assert 'set "SELF=%~f0"' in script
    assert "$p=$env:SELF" in script
    after_args = script.split(":parse_args", 1)[1]
    assert "%~f0" not in after_args


def test_windows_engine_keeps_credentials_out_of_temporary_files() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "deploy.bat").read_text(encoding="utf-8")
    assert "RUNENV" not in script
    assert "[Environment]::GetEnvironmentVariable" in script


def test_a_render_service_name_must_be_subdomain_safe() -> None:
    from aether.setup.validation import render_service_name_error

    message = render_service_name_error("My Aether", "rnd-key")
    assert message is not None and "lowercase" in message


def test_a_live_onrender_subdomain_is_refused(monkeypatch) -> None:
    from aether.setup import validation

    class Response:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

        def json(self):
            return []

    monkeypatch.setattr(validation, "_installed", lambda *modules: True)
    monkeypatch.setattr("httpx.get", lambda url, **kwargs: Response(200))
    validation.use_network(True)
    message = validation.render_service_name_error("aether", "rnd-key")
    assert message is not None and "already taken" in message


def test_a_taken_render_service_name_is_refused(monkeypatch) -> None:
    from aether.setup import validation

    class Response:
        def __init__(self, payload, status_code: int = 200) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    def fake_get(url, **kwargs):
        if "onrender.com" in url:
            name = url.removeprefix("https://").removesuffix(".onrender.com")
            return Response([], status_code=200 if name == "taken" else 404)
        if url.endswith("/owners"):
            return Response([{"owner": {"id": "tea-1"}, "cursor": "c"}])
        return Response([{"service": {"name": "taken"}, "cursor": "c"}])

    monkeypatch.setattr(validation, "_installed", lambda *modules: True)
    monkeypatch.setattr("httpx.get", fake_get)
    validation.use_network(True)
    assert validation.render_service_name_error("taken", "rnd-key") is not None
    assert validation.render_service_name_error("free-name", "rnd-key") is None


def test_dependent_questions_appear_only_when_relevant() -> None:
    ctx = ctx_for()
    stages = {stage.key: stage for stage in build_flow(ctx)}
    assert not stages["repo_url"].visible(ctx)
    ctx.plan.setup_target = "render"
    assert not stages["repo_url"].visible(ctx)
    ctx.plan.deploy_source = "fork"
    assert stages["repo_url"].visible(ctx)
    ctx.plan.uptime_mode = "email"
    assert stages["alert_email"].visible(ctx)


def test_non_interactive_mode_fills_defaults() -> None:
    ctx = ctx_for()
    run_flow(ctx, interactive=False, stages=build_flow(ctx))
    assert ctx.plan.database_mode == "neon"
    assert ctx.plan.llm_provider == "anthropic"
    assert ctx.plan.llm_model
    assert ctx.plan.plan == "free"


def test_back_navigation_revisits_the_previous_stage() -> None:
    calls: list[str] = []
    first = Stage("a", lambda ctx: calls.append("a"), lambda ctx: None)
    second_calls = 0

    def second(ctx: SetupContext) -> None:
        nonlocal second_calls
        second_calls += 1
        calls.append("b")
        if second_calls == 1:
            raise GoBack

    second_stage = Stage("b", second, lambda ctx: None)
    run_flow(ctx_for(), interactive=True, stages=[first, second_stage])
    assert calls == ["a", "b", "a", "b"]


def test_back_at_the_first_question_cancels() -> None:
    first = Stage("a", lambda ctx: (_ for _ in ()).throw(GoBack()), lambda ctx: None)
    with pytest.raises(Cancelled):
        run_flow(ctx_for(), interactive=True, stages=[first])


def test_ctrl_c_becomes_a_clean_cancellation() -> None:
    first = Stage(
        "a",
        lambda ctx: (_ for _ in ()).throw(KeyboardInterrupt()),
        lambda ctx: None,
    )
    with pytest.raises(Cancelled):
        run_flow(ctx_for(), interactive=True, stages=[first])


def test_required_secret_reprompts_and_rejects_placeholders() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r" + "change-me\r" + "real-value\r")
        ctx = SetupContext(plan=SetupPlan(), secrets={}, ui=make_ui(pipe))
        secret_stage("key", "KEY", "Key", required=True).run(ctx)
    assert ctx.secrets["KEY"] == "real-value"


def test_optional_secret_can_be_skipped() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r")
        ctx = SetupContext(plan=SetupPlan(), secrets={}, ui=make_ui(pipe))
        secret_stage("key", "KEY", "Key").run(ctx)
    assert "KEY" not in ctx.secrets


# -- persistence -----------------------------------------------------------------


def test_persist_writes_every_artifact(tmp_path: Path) -> None:
    ctx = ctx_for()
    ctx.secrets["DATABASE_URL"] = "postgresql://x"
    result = persist(ctx, tmp_path)
    for path in (
        result.answers_path,
        result.env_answers_path,
        result.secrets_path,
        result.render_path,
    ):
        assert path is not None and path.is_file()
    assert 'database_mode = "neon"' in result.answers_path.read_text()
    assert "DATABASE_MODE=neon" in result.env_answers_path.read_text()


def test_preload_state_reads_an_earlier_run(tmp_path: Path) -> None:
    persist(ctx_for(), tmp_path)
    plan, secrets = preload_state(tmp_path)
    assert plan is not None and plan.database_mode == "neon"
    assert "AETHER_TOKEN" not in secrets


def test_legacy_resume_cannot_reemit_private_settings(tmp_path: Path) -> None:
    legacy = {
        "AETHER_ENCRYPTION_KEY": "legacy-content-canary",
        "TOKEN_ENC_KEY": "legacy-oauth-canary",
        "AETHER_TOKEN": "legacy-panel-canary",
        "AETHER_CONFIG_B64": "legacy-config-canary",
        "OPENAI_KEY": "legacy-processor-canary",
    }
    (tmp_path / "secrets.env").write_text(
        "DATABASE_URL=postgresql://example/scratch\n"
        + "".join(f"{key}={value}\n" for key, value in legacy.items())
    )
    _, resumed = preload_state(tmp_path)
    ctx = ctx_for()
    assert resumed == {}
    ctx.secrets["DATABASE_URL"] = "postgresql://example/scratch"
    ctx.plan.llm_model = "private-model-canary"
    result = persist(ctx, tmp_path / "release")
    assert result.secrets == {"DATABASE_URL": "postgresql://example/scratch"}
    for path in (tmp_path / "release").iterdir():
        body = path.read_text()
        assert not any(value in body for value in legacy.values())
        assert "private-model-canary" not in body
    assert not (tmp_path / "release" / "config.generated.yaml").exists()
    assert "legacy-content-canary" in (tmp_path / "secrets.env").read_text()


# -- prompt rendering ------------------------------------------------------------


def test_choice_prompts_hide_the_stray_block_cursor() -> None:
    app = ChoiceList(make_ui(), "Question", ["A", "B"], multi=False)._build()
    assert app.layout.container.content.show_cursor is False


def test_a_key_hint_opens_its_page(monkeypatch) -> None:
    from aether.setup import links

    opened: list[str] = []
    monkeypatch.setattr(links.webbrowser, "open", lambda url, new=0: opened.append(url) or True)
    links.use_browser(True)
    assert links.open_hint("  https://t.me/BotFather") is True
    assert opened == ["https://t.me/BotFather"]


# -- local panel -----------------------------------------------------------------


def test_a_wheel_without_webapp_has_nothing_to_build(tmp_path: Path) -> None:
    assert needs_build(tmp_path) is False
    assert build_panel(tmp_path) is None


def test_a_fresh_checkout_needs_the_panel_built(tmp_path: Path) -> None:
    (tmp_path / "webapp").mkdir()
    (tmp_path / "webapp" / "package.json").write_text("{}", encoding="utf-8")
    assert needs_build(tmp_path) is True


def test_a_missing_node_reports_the_fix(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "webapp").mkdir()
    (tmp_path / "webapp" / "package.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("AETHER_SETUP_SKIP_PANEL", raising=False)
    monkeypatch.setattr("aether.setup.panel.shutil.which", lambda name: None)
    assert "Node 22" in build_panel(tmp_path)


def test_the_opt_out_skips_the_build(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "webapp").mkdir()
    (tmp_path / "webapp" / "package.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AETHER_SETUP_SKIP_PANEL", "1")
    assert build_panel(tmp_path) is None


# -- CLI -------------------------------------------------------------------------


def test_cli_without_a_tty_explains_the_flags() -> None:
    stream = io.StringIO()
    assert main(["--no-animation"], stream=stream) == 2
    assert "--answers answers.toml" in stream.getvalue()
    assert "--yes" in stream.getvalue()


def test_cli_yes_without_required_values_fails_fast(tmp_path: Path) -> None:
    stream = io.StringIO()
    assert main(["--yes", "--no-animation", "--state-dir", str(tmp_path)], stream=stream) == 2
    assert not (tmp_path / "answers.toml").exists()
    assert "DATABASE_URL" in stream.getvalue()


def test_cli_answers_with_secrets_writes_state(tmp_path: Path) -> None:
    source = tmp_path / "answers.env"
    source.write_text(
        "SETUP_TARGET=local\n"
        "CHANNELS=telegram\n"
        "SEMANTIC_MEMORY=no\n"
        "LLM_PROVIDER=anthropic\n"
        "LLM_MODEL=claude-opus-5\n"
        "DATABASE_URL=postgresql://x\n"
        "AETHER_VAULT_REQUEST_SIGNING_KEY=synthetic-request-signer\n"
        "TELEGRAM_BOT_TOKEN=123:abc\n"
        "TELEGRAM_INGRESS_OWNERS=1234\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    assert (
        main(
            [
                "--answers",
                str(source),
                "--no-animation",
                "--state-dir",
                str(state),
                "--prepare-only",
            ],
            stream=io.StringIO(),
        )
        == 0
    )
    assert (state / "answers.toml").is_file()
    assert (state / "deployment.env").is_file()
    assert not (state / "config.generated.yaml").exists()


def test_cli_dry_run_writes_nothing(tmp_path: Path) -> None:
    assert main(["--yes", "--dry-run", "--state-dir", str(tmp_path)], stream=io.StringIO()) == 2
    assert list(tmp_path.iterdir()) == []


def test_retry_reuses_the_saved_render_service_and_signer(tmp_path, monkeypatch) -> None:
    state = tmp_path / "operator profile"
    ctx = ctx_for(SetupPlan(setup_target="render"), dict(_LOCKED))
    persist(ctx, state)
    launched = []

    def launch(console, result, root, state_dir, *, force, interactive):
        assert not interactive
        launched.append((result, state_dir, force))
        return 0

    monkeypatch.setattr("aether.setup.cli._launch", launch)
    monkeypatch.setattr("aether.setup.cli.collect", lambda **kwargs: pytest.fail("asked again"))
    assert main(["--yes", "--force", "--state-dir", str(state)], stream=io.StringIO()) == 0
    ((result, state_dir, force),) = launched
    assert (state_dir, force) == (state, True)
    assert result.secrets == _LOCKED


@pytest.mark.parametrize("target", ["local", "render"])
def test_existing_install_accepts_worker_pins_and_reuses_them(tmp_path, monkeypatch, target):
    if target == "local" and os.sys.platform != "linux":
        pytest.skip("Local hosting requires Linux")
    initial = {**_LOCKED, "RENDER_API_KEY": "synthetic-render-token"}
    plan = SetupPlan(setup_target=target, public_origin="https://aether.example")
    persist(ctx_for(plan, initial), tmp_path)
    launches = []

    def launch(console, result, root, state_dir, *, force, interactive):
        launches.append((result, force))
        return 0

    monkeypatch.setattr("aether.setup.cli._launch", launch)
    pins = dict(
        zip(
            VAULT_DELEGATE_KEYS,
            ("https://worker.example", b64u_encode(bytes(65)), b64u_encode(bytes(32))),
            strict=True,
        )
    )
    worker_origin = VAULT_DELEGATE_KEYS[0]
    monkeypatch.setenv(worker_origin, pins[worker_origin])
    args = ["--yes", "--state-dir", str(tmp_path)]
    buffer = io.StringIO()
    assert main(args, stream=buffer) == 2
    assert "both public keys together" in buffer.getvalue()
    assert not launches
    assert preload_state(tmp_path)[1] == initial

    for key, value in pins.items():
        monkeypatch.setenv(key, value)
    assert main(args, stream=io.StringIO()) == 0
    assert launches[0][0].secrets == {**initial, **pins}
    assert launches[0][1] is True
    answers = (tmp_path / "answers.toml").read_text()
    blueprint = (tmp_path / "render.yaml").read_text()
    for key, value in pins.items():
        assert key not in answers
        assert f"- key: {key}\n        sync: false" in blueprint
        assert value not in blueprint
        monkeypatch.delenv(key)
    assert main(args, stream=io.StringIO()) == 0
    assert launches[1][0].secrets == {**initial, **pins}
    assert launches[1][1] is False


def test_scripted_setup_rejects_malformed_worker_pins():
    ctx = collect(
        ui=record_ui(),
        secrets={**_LOCKED, **dict.fromkeys(VAULT_DELEGATE_KEYS, "bad-value")},
        interactive=False,
    )
    assert len(ctx.problems) == 3
    assert all(
        any(problem.startswith(key) for problem in ctx.problems) for key in VAULT_DELEGATE_KEYS
    )


# -- end to end: only arrows, Space and Enter ------------------------------------

_LOCKED = {
    "DATABASE_URL": "postgresql://example/scratch",
    "AETHER_VAULT_REQUEST_SIGNING_KEY": "synthetic-request-signer",
    "AETHER_VAULT_INGRESS_IDENTITY_KEY": "a" * 43,
    "TELEGRAM_BOT_TOKEN": "123:real-token",
    "TELEGRAM_INGRESS_OWNERS": "[1234]",
}


def _ctx_locked(pipe):
    return collect(
        ui=make_ui(pipe),
        root=catalogs.repo_root(),
        interactive=True,
        secrets=dict(_LOCKED),
        locked_secrets=set(_LOCKED),
    )


def test_e2e_enter_through_the_whole_flow() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r" * 3)
        ctx = _ctx_locked(pipe)
    assert ctx.plan.setup_target == "local"
    assert ctx.plan.database_mode == "neon"
    assert ctx.plan.effective_embedding_model == "off"
    assert not ctx.problems


def test_e2e_arrow_keys_pick_a_different_option() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r\x1b[B\r\r")
        ctx = _ctx_locked(pipe)
    assert ctx.plan.database_mode == "existing"


def test_e2e_ctrl_c_cancels_cleanly() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\x03")
        with pytest.raises(Cancelled):
            collect(ui=make_ui(pipe), root=catalogs.repo_root(), interactive=True)


def test_e2e_backspace_returns_to_the_previous_question() -> None:
    with create_pipe_input() as pipe:
        pipe.send_text("\r\x08\r\r\r")
        ctx = _ctx_locked(pipe)
    assert ctx.plan.database_mode == "neon"


@pytest.mark.parametrize(
    "stale",
    ["runtime", "dockerfile", "context", "command", "env", "secret-file", "env-group", "identity"],
)
def test_existing_deployment_is_checked_before_update(stale):
    from aether.setup.deploy import check_existing_service

    service_id = "srv-test"
    signer = {"key": "AETHER_VAULT_REQUEST_SIGNING_KEY", "value": "existing-signer"}
    database = {"key": "DATABASE_URL", "value": "postgresql://example/shadow"}
    responses = {
        f"/services/{service_id}": {
            "ownerId": "tea-test",
            "serviceDetails": {
                "runtime": "docker",
                "envSpecificDetails": {"dockerfilePath": "./Dockerfile", "dockerContext": "."},
            },
        },
        f"/services/{service_id}/env-vars?limit=100": [
            {"envVar": signer},
            {"envVar": database},
        ],
        f"/services/{service_id}/secret-files?limit=1": [],
        "/env-groups?ownerId=tea-test&limit=100": [],
    }
    desired = {entry["key"]: entry["value"] for entry in (database, signer)}
    check_existing_service(responses.__getitem__, service_id, desired)

    details = responses[f"/services/{service_id}"]["serviceDetails"]
    if stale == "runtime":
        details["runtime"] = "python"
    elif stale == "dockerfile":
        details["envSpecificDetails"]["dockerfilePath"] = "Other.Dockerfile"
    elif stale == "context":
        details["envSpecificDetails"]["dockerContext"] = "unreviewed"
    elif stale == "command":
        details["envSpecificDetails"]["dockerCommand"] = "restore legacy config"
    elif stale == "env":
        responses[f"/services/{service_id}/env-vars?limit=100"].append(
            {"envVar": {"key": "AETHER_ENCRYPTION_KEY", "value": "legacy-material"}}
        )
    elif stale == "secret-file":
        responses[f"/services/{service_id}/secret-files?limit=1"].append(
            {"secretFile": {"name": "legacy-config", "content": "legacy-material"}}
        )
    elif stale == "env-group":
        responses["/env-groups?ownerId=tea-test&limit=100"].append(
            {"serviceLinks": [{"id": service_id}]}
        )
    else:
        desired["DATABASE_URL"] = "postgresql://example/legacy"

    with pytest.raises(ValueError) as failure:
        check_existing_service(responses.__getitem__, service_id, desired)
    assert "legacy-material" not in str(failure.value)


@pytest.mark.parametrize("target", ["render", "local"])
def test_upgrade_of_unversioned_phone_vault_setup(tmp_path, monkeypatch, target):
    if target == "local" and os.sys.platform != "linux":
        pytest.skip("Local hosting requires Linux")
    state = tmp_path / "older setup"
    initial = {**_LOCKED, "RENDER_API_KEY": "synthetic-token"}
    plan = SetupPlan(setup_target=target, public_origin="https://existing.example")
    persist(ctx_for(plan, initial), state)
    answers = state / "answers.toml"
    original = "\n".join(
        line
        for line in answers.read_text().splitlines()
        if not line.startswith(("setup_version", "embedding_"))
    )
    answers.write_text(original)
    service = state / "deployment-state.env"
    if target == "render":
        service.write_text("SERVICE_ID=srv-original\nSERVICE_URL=https://existing.example\n")
    args = ["--upgrade", "--state-dir", str(state), "--yes"]
    launched = []

    def launch(console, result, root, state_dir, *, force, interactive):
        assert force and not interactive and state_dir == state
        assert result.existing_service == ("srv-original" if target == "render" else "")
        assert result.secrets == initial and result.plan == plan
        launched.append(result)
        return 1 if len(launched) == 1 else 0

    monkeypatch.setattr("aether.setup.cli._launch", launch)
    assert main([*args, "--dry-run"], stream=io.StringIO()) == 0
    assert answers.read_text() == original
    assert main(args, stream=io.StringIO()) == 1
    assert 'setup_version = "0.2.1"' in answers.read_text()
    assert main(args, stream=io.StringIO()) == 0
    assert len(launched) == 2
    if target == "render":
        service.unlink()
        assert main(args, stream=io.StringIO()) == 2
        assert len(launched) == 2


def test_upgrade_refuses_unknown_version_or_missing_installation(tmp_path):
    args = ["--upgrade", "--yes", "--state-dir", str(tmp_path)]
    assert main(args, stream=io.StringIO()) == 2
    assert not list(tmp_path.iterdir())
    persist(ctx_for(SetupPlan(), _LOCKED), tmp_path)
    path = tmp_path / "answers.toml"
    for version in ("0.1.0", "99.0.0"):
        saved = f'setup_version = "{version}"\nsetup_target = "local"\n'
        path.write_text(saved)
        assert main(args, stream=io.StringIO()) == 2
        assert path.read_text() == saved


def test_upgrade_offers_new_options_once(tmp_path):
    from aether.setup.upgrade import upgrade_steps

    plan = SetupPlan(setup_target="local")
    persist(ctx_for(plan, _LOCKED), tmp_path)
    answers = tmp_path / "answers.toml"
    answers.write_text('setup_target = "local"\n')
    assert [stage.key for stage in upgrade_steps(tmp_path, plan, _LOCKED)] == [
        "embedding_model",
        "embedding_custom_model",
    ]
    plan.embedding_model = "off"
    assert upgrade_steps(tmp_path, plan, _LOCKED) == []
    persist(ctx_for(plan, _LOCKED), tmp_path)
    assert upgrade_steps(tmp_path, plan, _LOCKED) == []
