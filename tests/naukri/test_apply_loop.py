"""The apply loop must reach its target despite jobs it cannot apply to.

Most of a day's ranked queue is not applicable: company-site redirects cannot
be submitted through Naukri at all, and a questionnaire with one unanswerable
question abandons the whole application. Neither is knowable until the job page
is open, so the loop has to keep drawing from the queue until it has actually
submitted target_applications, not until it has tried that many times.

These tests drive the real cli.run() with Naukri replaced by a script of
outcomes, so the loop, the tier ordering and the run's stopping conditions are
exercised as they ship. Nothing here opens a browser or touches the network.
"""

import os
import sys
import tempfile

from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from naukri_bot import apply as apply_module
from naukri_bot import auth, cli, ranking, sources
from common import browser, llm
from common.ledger import Ledger
from sites_bot import external as external_module
from common.models import (
    ApplyResult,
    ApplyStatus,
    JobPosting,
    LoginResult,
    Profile,
    ScoredJob,
    Settings,
)


def _settings(**overrides):
    values = dict(
        email="t@example.com",
        password="secret",
        daily_quota=50,
        target_applications=50,
        min_score=55.0,
        max_days_old=3,
        apply_delay_min_s=0.0,
        apply_delay_max_s=0.0,
        dry_run=False,
    )
    values.update(overrides)
    return Settings(**values)


def _scored(score, days, jid, company=None):
    # llm_score is set because these tests are about the apply loop, not about
    # ranking health: without it every job looks unranked and the LLM coverage
    # guard stops the run before the loop is reached.
    return ScoredJob(
        job=JobPosting(
            job_id=jid,
            url="https://www.naukri.com/job-listings-%s" % jid,
            title="Role %s" % jid,
            company=company or "Co %s" % jid,
            location="Pune",
            posted_days_ago=days,
        ),
        score=score,
        llm_score=score,
    )


def _result(job, status):
    return ApplyResult(
        job_id=job.job_id,
        url=job.url,
        status=status,
        quota_consumed=(status == ApplyStatus.APPLIED),
    )


@pytest.fixture
def fake_naukri(monkeypatch, tmp_path):
    """Replace every outward edge of run() and record what the loop attempted."""
    monkeypatch.chdir(tmp_path)  # user/worklists/external_jobs.md is written to the cwd

    attempted = []

    class _Client:
        def available(self):
            return True

    monkeypatch.setattr(llm, "build_client", lambda settings: _Client())
    # An open browser: the loop asks it for its windows before each job.
    monkeypatch.setattr(browser, "create_driver", lambda settings: SimpleNamespace(window_handles=["main"]))
    monkeypatch.setattr(
        auth,
        "ensure_logged_in",
        lambda driver, settings: LoginResult(ok=True, reason="session_reused"),
    )
    monkeypatch.setattr(sources, "collect_candidates", lambda *a, **k: [])
    monkeypatch.setattr(apply_module, "apply_button_kind", lambda *a: pytest.fail("unexpected job probe"))
    monkeypatch.setattr(external_module, "apply_on_company_site", lambda *a: pytest.fail("unexpected employer attempt"))

    def _install(queue, script, *, accepted_abstentions=()):
        """`script` maps job_id -> ApplyStatus; anything unlisted applies cleanly."""
        monkeypatch.setattr(sources, "collect_candidates",
                            lambda *a, **k: [s.job for s in queue])
        monkeypatch.setattr(ranking, "rank", lambda *a, **k: list(queue))

        def _apply(driver, job, profile, engine, settings):
            attempted.append(job.job_id)
            result = _result(job, script.get(job.job_id, ApplyStatus.APPLIED))
            if job.job_id in accepted_abstentions:
                result.quota_consumed = True
            return result

        monkeypatch.setattr(apply_module, "apply_to_job", _apply)

    return _install, attempted


def _run(tmp_path, settings):
    settings.db_path = str(tmp_path / "test.db")
    return cli.run(settings, Profile(full_name="T", preferred_locations=["Pune"]))


