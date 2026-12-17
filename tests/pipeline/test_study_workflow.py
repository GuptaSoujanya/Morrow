"""Daily learning is a bounded subset and must not replace the job workflow."""
import datetime as dt
import os
from pathlib import Path

import pytest

from common.memory import Memory, FAILED
from pipeline import run


@pytest.mark.parametrize('previous', [None, '0'])
def test_run_day_scopes_codex_to_workers_and_final_stage(
    previous: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = 'MORROW_DAILY_CODEX'
    if previous is None:
        monkeypatch.delenv(marker, raising=False)
    else:
        monkeypatch.setenv(marker, previous)
    seen = []

    def worker() -> int:
        seen.append(('worker', os.getenv(marker)))
        return run.EXIT_OK

    def finish() -> int:
        seen.append(('final', os.getenv(marker)))
        if previous is not None:
            raise KeyboardInterrupt
        return run.EXIT_OK

    args = run.parse_args(['continue', '--dry-run'])
    stages = [run.Stage('research:test', worker, parallel=True), run.Stage('final:test', finish, final=True)]
    memory = Memory(tmp_path)
    if previous is None:
        assert run.run_day(args, stages, memory) == run.EXIT_OK
    else:
        with pytest.raises(KeyboardInterrupt):
            run.run_day(args, stages, memory)

    assert seen == [('worker', '1'), ('final', '1')]
    assert os.getenv(marker) == previous


def test_study_selects_only_course_papers_news_and_repositories():
    names = ['learn', 'research:resume', 'profile:naukri', 'apply:naukri',
             'brief:goal', 'brief:system-design', 'brief:companies',
             'brief:papers', 'brief:tech-news', 'brief:repositories']
    stages = [run.Stage(name, lambda: 0) for name in names]
    assert [stage.name for stage in run.selected(stages, ['study'], [])] == [
        'learn', 'brief:papers', 'brief:tech-news', 'brief:repositories']
    assert [stage.name for stage in run.selected(stages, ['study'], ['brief:papers'])] == [
        'learn', 'brief:tech-news', 'brief:repositories']


def test_study_preserves_unfinished_jobs_and_their_saved_options(tmp_path, monkeypatch):
    day = dt.date(2026, 11, 2)
    mem = Memory(tmp_path, day)
    options = {'cli': 'kiro', 'agents': 2, 'bots': 1, 'containers': True}
    mem.plan(['profile:naukri', 'apply:naukri'], options)
    mem.mark('profile:naukri', FAILED, 'Sign-in required')
    monkeypatch.setattr(run, 'write_index', lambda *_: None)
    monkeypatch.setattr(run, 'check_day', lambda *_: None)
    monkeypatch.setattr(run, 'sync_applied', lambda *_: None)
    args = run.parse_args(['study'])
    args.today = day
    calls = []
    stages = [run.Stage(name, lambda name=name: calls.append(name) or 0, name.startswith('brief:'))
              for name in ('learn', 'brief:papers', 'brief:tech-news', 'brief:repositories')]
    assert run.run_day(args, stages, mem) == run.EXIT_OK
    saved = Memory(tmp_path, day)
    assert set(calls) == {stage.name for stage in stages}
    assert saved.left() == ['profile:naukri', 'apply:naukri']
    assert saved.today['run_options'] == options
    assert saved.stage('profile:naukri')['status'] == FAILED
