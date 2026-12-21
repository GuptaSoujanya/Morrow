import sys
from pathlib import Path
from types import ModuleType

import pytest

from common import config, llm, model_check
from common.models import Settings


@pytest.fixture
def go_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    env = tmp_path / "synthetic.env"
    env.write_text("LLM_BACKEND=opencode-go\n", encoding="utf-8")
    for name in ("LLM_BACKEND", "OPENCODE_GO_API_KEY", "OPENCODE_GO_MODEL"):
        # Record even originally absent values for teardown after dotenv writes them.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    monkeypatch.setenv("BROWSER_PROFILE_DIR", "")
    monkeypatch.setenv("MORROW_USER_DIR", str(tmp_path / "user"))
    monkeypatch.setenv("MORROW_DATABASE_DIR", str(tmp_path / "database"))
    monkeypatch.setenv("LLM_MODEL", "generic-model")
    monkeypatch.setenv("LLM_API_KEY", "generic-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://generic.example.test")
    return env


def test_go_settings_do_not_inherit_generic_provider_values(go_env: Path) -> None:
    settings = config.load_settings(str(go_env))
    assert settings.llm_backend == "opencode-go"
    assert (settings.opencode_go_model, settings.opencode_go_api_key) == ("", "")


def test_go_settings_read_dedicated_env_and_keep_key_out_of_repr(go_env: Path) -> None:
    go_env.write_text(
        "LLM_BACKEND=opencode-go\nOPENCODE_GO_MODEL=go-test-model\nOPENCODE_GO_API_KEY=go-test-key\n",
        encoding="utf-8",
    )
    settings = config.load_settings(str(go_env))
    assert (settings.opencode_go_model, settings.opencode_go_api_key) == ("go-test-model", "go-test-key")
    assert "go-test-key" not in repr(settings)


class StubGoClient(llm.LLMClient):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def available(self) -> bool:
        return bool(self.settings.opencode_go_api_key)


@pytest.fixture
def go_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    adapter = ModuleType("common.opencode_go")
    setattr(adapter, "OpenCodeGoClient", StubGoClient)
    monkeypatch.setitem(sys.modules, adapter.__name__, adapter)


def test_factory_selects_go_only_when_explicitly_requested(go_adapter: None) -> None:
    settings = Settings(llm_backend="opencode-go", opencode_go_api_key="go-test-key")
    client = llm.build_client(settings)
    assert isinstance(client, StubGoClient) and client.settings is settings
    assert isinstance(llm.build_client(Settings(llm_backend="none", opencode_go_api_key="go-test-key")), llm.NullClient)


def test_unavailable_go_does_not_fall_back(go_adapter: None) -> None:
    settings = Settings(llm_backend="opencode-go", llm_api_key="generic-key", llm_model="generic-model")
    assert isinstance(llm.build_client(settings), llm.NullClient)


@pytest.mark.parametrize("codex_on_path", [True, False])
def test_daily_forces_codex_before_importing_go(monkeypatch: pytest.MonkeyPatch, codex_on_path: bool) -> None:
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.setitem(sys.modules, "common.opencode_go", None)
    monkeypatch.setattr(llm.shutil, "which", lambda name: name if codex_on_path else None)
    settings = Settings(llm_backend="opencode-go", llm_model="stale-model", opencode_go_model="go-only-model",
                        opencode_go_api_key="go-test-key", llm_timeout_s=17)

    client = llm.build_client(settings)
    if codex_on_path:
        assert isinstance(client, llm.CodexCLIClient)
        assert client.settings.llm_model == "" and client.settings.llm_timeout_s == 17
    else:
        assert isinstance(client, llm.NullClient)


def test_model_check_names_the_missing_dedicated_key_without_importing_go(
    go_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "common.opencode_go", None)
    assert model_check.main(["--env", str(go_env)]) == 1
    assert "OPENCODE_GO_API_KEY" in capsys.readouterr().out


def test_model_check_does_not_probe_go_during_daily(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.setitem(sys.modules, "common.opencode_go", None)
    settings = Settings(llm_backend="opencode-go", opencode_go_api_key="go-test-key")
    said: list[str] = []

    assert not model_check.check(settings, said.append)
    assert "Daily Flow" in " ".join(said)


@pytest.mark.parametrize("result,exit_code,advice", [
    ('{"ok": true}', 0, "OpenCode Go"),
    ("untrusted provider text: go-test-key", 1, "OPENCODE_GO_MODEL"),
    (llm.LLMRequestError("Key refused (HTTP 403)", status=403), 1, "OPENCODE_GO_API_KEY"),
    (llm.LLMRequestError("Limit reached (HTTP 429)", status=429, quota=True), 1, "usage limits"),
])
def test_model_check_sends_one_synthetic_request_and_prints_safe_advice(
    go_env: Path, go_adapter: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    result: str | llm.LLMRequestError, exit_code: int, advice: str,
) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-test-key")
    prompts: list[str] = []

    def complete_text(self: StubGoClient, prompt: str) -> str:
        prompts.append(prompt)
        if isinstance(result, llm.LLMRequestError):
            raise result
        return result

    monkeypatch.setattr(StubGoClient, "complete_text", complete_text, raising=False)
    assert model_check.main(["--env", str(go_env)]) == exit_code
    prompt, = prompts
    assert len(prompt) < 200 and '{"ok": true}' in prompt
    captured = capsys.readouterr()
    assert advice in captured.out
    output = captured.out + captured.err
    for value in ("go-test-key", "untrusted provider text", "generic-key", "generic-model", "generic.example.test",
                  "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL"):
        assert value not in prompt + output
    if isinstance(result, llm.LLMRequestError):
        assert str(result) in output
