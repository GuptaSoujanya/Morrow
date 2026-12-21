import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import ModuleType

import pytest

from common import ai_cli, config, llm
from common.models import Settings


class StubGoClient:
    label = "OpenCode Go"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def available(self) -> bool:
        return bool(self.settings.opencode_go_api_key)

    def complete_text(self, prompt: str) -> str:
        pytest.fail("Unexpected Go text request")


@pytest.fixture(autouse=True)
def _isolated_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LLM_BACKEND", "PIPELINE_AI_CLI", "MORROW_DAILY_CODEX", "LLM_MODEL",
                 "LLM_API_KEY", "LLM_BASE_URL", "OPENCODE_GO_API_KEY", "OPENCODE_GO_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ai_cli, "shutdown_event", None)
    monkeypatch.setattr(ai_cli.shutil, "which", lambda name: name if name == "claude" else None)
    monkeypatch.setattr(ai_cli.os_compat, "popen_group", lambda *args, **kwargs: pytest.fail("Unexpected CLI"))
    monkeypatch.setattr(llm.urllib.request, "urlopen", lambda *args, **kwargs: pytest.fail("Unexpected network"))
    adapter = ModuleType("common.opencode_go")
    setattr(adapter, "OpenCodeGoClient", StubGoClient)
    monkeypatch.setitem(sys.modules, adapter.__name__, adapter)