@pytest.mark.parametrize('anywhere,expected', [(False, ['s1', 'r1']), (True, ['s1', 's2', 'r1', 'r2'])])
def test_location_gate_precedes_ranking_and_application(fake_naukri, tmp_path, monkeypatch, anywhere, expected):
    install, attempted = fake_naukri
    queue = []
    for jid, source, location in [('s1', 'search:AI', 'Pune or Mumbai'), ('s2', 'search:AI', 'Mumbai'),
                                  ('r1', 'recommended:apply', 'Hybrid - Pune'), ('r2', 'recommended:apply', 'Remote')]:
        scored = _scored(95, 1, jid)
        scored.job.source, scored.job.location = source, location
        queue.append(scored)
    install(queue, {})
    def rank_input(profile, candidates, *args, **kwargs):
        assert [job.job_id for job in candidates] == expected
        return [item for item in queue if item.job in candidates]
    monkeypatch.setattr(ranking, 'rank', rank_input)
    summary = _run(tmp_path, _settings(any_location=anywhere))
    assert sorted(attempted) == sorted(expected)
    assert summary.outside_preferred_locations == len(queue) - len(expected)


def test_loop_draws_more_jobs_when_most_cannot_be_applied_to(fake_naukri, tmp_path):
    """The scenario from a real run: externals and abstains must not cost a slot."""
    install, attempted = fake_naukri
    # 120 fresh, good jobs. Every third is a company-site redirect and every
    # fifth abandons on a question, so only ~47% are actually applicable.
    queue = [_scored(80.0 - i * 0.1, 1, "j%03d" % i) for i in range(120)]
    script = {}
    for i in range(120):
        if i % 3 == 0:
            script["j%03d" % i] = ApplyStatus.EXTERNAL_SKIPPED
        elif i % 5 == 0:
            script["j%03d" % i] = ApplyStatus.ABSTAINED
    install(queue, script)

    summary = _run(tmp_path, _settings(target_applications=10))

    assert summary.applied == 10, "loop stopped short of the target"
    assert len(attempted) > 10, "loop counted attempts instead of applications"
    assert summary.skipped_external > 0 and summary.skipped_abstained > 0


def test_loop_stops_exactly_at_the_target(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(80.0, 1, "j%03d" % i) for i in range(100)]
    install(queue, {})  # every job applies

    summary = _run(tmp_path, _settings(target_applications=50))

    assert summary.applied == 50
    assert len(attempted) == 50, "loop kept applying past the target"


def test_the_loop_works_down_the_queue_in_score_order(fake_naukri, tmp_path):
    """Selection returns one score-ordered queue; the loop walks it in order.

    This replaced a test for a three-tier scheme that preferred fresher jobs
    over higher-scoring stale ones. The tiers were removed because the orders
    they produced were identical to plain score ordering, and because freshness
    already earns up to ten points inside the score.
    """
    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(20)]
    # Half of the best ones cannot be applied to, so the loop must keep going.
    script = {"j%02d" % i: ApplyStatus.EXTERNAL_SKIPPED for i in range(0, 10, 2)}
    install(queue, script)

    summary = _run(tmp_path, _settings(target_applications=10))

    assert summary.applied == 10
    assert attempted == sorted(attempted), "the queue was not walked in order"
    assert attempted[0] == "j00", "did not start with the highest score"


@pytest.mark.parametrize("target", [50, None])
def test_below_min_score_is_never_applied_to(fake_naukri, tmp_path, target):
    """A short run is preferable to an irrelevant application under the user's name.

    min_score is now the single quality bar; there is no second floor.
    """
    install, attempted = fake_naukri
    good = [_scored(60.0, 1, "ok%02d" % i) for i in range(5)]
    junk = [_scored(30.0, 1, "junk%02d" % i) for i in range(50)]
    install(good + junk, {})

    summary = _run(tmp_path, _settings(target_applications=target))

    assert summary.applied == 5, "run should end short rather than pad the count"
    assert attempted == ["ok%02d" % i for i in range(5)]


