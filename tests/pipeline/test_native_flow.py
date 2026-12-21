"""A fresh native pass and a forced replay share the same day's ledger."""

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from common import browser, config, llm, profile, report, resume, run as run_io
from common.ledger import open_ledger
from common.memory import DAY_DONE, Memory
from common.models import ApplyResult, ApplyStatus, JobPosting, Profile, ScoredJob, Settings
from instahyre_bot import questionnaires
from naukri_bot import ranking
from pipeline import native_budget, run
from sites_bot import platforms


def test_native_top_up_stops_at_100_and_replay_adds_no_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('MORROW_USER_DIR', str(tmp_path / 'user'))
    monkeypatch.setenv('PIPELINE_CONTAINERS', '0')
    settings = Settings(db_path=str(tmp_path / 'ledger.db'), platforms='hirist,instahyre', platform_limit=100,
                        keywords=['alpha', 'beta'], dry_run=False, browser_profile_dir='',
                        apply_delay_min_s=0, apply_delay_max_s=0, resume_out_dir=str(tmp_path / 'pdf'))
    monkeypatch.setattr(config, 'load_settings', lambda *_: settings)
    monkeypatch.setattr(profile, 'load_profile', lambda _: Profile(full_name='Test Candidate'))
    monkeypatch.setattr(run, 'MEMORY_DIR', tmp_path / 'memory')
    monkeypatch.setattr(run, '_replies_on', lambda _: '')  # no mailbox or browser profile discovery
    monkeypatch.setattr(browser, 'create_driver', lambda _: SimpleNamespace(window_handles=['main'], quit=lambda: None))
    monkeypatch.setattr(platforms, 'safe_get', lambda *_: True)
    monkeypatch.setattr(platforms, 'still_signed_out', lambda *_: False)
    monkeypatch.setattr(platforms, 'PAGE_WAIT_S', 0)
    monkeypatch.setattr(questionnaires, 'finish_pending', lambda *_, **__: None)
    monkeypatch.setattr(llm, 'build_client', lambda _: None)
    monkeypatch.setattr(resume, 'build_base_pdf', lambda _: None)
    monkeypatch.setattr(report, 'update_quietly', lambda _: None)
    monkeypatch.setattr(run_io, 'keep_log', lambda *_: None)

    def posting(job_id: str) -> JobPosting:
        return JobPosting(job_id, f'https://jobs.invalid/{job_id}', title='Engineer', company=job_id, posted_days_ago=0)

    # Each selected board has a target of 33. Only one more initial confirmation
    # fits on Hirist; the other three slots are initially granted to Instahyre.
    with open_ledger(settings) as db:
        for board, count in [('hirist', 32), ('instahyre', 24), ('cutshort', 40)]:
            for i in range(count):
                job = posting(f'{board}:{i}')
                db.record_attempt(ApplyResult(job.job_id, job.url, ApplyStatus.APPLIED_PLATFORM))

    first_terms: list[str] = []
    instahyre_jobs: list[JobPosting] = []
    ranked: list[set[str]] = []
    attempted: list[str] = []

    def listings(driver, board, keywords, *_) -> list[JobPosting]:
        if board.name == 'instahyre':
            return instahyre_jobs.copy()
        term = keywords[0]
        first_terms.append(term)
        # Both searches surface a seeded confirmation and the same featured role.
        return [posting('hirist:0'), posting('hirist:featured'), *(posting(f'hirist:{term}-{i}') for i in range(5))]

    def rank(_profile, jobs, *_, **__) -> list[ScoredJob]:
        ranked.append({job.job_id for job in jobs})
        return [ScoredJob(job, score=99 if job.job_id == 'hirist:featured' else 90, llm_score=90) for job in jobs]

    def receipt(driver, board, job: JobPosting, *_) -> ApplyResult:
        attempted.append(job.job_id)
        return ApplyResult(job.job_id, job.url, ApplyStatus.APPLIED_PLATFORM)

    monkeypatch.setattr(platforms, 'collect', listings)
    monkeypatch.setattr(ranking, 'rank', rank)
    monkeypatch.setattr(platforms, 'apply_to', receipt)

    flags = ['--bots', '1', '--ignore-window', '--only', 'apply:hirist', '--only', 'apply:instahyre']
    day = date.today()
    assert run.main(['--fresh', *flags], today=day) == run.EXIT_OK
    initial, top_up = first_terms
    assert {initial, top_up} == {'alpha', 'beta'}
    pools = [{f'hirist:{term}-{i}' for i in range(5)} for term in first_terms]
    assert ranked == [pools[0] | {'hirist:featured'}, pools[1]]
    assert attempted[0] == 'hirist:featured'
    assert len(attempted) == len(set(attempted)) == 4
    assert set(attempted[1:]) <= pools[1]

    checkpoint = Memory(tmp_path / 'memory', day)
    assert checkpoint.day_status() == DAY_DONE
    assert [checkpoint.stage(name)['attempts'] for name in ('apply:hirist', 'apply:instahyre')] == [2, 1]
    assert len(checkpoint.today['applied']) == 100

    # The board that missed now has jobs. Bypass the done flags, not the ledger cap.
    instahyre_jobs.extend(posting(f'instahyre:new-{i}') for i in range(5))
    assert run.main(['continue', '--redo', *flags], today=day) == run.EXIT_OK
    assert len(attempted) == 4
    start, end = native_budget.day_bounds(day)
    with open_ledger(settings) as db:
        rows = db.applications_between(start.isoformat(), end.isoformat())
    assert {row['status'] for row in rows} == {ApplyStatus.APPLIED_PLATFORM}
    assert len(rows) == len({row['job_id'] for row in rows}) == 100
