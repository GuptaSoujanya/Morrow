"""Ledger gates shared by the native application workers."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from common.ledger import Ledger, company_key
from common.models import JobPosting, RunSummary, ScoredJob
from common.native_pass import NativePass

def record_collection(ledger: Ledger, jobs: Sequence[JobPosting], summary: RunSummary) -> set[str]:
    fresh = set()
    for job in jobs:
        if not ledger.seen_before(job.job_id):
            fresh.add(job.job_id)
        ledger.record_seen(job)
    summary.collected = len(jobs)
    summary.fresh = len(fresh)
    return fresh


@dataclass(frozen=True)
class CandidateHistory:
    ledger: Ledger
    facts: str
    company_limit: int
    summary: RunSummary
    unanswered: Callable[[], set[str]] = set

    def actionable(self, jobs: Sequence[JobPosting]) -> list[JobPosting]:
        """One read of the current holds/caps per batch; a singleton refreshes them before send."""
        held = self.ledger.waiting_on_you(self.facts) | self.ledger.sent_unconfirmed() | self.unanswered()
        counts = self.ledger.open_per_company() if self.company_limit > 0 else {}
        kept = []
        for job in jobs:
            if self.ledger.has_applied(job.job_id):
                self.summary.already_applied += 1
            elif job.job_id in held:
                self.summary.held_back += 1
            elif self.company_limit > 0 and counts.get(company_key(job.company), 0) >= self.company_limit:
                self.summary.capped += 1
            else:
                kept.append(job)
        return kept

    def record_ranked(self, candidates: Sequence[JobPosting], ranked: Sequence[ScoredJob], floor: float) -> list[ScoredJob]:
        remaining = {job.job_id for job in candidates}
        accepted = []
        for item in ranked:
            if item.job.job_id not in remaining:
                continue
            remaining.remove(item.job.job_id)
            self.ledger.record_seen(item.job, item.score, item.gaps)
            if self.ledger.has_applied(item.job.job_id):
                self.summary.already_applied += 1
            elif item.score < floor:
                self.summary.below_score += 1
            accepted.append(item)
        self.summary.ranked = len(accepted)
        self.summary.not_ranked = len(remaining)
        return accepted


class NativeBudgetUnavailable(RuntimeError):
    pass


def budget_open(pass_info: NativePass | None, dry_run: bool) -> bool:
    if pass_info is None or dry_run:
        return True
    try:
        return pass_info.remaining() > 0
    except Exception as exc:
        raise NativeBudgetUnavailable("Cannot verify the daily application budget; stopping before dispatch.") from exc