def test_session_expiration_stops_the_run_even_with_company_sites_enabled(fake_naukri, tmp_path):
    """A signed-out session must not keep opening job pages."""
    install, attempted = fake_naukri
    queue = [_scored(80.0, 1, "j%02d" % i) for i in range(30)]
    install(queue, {"j03": ApplyStatus.SESSION_EXPIRED})

    summary = _run(tmp_path, _settings(target_applications=50, external_apply=True))

    assert summary.applied == 3
    assert len(attempted) == 4, "loop continued past a terminal status"


def test_per_company_cap_spreads_applications(fake_naukri, tmp_path):
    """One prolific poster must not take a large share of the day's quota."""
    install, attempted = fake_naukri
    # 20 roles at one employer, all scoring well, then 10 elsewhere.
    hoard = [_scored(80.0 - i * 0.01, 1, "soul%02d" % i) for i in range(20)]
    others = [_scored(60.0, 1, "other%02d" % i) for i in range(10)]
    for s in hoard:
        s.job.company = "Soul Ai"
    for i, s in enumerate(others):
        s.job.company = "Company %d" % i
    install(hoard + others, {})

    summary = _run(tmp_path, _settings(target_applications=10, max_per_company=3))

    soul = [j for j in attempted if j.startswith("soul")]
    assert len(soul) == 3, "cap did not hold: %d roles attempted at one company" % len(soul)
    assert summary.applied == 10, "cap must not stop the run reaching its target"


def test_company_cap_ignores_suffix_and_case_differences(fake_naukri, tmp_path):
    """Naukri prints the same employer inconsistently; the cap must still group them."""
    install, attempted = fake_naukri
    variants = ["Soul Ai", "SOUL AI", "Soul Ai Pvt Ltd", "soul ai private limited"]
    jobs = [_scored(80.0 - i, 1, "v%d" % i) for i in range(4)]
    for job, name in zip(jobs, variants):
        job.job.company = name
    filler = [_scored(60.0, 1, "f%02d" % i) for i in range(10)]
    for i, f in enumerate(filler):
        f.job.company = "Other %d" % i
    install(jobs + filler, {})

    _run(tmp_path, _settings(target_applications=5, max_per_company=2))

    assert len([j for j in attempted if j.startswith("v")]) == 2, (
        "suffix or case variants were treated as different companies"
    )


def test_company_slots_in_preview_keep_failed_roles_replaceable(fake_naukri, tmp_path, caplog):
    install, attempted = fake_naukri
    install([_scored(90, 1, "old", "Soul AI")], {})
    assert _run(tmp_path, _settings()).applied == 1
    queue = [_scored(90, 1, "first", "Soul AI Pvt Ltd"),
             _scored(85, 1, "backup", "SOUL AI"), _scored(80, 1, "other")]
    install(queue, {"first": ApplyStatus.ABSTAINED})
    attempted.clear()
    caplog.set_level("INFO", logger=cli.logger.name)
    for cap, expected in [(2, ["first", "other"]), (1, ["other"]), (0, ["first", "backup", "other"])]:
        caplog.clear()
        _run(tmp_path, _settings(dry_run=True, max_per_company=cap))
        links = [r.getMessage().strip() for r in caplog.records if r.getMessage().strip().startswith("https://")]
        assert links == ["https://www.naukri.com/job-listings-" + jid for jid in expected]
        assert not attempted
    summary = _run(tmp_path, _settings(max_per_company=2))
    assert attempted == ["first", "backup", "other"]
    assert summary.applied == 2


