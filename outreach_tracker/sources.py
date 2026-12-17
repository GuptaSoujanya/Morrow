"""Read the local application ledger for the manual outreach workbook."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from common.company_outreach import hiring_contacts
from common.company_store import company_key
from common.config import load_settings
from common.models import ApplyStatus

from .workbook import TrackerRow

_FOLLOW_UP: Final = "Follow-up suggested"
_REVIEW: Final = "Review needed"
_NO_DIAGNOSIS: Final = "No diagnosis"
_OUTCOMES: Final = {
    ApplyStatus.APPLIED: ("Submitted", _FOLLOW_UP),
    ApplyStatus.APPLIED_PLATFORM: ("Submitted", _FOLLOW_UP),
    ApplyStatus.APPLIED_EXTERNAL: ("Submitted", _FOLLOW_UP),
    ApplyStatus.ALREADY_APPLIED: ("Already applied (prior attempt)", _NO_DIAGNOSIS),
    ApplyStatus.EXTERNAL_SKIPPED: ("Company site skipped", _NO_DIAGNOSIS),
    ApplyStatus.EXTERNAL_MANUAL: ("Manual action needed", _REVIEW),
    ApplyStatus.ABSTAINED: ("Abstained", _REVIEW),
    ApplyStatus.NO_APPLY_BUTTON: ("No apply button", _REVIEW),
    ApplyStatus.QUOTA_EXPIRED: ("Quota expired", _REVIEW),
    ApplyStatus.SESSION_EXPIRED: ("Session expired", _REVIEW),
    ApplyStatus.CHATBOT_TIMEOUT: ("Chatbot timed out", _REVIEW),
    ApplyStatus.NAUKRI_REFUSED: ("Naukri refused", _REVIEW),
    ApplyStatus.OWN_COMPANY: ("Skipped: own company", _NO_DIAGNOSIS),
    ApplyStatus.ERROR: ("Attempt error", _REVIEW),
}
_BOARDS: Final = {
    "naukri": "Naukri",
    "hirist": "Hirist",
    "instahyre": "Instahyre",
    "cutshort": "Cutshort",
    "wellfound": "Wellfound",
    "linkedin": "LinkedIn",
}
_BOARD_DOMAINS: Final = {
    "naukri.com": "naukri",
    "hirist.com": "hirist",
    "hirist.tech": "hirist",
    "instahyre.com": "instahyre",
    "cutshort.io": "cutshort",
    "wellfound.com": "wellfound",
    "linkedin.com": "linkedin",
}


def _outcome(status: str, detail: str) -> tuple[str, str]:
    label, suggestion = _OUTCOMES.get(status, ("Unknown attempt status", _REVIEW))
    if suggestion != _FOLLOW_UP and any(
        marker in detail.casefold()
        for marker in ("submit was clicked", "browser agent did not report")
    ):
        return "Submission unconfirmed", _REVIEW
    return label, suggestion


def _board_from_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        return ""
    if parsed.scheme not in ("https", "http"):
        return ""
    return next(
        (board for domain, board in _BOARD_DOMAINS.items()
         if host == domain or host.endswith("." + domain)),
        "",
    )


def _platform(attempt: sqlite3.Row, job_url: str) -> str:
    """Prefer explicit submission channels over the posting's original source."""
    status = attempt["status"]
    if status == ApplyStatus.APPLIED_EXTERNAL:
        return "Company site"
    if status in (ApplyStatus.APPLIED, ApplyStatus.NAUKRI_REFUSED):
        return "Naukri"

    source = (attempt["source"] or "").partition(":")[0].strip().casefold()
    job_id = (attempt["job_id"] or "").strip()
    prefix = job_id.partition(":")[0].casefold() if ":" in job_id else ""
    if source in {"search", "recommended", "nvite"}:
        source = "naukri"
    candidates = {source, prefix, _board_from_url(job_id), _board_from_url(job_url)}
    known_boards = candidates.intersection(_BOARDS)
    if len(known_boards) == 1:
        return _BOARDS[next(iter(known_boards))]
    if status == ApplyStatus.APPLIED_PLATFORM:
        return "Job board"
    if not known_boards:
        return {"yc": "Y Combinator", "hn": "Hacker News"}.get(source, "")
    return ""


