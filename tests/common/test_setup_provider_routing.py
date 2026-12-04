import os
from pathlib import Path
from unittest.mock import patch

import pytest

from common import grok_cli, llm, local_setup
from diagnose import cli as diagnose, llm_review, local, report, resume, rootcause
from diagnose.autofix import cli_order
from linkedin_bot import cli as poster, config as linkedin
from pipeline import run
from scripts import setup_defaults


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    with patch.dict(os.environ, {'HOME': str(tmp_path), 'PATH': '', 'LINKEDIN_TOPICS': 'testing',
                                 'MORROW_USER_DIR': str(tmp_path / 'user')}, clear=True):
        monkeypatch.setattr(setup_defaults, 'chrome_binary', lambda: None)
        monkeypatch.setattr(grok_cli, 'executable', lambda: '/fixture/grok')
        yield


@pytest.mark.parametrize('initial', ['empty', 'sample', 'legacy sample'])
def test_installer_to_linkedin_clients(tmp_path, initial):
    env = tmp_path / '.env'
    if initial == 'sample':
        env.write_text((Path(__file__).resolve().parents[2] / '.env.example').read_text())
    elif initial == 'legacy sample':
        env.write_text('LINKEDIN_WRITER=claude\nLINKEDIN_RESEARCH=claude\nLINKEDIN_CRITIC=kiro\nLINKEDIN_IMAGE=claude\n')
    setup_defaults.configure(tmp_path, 'grok')
    settings = linkedin.load_settings(str(env))
    assert settings.research == settings.image == 'grok'
    assert all(isinstance(poster.ai_client(settings, role), llm.GrokCLIClient)
               for role in (settings.writer, settings.critic, settings.image))


def test_linkedin_explicit_role_overrides_are_kept(tmp_path):
    env = tmp_path / '.env'
    env.write_text('LINKEDIN_WRITER=backend\nLINKEDIN_CRITIC=kiro\nLINKEDIN_RESEARCH=none\nLINKEDIN_IMAGE=card\n')
    setup_defaults.configure(tmp_path, 'grok')
    settings = linkedin.load_settings(str(env))
    assert (settings.writer, settings.critic, settings.research, settings.image) == ('backend', 'kiro', 'none', 'card')


@pytest.mark.parametrize('selection', ['setup', 'flag'])
def test_pipeline_passes_grok_to_audit_and_auto_coder(tmp_path, monkeypatch, selection):
    env = tmp_path / '.env'
    setup_defaults.configure(tmp_path, 'grok' if selection == 'setup' else 'kiro')
    args = run.parse_args(['--env', str(env)] + (['--cli', 'grok'] if selection == 'flag' else []))
    args.today = None
    run.base_profile(args.env)
    monkeypatch.setattr(run, '_replies_on', lambda _: '')
    flags = []
    monkeypatch.setattr(run, '_autofix', flags.extend)
    stages = {s.name: s for s in run.build_stages(args, [])}
    stages['autofix'].work()
    chosen = flags[flags.index('--cli') + 1] if '--cli' in flags else 'auto'
    assert cli_order(chosen, which=lambda name: '/fixture/' + name) == ['grok']

    models = []
    monkeypatch.setattr(diagnose, '_mail', lambda *a: None)
    monkeypatch.setattr(local, 'analyse', lambda _: {'applications': [], 'profile': {}})
    monkeypatch.setattr(resume, 'analyse', lambda *a: {})
    monkeypatch.setattr(rootcause, 'rank', lambda *a: [])
    monkeypatch.setattr(llm_review, 'review_causes', lambda model, *a: (models.append(model) or [], {}))
    monkeypatch.setattr(report, 'write', lambda *a, **kw: {'markdown': 'fixture', 'json': 'fixture'})
    assert stages['diagnose'].work() == 0
    assert isinstance(models.pop().client, llm.GrokCLIClient)
    monkeypatch.setattr(grok_cli, 'executable', lambda: None)
    assert stages['diagnose'].work() == 0 and models == [None]


def test_explicit_coding_override_and_dry_run_reach_autofix(tmp_path, monkeypatch):
    env = tmp_path / '.env'
    setup_defaults.configure(tmp_path, 'grok')
    args = run.parse_args(['--env', str(env), '--cli', 'grok', '--dry-run'])
    args.today = None
    monkeypatch.setenv('AUTOFIX_CLI', 'kiro')
    monkeypatch.setattr(run, '_replies_on', lambda _: '')
    monkeypatch.setattr(run, '_autofix', lambda flags: flags)
    flags = next(s for s in run.build_stages(args, []) if s.name == 'autofix').work()
    assert '--dry-run' in flags
    chosen = flags[flags.index('--cli') + 1] if '--cli' in flags else 'auto'
    assert cli_order(chosen, which=lambda _: '/fixture/kiro-cli') == ['kiro']


def test_setup_rerun_supersedes_saved_onboarding_provider(tmp_path):
    setup = local_setup.LocalSetup(tmp_path)
    setup._save_manifest({'provider': 'kiro'})
    old = setup.status()['revision']
    setup_defaults.configure(tmp_path, 'grok')
    state = setup.status()
    assert state['provider'] == 'grok' and state['revision'] != old