def test_external_roles_survive_an_interrupted_run(fake_naukri, tmp_path, monkeypatch):
    """The worklist is written as roles are found, not after the loop ends.

    A terminal status still breaks the loop cleanly and reaches the post-loop
    write, so it proves nothing here. This kills the run mid-loop the way a
    crash or a SIGKILL does, where no code after the loop ever executes.
    """
    install, attempted = fake_naukri
    queue = [_scored(80.0, 1, "j%02d" % i) for i in range(10)]
    install(queue, {"j%02d" % i: ApplyStatus.EXTERNAL_SKIPPED for i in range(4)})

    # Blow up on the 5th job, after four company-site roles have been found.
    real_apply = apply_module.apply_to_job

    def _explode(driver, job, profile, engine, settings):
        if job.job_id == "j04":
            raise RuntimeError("simulated crash mid-loop")
        return real_apply(driver, job, profile, engine, settings)

    monkeypatch.setattr(apply_module, "apply_to_job", _explode)

    with pytest.raises(RuntimeError):
        _run(tmp_path, _settings(target_applications=50))

    written = (tmp_path / "user/worklists/external_jobs.md").read_text()
    for i in range(4):
        assert "job-listings-j%02d" % i in written, (
            "company-site role found before the crash was lost"
        )


def test_company_site_roles_are_recorded_for_manual_application(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(80.0, 1, "j%02d" % i) for i in range(10)]
    install(queue, {"j%02d" % i: ApplyStatus.EXTERNAL_SKIPPED for i in range(5)})

    _run(tmp_path, _settings(target_applications=5))

    written = (tmp_path / "user/worklists/external_jobs.md").read_text()
    for i in range(5):
        assert "job-listings-j%02d" % i in written, "external role was lost"


