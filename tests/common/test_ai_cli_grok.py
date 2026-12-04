from contextlib import contextmanager, nullcontext
import subprocess
from threading import Event
from unittest.mock import Mock

import pytest

from common import ai_cli, grok_cli, llm


@pytest.mark.parametrize('expected_web', [False, True])
def test_grok_uses_scoped_invocation_for_text_and_research(monkeypatch, tmp_path, expected_web):
    monkeypatch.setenv('PIPELINE_AI_CLI', 'grok-cli')
    monkeypatch.setenv('PIPELINE_AI_MODEL', 'fixture-model')
    monkeypatch.setattr(grok_cli, 'executable', lambda: '/fake/grok')
    command, env = ['/fake/grok', '--fixture'], {'TEST': 'isolated'}
    active = Event()

    @contextmanager
    def invocation(prompt, *, model, web):
        assert (prompt, model, web) == ('fixture prompt', 'fixture-model', expected_web)
        active.set()
        try:
            yield command, tmp_path, env
        finally:
            active.clear()

    def communicate(timeout):
        assert active.is_set()
        return '\x1b[32mfixture answer\x1b[0m\n', ''

    launch = Mock(return_value=Mock(returncode=0, communicate=communicate))
    monkeypatch.setattr(grok_cli, 'invocation', invocation)
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', launch)
    assert ai_cli.ask('fixture prompt', web=expected_web) == 'fixture answer'
    launch.assert_called_once_with(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, start_new_session=True, cwd=tmp_path, env=env)
    assert not active.is_set()


@pytest.mark.parametrize(('stdout', 'diagnostic', 'error'), [
    ('', 'usage limit reached', ai_cli.QuotaError),
    ('', 'request failed: HTTP 429', ai_cli.QuotaError),
    ('usage limit reached', 'sign-in required', ai_cli.AIError),
])
def test_grok_failure_does_not_disclose_diagnostics(monkeypatch, tmp_path, stdout, diagnostic, error, caplog):
    monkeypatch.setattr(grok_cli, 'executable', lambda: '/fake/grok')
    monkeypatch.setattr(grok_cli, 'invocation', lambda *a, **k: nullcontext((['/fake/grok'], tmp_path, {})))
    proc = Mock(returncode=1, communicate=Mock(return_value=(stdout, f'SYNTHETIC-MARKER: {diagnostic}')))
    monkeypatch.setattr(ai_cli.subprocess, 'Popen', Mock(return_value=proc))
    with pytest.raises(error) as caught:
        ai_cli.ask('fixture', cli='grok')
    assert type(caught.value) is error
    assert ai_cli.grok_quota_exhausted.is_set() == (error is ai_cli.QuotaError)
    assert not llm.out_of_quota()
    assert 'SYNTHETIC-MARKER' not in str(caught.value) + llm.out_of_quota() + caplog.text
