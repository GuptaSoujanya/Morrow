import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values

from common import ai_cli, go_credentials

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('morrow_setup_defaults', ROOT / 'scripts/setup_defaults.py')
defaults = importlib.util.module_from_spec(spec)
spec.loader.exec_module(defaults)


def test_installer_configuration_rerun_preserves_credentials_and_personal_files(tmp_path):
    env = tmp_path / '.env'
    env.write_text('NAUKRI_PASSWORD="private value"\nCUSTOM=yes\nLLM_BACKEND=claude-cli\nPIPELINE_AI_CLI=claude\n')
    profile = tmp_path / 'profile.yaml'; profile.write_text('personal data')
    defaults.configure(tmp_path, 'kiro')
    first = env.read_text()
    defaults.configure(tmp_path, 'kiro')
    assert env.read_text() == first
    values = dotenv_values(env)
    assert values['NAUKRI_PASSWORD'] == 'private value' and values['CUSTOM'] == 'yes'
    assert values['LLM_BACKEND'] == 'kiro-cli' and values['PIPELINE_AI_CLI'] == 'kiro'
    assert profile.read_text() == 'personal data'
    assert env.stat().st_mode & 0o777 == 0o600


def test_installer_names_another_model_and_keeps_its_key_on_reruns(tmp_path):
    env = tmp_path / '.env'
    env.write_text('LLM_BACKEND=claude-cli\nPIPELINE_AI_CLI=claude\n')
    defaults.configure(tmp_path, 'openai', {'LLM_BASE_URL': 'https://api.groq.com/openai/v1', 'LLM_MODEL': 'model-a',
                                            'LLM_API_KEY': "key'with$quote"})
    defaults.configure(tmp_path, 'openai', {'LLM_BASE_URL': '', 'LLM_MODEL': 'model-b', 'LLM_API_KEY': ''})
    values = dotenv_values(env)
    assert values['LLM_BACKEND'] == 'openai' and 'PIPELINE_AI_CLI' not in values
    assert values['LLM_MODEL'] == 'model-b' and values['LLM_BASE_URL'] == 'https://api.groq.com/openai/v1'
    assert values['LLM_API_KEY'] == "key'with$quote"
    assert env.stat().st_mode & 0o777 == 0o600
    # Back to Claude: the other server's model name would make every claude call fail.
    defaults.configure(tmp_path, 'claude')
    values = dotenv_values(env)
    assert values['LLM_BACKEND'] == 'claude-cli' and 'LLM_MODEL' not in values
    assert values['LLM_BASE_URL'] == 'https://api.groq.com/openai/v1'


@pytest.mark.parametrize(('backend', 'researcher'), [('openai', 'kiro'), ('claude-cli', None)])
def test_selecting_codex_changes_only_text_provider_settings(
    tmp_path: Path, backend: str, researcher: str | None,
) -> None:
    env = tmp_path / '.env'
    saved_settings = (
        '# Keep these local choices\n'
        'LLM_API_KEY="synthetic key"\nLLM_BASE_URL=http://localhost:1234/v1\n'
        'BROWSER_AGENT=true\nBROWSER_AGENT_LIMIT=3\nBROWSER_AGENT_BUDGET_USD=0.75\n'
        'CHROME_BINARY=/example/chrome\nCHROMEDRIVER=/example/driver\n'
        'NAUKRI_PASSWORD="synthetic password"\nCUSTOM=yes\n'
    )
    if researcher:
        saved_settings += f"export PIPELINE_AI_CLI='{researcher}' # research only\n"
    env.write_text(saved_settings + f'LLM_BACKEND={backend}\nLLM_MODEL=previous-provider-model\n')
    profile = tmp_path / 'user' / 'inputs' / 'profile.yaml'
    profile.parent.mkdir(parents=True)
    profile.write_text('name: Synthetic Candidate\n')

    defaults.configure(tmp_path, 'codex')
    first = env.read_text()
    defaults.configure(tmp_path, 'codex')

    assert env.read_text() == first == saved_settings + 'LLM_BACKEND=codex-cli\n'
    assert profile.read_text() == 'name: Synthetic Candidate\n'
    assert env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(('provider', 'backend', 'new_model'), [
    ('codex', 'codex-cli', None),
    ('claude', 'claude-cli', None),
    ('kiro', 'kiro-cli', None),
    ('openai', 'openai', None),
    ('openai', 'openai', 'new-server-model'),
])
def test_codex_model_survives_only_reselection_or_explicit_replacement(
    tmp_path: Path, provider: str, backend: str, new_model: str | None,
) -> None:
    env = tmp_path / '.env'
    env.write_text('LLM_BACKEND=codex-cli\nexport LLM_MODEL="intentional-codex-model"\n')

    defaults.configure(tmp_path, provider, {'LLM_MODEL': new_model} if new_model else None)

    values = dotenv_values(env)
    assert values['LLM_BACKEND'] == backend
    assert values.get('LLM_MODEL') == ('intentional-codex-model' if provider == 'codex' else new_model)


def test_installer_help_has_no_setup_side_effects(tmp_path):
    script = tmp_path / 'setup.sh'; script.write_text((ROOT / 'setup.sh').read_text())
    result = subprocess.run(['bash', str(script), '--help'], capture_output=True, text=True)
    assert result.returncode == 0 and '--provider' in result.stdout
    assert list(tmp_path.iterdir()) == [script]
    assert subprocess.run(['bash', str(script), '--provider', 'unknown'], capture_output=True).returncode == 2