def test_a_job_that_stopped_for_you_waits_until_you_answer(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    install([_scored(80.0, 1, "a"), _scored(75.0, 1, "b")], {"a": ApplyStatus.ABSTAINED})

    _run(tmp_path, _settings(target_applications=5))
    _run(tmp_path, _settings(target_applications=5))
    assert attempted == ["a", "b"]

    (tmp_path / "user" / "inputs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "user" / "inputs" / "answers.txt").write_text("Q: What is your notice period?\nA: 30 days\n")
    _run(tmp_path, _settings(target_applications=5))
    assert attempted == ["a", "b", "a"]


def test_only_the_latest_attempt_under_the_same_facts_keeps_a_job_waiting(tmp_path):
    from common.ledger import Ledger

    ledger = Ledger(str(tmp_path / "w.db"))
    job = _scored(80.0, 1, "a").job
    other = _scored(80.0, 1, "b").job
    unloaded = _scored(80.0, 1, "c").job
    ledger.record_attempt(_result(job, ApplyStatus.ABSTAINED), facts="f1")
    needs_her = _result(other, ApplyStatus.EXTERNAL_MANUAL)
    needs_her.detail = "greenhouse | needs you for: Cover letter"
    ledger.record_attempt(needs_her, facts="f1")
    not_loaded = _result(unloaded, ApplyStatus.EXTERNAL_MANUAL)
    not_loaded.detail = "workday | no application form found on https://x (controls: none)"
    ledger.record_attempt(not_loaded, facts="f1")
    assert ledger.waiting_on_you("f1") == {"a", "b"}
    assert ledger.waiting_on_you("f2") == set()

    ledger.record_attempt(_result(job, ApplyStatus.ERROR), facts="f1")
    assert ledger.waiting_on_you("f1") == {"b"}
    assert ledger.waiting_on_you("") == set()
    ledger.close()


def test_a_company_site_submit_without_a_confirmation_is_never_sent_again(fake_naukri, tmp_path):
    from common.ledger import Ledger

    install, attempted = fake_naukri
    install([_scored(80.0, 1, "sent"), _scored(75.0, 1, "agent"), _scored(70.0, 1, "fresh")], {})
    ledger = Ledger(str(tmp_path / "test.db"))
    clicked = _result(_scored(80.0, 1, "sent").job, ApplyStatus.ERROR)
    clicked.detail = "https://acme.test/careers | Submit was clicked but no confirmation within 30 seconds"
    ledger.record_attempt(clicked, facts="old")
    silent = _result(_scored(75.0, 1, "agent").job, ApplyStatus.ERROR)
    silent.detail = "website | the browser agent did not report (timeout); check the site before trying again"
    ledger.record_attempt(silent, facts="old")
    assert ledger.sent_unconfirmed() == {"sent", "agent"}
    ledger.close()

    summary = _run(tmp_path, _settings(target_applications=5))

    assert attempted == ["fresh"]
    assert summary.held_back == 2


def test_the_summary_says_where_every_collected_job_went(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(80, 1, "good"), _scored(30, 1, "weak"), _scored(60, 1, "fine")]
    install(queue, {})

    summary = _run(tmp_path, _settings(target_applications=5))

    assert (summary.collected, summary.below_score, summary.eligible) == (3, 1, 2)
    assert (summary.too_old, summary.not_ranked, summary.held_back) == (0, 0, 0)
    assert sorted(attempted) == ["fine", "good"]


def test_uncertain_native_click_is_not_replayed_including_old_chatbot_rows(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(90 - i, 1, jid) for i, jid in enumerate(("new", "legacy", "preclick", "timeout"))]
    with Ledger(str(tmp_path / "test.db")) as ledger:
        for scored, status, detail in zip(queue,
                ("naukri_apply_unconfirmed", ApplyStatus.CHATBOT_TIMEOUT, ApplyStatus.ERROR, ApplyStatus.CHATBOT_TIMEOUT),
                ("review", "InvalidSessionIdException: Message: invalid session id", "InvalidSessionIdException: before click", "timeout")):
            ledger.record_attempt(ApplyResult(scored.job.job_id, scored.job.url, status, detail), facts="old")
    install(queue, {})
    summary = _run(tmp_path, _settings())
    assert attempted == ["preclick", "timeout"]
    assert summary.held_back == 2


def test_three_refusals_in_a_row_end_the_run_after_one_cool_off(fake_naukri, tmp_path, monkeypatch):
    install, attempted = fake_naukri
    waited = []
    monkeypatch.setattr(cli, "REFUSAL_COOLOFF_S", 7)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: waited.append(seconds))
    queue = [_scored(80.0, 1, "j%03d" % i) for i in range(10)]
    install(queue, {"j002": ApplyStatus.NAUKRI_REFUSED, "j003": ApplyStatus.NAUKRI_REFUSED,
                    "j004": ApplyStatus.NAUKRI_REFUSED})

    summary = _run(tmp_path, _settings(target_applications=10))

    assert attempted == ["j000", "j001", "j002", "j003", "j004"]
    assert summary.applied == 2
    assert 7 in waited, "the bot cooled off after the second refusal before the last try"


def test_two_refusals_followed_by_an_application_keep_the_run_going(fake_naukri, tmp_path, monkeypatch):
    install, attempted = fake_naukri
    monkeypatch.setattr(cli, "REFUSAL_COOLOFF_S", 0)
    queue = [_scored(80.0, 1, "j%03d" % i) for i in range(6)]
    install(queue, {"j001": ApplyStatus.NAUKRI_REFUSED, "j002": ApplyStatus.NAUKRI_REFUSED})

    summary = _run(tmp_path, _settings(target_applications=10))

    assert len(attempted) == 6
    assert summary.applied == 4


def test_one_refusal_between_applications_does_not_end_the_run(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(80.0, 1, "j%03d" % i) for i in range(5)]
    install(queue, {"j001": ApplyStatus.NAUKRI_REFUSED, "j003": ApplyStatus.NAUKRI_REFUSED})

    summary = _run(tmp_path, _settings(target_applications=10))

    assert len(attempted) == 5
    assert summary.applied == 3


def test_naukris_own_quota_does_not_stop_the_employers_sites(fake_naukri, tmp_path, monkeypatch):
    """Naukri's cap is Naukri's: a company-site application never consumed it."""
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(5)]
    install(queue, {"j00": ApplyStatus.QUOTA_EXPIRED})

    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: "external")
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.APPLIED_EXTERNAL, url=job.url, detail="the site says: applied")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)

    summary = _run(tmp_path, _settings(target_applications=5, external_apply=True, external_apply_limit=4))

    assert attempted == ["j00"], "Naukri's own Apply is not pressed again after the 403"
    assert sites == ["j01", "j02", "j03", "j04"], "every remaining posting went to the employer's site"
    assert summary.applied_external == 4


