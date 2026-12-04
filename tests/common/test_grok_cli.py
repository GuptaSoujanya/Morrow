import os
from pathlib import Path
import subprocess

import pytest

from common import grok_cli, llm
from common.models import Settings


@pytest.fixture
def install(tmp_path, monkeypatch):
    home = tmp_path / "home"
    binary = home / ".grok/bin/grok"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    (home / ".grok/auth.json").write_text("synthetic-login")
    (home / ".grok/config.toml").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path))
    return binary


def test_lookup_prefers_path_then_home_then_none(install, tmp_path):
    path_cli = tmp_path / "grok"
    path_cli.touch(mode=0o700)
    assert grok_cli.executable() == str(path_cli)
    path_cli.unlink()
    assert grok_cli.executable() == str(install)
    install.chmod(0o600)
    (tmp_path / "claude").touch(mode=0o700)
    assert grok_cli.executable() is None
    assert not llm.build_client(Settings(llm_backend="grok-cli")).available()


@pytest.mark.parametrize("web", [False, True])
def test_invocation_is_private_and_scoped_even_on_cancellation(install, monkeypatch, web):
    for key in ("XAI_API_KEY", "GROK_AUTH", "GROK_CONFIG", "GROK_AUTH_PROVIDER_COMMAND", "GROK_HOME", "TMPDIR"):
        monkeypatch.setenv(key, "inherited-marker")
    prompt = "Private sample\n🙂"
    with pytest.raises(InterruptedError):
        with grok_cli.invocation(prompt, web=web, model="sample") as (cmd, cwd, env):
            assert str(install) == cmd[0] and "--model=sample" in cmd
            assert prompt not in " ".join(cmd) and "inherited-marker" not in env.values()
            assert env["GROK_DISABLE_API_KEY_AUTH"] == "1"
            state = Path(env["GROK_HOME"])
            assert state == Path(env["HOME"]) / ".grok" and not (state / "config.toml").exists()
            login = state / "auth.json"
            assert not os.path.samefile(login, Path.home() / ".grok/auth.json")
            assert login.stat().st_mode & 0o777 == 0o600
            assert not list(Path(cwd).iterdir())
            request = Path(cmd[cmd.index("--prompt-file") + 1])
            assert request.read_text() == prompt and request.stat().st_mode & 0o777 == 0o600
            allow = set(cmd[cmd.index("--tools") + 1].split(","))
            deny = set(cmd[cmd.index("--disallowed-tools") + 1].split(","))
            assert allow - deny == ({"web_search", "web_fetch"} if web else set())
            assert {"use_tool", "search_tool", "CallMcpTool"} <= deny
            assert ("--disable-web-search" in cmd) == (not web)
            raise InterruptedError
    assert not Path(cwd).exists() and not login.exists() and not request.exists()


def test_missing_login_does_not_use_api_key(install, monkeypatch):
    (Path.home() / ".grok/auth.json").unlink()
    monkeypatch.setenv("XAI_API_KEY", "synthetic-key")
    with pytest.raises(PermissionError):
        with grok_cli.invocation("example"):
            pytest.fail("must refuse to launch")


def test_scores_using_private_prompt_and_closed_stdin(install):
    install.write_text('''#!/bin/sh
read -r line && exit 1
while test "$1" != --prompt-file; do shift || exit 2; done
grep -q 'synthetic job' "$2" && grep -q 'synthetic schema' "$2" || exit 3
printf '{"score":77}'
''')
    client = llm.build_client(Settings(llm_backend="grok-cli"))
    assert client.complete_json("synthetic job", "synthetic schema") == {"score": 77}


@pytest.mark.parametrize("code,stdout,stderr,limited", [
    (0, "[1]", "", False), (0, "sample-private", "", False),
    (1, '{"score":9}', "Error: not signed in", False),
    (1, "rate limit reached", "Error: connection refused", False),
    (1, "", "Error: HTTP 429 Too Many Requests: sample-private", True),
])
def test_failed_scores_are_private_and_only_quota_suppresses_next_call(install, monkeypatch, caplog,
                                                                       code, stdout, stderr, limited):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    client = llm.GrokCLIClient(Settings())
    for _ in range(2):
        assert client.complete_json("sample-private", "{}") is None
    assert len(calls) == (1 if limited else 2)
    assert not llm.out_of_quota() and "sample-private" not in caplog.text


def test_timeout_cleans_up_and_does_not_log_diagnostics(install, monkeypatch, caplog):
    requests = []

    def timeout(cmd, **kwargs):
        requests.append(Path(cmd[cmd.index("--prompt-file") + 1]))
        assert kwargs["timeout"] == 17
        raise subprocess.TimeoutExpired(cmd, 17, stderr="sample-private")

    monkeypatch.setattr(subprocess, "run", timeout)
    assert llm.GrokCLIClient(Settings(llm_timeout_s=17)).complete_json("sample-private", "{}") is None
    assert not requests[0].exists() and "sample-private" not in caplog.text