@pytest.mark.parametrize('next_provider', ['openai', 'codex', 'kiro', 'claude'])
def test_go_keeps_endpoint_credentials_but_only_restores_model_for_openai(tmp_path, next_provider):
    env = tmp_path / '.env'
    env.write_text('LLM_BACKEND=openai\nLLM_MODEL=local\nLLM_BASE_URL=http://localhost:1234/v1\n'
                   'LLM_API_KEY=endpoint-fixture\nPIPELINE_AI_CLI=kiro\nBROWSER_AGENT=false\n')
    key = "go's\\fixture #1"
    defaults.configure(tmp_path, 'opencode-go', {'LLM_API_KEY': key, 'LLM_MODEL': 'wrong',
                       'OPENCODE_GO_API_KEY': key, 'OPENCODE_GO_MODEL': 'subscription-model'})
    defaults.configure(tmp_path, 'opencode-go', {'OPENCODE_GO_API_KEY': '', 'OPENCODE_GO_MODEL': ''})
    saved = dotenv_values(env)
    assert saved['LLM_BACKEND'] == 'opencode-go' and saved['PIPELINE_AI_CLI'] == 'kiro'
    assert saved['BROWSER_AGENT'] == 'false' and env.stat().st_mode & 0o777 == 0o600
    assert saved['OPENCODE_GO_API_KEY'] == key and saved['OPENCODE_GO_MODEL'] == 'subscription-model'
    defaults.configure(tmp_path, next_provider)
    switched = dotenv_values(env)
    assert switched['LLM_API_KEY'] == 'endpoint-fixture' and switched['LLM_BASE_URL'] == 'http://localhost:1234/v1'
    assert switched.get('LLM_MODEL') == ('local' if next_provider == 'openai' else None)


def test_installer_rotates_complete_go_key_bindings(tmp_path: Path) -> None:
    env = tmp_path / '.env'
    neighbor = 'export CUSTOM="keep\r\nOPENCODE_GO_API_KEY=literal text"  # untouched\r\n'
    env.write_bytes(("export 'OPENCODE_GO_API_KEY' = 'old-head\nold-tail'\n" + neighbor
                     + 'OPENCODE_GO_API_KEY=old-duplicate\n').encode())

    defaults.configure(tmp_path, 'opencode-go', {'OPENCODE_GO_API_KEY': 'synthetic-new'})

    saved = env.read_bytes().decode()
    editable = go_credentials.masked(saved)
    assert 'old-' not in saved and 'old-' not in editable and 'synthetic-new' not in editable
    assert neighbor in saved and dotenv_values(env)['OPENCODE_GO_API_KEY'] == 'synthetic-new'
    assert env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('source', ['saved', 'environment', 'missing'])
def test_go_installer_check_only_reports_dedicated_key_presence(tmp_path, source):
    for path in ('setup.sh', 'scripts/setup_defaults.py'):
        dest = tmp_path / path
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / path, dest)
    (tmp_path / 'common').symlink_to(ROOT / 'common', target_is_directory=True)
    (tmp_path / 'venv').symlink_to(sys.prefix, target_is_directory=True)
    tools = tmp_path / '.runtime/node/bin'
    tools.mkdir(parents=True)
    for name in ('git', 'curl', 'pdftotext', 'node', 'python3.12'):
        (tools / name).symlink_to('/usr/bin/true')
    key = 'test-only-do-not-print'
    settings = 'LLM_API_KEY=not-a-go-key\n'
    env = {'HOME': str(tmp_path), 'PATH': os.defpath, 'PYTHONDONTWRITEBYTECODE': '1'}
    args = ['--provider', 'opencode-go']
    if source == 'saved':
        settings += f"export LLM_BACKEND='opencode-go'\nOPENCODE_GO_API_KEY='{key}'\n"
        args = []
    elif source == 'environment':
        env['OPENCODE_GO_API_KEY'] = key
    (tmp_path / '.env').write_text(settings)
    result = subprocess.run(['bash', 'setup.sh', '--check', *args], cwd=tmp_path, env=env, text=True, capture_output=True)
    assert result.returncode == (1 if source == 'missing' else 0), result.stderr
    output = result.stdout + result.stderr
    assert ('Missing: OPENCODE_GO_API_KEY' if source == 'missing' else 'not verified') in output
    assert key not in output and 'not-a-go-key' not in output
    assert (tmp_path / '.env').read_text() == settings


def test_closing_dashboard_kills_ai_process_group(monkeypatch):
    stop = threading.Event()
    process = SimpleNamespace(args=['synthetic-cli'], returncode=None)
    killed = []
    monkeypatch.setattr(ai_cli, 'chosen_cli', lambda _, **kw: 'claude')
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
    monkeypatch.setattr(ai_cli, 'chosen_cli', lambda _, **kw: 'claude')
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(ai_cli, '_kill_group', killed.append)
    clock = iter([0, 0.5, 2])
    monkeypatch.setattr(ai_cli.time, 'monotonic', lambda: next(clock))
    with pytest.raises(ai_cli.AIError, match='ran past'):
        ai_cli.ask('Synthetic fixture', timeout_s=1, web=False, cancel_event=stop)
    assert killed == [process]
