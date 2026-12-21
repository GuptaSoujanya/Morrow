"""Persistent application and screening-answer ledger."""

# noqa: SIZE_OK - the requested Ledger contract is an indivisible persistence unit.

import csv
import json
import logging
import os
import re
import sqlite3
import string
import threading
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import Any, Dict, Iterable, List, Optional, Set, Type

from .models import (
    OPEN_APPLICATION_DAYS, Answer, AnswerSource, ApplyResult, ApplyStatus, JobPosting, Settings,
)


logger = logging.getLogger(__name__)


class LedgerExportError(ValueError):
    """Raised when an export would overwrite the ledger database."""


def _now() -> str:
    """Return the current time as a UTC ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


_STALLED_QUESTION = re.compile(r"question='([^']*)'")


def _normalise_question(text: str) -> str:
    """Create the exact-match cache key for a screening question."""
    collapsed = " ".join(text.lower().split())
    return collapsed.rstrip(string.punctuation).rstrip()


_COMPANY_SUFFIXES = (
    " private limited", " pvt ltd", " pvt. ltd.", " pvt limited",
    " limited", " ltd.", " ltd", " inc.", " inc", " llp", " llc",
    " technologies", " technology", " solutions", " services",
)


def company_key(company: Optional[str]) -> str:
    """Normalise a company name enough to group its postings together.

    Boards print the same employer inconsistently ("Soul Ai", "Soul AI",
    "Accenture Solutions Pvt Ltd"), so the per-company cap compares something
    steadier than the raw string. Suffixes like Pvt Ltd are dropped.
    """
    if not company:
        return ""
    name = " ".join(company.split()).casefold()
    # "Pvt. Ltd", "Pvt Ltd." and "Ltd" are one suffix: drop the full stops that abbreviate it.
    name = re.sub(r"\b(pvt|ltd|inc)\.", r"\1", name)
    changed = True
    while changed:
        changed = False
        name = name.rstrip(" ,.")
        for suffix in _COMPANY_SUFFIXES:
            if name.endswith(suffix):
                name = name[: -len(suffix)].rstrip(" ,.")
                changed = True
    return name.strip(" ,.")


#: Statuses that mean an application went out and may still be read by the employer.
OPEN_STATUSES = (ApplyStatus.APPLIED, ApplyStatus.APPLIED_EXTERNAL, ApplyStatus.APPLIED_PLATFORM)


class Ledger:
    """Own the durable SQLite state shared by all bot runs."""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        try:
            self._connection = sqlite3.connect(
                db_path,
                detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
                check_same_thread=False,
                # Bots running side by side (pipeline --bots N) wait for each other's writes.
                timeout=30,
            )
            self._connection.row_factory = sqlite3.Row
            # WAL by default; LEDGER_JOURNAL_MODE=DELETE when bots in Docker containers share
            # the file with this machine, where WAL's shared memory does not work.
            self._set_journal_mode("delete" if os.environ.get("LEDGER_JOURNAL_MODE", "").upper() == "DELETE"
                                   else "wal")
            self._migrate()
            self._ensure_fingerprint_column()
            self._ensure_facts_column()
            self._ensure_gaps_column()
            self._ensure_description_column()
            self._ensure_experience_column()
            self._ensure_answer_facts_column()
        except sqlite3.Error:
            logger.exception("failed to open ledger database at %s", db_path)
            raise

    def _ensure_fingerprint_column(self) -> None:
        with self._lock, self._connection:
            # Separate agents can initialize the same old ledger together.
            # Reserve the writer before checking, so only one decides to ALTER.
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {
                row[1]
                for row in self._connection.execute("PRAGMA table_info(answers)")
            }
            if "profile_fingerprint" not in columns:
                self._connection.execute(
                    "ALTER TABLE answers ADD COLUMN profile_fingerprint TEXT"
                )

    def _ensure_facts_column(self) -> None:
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {
                row[1]
                for row in self._connection.execute("PRAGMA table_info(applications)")
            }
            if "facts_fingerprint" not in columns:
                self._connection.execute(
                    "ALTER TABLE applications ADD COLUMN facts_fingerprint TEXT"
                )

    def _ensure_gaps_column(self) -> None:
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {
                row[1]
                for row in self._connection.execute("PRAGMA table_info(jobs_seen)")
            }
            if "gaps_json" not in columns:
                self._connection.execute(
                    "ALTER TABLE jobs_seen ADD COLUMN gaps_json TEXT"
                )

    def _ensure_description_column(self) -> None:
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self._connection.execute("PRAGMA table_info(jobs_seen)")}
            if "description" not in columns:
                self._connection.execute("ALTER TABLE jobs_seen ADD COLUMN description TEXT NOT NULL DEFAULT ''")

    def _ensure_experience_column(self) -> None:
        # The card's experience label ("3-5 Yrs"). The report reads it back to say which
        # applications asked for more years than the profile has.
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self._connection.execute("PRAGMA table_info(jobs_seen)")}
            if "experience" not in columns:
                self._connection.execute("ALTER TABLE jobs_seen ADD COLUMN experience TEXT NOT NULL DEFAULT ''")

    def _ensure_answer_facts_column(self) -> None:
        # The facts an answer was learned under. profile_fingerprint holds the cache key,
        # which also covers the offered choices, so it cannot say whether the facts changed.
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self._connection.execute("PRAGMA table_info(answers)")}
            if "facts_fingerprint" not in columns:
                self._connection.execute("ALTER TABLE answers ADD COLUMN facts_fingerprint TEXT")

    def _set_journal_mode(self, mode: str) -> None:
        """Switch the journal mode only when it differs; a switch needs the file to itself, so when
        another bot has it open, keep the current mode (both are safe) instead of failing."""
        current = self._connection.execute("PRAGMA journal_mode").fetchone()[0]
        if current == mode:
            return
        try:
            self._connection.execute("PRAGMA journal_mode=%s" % mode)
        except sqlite3.OperationalError as exc:
            logger.info("ledger: keeping journal mode %s (%s)", current, exc)

    def _migrate(self) -> None:
        """Create the ledger schema if it does not already exist."""
        try:
            with self._lock, self._connection:
                self._connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS jobs_seen(
                        job_id TEXT PRIMARY KEY, url TEXT, title TEXT,
                        company TEXT, source TEXT, first_seen TEXT,
                        last_seen TEXT, score REAL
                    );
                    CREATE TABLE IF NOT EXISTS applications(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT,
                        url TEXT, title TEXT, company TEXT, status TEXT,
                        detail TEXT, quota_consumed INTEGER,
                        questions_answered INTEGER, questions_abstained INTEGER,
                        at TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_applications_job_id
                        ON applications(job_id);
                    CREATE INDEX IF NOT EXISTS idx_applications_at
                        ON applications(at);
                    CREATE TABLE IF NOT EXISTS answers(
                        question_norm TEXT PRIMARY KEY, question_text TEXT,
                        answer TEXT, field_type TEXT, grounded_in TEXT,
                        source TEXT, confidence REAL, created_at TEXT,
                        updated_at TEXT, times_used INTEGER DEFAULT 0,
                        profile_fingerprint TEXT
                    );
                    CREATE TABLE IF NOT EXISTS runs(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT,
                        finished_at TEXT, collected INTEGER, ranked INTEGER,
                        attempted INTEGER, applied INTEGER, summary_json TEXT
                    );
                    CREATE TABLE IF NOT EXISTS early_access_shares(
                        role_key TEXT PRIMARY KEY, title TEXT, company TEXT,
                        experience TEXT, location TEXT, posted_label TEXT,
                        shared_at TEXT
                    );
                    """
                )
        except sqlite3.Error:
            logger.exception("failed to migrate ledger database")
            raise

    def has_applied(self, job_id: str) -> bool:
        try:
            with self._lock:
                row = self._connection.execute(
                    "SELECT 1 FROM applications WHERE job_id = ? AND status IN (?, ?, ?, ?) LIMIT 1",
                    (
                        job_id,
                        ApplyStatus.APPLIED,
                        ApplyStatus.APPLIED_EXTERNAL,
                        ApplyStatus.APPLIED_PLATFORM,
                        ApplyStatus.ALREADY_APPLIED,
                    ),
                ).fetchone()
            return row is not None
        except sqlite3.Error:
            logger.exception("failed to check applied status for job %s", job_id)
            raise

    def attempt_count(self, job_id: str) -> int:
        try:
            with self._lock:
                row = self._connection.execute(
                    "SELECT COUNT(*) AS count FROM applications WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
            return int(row["count"])
        except sqlite3.Error:
            logger.exception("failed to count attempts for job %s", job_id)
            raise

    def seen_before(self, job_id: str) -> bool:
        try:
            with self._lock:
                row = self._connection.execute(
                    "SELECT 1 FROM jobs_seen WHERE job_id = ? LIMIT 1", (job_id,)
                ).fetchone()
            return row is not None
        except sqlite3.Error:
            logger.exception("failed to check seen status for job %s", job_id)
            raise

    def has_shared_interest(self, role_key: str) -> bool:
        try:
            with self._lock:
                row = self._connection.execute(
                    "SELECT 1 FROM early_access_shares WHERE role_key = ? LIMIT 1",
                    (role_key,),
                ).fetchone()
        except sqlite3.Error:
            logger.exception("failed to read early access share %s", role_key)
            raise
        return row is not None

    def record_interest_share(
        self,
        role_key: str,
        title: str = "",
        company: str = "",
        experience: str = "",
        location: str = "",
        posted_label: str = "",
    ) -> None:
        now = _now()
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    """
                    INSERT INTO early_access_shares(
                        role_key, title, company, experience, location,
                        posted_label, shared_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(role_key) DO UPDATE SET
                        shared_at = excluded.shared_at
                    """,
                    (role_key, title, company, experience, location, posted_label, now),
                )
        except sqlite3.Error:
            logger.exception("failed to record early access share %s", role_key)
            raise

    def record_seen(
        self, job: JobPosting, score: Optional[float] = None, gaps: Optional[List[str]] = None
    ) -> None:
        seen_at = _now()
        gaps_json = json.dumps(gaps) if gaps else None
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    """INSERT INTO jobs_seen(
                           job_id, url, title, company, source, first_seen, last_seen, score, gaps_json, description,
                           experience
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(job_id) DO UPDATE SET
                           last_seen = excluded.last_seen,
                           score = COALESCE(excluded.score, score),
                           gaps_json = COALESCE(excluded.gaps_json, gaps_json),
                           description = CASE WHEN excluded.description != '' THEN excluded.description ELSE description END,
                           experience = CASE WHEN excluded.experience != '' THEN excluded.experience ELSE experience END""",
                    (
                        job.job_id, job.url, job.title, job.company, job.source,
                        seen_at, seen_at, score, gaps_json, (job.description or '')[:12000],
                        (job.experience or '')[:200],
                    ),
                )
        except sqlite3.Error:
            logger.exception("failed to record seen job %s", job.job_id)
            raise

    def postings(self, job_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """What jobs_seen holds for each id: title, company, url, experience, description."""
        wanted = [job_id for job_id in dict.fromkeys(str(job_id) for job_id in job_ids if job_id)]
        found: Dict[str, Dict[str, Any]] = {}
        try:
            with self._lock:
                for start in range(0, len(wanted), 500):
                    chunk = wanted[start:start + 500]
                    rows = self._connection.execute(
                        "SELECT job_id, title, company, url, experience, description FROM jobs_seen "
                        "WHERE job_id IN (%s)" % ",".join("?" * len(chunk)),
                        chunk,
                    ).fetchall()
                    found.update({row["job_id"]: dict(row) for row in rows})
        except sqlite3.Error:
            logger.exception("failed to read %d seen jobs", len(wanted))
            raise
        return found

    def record_attempt(
        self, result: ApplyResult, title: str = "", company: str = "", facts: str = ""
    ) -> None:
        if (result.status == ApplyStatus.APPLIED and not result.quota_consumed) or (
            result.quota_consumed and result.status not in ApplyStatus.MAY_CONSUME_QUOTA
        ):
            logger.warning(
                "inconsistent application result for job %s: status=%s, quota_consumed=%s",
                result.job_id,
                result.status,
                result.quota_consumed,
            )
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    """INSERT INTO applications(
                           job_id, url, title, company, status, detail,
                           quota_consumed, questions_answered,
                           questions_abstained, at, facts_fingerprint
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        result.job_id, result.url, title, company, result.status,
                        result.detail, int(result.quota_consumed),
                        result.questions_answered, result.questions_abstained, _now(),
                        facts or None,
                    ),
                )
        except sqlite3.Error:
            logger.exception("failed to record attempt for job %s", result.job_id)
            raise

    def waiting_on_you(self, facts: str) -> Set[str]:
        """Jobs whose latest attempt stopped for you while `facts` was what it is now.

        `facts` fingerprints the answers and facts the user edits; until it
        changes, the same question stops the same application again. A company
        site that stopped for any other reason (it had not loaded, it wanted an
        account) is tried again: a fix to the bot can get past those.
        """
        if not facts:
            return set()
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT a.job_id FROM applications a
                       WHERE a.id = (SELECT MAX(b.id) FROM applications b WHERE b.job_id = a.job_id)
                         AND (a.status = ? OR (a.status = ? AND a.detail LIKE ?))
                         AND a.facts_fingerprint = ?""",
                    (ApplyStatus.ABSTAINED, ApplyStatus.EXTERNAL_MANUAL, "%needs you for%", facts),
                ).fetchall()
            return {row[0] for row in rows}
        except sqlite3.Error:
            logger.exception("failed to list applications waiting on the user")
            raise

    def sent_unconfirmed(self) -> Set[str]:
        """Jobs whose latest attempt may have submitted without a confirmation.

        The application may have gone through, so another attempt could send it twice.
        """
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT a.job_id FROM applications a
                       WHERE a.id = (SELECT MAX(b.id) FROM applications b WHERE b.job_id = a.job_id)
                         AND (a.detail LIKE ? OR a.detail LIKE ? OR a.status = ?
                              OR (a.status = ? AND (a.detail LIKE ? OR a.detail LIKE ?)))""",
                    ("%submit was clicked%", "%browser agent did not report%", ApplyStatus.NAUKRI_APPLY_UNCONFIRMED,
                     ApplyStatus.CHATBOT_TIMEOUT, "InvalidSessionIdException:%", "NoSuchWindowException:%"),
                ).fetchall()
            return {row[0] for row in rows}
        except sqlite3.Error:
            logger.exception("failed to list attempts without a submission confirmation")
            raise

    def external_history(self) -> Dict[str, Dict[str, Any]]:
        """When each company-site role was first and last encountered.

        The worklist file is cleared by hand most mornings, so it cannot
        remember which roles have already been offered. The ledger can: every
        skipped company-site role is recorded with a timestamp.
        """
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT url,
                              MIN(at) AS first_seen,
                              MAX(at) AS last_seen,
                              COUNT(*) AS times_seen
                       FROM applications
                       WHERE status = ?
                       GROUP BY url""",
                    (ApplyStatus.EXTERNAL_SKIPPED,),
                ).fetchall()
            return {
                row["url"]: {
                    "first_seen": row["first_seen"],
                    "last_seen": row["last_seen"],
                    "times_seen": int(row["times_seen"]),
                }
                for row in rows
            }
        except sqlite3.Error:
            logger.exception("failed to read company-site history")
            return {}

    def quota_used(self, window_hours: int = 24) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        try:
            with self._lock:
                row = self._connection.execute(
                    """SELECT COUNT(*) AS count FROM applications
                       WHERE quota_consumed = ? AND at >= ?""",
                    (1, cutoff),
                ).fetchone()
            return int(row["count"])
        except sqlite3.Error:
            logger.exception("failed to calculate quota used")
            raise

    def quota_remaining(self, daily_quota: int = 50, window_hours: int = 24) -> int:
        return max(0, daily_quota - self.quota_used(window_hours))

    def quota_frees_at(
        self, daily_quota: int = 50, slots: int = 1, window_hours: int = 24
    ) -> Optional[datetime]:
        """When `slots` of the allowance are free again (UTC); None when they are free now."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT at FROM applications
                       WHERE quota_consumed = ? AND at >= ? ORDER BY at""",
                    (1, cutoff),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("failed to calculate when the quota frees")
            raise
        free_now = daily_quota - len(rows)
        if free_now >= slots:
            return None
        ageing_out = min(slots - free_now, len(rows))
        if ageing_out <= 0:
            return None
        oldest_needed = datetime.fromisoformat(rows[ageing_out - 1]["at"])
        if oldest_needed.tzinfo is None:
            oldest_needed = oldest_needed.replace(tzinfo=timezone.utc)
        return oldest_needed + timedelta(hours=window_hours)

    def stopped_at_question(self, since_hours: int = 24 * 7) -> Dict[str, str]:
        """job_id -> the questionnaire question its latest attempt stopped at."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT a.job_id, a.status, a.detail FROM applications a
                       WHERE a.id = (SELECT MAX(b.id) FROM applications b WHERE b.job_id = a.job_id)
                         AND a.status IN (?, ?) AND a.at >= ?""",
                    (ApplyStatus.ABSTAINED, ApplyStatus.CHATBOT_TIMEOUT, cutoff),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("failed to list applications stopped at a question")
            raise
        stopped: Dict[str, str] = {}
        for row in rows:
            detail = (row["detail"] or "").strip()
            if row["status"] == ApplyStatus.CHATBOT_TIMEOUT:
                found = _STALLED_QUESTION.search(detail)
                detail = found.group(1).strip() if found else ""
            if detail:
                stopped[row["job_id"]] = detail
        return stopped

    def open_per_company(self, days: int = OPEN_APPLICATION_DAYS) -> Dict[str, int]:
        """Open applications per company_key(): sent in the last `days` days, every bot counted.

        Seeds the per-company cap so a second morning, or a second bot, does
        not add a third application at an employer the first already reached.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(days, 1))).isoformat()
        placeholders = ", ".join("?" for _ in OPEN_STATUSES)
        try:
            with self._lock:
                rows = self._connection.execute(
                    """SELECT company, COUNT(DISTINCT job_id) AS count FROM applications
                       WHERE status IN (%s) AND at >= ? GROUP BY company""" % placeholders,
                    (*OPEN_STATUSES, cutoff),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("failed to count open applications per company")
            raise
        counts: Dict[str, int] = {}
        for row in rows:
            key = company_key(row["company"])
            if key:
                counts[key] = counts.get(key, 0) + int(row["count"])
        return counts

    def recent_applications(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT * FROM applications ORDER BY at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            logger.exception("failed to list recent applications")
            raise

    def applications_between(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Every attempt with start <= at < end (UTC ISO strings), oldest first."""
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT * FROM applications WHERE at >= ? AND at < ? ORDER BY at, id",
                    (start, end),
                ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error:
            logger.exception("failed to list applications between %s and %s", start, end)
            raise

    def gaps_between(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Jobs scored in [start, end) with what each asked that the profile lacks."""
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT job_id, title, company, score, gaps_json FROM jobs_seen "
                    "WHERE last_seen >= ? AND last_seen < ? AND gaps_json IS NOT NULL "
                    "ORDER BY score DESC",
                    (start, end),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("failed to list gaps between %s and %s", start, end)
            raise
        jobs = []
        for row in rows:
            record = dict(row)
            try:
                record["gaps"] = [g for g in json.loads(record.pop("gaps_json")) if isinstance(g, str)]
            except (TypeError, ValueError):
                continue
            jobs.append(record)
        return jobs

    def runs_between(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Runs that started in [start, end), with summary_json decoded as `summary`."""
        try:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT * FROM runs WHERE started_at >= ? AND started_at < ? ORDER BY started_at, id",
                    (start, end),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("failed to list runs between %s and %s", start, end)
            raise
        runs = []
        for row in rows:
            record = dict(row)
            try:
                record["summary"] = json.loads(record.get("summary_json") or "{}")
            except ValueError:
                record["summary"] = {}
            runs.append(record)
        return runs

    def get_answer(
        self, question_text: str, profile_fingerprint: Optional[str] = None
    ) -> Optional[Answer]:
        question_norm = _normalise_question(question_text)
        try:
            with self._lock, self._connection:
                row = self._connection.execute(
                    """SELECT answer, grounded_in, confidence, profile_fingerprint
                       FROM answers WHERE question_norm = ?""",
                    (question_norm,),
                ).fetchone()
                if row is None:
                    return None
                if (
                    profile_fingerprint is not None
                    and row["profile_fingerprint"] != profile_fingerprint
                ):
                    # Learned under facts that have since changed (a new city,
                    # a new notice period): keeping the row risks it coming
                    # back as the cached answer once a caller passes no
                    # fingerprint. Drop it; the next ask learns afresh.
                    self._connection.execute(
                        "DELETE FROM answers WHERE question_norm = ?", (question_norm,)
                    )
                    return None
                self._connection.execute(
                    "UPDATE answers SET times_used = times_used + 1 WHERE question_norm = ?",
                    (question_norm,),
                )
            return Answer(
                text=row["answer"],
                grounded_in=row["grounded_in"],
                source=AnswerSource.CACHE,
                confidence=float(row["confidence"]),
            )
        except sqlite3.Error:
            logger.exception("failed to get cached answer")
            raise

    def purge_stale_answers(self, profile_fingerprint: str) -> int:
        """Delete every learned answer made under a different profile fingerprint.

        Called when a run starts with changed facts, so a contradiction fixed in
        profile.yaml or answers.txt cannot keep being sent from the cache.
        Returns how many rows went.
        """
        if not profile_fingerprint:
            return 0
        try:
            with self._lock, self._connection:
                # A row saved with the facts it was learned under is judged by them; one
                # saved without (older rows, direct callers) by its profile_fingerprint.
                cursor = self._connection.execute(
                    """DELETE FROM answers
                       WHERE COALESCE(facts_fingerprint, profile_fingerprint) IS NULL
                          OR COALESCE(facts_fingerprint, profile_fingerprint) != ?""",
                    (profile_fingerprint,),
                )
                return int(cursor.rowcount or 0)
        except sqlite3.Error:
            logger.exception("failed to purge stale cached answers")
            raise

    def save_answer(
        self,
        question_text: str,
        answer: Answer,
        field_type: str = "text",
        profile_fingerprint: Optional[str] = None,
        facts_fingerprint: Optional[str] = None,
    ) -> None:
        """Cache an answer under `profile_fingerprint` (the lookup key); `facts_fingerprint` is
        the facts it was learned under, which purge_stale_answers compares when given."""
        question_norm = _normalise_question(question_text)
        saved_at = _now()
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    """INSERT INTO answers(
                           question_norm, question_text, answer, field_type,
                           grounded_in, source, confidence, created_at,
                           updated_at, profile_fingerprint, facts_fingerprint
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(question_norm) DO UPDATE SET
                           question_text = excluded.question_text,
                           answer = excluded.answer,
                           field_type = excluded.field_type,
                           grounded_in = excluded.grounded_in,
                           source = excluded.source,
                           confidence = excluded.confidence,
                           updated_at = excluded.updated_at,
                           profile_fingerprint = excluded.profile_fingerprint,
                           facts_fingerprint = excluded.facts_fingerprint""",
                    (
                        question_norm, question_text, answer.text, field_type,
                        answer.grounded_in, answer.source, answer.confidence,
                        saved_at, saved_at, profile_fingerprint, facts_fingerprint,
                    ),
                )
        except sqlite3.Error:
            logger.exception("failed to save cached answer")
            raise

    def start_run(self) -> int:
        try:
            with self._lock, self._connection:
                cursor = self._connection.execute(
                    "INSERT INTO runs(started_at) VALUES (?)", (_now(),)
                )
                run_id = cursor.lastrowid
            if run_id is None:
                raise sqlite3.DatabaseError("run insert did not return an id")
            return run_id
        except sqlite3.Error:
            logger.exception("failed to start run")
            raise

    def progress_run(self, run_id: int, summary_dict: Dict[str, Any]) -> None:
        """Publish a replacement snapshot; only finish_run writes the final counters."""
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE runs SET summary_json = ? WHERE id = ? AND finished_at IS NULL",
                (json.dumps(summary_dict, sort_keys=True), run_id),
            )

    def finish_run(self, run_id: int, summary: Dict[str, Any]) -> None:
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    """UPDATE runs SET finished_at = ?, collected = ?, ranked = ?,
                           attempted = ?, applied = ?, summary_json = ? WHERE id = ?""",
                    (
                        _now(), summary.get("collected", 0), summary.get("ranked", 0),
                        summary.get("attempted", 0), summary.get("applied", 0),
                        json.dumps(summary, sort_keys=True), run_id,
                    ),
                )
        except sqlite3.Error:
            logger.exception("failed to finish run %s", run_id)
            raise

    def export_csv(self, path: str) -> None:
        export_path = os.path.abspath(path)
        database_path = os.path.abspath(self._db_path)
        overwrites_database = self._db_path != ":memory:" and (
            export_path == database_path
            or (
                os.path.exists(export_path)
                and os.path.exists(database_path)
                and os.path.samefile(export_path, database_path)
            )
        )
        if overwrites_database:
            raise LedgerExportError("CSV export path is the ledger database")
        try:
            with self._lock:
                cursor = self._connection.execute(
                    "SELECT * FROM applications ORDER BY id ASC"
                )
                rows = cursor.fetchall()
                fieldnames = [column[0] for column in cursor.description]
        except sqlite3.Error:
            logger.exception("failed to read applications for CSV export")
            raise
        parent = os.path.dirname(export_path)
        os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(dict(row) for row in rows)

    def close(self) -> None:
        try:
            with self._lock:
                self._connection.close()
        except sqlite3.Error:
            logger.exception("failed to close ledger database")
            raise

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.close()


def open_ledger(settings: Settings) -> Ledger:
    return Ledger(settings.db_path)