def test_native_and_company_site_submissions_share_the_run_limit(fake_naukri, tmp_path, monkeypatch):
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(8)]
    install(queue, {"j00": ApplyStatus.EXTERNAL_SKIPPED, "j02": ApplyStatus.EXTERNAL_SKIPPED})
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.APPLIED_EXTERNAL, url=job.url, detail="Application confirmed")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)
    overrides = cli.build_overrides(cli.parse_args(["--limit", "3"]))
    summary = _run(tmp_path, _settings(external_apply=True, external_apply_limit=10, **overrides))

    assert attempted == ["j00", "j01", "j02"], "the next job must not open once both routes fill the target"
    assert sites == ["j00", "j02"]
    assert (summary.applied, summary.applied_external) == (1, 2)


@pytest.mark.parametrize("quota_used", [2, 3])
def test_company_sites_fill_only_the_remaining_run_budget_after_native_quota(
        fake_naukri, tmp_path, monkeypatch, quota_used):
    """The native quota can expire during the run or already be exhausted."""
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(8)]
    install(queue, {})
    ledger = Ledger(str(tmp_path / "test.db"))
    for i in range(quota_used):
        ledger.record_attempt(_result(_scored(80, 1, "earlier-%d" % i).job, ApplyStatus.APPLIED))
    ledger.close()
    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: "external")
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.APPLIED_EXTERNAL, url=job.url, detail="Application confirmed")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)
    settings = _settings(daily_quota=3, target_applications=3, external_apply=True, external_apply_limit=10)
    summary = _run(tmp_path, settings)

    assert attempted == (["j00"] if quota_used == 2 else [])
    assert sites == (["j01", "j02"] if quota_used == 2 else ["j00", "j01", "j02"])
    assert summary.applied == 3 - quota_used
    assert summary.applied + summary.applied_external == 3
    assert summary.quota_after == 3, "company-site submissions must not consume Naukri's native quota"
    assert settings.target_applications == 3, "native quota must not rewrite the personal cap"


@pytest.mark.parametrize("daily_quota,used,target", [(0, 49, None), (0, 50, None), (80, 49, 5), (80, 50, 5)])
def test_provider_click_budget_counts_accepted_abstentions_and_stops_native_apply(
        fake_naukri, tmp_path, daily_quota, used, target):
    install, attempted = fake_naukri
    with Ledger(str(tmp_path / "test.db")) as ledger:
        for i in range(used):
            ledger.record_attempt(_result(_scored(80, 1, f"earlier-{i}").job, ApplyStatus.APPLIED))
    install([_scored(90, 1, "question"), _scored(80, 1, "native")],
            {"question": ApplyStatus.ABSTAINED}, accepted_abstentions={"question"})

    summary = _run(tmp_path, _settings(daily_quota=daily_quota, target_applications=target, external_apply=False))

    assert attempted == (["question"] if used == 49 else [])
    assert (summary.applied, summary.quota_before, summary.quota_after) == (0, used, 50)


