"""Search order and bounded candidate selection shared by native boards."""

from collections.abc import Iterator
from datetime import date

from common.models import JobPosting


class _TopUpOrder(list[str]):
    """An ordered keyword list whose first searches should precede the feed."""


def search_order(keywords: list[str], board: str, day: date, top_up: bool) -> list[str]:
    """Rotate exact, nonblank queries; a top-up starts at the untried end.

    Pass the result directly to the collector to defer its feed on a top-up.
    """
    terms = list(dict.fromkeys(term for term in keywords if term.strip()))
    if not terms:
        return []
    start = (day.toordinal() + sum(board.encode())) % len(terms)
    rotated = terms[start:] + terms[:start]
    return _TopUpOrder(reversed(rotated)) if top_up else rotated


class CandidateMix:
    """Keep early overflow for backfill, replacing only its tail with new jobs."""

    def __init__(self, limit: int):
        self.limit = max(0, limit)
        self._preferred: list[JobPosting] = []
        self._backfill: list[JobPosting] = []
        self._seen: set[str] = set()
        self._ceiling = self.limit

    @property
    def full(self) -> bool:
        return len(self._preferred) + len(self._backfill) >= self.limit

    def groups(self, keywords: list[str]) -> Iterator[str | None]:
        """Yield the feed (None) and search terms; only two terms may probe a full pool."""
        if not self.limit:
            return
        terms = list(dict.fromkeys(term for term in keywords if term.strip()))
        if not isinstance(keywords, _TopUpOrder):
            if terms:
                self._ceiling = min(self.limit // 2, max(0, self.limit - min(2, len(terms))))
            yield None
        for index, term in enumerate(terms[:2]):
            room = self.limit - len(self._preferred)
            self._ceiling = (self.limit - room // 2 if index == 0 and len(terms) > 1 else self.limit)
            yield term
        self._ceiling = self.limit
        if isinstance(keywords, _TopUpOrder) and not self.full:
            yield None
        for term in terms[2:]:
            if self.full:
                break
            yield term

    def add(self, job: JobPosting) -> bool:
        if job.job_id in self._seen:
            return False
        # Remember IDs even beyond the cutoff: a later page must not relabel them.
        self._seen.add(job.job_id)
        if len(self._preferred) < self._ceiling:
            if self.full:
                self._backfill.pop()
            self._preferred.append(job)
        elif not self.full:
            self._backfill.append(job)
        return True

    def results(self) -> list[JobPosting]:
        return self._preferred + self._backfill
