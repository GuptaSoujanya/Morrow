"""Identity and receipt rules for new Cutshort applications, not questionnaires."""

import re
from typing import Final
from urllib.parse import ParseResult, parse_qs, urlparse

from common.models import JobPosting
from cutshort_bot.board import BOARD

# Search only the selected panel's status elements, never its chat or forms.
PROOF_IN_PANEL: Final = r"""
const excluded = 'header, nav, footer, form, [role="dialog"], [role="tablist"], '
  + '[role="log"], [data-message-id], [contenteditable]';
const lines = [...panel.querySelectorAll('[role="status"], [role="alert"]')]
  .filter(el => visible(el) && !el.closest(excluded) && !el.querySelector(excluded + ', [role="status"], [role="alert"]'))
  .map(el => (el.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
return [...new Set(lines)];
"""

_RECEIPT: Final = re.compile(
    r"(?:your )?application (?:(?:has been|was) )?(?:successfully )?(?:submitted|sent|received)"
    r"(?: successfully)?[.!]?"
)


def cutshort_url(url: str) -> ParseResult:
    try:
        parsed = urlparse(url) if not re.search(r"[\x00-\x20\x7f\\]", url) else urlparse("")
    except ValueError:
        return urlparse("")
    if parsed.scheme == "https" and parsed.netloc.lower() in (
        "cutshort.io", "www.cutshort.io", "cutshort.io:443", "www.cutshort.io:443",
    ):
        return parsed
    return urlparse("")


def signed_in_job_id(url: str) -> str:
    parsed = cutshort_url(url)
    values = parse_qs(parsed.query, keep_blank_values=True).get("jobid", [])
    return values[0] if parsed.path.rstrip("/") == "/profile/all-jobs" and len(values) == 1 else ""


def public_job_id(url: str) -> str:
    path = cutshort_url(url).path.rstrip("/")
    if not re.fullmatch(BOARD.job_link, "https://cutshort.io" + path):
        return ""
    found = re.search(BOARD.job_id, path)
    return f"cutshort:{found[1]}" if found else ""


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def matches_job(context: dict[str, list[str]], job: JobPosting) -> bool:
    """Require one unambiguous title, employer and public job link in the panel."""
    title, company = _norm(job.title), _norm(job.company)
    jobs = context.get("jobs", [])
    return bool(title and company and len(jobs) == 1 and public_job_id(jobs[0]) == job.job_id
                and {_norm(text) for text in context.get("titles", [])} == {title}
                and {_norm(text) for text in context.get("companies", [])} == {company})


def confirms_submission(lines: list[str]) -> bool:
    """Do not select the convenient positive from conflicting status lines."""
    statuses = {_norm(line) for line in lines if line.strip()}
    return len(statuses) == 1 and bool(_RECEIPT.fullmatch(next(iter(statuses))))
