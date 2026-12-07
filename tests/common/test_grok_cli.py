import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from common import grok_cli, llm
from common.models import Settings


@pytest.fixture
def trusted_install(tmp_path, monkeypatch):
    home = tmp_path / "home"
    binary = home / ".grok/bin/grok"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    (home / ".grok/auth.json").write_text("synthetic-login")
    (home / ".grok/config.toml").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(grok_cli.sys, 'platform', 'darwin')
    monkeypatch.setattr(grok_cli.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(grok_cli, '_RELEASE', (binary.stat().st_size, hashlib.sha256(binary.read_bytes()).hexdigest()))
    return binary


@pytest.fixture
def install(trusted_install, monkeypatch):
    # Transport tests supply their own synthetic scoring program.
    monkeypatch.setattr(grok_cli, '_verified_executable', lambda snapshot=None: str(trusted_install))
    return trusted_install


def test_lookup_ignores_path_and_follows_only_official_install(trusted_install, tmp_path):
    path_cli = tmp_path / "grok"
    path_cli.write_bytes(trusted_install.read_bytes())
    path_cli.chmod(0o700)
    target = Path.home() / '.grok/downloads/grok-macos-aarch64'
    target.parent.mkdir()
    trusted_install.rename(target)
    trusted_install.symlink_to('../downloads/grok-macos-aarch64')
    assert grok_cli.executable() == str(target.resolve())
    target.chmod(0o600)
    assert grok_cli.executable() is None
    trusted_install.unlink()
    trusted_install.symlink_to(path_cli)
    assert grok_cli.executable() is None
    assert not llm.build_client(Settings(llm_backend="grok-cli")).available()


@pytest.mark.parametrize(('system', 'cpu'), [('linux', 'arm64'), ('darwin', 'x86_64')])
def test_lookup_rejects_unsupported_platform(trusted_install, monkeypatch, system, cpu):
    monkeypatch.setattr(grok_cli.sys, 'platform', system)
    monkeypatch.setattr(grok_cli.platform, 'machine', lambda: cpu)
    assert grok_cli.executable() is None


def test_same_size_tamper_refused_before_login_or_auth_copy(trusted_install, monkeypatch):
    trusted_install.write_bytes(trusted_install.read_bytes().replace(b'exit 1', b'exit 0'))
    copy = grok_cli.shutil.copyfile

    def public_copy(source, destination):
        assert Path(source).name != 'auth.json'
        return copy(source, destination)

    monkeypatch.setattr(grok_cli.shutil, 'copyfile', public_copy)
    monkeypatch.setattr(subprocess, 'call', lambda *a, **kw: pytest.fail('ran unverified login'))
    assert grok_cli._setup(['--login']) == 1
    with pytest.raises(FileNotFoundError, match='verified'):
        with grok_cli.invocation('synthetic'):
            pytest.fail('unverified invocation')


def test_setup_login_launches_verified_snapshot_and_returns_cli_status(trusted_install, monkeypatch):
    def login(argv, *, cwd):
        binary = Path(argv[0])
        assert binary.parent == Path(cwd) and binary != trusted_install
        assert binary.read_bytes() == trusted_install.read_bytes()
        assert argv[1:] == ['--no-auto-update', 'login']
        assert not (binary.parent / 'auth.json').exists()
        return 17

    monkeypatch.setattr(subprocess, 'call', login)
    assert grok_cli._setup(['--login']) == 17


@pytest.mark.parametrize("web", [False, True])
def test_invocation_is_private_and_scoped_even_on_cancellation(trusted_install, monkeypatch, web):
    for key in ("XAI_API_KEY", "GROK_AUTH", "GROK_CONFIG", "GROK_AUTH_PROVIDER_COMMAND", "GROK_HOME", "TMPDIR"):
        monkeypatch.setenv(key, "inherited-marker")
    prompt = "Private sample\n🙂"
    with pytest.raises(InterruptedError):
        with grok_cli.invocation(prompt, web=web, model="sample") as (cmd, cwd, env):
            snapshot = Path(cmd[0])
            original = trusted_install.read_bytes()
            trusted_install.write_text('replaced after check')
            assert snapshot.read_bytes() == original and "--model=sample" in cmd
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
    assert not Path(cwd).exists() and not login.exists() and not request.exists() and not snapshot.exists()


def test_missing_login_does_not_use_api_key(trusted_install, monkeypatch):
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
def test_failed_scores_are_private_and_only_quota_suppresses_next_call(install, caplog,
                                                                       code, stdout, stderr, limited):
    from shlex import quote

    calls = install.parent / 'launches'
    install.write_text(f'''#!/bin/sh
echo called >> {quote(str(calls))}
printf '%s' {quote(stdout)}
printf '%s' {quote(stderr)} >&2
exit {code}
''')
    for _ in range(2):
        assert llm.GrokCLIClient(Settings()).complete_json("sample-private", "{}") is None
    assert len(calls.read_text().splitlines()) == (1 if limited else 2)
    assert not llm.out_of_quota() and "sample-private" not in caplog.text


def test_writing_quota_pauses_scoring_until_reset(install):
    from common import ai_cli
    from common.models import JobPosting, Profile

    install.write_text("#!/bin/sh\nprintf 'API error (429)' >&2\nexit 1\n")
    with pytest.raises(ai_cli.QuotaError):
        ai_cli.ask('synthetic', cli='grok')
    install.write_text('''#!/bin/sh
printf '{"jobs":[{"job_id":"job","score":77}]}'
''')
    client = llm.GrokCLIClient(Settings())
    jobs = [JobPosting('job', 'https://example.test/job')]
    assert llm.score_jobs(client, Profile(), jobs) == {}
    llm.allow_quota_again()
    assert llm.score_jobs(client, Profile(), jobs)['job']['score'] == 77


@pytest.mark.parametrize('path', ['score', 'write'])
@pytest.mark.parametrize('unwind', ['timeout', 'cancel', 'interrupt'])
def test_group_stops_before_private_context_closes(install, monkeypatch, caplog, path, unwind):
    from contextlib import contextmanager, nullcontext
    from select import select
    from threading import Event
    from common import ai_cli

    install.write_text('#!/bin/sh\n/bin/sleep 8 &\nprintf R\nwait\n')
    stop = Event()
    monkeypatch.setattr(ai_cli, 'shutdown_event', stop if unwind == 'cancel' else None)
    launched = []
    original = grok_cli.invocation

    class Process(subprocess.Popen):
        def communicate(self, timeout=None):
            pipe = os.fdopen(os.dup(self.stdout.fileno()), 'rb', buffering=0)
            launched.append((self, pipe))
            assert select([pipe], [], [], 3)[0] and pipe.read(1) == b'R'
            if unwind == 'interrupt':
                raise KeyboardInterrupt
            stop.set()
            raise subprocess.TimeoutExpired(self.args, timeout, stderr='sample-private')

    @contextmanager
    def observed(*args, **kwargs):
        with original(*args, **kwargs) as invocation:
            try:
                yield invocation
            finally:
                proc, pipe = launched[0]
                with pipe:
                    assert proc.returncode is not None
                    assert select([pipe], [], [], 2)[0] and pipe.read(1) == b''

    monkeypatch.setattr(grok_cli, 'invocation', observed)
    monkeypatch.setattr(subprocess, 'Popen', Process)
    expected = KeyboardInterrupt if unwind == 'interrupt' else ai_cli.AIError if path == 'write' else None
    with pytest.raises(expected) if expected else nullcontext():
        if path == 'write':
            ai_cli.ask('sample-private', cli='grok', timeout_s=17)
        else:
            assert llm.GrokCLIClient(Settings(llm_timeout_s=17)).complete_json('sample-private', '{}') is None
    assert 'sample-private' not in caplog.text