@pytest.mark.parametrize("limit,sites_expected", [
    (None, ["manual", "first", "last"]), (2, ["manual", "first"]), (0, []),
])
def test_after_native_quota_only_clear_eligible_employer_forms_spend_attempts(
        fake_naukri, tmp_path, monkeypatch, limit, sites_expected):
    install, attempted = fake_naukri
    with Ledger(str(tmp_path / "test.db")) as ledger:
        unconfirmed = _result(_scored(84, 1, "uncertain").job, ApplyStatus.ERROR)
        unconfirmed.detail = "employer | Submit was clicked but no confirmation within 30 seconds"
        ledger.record_attempt(unconfirmed)
    queue = [_scored(90 - i, 1, jid) for i, jid in enumerate(
        ["native", "another-native", "unknown", "uncertain", "manual", "first", "last"])]
    install(queue + [_scored(30, 1, "below-floor")], {})
    kinds = {"another-native": "native", "unknown": "", "manual": "external",
             "first": "external", "last": "external"}
    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: kinds[job.job_id])
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        status = ApplyStatus.EXTERNAL_MANUAL if job.job_id == "manual" else ApplyStatus.APPLIED_EXTERNAL
        return external_module.ExternalResult(status=status, url=job.url)

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)
    summary = _run(tmp_path, _settings(daily_quota=1, target_applications=None,
                                     external_apply=True, external_apply_limit=limit))

    assert attempted == ["native"]
    assert sites == sites_expected
    assert summary.quota_after == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_zero_limit_never_submits_on_either_route(fake_naukri, tmp_path, dry_run):
    install, attempted = fake_naukri
    install([_scored(90, 1, "native"), _scored(80, 1, "external")],
            {"external": ApplyStatus.EXTERNAL_SKIPPED})
    args = ["--limit", "0"] + (["--dry-run"] if dry_run else [])

    summary = _run(tmp_path, _settings(external_apply=True, external_apply_limit=None,
                                     **cli.build_overrides(cli.parse_args(args))))

    assert attempted == []
    assert summary.attempted == summary.quota_after == 0
    if dry_run:
        assert summary.eligible == 2


def test_cli_negative_limit_is_rejected():
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(["--limit", "-1"])
    assert exc.value.code == 2


def test_a_used_up_naukri_quota_stops_the_run_when_company_sites_are_off(fake_naukri, tmp_path):
    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(5)]
    install(queue, {"j00": ApplyStatus.QUOTA_EXPIRED})

    summary = _run(tmp_path, _settings(target_applications=5, external_apply=False))

    assert attempted == ["j00"] and summary.applied == 0


def test_one_employers_site_cannot_take_the_whole_company_site_budget(fake_naukri, tmp_path, monkeypatch):
    """Accenture listed 34 roles in one run; each failed the same way and used up every try."""
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i, company="Accenture") for i in range(6)]
    install(queue, {"j00": ApplyStatus.QUOTA_EXPIRED})

    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: "external")
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.EXTERNAL_MANUAL, url=job.url,
                              detail="needs you for: PAN Card*")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)

    _run(tmp_path, _settings(target_applications=6, external_apply=True, external_apply_limit=6))

    assert attempted == ["j00"]
    assert len(sites) == 2, "after two identical failures the rest of that company's postings are left"


def test_company_sites_wait_for_the_next_run_once_the_model_is_out(fake_naukri, tmp_path, monkeypatch):
    """Their forms need the model; without it a run turned 53 good postings into errors."""
    from common import llm
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    queue = [_scored(80.0 - i, 1, "j%02d" % i) for i in range(5)]
    install(queue, {"j00": ApplyStatus.QUOTA_EXPIRED})

    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: "external")
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.APPLIED_EXTERNAL, url=job.url, detail="the site says: applied")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)
    llm.note_out_of_quota("You've hit your session limit · resets 3pm (Asia/Calcutta)")

    summary = _run(tmp_path, _settings(target_applications=5, external_apply=True, external_apply_limit=4))

    assert attempted == ["j00"]
    assert sites == [], "no employer's form is opened while the model cannot answer its questions"
    assert summary.applied_external == 0


def test_a_daily_quota_below_the_run_target_is_a_valid_setup():
    """DAILY_QUOTA=20 under TARGET_APPLICATIONS=100 was a config error, so the pipeline's Naukri stage exited 1."""
    assert _settings(daily_quota=20, target_applications=100).validate() == []