def _contacts(connection: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """Read saved research only, ignoring companies without usable email evidence."""
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'company_research'"
    ).fetchone():
        return {}

    contacts: dict[str, tuple[str, str]] = {}
    for key, payload in connection.execute("SELECT company_id, data_json FROM company_research"):
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            continue
        fields = data.get("fields") if isinstance(data, dict) else None
        emails = fields.get("email") if isinstance(fields, dict) else None
        if not isinstance(emails, list):
            continue
        entries = [
            entry for entry in emails
            if isinstance(entry, dict)
            and entry.get("source_checked") is True
            and isinstance(entry.get("source"), str)
        ]
        verified = hiring_contacts({"fields": {"email": entries}})
        if verified:
            contact = verified[0]
            contacts[key] = (contact["value"], contact["source"].strip())
    return contacts


def _attempt_date(stamp: str) -> date:
    """Use the same local calendar day as the dashboard and diagnose funnel."""
    try:
        return datetime.fromisoformat(stamp).astimezone().date()
    except (TypeError, ValueError, OverflowError) as exc:
        raise sqlite3.DataError("Invalid application timestamp in the ledger") from exc


def load_tracker_rows(*, day: date | None = None, db_path: Path | None = None) -> list[TrackerRow]:
    """Read ledger attempts with offline outreach suggestions, optionally for one local day."""
    path = Path(load_settings().db_path) if db_path is None else db_path
    path.stat()  # Report a missing ledger as FileNotFoundError, not a SQLite open error.
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection:
        connection.row_factory = sqlite3.Row
        attempts = connection.execute(
            """
            SELECT a.id, a.job_id, a.at, a.status, a.detail, j.source,
                   COALESCE(NULLIF(TRIM(a.company), ''), j.company, '') AS company,
                   COALESCE(NULLIF(TRIM(a.title), ''), j.title, '') AS role,
                   COALESCE(NULLIF(TRIM(a.url), ''), j.url, '') AS job_url,
                   CASE WHEN typeof(j.score) IN ('integer', 'real') AND j.score BETWEEN 0 AND 100
                        THEN j.score END AS match_score
            FROM applications AS a
            LEFT JOIN jobs_seen AS j ON a.job_id = j.job_id
            ORDER BY a.id
            """
        )
        selected: list[tuple[sqlite3.Row, date]] = []
        for attempt in attempts:
            local_day = _attempt_date(attempt["at"])
            if day is None or local_day == day:
                selected.append((attempt, local_day))
        contacts = _contacts(connection) if selected else {}

    rows: list[TrackerRow] = []
    for attempt, local_day in selected:
        company = " ".join(attempt["company"].split())
        role = " ".join(attempt["role"].split())
        job_url = attempt["job_url"].strip()
        platform = _platform(attempt, job_url)
        status, suggestion = _outcome(attempt["status"], attempt["detail"] or "")
        email, source = contacts.get(company_key(company), ("", ""))
        draft = ""
        if suggestion == _FOLLOW_UP and company and role:
            via = " through your careers site" if platform == "Company site" else ""
            if platform in _BOARDS.values():
                via = f" via {platform}"
            draft = (
                f"Hi, I applied for the {role} role at {company}{via} and wanted to follow up. "
                "I'd be happy to share more about my background. Thanks for your time!"
            )
        rows.append(TrackerRow(
            key=f"attempt-{attempt['id']}",
            date=local_day,
            company=company,
            role=role,
            platform=platform,
            job_url=job_url,
            contact_email=email,
            email_source=source,
            application_status=status,
            diagnose_status=suggestion,
            linkedin_draft=draft,
            job_id=attempt["job_id"] or "",
            # Writers store the posting URL; browser URLs in detail can be receipts or inboxes.
            apply_url=job_url,
            match_score=attempt["match_score"],
        ))
    return rows