@pytest.mark.parametrize("selection", ["explicit", "settings", "environment"])
def test_go_text_selection_beats_legacy_web_cli(selection: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPELINE_AI_CLI", "claude")
    settings = None
    cli = None
    if selection == "environment":
        monkeypatch.setenv("LLM_BACKEND", "opencode-go")
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_API_KEY", "generic-key")
        monkeypatch.setenv("LLM_TIMEOUT_S", "15")
        assert ai_cli.chosen_cli(web=False) == "opencode-go"
        assert ai_cli.chosen_cli(web=True) == "claude"
        load_settings = config.load_settings

        def load_synthetic_settings() -> Settings:
            return load_settings(str(tmp_path / "synthetic.env"))

        monkeypatch.setattr(config, "load_settings", load_synthetic_settings)
    else:
        cli = "opencode-go" if selection == "explicit" else None
        settings = Settings(llm_backend="openai" if cli else "opencode-go", llm_model="not-a-go-model",
                            opencode_go_api_key="synthetic-key", llm_timeout_s=15)

    def answer(client: StubGoClient, prompt: str) -> str:
        assert client.available() and client.settings.llm_backend == "opencode-go"
        assert client.settings.llm_timeout_s == 20
        assert client.settings.opencode_go_model == ""
        assert prompt == "Draft a synthetic answer"
        return "A Go answer"

    monkeypatch.setattr(StubGoClient, "complete_text", answer)
    assert ai_cli.ask("Draft a synthetic answer", cli=cli, web=False, timeout_s=20, settings=settings) == "A Go answer"


def test_explicit_go_loads_key_from_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("OPENCODE_GO_API_KEY=synthetic-file-key\n", encoding="utf-8")
    monkeypatch.setattr(os, "environ", os.environ.copy())
    load_settings = config.load_settings
    monkeypatch.setattr(config, "load_settings", lambda: load_settings(str(dotenv)))

    def answer(client: StubGoClient, prompt: str) -> str:
        assert client.settings.opencode_go_api_key == "synthetic-file-key"
        return "A Go answer"

    monkeypatch.setattr(StubGoClient, "complete_text", answer)
    assert ai_cli.ask("Draft", cli="opencode-go", web=False) == "A Go answer"


@pytest.mark.parametrize("wanted,backend", [("claude", "opencode-go"), (None, "claude-cli")])
def test_explicit_cli_or_workspace_backend_takes_precedence_over_go_env(
    wanted: str | None, backend: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_BACKEND", "opencode-go")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "synthetic-key")
    assert ai_cli.chosen_cli("claude", web=False) == "claude"

    def launch(command: list[str], **kwargs: str) -> subprocess.Popen[str]:
        assert command[0] == "claude"
        raise OSError("synthetic CLI launch failure")

    monkeypatch.setattr(ai_cli.os_compat, "popen_group", launch)
    with pytest.raises(ai_cli.AIError, match="claude could not be started"):
        ai_cli.ask("Draft", cli=wanted, web=False, settings=Settings(llm_backend=backend))


def test_go_web_selection_fails_without_dispatch_and_default_team_stays_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BACKEND", "opencode-go")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "synthetic-key")
    assert ai_cli.team() == ["claude"]
    assert ai_cli.chosen_cli("opencode-go", web=True) == ""
    assert ai_cli.chosen_cli("opencode-go", web=False) == "opencode-go"
    with pytest.raises(ai_cli.AIError, match="text-only"):
        ai_cli.ask("Research", cli="opencode-go", settings=Settings(opencode_go_api_key="synthetic-key"))


def test_go_configured_without_research_cli_explains_text_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_cli.shutil, "which", lambda name: None)
    monkeypatch.setenv("LLM_BACKEND", "opencode-go")
    with pytest.raises(ai_cli.AIError, match="OpenCode Go is text-only"):
        ai_cli.ask("Research")


@pytest.mark.parametrize("wanted", [None, "opencode-go"])
def test_go_missing_key_error_does_not_fall_back_to_generic_api(
    wanted: str | None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("LLM_BACKEND", "opencode-go")
    monkeypatch.setenv("LLM_API_KEY", "generic-key")
    monkeypatch.setenv("LLM_MODEL", "generic-model")
    monkeypatch.setenv("PIPELINE_AI_CLI", "claude")
    settings = Settings(llm_backend="opencode-go", llm_api_key="generic-key", llm_model="generic-model")

    assert ai_cli.chosen_cli(wanted, web=False) == ""
    with pytest.raises(ai_cli.AIError, match="OPENCODE_GO_API_KEY") as caught:
        ai_cli.ask("Draft", cli=wanted, web=False, settings=settings)
    assert "generic-key" not in str(caught.value) + caplog.text


def test_daily_marker_never_falls_back_to_go_when_codex_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.setenv("LLM_BACKEND", "opencode-go")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "synthetic-key")
    settings = Settings(llm_backend="opencode-go", opencode_go_api_key="synthetic-key")
    assert ai_cli.chosen_cli(web=False) == ""
    with pytest.raises(ai_cli.AIError, match="Codex CLI"):
        ai_cli.ask("Draft", web=False, settings=settings)
    monkeypatch.setattr(ai_cli.shutil, "which", lambda name: name)
    assert ai_cli.chosen_cli(web=False) == "codex"


@pytest.mark.parametrize("quota,error_type", [(True, ai_cli.QuotaError), (False, ai_cli.AIError)])
def test_go_text_propagates_adapter_failure(quota: bool, error_type: type[ai_cli.AIError],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(client: StubGoClient, prompt: str) -> str:
        raise llm.LLMRequestError("synthetic request failure", quota=quota)

    monkeypatch.setattr(StubGoClient, "complete_text", fail)
    with pytest.raises(error_type, match="synthetic request failure") as caught:
        ai_cli.ask("Draft", cli="opencode-go", web=False, settings=Settings(opencode_go_api_key="synthetic-key"))
    assert type(caught.value) is error_type


def test_go_does_not_return_a_reply_after_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = Event()

    def answer(client: StubGoClient, prompt: str) -> str:
        stop.set()
        return "Do not deliver"

    monkeypatch.setattr(StubGoClient, "complete_text", answer)
    with pytest.raises(ai_cli.AIError, match="cancelled"):
        ai_cli.ask("Draft", cli="opencode-go", web=False, cancel_event=stop,
                   settings=Settings(opencode_go_api_key="synthetic-key"))
