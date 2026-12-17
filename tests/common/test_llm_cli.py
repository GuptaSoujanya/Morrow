"""The CLI-backed LLM clients: what counts as a reply."""

import subprocess
from threading import Barrier, Lock

import pytest

from common import llm
from common.models import JobPosting, Profile, Settings


def _kiro(monkeypatch, returncode, stdout):
    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(llm.subprocess, "run", run)
    return llm.KiroCLIClient(Settings())


def test_claude_gets_the_request_on_stdin_and_kiro_as_an_argument(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(llm.subprocess, "run", run)
    monkeypatch.setattr(llm, "out_of_quota", lambda: False)
    assert llm.ClaudeCLIClient(Settings()).complete_json("rank this", "{}") == {"ok": True}
    assert llm.KiroCLIClient(Settings()).complete_json("rank this", "{}") == {"ok": True}
    (claude, given), (kiro, kiro_given) = calls
    assert claude == ["claude", "-p"] and "rank this" in given["input"] and "stdin" not in given
    assert "rank this" in kiro[-1] and kiro_given["stdin"] is subprocess.DEVNULL


def test_a_complete_json_reply_counts_even_when_the_cli_exits_non_zero(monkeypatch):
    """Kiro printed a whole edit plan for Hirist and then exited 1; the plan was thrown away and the
    agent worked without one for 100 minutes."""
    client = _kiro(monkeypatch, 1, 'Here it is:\n{"completeness": "70%", "sections": [{"name": "About"}]}\n')
    assert client.complete_json("plan the edits", "{}") == {"completeness": "70%", "sections": [{"name": "About"}]}


def test_a_non_zero_exit_without_a_reply_is_still_a_failure(monkeypatch):
    client = _kiro(monkeypatch, 1, "Error: not signed in")
    assert client.complete_json("plan the edits", "{}") is None


def test_a_cut_off_reply_is_not_mistaken_for_a_whole_one(monkeypatch):
    client = _kiro(monkeypatch, 1, '{"completeness": "70%", "sections": [{"name": "About"')
    assert client.complete_json("plan the edits", "{}") is None


def test_codex_receives_only_the_prompt_and_returns_the_final_object(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text('''#!/bin/sh
test "$1" = exec && test -z "$NAUKRI_PASSWORD" && test ! -f .env || exit 1
case "$*" in *candidate@example.test*) exit 2;; esac
case "$*" in *"--model sample-model"*) ;; *) exit 3;; esac
case "$*" in *'web_search="disabled"'*) ;; *) exit 5;; esac
case "$*" in *--search*|*'web_search="live"'*) exit 6;; esac
input=$(cat)
case "$input" in *candidate@example.test*score*) printf '{"score":82}';; *) exit 4;; esac
''')
    binary.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch()
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NAUKRI_PASSWORD", "example-secret")
    client = llm.build_client(Settings(llm_backend="codex-cli", llm_model="sample-model"))
    assert client.complete_json("Rank candidate@example.test", '{"score": number}') == {"score": 82}


@pytest.mark.parametrize("status,output", [(1, '{"score": 92}'), (0, '[92]'), (0, '{"score":')])
def test_codex_rejects_failed_process_or_invalid_object(monkeypatch, caplog, status, output):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, status, stdout=output, stderr="candidate@example.test"))
    assert llm.CodexCLIClient(Settings()).complete_json("candidate@example.test", "{}") is None
    assert "candidate@example.test" not in caplog.text


def test_codex_timeout_does_not_leak_the_prompt(monkeypatch, caplog):
    def timeout(cmd, **kwargs):
        assert kwargs["timeout"] == 17
        raise subprocess.TimeoutExpired(cmd, 17, stderr="candidate@example.test")

    monkeypatch.setattr(subprocess, "run", timeout)
    client = llm.CodexCLIClient(Settings(llm_timeout_s=17))
    assert client.complete_json("candidate@example.test", "{}") is None
    assert "candidate@example.test" not in caplog.text


def test_codex_timeouts_stop_later_parallel_ranking_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    first_wave = Barrier(2)
    attempts_lock = Lock()
    attempts = 0

    def run(
        cmd: list[str], *, timeout: int, input: str, **kwargs: str | bool | dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        if input.startswith("fresh call"):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"score":82}', stderr="")
        with attempts_lock:
            attempts += 1
            in_first_wave = attempts <= 2
        if in_first_wave:
            first_wave.wait(timeout=5)
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(llm.shutil, "which", lambda executable: executable)
    settings = Settings(llm_backend="codex-cli", llm_rank_workers=2, llm_rank_batch_size=1)
    client = llm.build_client(settings)
    jobs = [JobPosting(job_id=str(i), title="Engineer", company="Example", url=f"https://example.test/{i}")
            for i in range(6)]

    assert llm.score_jobs(client, Profile(), jobs) == {}
    assert 2 <= attempts <= 3  # The next batch may be admitted before the second timeout is recorded.
    assert llm.build_client(settings).complete_json("fresh call", "{}") == {"score": 82}
    assert llm.ClaudeCLIClient(settings).complete_json("fresh call", "{}") == {"score": 82}


def test_missing_codex_does_not_select_another_service(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert not llm.build_client(Settings(llm_backend="codex-cli")).available()


def test_daily_codex_overrides_only_provider_specific_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm.shutil, "which", lambda executable: executable)
    settings = Settings(llm_backend="openai", llm_model="ollama-model", llm_timeout_s=17)
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    client = llm.build_client(settings)
    assert isinstance(client, llm.CodexCLIClient)
    assert not client.settings.llm_model and client.settings.llm_timeout_s == 17

    monkeypatch.delenv("MORROW_DAILY_CODEX")
    standalone = llm.build_client(settings)
    assert isinstance(standalone, llm.OpenAICompatibleClient)
    assert standalone.settings.llm_model == "ollama-model"


def test_daily_codex_missing_does_not_fall_back_to_configured_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.setattr(llm.shutil, "which", lambda executable: None)
    assert isinstance(llm.build_client(Settings(llm_backend="openai", llm_model="m")), llm.NullClient)


def test_codex_stops_spending_calls_after_a_usage_limit(monkeypatch, caplog):
    from sites_bot import browser_agent

    attempts = []

    def limited(cmd, **kwargs):
        attempts.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: usage limit for candidate@example.test")

    monkeypatch.setattr(subprocess, "run", limited)
    monkeypatch.setattr(llm, "_out_of_quota", "")
    monkeypatch.setattr(browser_agent, "_started", 0)
    client = llm.CodexCLIClient(Settings())
    assert client.complete_json("score", "{}") is None
    assert client.complete_json("score again", "{}") is None
    assert len(attempts) == 1
    assert browser_agent.reserve_task(Settings(browser_agent=True, browser_agent_limit=1))
    assert "candidate@example.test" not in caplog.text