@pytest.mark.parametrize("company_sites", [True, False])
def test_a_daily_quota_below_the_run_target_caps_naukri_and_leaves_the_rest_to_company_sites(
        fake_naukri, tmp_path, monkeypatch, company_sites):
    from sites_bot import external as external_module
    from sites_bot.external import ExternalResult

    install, attempted = fake_naukri
    install([_scored(80.0 - i, 1, "j%02d" % i) for i in range(10)], {})
    monkeypatch.setattr(apply_module, "apply_button_kind", lambda driver, job: "external")
    sites = []

    def on_site(driver, job, profile, engine, settings, pdf):
        sites.append(job.job_id)
        return ExternalResult(status=ApplyStatus.APPLIED_EXTERNAL, url=job.url, detail="Application confirmed")

    monkeypatch.setattr(external_module, "apply_on_company_site", on_site)

    summary = _run(tmp_path, _settings(daily_quota=2, target_applications=5,
                                       external_apply=company_sites, external_apply_limit=10))

    assert len(attempted) == 2 and summary.applied == 2 and summary.quota_after == 2
    assert len(sites) == (3 if company_sites else 0)


def test_a_job_stopped_at_a_question_waits_for_that_question_not_for_any_answer(fake_naukri, tmp_path, monkeypatch):
    """Any new answer anywhere used to release every held job, and each retry spent a
    Naukri slot on the same unanswered question. Only the question itself releases it now."""
    install, attempted = fake_naukri
    install([_scored(80.0, 1, "a"), _scored(75.0, 1, "b")], {})
    question = "How many years of experience do you have in AI Agents?"

    def _apply(driver, job, profile, engine, settings):
        attempted.append(job.job_id)
        if job.job_id == "a":
            stopped = _result(job, ApplyStatus.ABSTAINED)
            stopped.detail = question
            stopped.quota_consumed = True
            return stopped
        return _result(job, ApplyStatus.APPLIED)

    monkeypatch.setattr(apply_module, "apply_to_job", _apply)
    answers = tmp_path / "user" / "inputs" / "answers.txt"
    answers.parent.mkdir(parents=True, exist_ok=True)

    _run(tmp_path, _settings(target_applications=5))
    assert attempted == ["a", "b"]

    answers.write_text("Q: What is your notice period?\nA: 30 days\n")
    _run(tmp_path, _settings(target_applications=5))
    assert attempted == ["a", "b"], "an unrelated answer must not spend another slot on the same question"

    answers.write_text("Q: What is your notice period?\nA: 30 days\n\nQ: %s\nA: 1\n" % question)
    _run(tmp_path, _settings(target_applications=5))
    assert attempted == ["a", "b", "a"]


def test_the_ledger_counts_spent_slots_and_says_when_they_free(tmp_path):
    from datetime import datetime, timedelta, timezone
    from common.ledger import Ledger

    ledger = Ledger(str(tmp_path / "q.db"))
    assert ledger.quota_frees_at(2) is None

    ledger.record_attempt(_result(_scored(80.0, 1, "a").job, ApplyStatus.APPLIED))
    abandoned = _result(_scored(80.0, 1, "b").job, ApplyStatus.ABSTAINED)
    abandoned.detail = "How many years in X?"
    abandoned.quota_consumed = True
    ledger.record_attempt(abandoned)
    stalled = _result(_scored(80.0, 1, "c").job, ApplyStatus.CHATBOT_TIMEOUT)
    stalled.detail = "stalled; question='In which domain?' controls={'radios': 0}"
    ledger.record_attempt(stalled)

    assert ledger.quota_used() == 2
    frees = ledger.quota_frees_at(2)
    until = frees - datetime.now(timezone.utc)
    assert timedelta(hours=23, minutes=59) < until <= timedelta(hours=24)
    assert ledger.quota_frees_at(2, slots=2) >= frees
    assert ledger.quota_frees_at(3) is None
    assert ledger.stopped_at_question() == {"b": "How many years in X?", "c": "In which domain?"}
    ledger.close()
