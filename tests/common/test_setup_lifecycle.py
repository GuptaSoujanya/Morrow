import importlib.util
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from common import ai_cli

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('morrow_setup_defaults', ROOT / 'scripts/setup_defaults.py')
defaults = importlib.util.module_from_spec(spec)
spec.loader.exec_module(defaults)


@pytest.mark.parametrize('provider', ['kiro', 'grok'])
def test_installer_configuration_rerun_preserves_credentials_and_personal_files(tmp_path, provider):
    env = tmp_path / '.env'
    env.write_text('NAUKRI_PASSWORD="private value"\nCUSTOM=yes\nLLM_BACKEND=claude-cli\nPIPELINE_AI_CLI=claude\n')
    profile = tmp_path / 'profile.yaml'; profile.write_text('personal data')
    defaults.configure(tmp_path, provider)
    first = env.read_text()
    defaults.configure(tmp_path, provider)
    assert env.read_text() == first
    values = dotenv_values(env)
    assert values['NAUKRI_PASSWORD'] == 'private value' and values['CUSTOM'] == 'yes'
    assert values['LLM_BACKEND'] == provider + '-cli' and values['PIPELINE_AI_CLI'] == provider
    assert profile.read_text() == 'personal data'
    assert env.stat().st_mode & 0o777 == 0o600


def test_installer_help_has_no_setup_side_effects(tmp_path):
    script = tmp_path / 'setup.sh'; script.write_text((ROOT / 'setup.sh').read_text())
    result = subprocess.run(['bash', str(script), '--help'], capture_output=True, text=True)
    assert result.returncode == 0 and '--provider' in result.stdout
    assert list(tmp_path.iterdir()) == [script]
    assert subprocess.run(['bash', str(script), '--provider', 'unknown'], capture_output=True).returncode == 2


def fake_command(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\n' + body + '\n')
    path.chmod(0o700)


@pytest.mark.parametrize('skip_login', [False, True])
def test_setup_delegates_check_and_login_to_verifier(tmp_path, skip_login):
    script = tmp_path / 'setup.sh'
    script.write_text((ROOT / 'setup.sh').read_text())
    tools = tmp_path / '.runtime/node/bin'
    for name in ('node', 'npm', 'pdftotext'):
        fake_command(tools / name, 'exit 0')
    (tools / 'python3.12').symlink_to(sys.executable)
    for name in ('git', 'curl', 'brew', 'sudo', 'claude', 'kiro-cli'):
        fake_command(tools / name, 'exit 91')
    (tmp_path / 'froned-dashbord').mkdir()
    (tmp_path / 'froned-dashbord/package.json').write_text('{}')
    fake_command(tmp_path / 'scripts/morrow', 'exit 0')
    fake_command(tmp_path / 'venv/bin/python', 'exit 0')
    home = tmp_path / 'home'
    fake_command(home / '.grok/bin/grok', 'exit 91')
    fake_command(tools / 'grok', 'exit 91')
    verifier = tmp_path / 'common/grok_cli.py'
    verifier.parent.mkdir()
    verifier.write_text('import sys\nfrom pathlib import Path\n'
                        'with (Path.home()/"calls").open("a") as f: print(sys.argv[1], file=f)\n')
    flags = ['--skip-login'] if skip_login else []
    subprocess.run(['/bin/bash', str(script), '--provider', 'grok', '--no-start', *flags],
                   env={'HOME': str(home), 'PATH': '/usr/bin:/bin'}, check=True, timeout=10)
    calls = (home / 'calls').read_text().splitlines()
    assert '--check' in calls and calls.count('--login') == (0 if skip_login else 1)
    if not skip_login:
        assert calls[-1] == '--login'


@pytest.mark.parametrize('flags', [[], ['--check']])
def test_setup_refuses_impostor_before_install_or_login(tmp_path, flags):
    script = tmp_path / 'setup.sh'
    script.write_text((ROOT / 'setup.sh').read_text())
    (tmp_path / 'common').mkdir()
    (tmp_path / 'common/grok_cli.py').symlink_to(ROOT / 'common/grok_cli.py')
    tools = tmp_path / '.local/bin'
    body = 'touch "$HOME/ran"; echo "grok 1.0.100 (a43f92cc35ed)"'
    fake_command(tools / 'grok', body)
    (tools / 'python3.12').symlink_to(sys.executable)
    fake_command(tmp_path / '.grok/bin/grok', body)
    run = subprocess.run(['/bin/bash', str(script), '--provider', 'grok', *flags], text=True, capture_output=True,
                         env={'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin'}, timeout=5)
    assert run.returncode == 1 and 'verified xAI Grok Build' in run.stderr
    assert not (tmp_path / 'ran').exists()
    assert not (tmp_path / '.runtime').exists()


@pytest.mark.parametrize('selector', [{'LLM_BACKEND': 'grok-cli'}, {'PIPELINE_AI_CLI': 'grok'}])
def test_container_missing_grok_fails_before_starting_the_display(tmp_path, selector):
    fake_command(tmp_path / 'grok', 'echo ran > "$HOME/ran"')
    run = subprocess.run(['/bin/sh', str(ROOT / 'docker/entrypoint.sh'), 'unreachable'],
                         env={'HOME': str(tmp_path), 'PATH': str(tmp_path), **selector},
                         timeout=5, capture_output=True, text=True)
    assert run.returncode == 1 and 'unsupported in Linux containers' in run.stderr
    assert not (tmp_path / 'ran').exists()


@pytest.mark.parametrize('cli', ['claude', 'grok'])
def test_closing_dashboard_kills_ai_process_group(monkeypatch, cli, tmp_path):
    from contextlib import nullcontext

    stop = threading.Event()
    process = SimpleNamespace(args=['synthetic-cli'], returncode=None)
    killed = []
    monkeypatch.setattr(ai_cli, 'chosen_cli', lambda _: cli)
    if cli == 'grok':
        monkeypatch.setattr(ai_cli.grok_cli, 'invocation', lambda *a, **k: nullcontext((['fake'], tmp_path, {})))
    def launch(*args, **kwargs):
        stop.set()
        return process
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', launch)
    monkeypatch.setattr(ai_cli, '_kill_group', killed.append)
    with pytest.raises(ai_cli.AIError, match='cancelled'):
        ai_cli.ask('Synthetic fixture', web=False, cancel_event=stop)
    assert killed == [process]


def test_cancelled_preparation_does_not_launch_another_ai_process(monkeypatch):
    stop = threading.Event(); stop.set()
    def launch(*args, **kwargs):
        pytest.fail('Cancelled preparation must not launch an AI process')
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', launch)
    with pytest.raises(ai_cli.AIError, match='cancelled'):
        ai_cli.ask('Synthetic fixture', cancel_event=stop)


def test_ai_cancellation_polling_keeps_real_timeout(monkeypatch):
    stop = threading.Event()
    process = SimpleNamespace(args=['synthetic-cli'], returncode=None,
                              communicate=lambda **_: (_ for _ in ()).throw(subprocess.TimeoutExpired('synthetic', 1)))
    killed = []
    monkeypatch.setattr(ai_cli, 'chosen_cli', lambda _: 'claude')
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(ai_cli, '_kill_group', killed.append)
    clock = iter([0, 0.5, 2])
    monkeypatch.setattr(ai_cli.time, 'monotonic', lambda: next(clock))
    with pytest.raises(ai_cli.AIError, match='ran past'):
        ai_cli.ask('Synthetic fixture', timeout_s=1, web=False, cancel_event=stop)
    assert killed == [process]
