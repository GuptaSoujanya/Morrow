"""The loop every job board bot other than Naukri runs.

Each board is a Board record: its search pages, what its job links look like,
and the words on its Apply and Applied controls. The loop collects job cards
from the search pages, ranks them with the same scoring as Naukri, opens each
chosen job, clicks Apply, answers any form with the company-site filler, and
counts the application only when the board shows the job as applied after a
reload. A board page the script cannot finish goes to the browser agent when
it is on, and otherwise to user/inputs/company_sites.md for a person.

Each board is its own bot (hirist_bot, instahyre_bot, cutshort_bot,
wellfound_bot) with its Board in <name>_bot/board.py; this module is the loop
they share, and can still run several boards at once:

    python3 -m hirist_bot --limit 10 [--dry-run]
    python3 -m hirist_bot.update_profile                       # refresh the profile, apply nowhere
    python3 -m sites_bot.platforms --site all --profile-only   # every board in one run
"""

import argparse
import importlib
import logging
import re
import sys
import time
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote_plus, urljoin, urlparse

from selenium.common.exceptions import InvalidSessionIdException, TimeoutException, WebDriverException
from urllib3.exceptions import HTTPError as TransportError

from . import browser_agent, profile_agent
from . import external as ext
from .board import Board
from common import guardrails, llm, memory, profile_plan
from common.browser import BrowserError, human_pause, safe_get
from common.models import ApplyResult, ApplyStatus, JobPosting, Profile, RunSummary, Settings
from cutshort_bot.board import BOARD as CUTSHORT
from hirist_bot.board import BOARD as HIRIST
from instahyre_bot.board import BOARD as INSTAHYRE
from wellfound_bot.board import BOARD as WELLFOUND

logger = logging.getLogger(__name__)

DRY_RUN = "dry_run"
PAGE_WAIT_S = 4.0
#: How long a reloaded job page gets to show its Applied marker after a submit.
VERIFY_WAIT_S = 20.0
AFTER_CLICK_WAIT_S = 15.0
POLL_S = 0.5
MAX_FORM_PAGES = 6
SUBMIT_SETTLE_S = 6.0
#: A Chrome that closes mid-run (quit by hand, or gone under the browser agent) is
#: reopened this many times before the run stops.
MAX_BROWSER_RESTARTS = 2
#: Applications that went through without the board showing Applied, before the
#: board is left alone: the bot can no longer tell what its clicks are doing.
UNCONFIRMED_BEFORE_STOP = 2
#: Job pages that show no controls at all, in a row: a board throttling the bot
#: serves empty pages. After the first few the bot pauses; after more it stops.
BLANK_PAGES_BEFORE_PAUSE = 3
BLANK_PAGE_COOLOFF_S = 60
BLANK_PAGES_BEFORE_STOP = 8
#: The browser stopped answering: Chrome closed, chromedriver died, or a new one
#: could not start. urllib3's errors reach us untranslated once chromedriver is gone.
BROWSER_GONE = (WebDriverException, BrowserError, TransportError, ConnectionError, TimeoutError)


class CandidateCollectionSessionLost(BrowserError):
    pass


def _page_stalled(result: ApplyResult) -> bool:
    """The board served nothing usable for this job: an empty page, or none at all."""
    detail = result.detail.casefold()
    if result.status == ApplyStatus.NO_APPLY_BUTTON:
        return detail.endswith("(controls: )")
    return result.status == ApplyStatus.ERROR and "could not open the job page" in detail


def _reason(exc: BaseException) -> str:
    return str(exc).strip().split("\n")[0] or type(exc).__name__


def attempt_board(board: Board, run: Callable[[], RunSummary],
                  restart: Callable[[], Optional[Any]]) -> Optional[RunSummary]:
    """Run one board; when the browser stops answering, reopen it and try the board once more."""
    for attempt in (1, 2):
        try:
            return run()
        except CandidateCollectionSessionLost:
            logger.error("%s: candidate collection failed because the browser session was lost. "
                         "Retry with a fresh browser session.", board.label)
            return None
        except BROWSER_GONE as exc:
            if attempt == 1 and restart() is not None:
                logger.warning("%s: the browser stopped answering (%s). It was reopened and %s is tried once more; "
                               "applications already sent are in the ledger and are not repeated.",
                               board.label, _reason(exc), board.label)
                continue
            logger.error("%s: the browser stopped answering (%s); moving on.", board.label, _reason(exc))
    return None


# Each board lives in its own package (<name>_bot/board.py); this is the list the loop knows.
BOARDS = {board.name: board for board in (HIRIST, INSTAHYRE, CUTSHORT, WELLFOUND)}


def board_job_id(board: Board, url: str) -> str:
    found = re.search(board.job_id, url.split("?")[0].split("#")[0])
    return "%s:%s" % (board.name, found.group(1) if found else url)


_CITY_ALIASES = {"gurugram": "gurgaon", "bengaluru": "bangalore", "delhi ncr": "delhi", "new delhi": "delhi",
                 "ncr": "delhi", "bombay": "mumbai"}


def city_slug(city: str) -> str:
    plain = re.sub(r"\(.*?\)", " ", city).strip().lower()
    plain = _CITY_ALIASES.get(re.sub(r"\s+", " ", plain), plain)
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


def search_url(board: Board, keyword: str, page: int = 1, city: str = "") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", keyword.lower()).strip("-")
    if city and board.search_in_city:
        return board.search_in_city.format(slug=slug, query=quote_plus(keyword), city=city_slug(city), page=page)
    template = board.search_page if page > 1 and board.search_page else board.search
    return template.format(slug=slug, query=quote_plus(keyword), page=page)


# ---------------------------------------------------------------------------
# Reading job cards
# ---------------------------------------------------------------------------

# Each job link climbs to the largest ancestor that still holds only that one
# job, which is the card on every board seen so far, and returns its lines.
_CARDS_SCRIPT = r"""
const pattern = new RegExp(arguments[0]);
const key = h => h.split('#')[0].split('?')[0];
const jobsIn = el => new Set([...el.querySelectorAll('a[href]')].map(x => key(x.href)).filter(h => pattern.test(h))).size;
const lines = el => (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
const out = new Map();
for (const a of document.querySelectorAll('a[href]')) {
  const href = key(a.href);
  if (!pattern.test(href) || out.has(href)) continue;
  let card = a;
  while (card.parentElement && card.parentElement !== document.body && jobsIn(card.parentElement) <= 1) {
    card = card.parentElement;
    if (lines(card).length >= 25) break;
  }
  out.set(href, {href: href, heading: (a.innerText || '').trim().split('\n')[0], lines: lines(card).slice(0, 30)});
}
return [...out.values()];
"""

_EXPERIENCE = re.compile(r"^\d+(?:\.\d+)?\s*(?:-|to)\s*\d+(?:\.\d+)?\s*(?:yrs?|years?)$|^\d+\+?\s*(?:yrs?|years?)$", re.I)
_POSTED = re.compile(r"^(?:posted(?:\s+on)?:?\s*)(.+)$|^(\d+\+?\s*(?:days?|weeks?|months?|hours?)\s+ago|today|just now|yesterday)$", re.I)
_COMPANY_LINE = re.compile(r"^at (.+)$", re.I)
_SALARY = re.compile(r'(?:\b(?:lpa|lakhs?|lacs?|salary|not disclosed)\b|[₹$€£])', re.I)
_ROLE_PREFIX = re.compile(r'\b(?:engineers?|developers?|scientists?|analysts?|architects?|consultants?|'
                          r'managers?|specialists?|programmers?|lead|head|director|intern)\b', re.I)
_NOISE = re.compile(
    r"^(?:\d+(?:\.\d+)?|\+\d+ more|\+\d+|[\d,]+\+?\s*reviews?|view job.*|apply(?: now| to this job)?|save|share"
    r"|founded in \d{4}|posted by .+|[₹$€£][\d.,]+[lk]?\s*-\s*[₹$€£][\d.,]+[lk]?(?:\s*/\s*yr)?"
    r"|[\d,]+\s*-\s*[\d,]+ employees|[\d,]+\+? employees|promoted|featured|new|be an early applicant)$",
    re.I,
)


def _posted_days(label: str) -> Optional[float]:
    """Naukri-style "3 days ago", or a date such as "7 Oct 2026" (Cutshort)."""
    from naukri_bot.sources import parse_posted_days

    days = parse_posted_days(label)
    if days is not None or not label:
        return days
    for layout in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            posted = datetime.strptime(label.strip(), layout).date()
        except ValueError:
            continue
        return float(max(0, (date.today() - posted).days))
    return None


def card_to_job(board: Board, href: str, heading: str, lines: List[str]) -> Optional[JobPosting]:
    # Cutshort puts "Bengaluru · 5 - 8 years · ₹2L - ₹15L / yr · Posted 7 Oct 2026" on one line.
    lines = [part.strip() for line in lines if line for part in line.split(" · ") if part.strip()]
    heading = (heading or (lines[0] if lines else "")).strip()
    if not heading:
        return None
    company, title = "", heading
    if board.company_first and " - " in heading:
        prefix, remainder = [part.strip() for part in heading.split(" - ", 1)]
        # Hirist also uses "Data Scientist - AI/ML Solutions" as a complete
        # job title. It is not a company called Data Scientist.
        if board.name != 'hirist' or not _ROLE_PREFIX.search(prefix):
            company, title = prefix, remainder
    experience = posted = location = ""
    tags = []  # type: List[str]
    blurbs = []  # type: List[str]
    for line in lines:
        if line == heading or line in (title, company):
            continue
        company_match = _COMPANY_LINE.match(line)
        if not company and company_match:
            company = company_match.group(1).strip()
            continue
        posted_match = None if line.casefold().startswith("posted by") else _POSTED.match(line)
        if not experience and _EXPERIENCE.match(line):
            experience = line
        elif not posted and posted_match:
            posted = (posted_match.group(1) or posted_match.group(2) or "").strip()
        elif _NOISE.match(line) or _SALARY.search(line):
            continue
        elif len(line) >= 60:
            blurbs.append(line)
        elif not location:
            location = line
        else:
            tags.append(line)
    return JobPosting(
        job_id=board_job_id(board, href),
        url=href,
        title=title,
        company=company,
        location=location,
        experience=experience,
        description=" ".join(blurbs),
        tags=tags[:15],
        posted_label=posted,
        posted_days_ago=_posted_days(posted),
        source="%s:%s" % (board.name, "cards"),
    )


def read_cards(driver: Any, board: Board) -> List[JobPosting]:
    try:
        raw = driver.execute_script(_CARDS_SCRIPT, board.job_link) or []
        if board.cards_script:
            seen = {item.get("href") for item in raw}
            raw += [item for item in (driver.execute_script(board.cards_script) or []) if item.get("href") not in seen]
    except InvalidSessionIdException:
        raise
    except WebDriverException as exc:
        logger.warning("%s: could not read the job cards: %s", board.label, str(exc).split("\n")[0])
        return []
    jobs = []
    for item in raw:
        job = card_to_job(board, item.get("href", ""), item.get("heading", ""), item.get("lines") or [])
        if job is not None:
            jobs.append(job)
    return jobs


def collect(driver: Any, board: Board, keywords: List[str], limit: int, pages: int = 1,
            locations: Sequence[str] = ()) -> List[JobPosting]:
    """Mix the board's feed and keyword results without paging a full pool."""
    from collections.abc import Iterable
    from common.discovery import CandidateMix

    mix = CandidateMix(limit)
    depth = max(pages, 1) if board.search_page else 1

    def visit(urls: Iterable[str], source: str) -> None:
        number = 0
        for number, url in enumerate(urls, 1):
            if not safe_get(driver, url, raise_on_session_loss=True):
                logger.info("%s: could not open %s", board.label, url)
                return
            time.sleep(PAGE_WAIT_S)
            if not _take(driver, board, mix.add, source, number) or mix.full:
                return
        while number and board.next_script and number < pages:
            if not _click_next(driver, board):
                return
            number += 1
            time.sleep(PAGE_WAIT_S)
            if not _take(driver, board, mix.add, source, number) or mix.full:
                return

    for keyword in mix.groups(keywords if board.search else []):
        if keyword is None:
            for url in board.feeds:
                if mix.full:
                    break
                visit((url,), "feed")
            continue
        visit((search_url(board, keyword, n) for n in range(1, depth + 1)), "search:%s" % keyword)
        for city in locations if board.search_in_city else ():
            if mix.full:
                break
            visit((search_url(board, keyword, n, city) for n in range(1, depth + 1)),
                  "search:%s in %s" % (keyword, city))
    return mix.results()


def _take(driver: Any, board: Board, add: Callable[[JobPosting], bool], source: str, number: int) -> int:
    _scroll(driver)
    jobs = read_cards(driver, board)
    fresh = sum(add(replace(job, source="%s:%s" % (board.name, source))) for job in jobs)
    shown = source if number == 1 else "%s page %d" % (source, number)
    logger.info("%s: %s gave %d jobs (%d new)", board.label, shown, len(jobs), fresh)
    return fresh


def _click_next(driver: Any, board: Board) -> bool:
    try:
        return bool(driver.execute_script(board.next_script))
    except InvalidSessionIdException:
        raise
    except WebDriverException as exc:
        logger.warning("%s: could not turn the page: %s", board.label, str(exc).split("\n")[0])
        return False


def _scroll(driver: Any, rounds: int = 6) -> None:
    """Scroll to the bottom until the page stops growing, so a feed that loads on scroll is read whole."""
    last = None
    for _ in range(rounds):
        try:
            height = driver.execute_script("window.scrollBy(0, document.body.scrollHeight); return document.body.scrollHeight")
        except InvalidSessionIdException:
            raise
        except WebDriverException:
            return
        time.sleep(1.0)
        if height == last:
            return
        last = height


# ---------------------------------------------------------------------------
# One job
# ---------------------------------------------------------------------------


def _controls(driver: Any, pattern: str) -> List[Any]:
    wanted = re.compile(pattern, re.I)
    return [control for control in ext._visible_controls(driver) if wanted.search(ext._control_text(control))]


# Shown controls outside the site's navigation, enabled or not. Wellfound and
# Hirist keep an "Applied" tab in the top bar of every page, which read as
# "already applied" for every job; Instahyre's "Application sent!" is disabled.
_MARKERS_SCRIPT = r"""
const out = [];
for (const el of document.querySelectorAll("button, a, [role='button'], [type='submit']")) {
  const box = el.getBoundingClientRect();
  if (!box.width || !box.height) continue;
  if (el.closest("nav, header, footer, [role='navigation'], [role='banner']")) continue;
  out.push((el.innerText || el.value || el.getAttribute('aria-label') || '').trim());
}
return out;
"""


def shows_applied(driver: Any, board: Board) -> bool:
    if board.name == "cutshort":
        from cutshort_bot.questionnaires import application_conversation
        if application_conversation(driver):
            return True
    try:
        texts = driver.execute_script(_MARKERS_SCRIPT) or []
    except WebDriverException:
        return False
    wanted = re.compile(board.applied, re.I)
    # Wellfound writes "✓ Applied": a tick, an icon or a bullet around the word is still the word.
    return any(wanted.search(re.sub(r"^[^\w]+|[^\w.]+$", "", " ".join(str(text).split()))) for text in texts)


def signed_out(driver: Any, board: Board) -> bool:
    return bool(_controls(driver, board.signed_out))


def still_signed_out(driver: Any, board: Board, url: str) -> bool:
    """True when `url`, already open, shows the board's sign-in control and does again after one more load.

    A new browser can get a board's signed-out landing page on its first visit while the saved session is
    restored behind it: Hirist answers that visit with its home page and a Login button, and serves the
    signed-in job feed from the same address on the next.
    """
    if not signed_out(driver, board):
        return False
    if not safe_get(driver, url):
        return True
    time.sleep(PAGE_WAIT_S)
    return signed_out(driver, board)


def sign_in_hint(settings: Settings, board: Board) -> str:
    """Where to sign in to the browser profile this run used: the board's own lane, or the main profile."""
    if Path(settings.browser_profile_dir or "").name == board.name:
        return ("Sign in under Connections in the dashboard, on 'Parallel lane · %s' or on the Main browser; a "
                "Main-browser sign-in reaches this site's browser at the next run that starts while the Main browser "
                "is closed" % board.label)
    return "Sign in once with: scripts/google_login.py %s" % board.home


def _page_text(driver: Any) -> str:
    try:
        return driver.execute_script("return document.body ? document.body.innerText : ''") or ""
    except WebDriverException:
        return ""


def browser_alive(driver: Any) -> bool:
    try:
        return bool(driver.window_handles)
    except WebDriverException:
        return False


def _host(url: str) -> str:
    return (urlparse(url).netloc or "").lower().replace("www.", "")


def _names_from_page(driver: Any, board: Board, job: JobPosting) -> None:
    """Take the title and company from the job page's <title>, which is cleaner than the card's heading."""
    if not board.page_title:
        return
    try:
        found = re.match(board.page_title, (driver.title or "").strip())
    except WebDriverException:
        return
    if found:
        company = found.group("company").strip()
        title = found.group("title").strip()
        if company and title.casefold().startswith(company.casefold() + " - "):
            title = title[len(company) + 3:].strip()
        job.title = title or job.title
        job.company = company or job.company


def _result(job: JobPosting, status: str, detail: str, filled: int = 0, missing: int = 0) -> ApplyResult:
    return ApplyResult(
        job_id=job.job_id, url=job.url, status=status, detail=detail[:500], quota_consumed=False,
        questions_answered=filled, questions_abstained=missing,
    )


def _on_board(board: Board, url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    home = _host(board.home)
    domains = (home, "hirist.tech") if board.name == "hirist" else (home,)
    return parsed.scheme in ("http", "https") and any(
        host == domain or host.endswith("." + domain) for domain in domains
    )


def _on_board_control(board: Board, url: str, control: Any) -> bool:
    href = control.get_attribute("href")
    return not href or _on_board(board, urljoin(url, href))


def _field_labels(driver: Any) -> set:
    return {item.question or item.name for item in ext.application_fields(ext.discover_fields(driver))}


def _wait_after_click(
    driver: Any, board: Board, handles: List[str], timeout_s: float, before: set, *, native_only: bool = False,
) -> str:
    """What the Apply click led to: 'applied', 'site' (left the board), 'form', or '' (nothing seen)."""
    deadline = time.monotonic() + timeout_s
    home = _host(board.home)
    if board.name == "cutshort":
        from cutshort_bot.questionnaires import thread_id
    while time.monotonic() < deadline:
        new = [handle for handle in driver.window_handles if handle not in handles]
        if new:
            driver.switch_to.window(new[-1])
        url = ext._current_url(driver)
        on_board = _on_board(board, url) if native_only else home in _host(url)
        if url and not on_board and "about:blank" not in url:
            return "site"
        if board.name == "cutshort" and thread_id(url):
            return "applied"
        if shows_applied(driver, board) or (board.applied_url and re.search(board.applied_url, url or "")):
            return "applied"
        if _field_labels(driver) - before:
            return "form"
        time.sleep(POLL_S)
    return ""


def application_landed(driver: Any, board: Board) -> bool:
    """The board already took the application: its Applied marker, applied page or a confirmation page is showing."""
    url = ext._current_url(driver) or ""
    if board.applied_url and re.search(board.applied_url, url):
        return True
    return shows_applied(driver, board) or ext._confirmation_url(url)


def answer_form(
    driver: Any, board: Board, job: JobPosting, profile: Profile, engine: Any, settings: Settings,
    resume_pdf: Optional[Path], *, before_cutshort_submit: Optional[Callable[[], None]] = None,
) -> Tuple[bool, List[str], List[str]]:
    """Fill the board's own application form page by page; (submitted, filled, missing).

    Hirist's last "Next" sends the application and lands on its applied page, so a form
    with no Submit button is checked for that before it is reported as needing a person.
    """
    writer = ext.long_answer_writer(settings, engine, job)
    filled = []  # type: List[str]
    fields = []  # type: List[Any]
    for _ in range(MAX_FORM_PAGES):
        if settings.native_board_only and not _on_board(board, ext._current_url(driver)):
            return False, filled, ["the form left the job board"]
        if application_landed(driver, board):
            return True, filled, []
        fields = ext.application_fields(ext.settled_fields(driver))
        outcome = ext.fill_form(driver, fields, profile, engine, resume_pdf, writer, settings)
        filled += outcome.filled
        missing = list(outcome.missing)
        if not missing and outcome.skipped and ext.disabled_step(driver):
            fields = ext.application_fields(ext.settled_fields(driver))
            outcome = ext.fill_form(driver, fields, profile, engine, None, writer, settings, insist=True)
            filled += outcome.filled
            missing = list(outcome.missing)
        if ext.challenge_shown(driver):
            missing.append("captcha (a check only a person may answer)")
        if missing:
            return False, filled, missing
        step = ext.find_next(driver)
        if step is None:
            break
        moved, problem = ext.next_page(driver, step)
        if not moved and problem.startswith("the site reported") and ext.repair_refused(driver, engine, problem):
            moved, problem = ext.next_page(driver, step)
        if not moved:
            return False, filled, ["the form did not move on (%s)" % problem]
    if settings.native_board_only and not _on_board(board, ext._current_url(driver)):
        return False, filled, ["the form left the job board"]
    held = ext.disabled_step(driver)
    if held:
        blank = [item.question or item.name for item in fields if (item.question or item.name) not in filled and not item.value]
        return False, filled, ["the '%s' button stays disabled until every question is answered; still blank: %s"
                               % (held, ", ".join(blank) or "none the bot can see")]
    submit = ext.find_submit(driver)
    if submit is None:
        if application_landed(driver, board):
            return True, filled, []
        return False, filled, ["no Submit button on the form"]
    if board.name == "cutshort":
        if before_cutshort_submit is not None:
            before_cutshort_submit()
        submit.click()
        return True, filled, []
    ext._click(driver, submit)
    refused = _submit_refused(driver, board)
    if refused:
        return False, filled, [refused]
    return True, filled, []


def _submit_refused(driver: Any, board: Board) -> str:
    """Why a clicked Submit sent nothing, or "" when the form went away and the click may have.

    Wellfound turns the click down and keeps its apply box open with the location question
    unanswered. Calling that an application sent blind both mislabels it and spends the run's
    blind-apply guard, so a form still on screen is reported as unfinished instead.
    """
    deadline = time.monotonic() + SUBMIT_SETTLE_S
    while True:
        if application_landed(driver, board):
            return ""
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_S)
    fields = ext.application_fields(ext.settled_fields(driver))
    if not fields:
        return ""
    blank = [item.question or item.name for item in fields if not item.value]
    return "the form is still on screen after the Submit click; %s" % (
        "still blank: " + ", ".join(blank[:6]) if blank else "the site turned the click down")


def _wait_for_controls(driver: Any, pattern: str, timeout_s: float) -> List[Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        found = _controls(driver, pattern)
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(POLL_S)


def _cutshort_verifier() -> Optional[Callable[[Any, JobPosting], bool]]:
    try:
        from cutshort_bot import questionnaires
    except ImportError:
        return None
    verify = getattr(questionnaires, "verify_application", None)
    return verify if callable(verify) else None


def _verified(driver: Any, board: Board, job: JobPosting) -> bool:
    """Reload the job page in the board's tab and look for its Applied marker.

    Boards write the marker late: Wellfound reloaded right after Submit still
    showed the Apply button while the application was already on record. The
    page is given VERIFY_WAIT_S to catch up, then reloaded once more.
    """
    if board.name == "cutshort":
        verify = _cutshort_verifier()
        return verify is not None and verify(driver, job)
    for _ in range(2):
        if not safe_get(driver, job.url):
            return False
        deadline = time.monotonic() + VERIFY_WAIT_S
        while True:
            time.sleep(PAGE_WAIT_S)
            if shows_applied(driver, board):
                return True
            if time.monotonic() >= deadline:
                break
    return _listed_as_application(driver, board, job)


_APPLICATIONS_PAGE = {
    "wellfound": "https://wellfound.com/jobs/applications",
}
LIST_WAIT_S = 30.0


def _listed_as_application(driver: Any, board: Board, job: JobPosting) -> bool:
    """The board's own list of sent applications names this job (Wellfound lists it as Pending minutes before the job page shows Applied)."""
    page = _APPLICATIONS_PAGE.get(board.name)
    title = " ".join((job.title or "").split()).casefold()
    if not page or len(title) < 8 or not safe_get(driver, page):
        return False
    deadline = time.monotonic() + LIST_WAIT_S
    while True:
        time.sleep(PAGE_WAIT_S)
        if title in " ".join(_page_text(driver).split()).casefold():
            return True
        if time.monotonic() >= deadline:
            return False


def apply_to(
    driver: Any,
    board: Board,
    job: JobPosting,
    profile: Profile,
    engine: Any,
    settings: Settings,
    resume_pdf: Optional[Path],
    dry_run: bool,
) -> ApplyResult:
    """Apply to one job on the board; APPLIED_PLATFORM only when the board shows it applied after a reload."""
    from cutshort_bot.receipts import cutshort_url
    from .page_brain import dead_reason
    from .application_brain import blocked
    own = guardrails.guard_job(profile, job)
    if own:
        return _result(job, ApplyStatus.OWN_COMPANY, guardrails.refusal(own))
    prior = blocked(settings, job)
    if prior:
        return _result(job, ApplyStatus.ALREADY_APPLIED if prior == 'confirmed' else ApplyStatus.EXTERNAL_MANUAL,
                       'Application agent: %s. Review the saved attempt before retrying.' % prior)

    cutshort = board.name == "cutshort"
    if cutshort and not dry_run and _cutshort_verifier() is None:
        return _result(job, ApplyStatus.ERROR, "Cutshort application confirmation is unavailable; nothing clicked")
    cutshort_submit = False

    def mark_cutshort_submit() -> None:
        nonlocal cutshort_submit
        cutshort_submit = True

    lost_confirmation = "Submit was clicked but the Cutshort page was lost before confirmation"
    left_board = "Submit was clicked but the page left the board before confirmation"
    home_handle = driver.current_window_handle
    keep = list(driver.window_handles)
    set_context = getattr(engine, "set_job_context", None)
    if callable(set_context):
        set_context(job)
    try:
        if not safe_get(driver, job.url):
            return _result(job, ApplyStatus.ERROR, "could not open the job page")
        time.sleep(PAGE_WAIT_S)
        _names_from_page(driver, board, job)
        from naukri_bot.ranking import excluded_title
        word = excluded_title(job.title, settings)
        if word:
            return _result(job, ApplyStatus.ABSTAINED, "the title %r matches EXCLUDE_TITLES (%s)" % (job.title, word))
        if shows_applied(driver, board):
            return _result(job, ApplyStatus.ALREADY_APPLIED, "%s shows this job as applied" % board.label)
        if signed_out(driver, board):
            return _result(job, ApplyStatus.SESSION_EXPIRED, "%s is signed out" % board.label)
        gone = dead_reason(ext._page_text(driver))
        if gone:
            return _result(job, ApplyStatus.NO_APPLY_BUTTON, "the posting is gone: %s" % gone)
        buttons = _wait_for_controls(driver, board.apply, AFTER_CLICK_WAIT_S)
        if settings.native_board_only:
            url = ext._current_url(driver)
            if not _on_board(board, url):
                return ext.native_referral(settings, job, profile, url=url, dry_run=dry_run)
            native_buttons = [button for button in buttons if _on_board_control(board, url, button)]
            if not native_buttons and (off_board := buttons or _controls(driver, board.external)):
                return ext.native_referral(settings, job, profile, controls=off_board, dry_run=dry_run)
            buttons = native_buttons
        else:
            buttons += _controls(driver, board.external)
        if not buttons:
            return _result(job, ApplyStatus.NO_APPLY_BUTTON, "no Apply button (controls: %s)" % ", ".join(
                [ext._control_text(c) for c in ext._visible_controls(driver)][:8]))
        button = buttons[0]
        label = ext._control_text(button)
        if dry_run:
            return _result(job, DRY_RUN, "dry run: found %r, nothing clicked" % label)
        handles = list(driver.window_handles)
        before = _field_labels(driver)
        ext._click(driver, button)
        checked = job
        second = []
        if board.second_apply:
            if settings.native_board_only and not _on_board(board, url := ext._current_url(driver)):
                return ext.native_referral(settings, job, profile, url=url, dry_run=dry_run)
            second = _wait_for_controls(driver, board.second_apply, AFTER_CLICK_WAIT_S)
            checked = replace(job, url=ext._current_url(driver))
            # Cutshort keeps the public Apply link after an application. Its
            # signed-in job card instead links to the existing conversation.
            if shows_applied(driver, board):
                return _result(job, ApplyStatus.ALREADY_APPLIED,
                               "%s shows an existing application conversation" % board.label)
            if second:
                if settings.native_board_only and (
                    not _on_board(board, checked.url) or not _on_board_control(board, checked.url, second[0])
                ):
                    return ext.native_referral(settings, job, profile, url=checked.url, controls=second[:1], dry_run=dry_run)
                before = _field_labels(driver)
                if cutshort:
                    mark_cutshort_submit()
                    second[0].click()
                else:
                    ext._click(driver, second[0])
        wait_options = {"native_only": True} if settings.native_board_only else {}
        landed = _wait_after_click(driver, board, handles, AFTER_CLICK_WAIT_S, before, **wait_options)
        if cutshort_submit:
            url = ext._current_url(driver)
            if not url:
                return _result(job, ApplyStatus.ERROR, lost_confirmation)
            if landed == "site" or not cutshort_url(url).netloc:
                return _result(job, ApplyStatus.ERROR, left_board)
        elif settings.native_board_only:
            url = ext._current_url(driver)
            if landed == "site" or not _on_board(board, url):
                if label.casefold() == "send application":
                    return _result(job, ApplyStatus.ERROR, left_board)
                return ext.native_referral(settings, job, profile, url=url, dry_run=dry_run)
        if landed == "site":
            return _company_site(driver, board, job, profile, engine, settings, resume_pdf)
        confirmation = ("a submission receipt in the matching conversation" if board.name == "cutshort"
                        else "Applied after a reload")
        if landed == "applied" or (board.name == "cutshort" and second and not landed):
            if _verified(driver, board, checked):
                return _result(job, ApplyStatus.APPLIED_PLATFORM, f"{board.label} shows {confirmation}")
            return _result(job, ApplyStatus.ERROR, f"Submit was clicked (Apply) but {board.label} did not show {confirmation}")
        filled, missing = [], ["the Apply click opened nothing the bot recognised"]  # type: List[str], List[str]
        if landed == "form":
            submit_options = {"before_cutshort_submit": mark_cutshort_submit} if cutshort else {}
            sent, filled, missing = answer_form(driver, board, job, profile, engine, settings, resume_pdf,
                                                **submit_options)
            if cutshort_submit:
                url = ext._current_url(driver)
                if not cutshort_url(url).netloc:
                    return _result(job, ApplyStatus.ERROR, left_board if url else lost_confirmation, len(filled))
            if sent:
                human_pause(2.0, 4.0)
                if _verified(driver, board, checked):
                    return _result(job, ApplyStatus.APPLIED_PLATFORM, f"form sent; {board.label} shows {confirmation}",
                                   len(filled))
                return _result(job, ApplyStatus.ERROR, f"Submit was clicked but {board.label} did not show {confirmation}",
                               len(filled))
        stuck = ext.ExternalResult(
            status=ApplyStatus.EXTERNAL_MANUAL, url=ext._current_url(driver), ats=board.name,
            detail="needs you for: %s" % "; ".join(missing), filled=filled, missing=missing,
            resume=str(resume_pdf or ""))
        if settings.native_board_only or (cutshort and landed == "form"):
            return _result(job, ApplyStatus.EXTERNAL_MANUAL, stuck.detail, len(filled), len(missing))
        taken = browser_agent.take_over(driver, job, profile, settings, resume_pdf, False, stuck)
        if taken is not stuck and taken.status == ApplyStatus.APPLIED_EXTERNAL:
            if (_host(taken.url) != _host(board.home) if board.name == "cutshort"
                    else urlparse(taken.url).hostname != urlparse(board.home).hostname):
                return taken.to_apply_result(job)
            if _verified(driver, board, checked):
                return _result(job, ApplyStatus.APPLIED_PLATFORM, f"the browser agent applied; {board.label} shows {confirmation}")
            return _result(job, ApplyStatus.ERROR, f"Submit was clicked by the browser agent but {board.label} did not show {confirmation}")
        if taken.status == ApplyStatus.ERROR:
            return _result(job, ApplyStatus.ERROR, taken.detail)
        ext.record_company_site(settings, job, taken)
        return _result(job, ApplyStatus.EXTERNAL_MANUAL, taken.detail, len(taken.filled), len(taken.missing))
    except BROWSER_GONE as exc:
        if cutshort_submit:
            return _result(job, ApplyStatus.ERROR, lost_confirmation)
        if not isinstance(exc, WebDriverException):
            raise
        return _result(job, ApplyStatus.ERROR, "%s: %s" % (type(exc).__name__, str(exc).split("\n")[0]))
    finally:
        try:
            ext.return_to(driver, home_handle, keep)
        except BROWSER_GONE:
            if not cutshort_submit:
                raise


def _company_site(
    driver: Any, board: Board, job: JobPosting, profile: Profile, engine: Any, settings: Settings,
    resume_pdf: Optional[Path],
) -> ApplyResult:
    """The board's Apply led to the employer's own site: the company-site flow takes it from here."""
    url = ext._current_url(driver)
    if not settings.external_apply:
        ext.record_company_site(settings, job, ext.ExternalResult(
            status=ApplyStatus.EXTERNAL_MANUAL, url=url, ats=ext.detect_ats(url),
            detail="%s sends this one to the company's site; EXTERNAL_APPLY is off" % board.label))
        return _result(job, ApplyStatus.EXTERNAL_SKIPPED, "company site: %s" % url)
    if llm.out_of_quota():
        # These forms need the model, so the posting is kept for the next run
        # rather than recorded as something gone wrong.
        ext.record_company_site(settings, job, ext.ExternalResult(
            status=ApplyStatus.EXTERNAL_MANUAL, url=url, ats=ext.detect_ats(url),
            detail="waiting for the model: %s" % llm.out_of_quota()))
        return _result(job, ApplyStatus.EXTERNAL_SKIPPED,
                       "company site left for the next run (the model is out): %s" % url)
    logger.info("      company site: %s (%s)", url, ext.detect_ats(url))
    result = ext.apply_here(driver, job, profile, engine, settings, resume_pdf, False)
    result = browser_agent.take_over(driver, job, profile, settings, resume_pdf, False, result)
    if result.status in (ApplyStatus.APPLIED_EXTERNAL, ApplyStatus.ALREADY_APPLIED, ext.GONE):
        ext.forget_company_site(settings, job)
    else:
        ext.record_company_site(settings, job, result)
    return result.to_apply_result(job)


# ---------------------------------------------------------------------------
# A run on one board
# ---------------------------------------------------------------------------


#: Boards whose inbox carries recruiter questionnaires for sent applications; the module's
#: finish_pending(driver, profile, settings, limit) answers them before new applications.
_QUESTIONNAIRES = {
    "cutshort": "cutshort_bot.questionnaires",
    "instahyre": "instahyre_bot.questionnaires",
}


def _llm_ranking_covered(ranked: Sequence[Any], settings: Settings, client: Any, dry_run: bool, board: Board) -> bool:
    """False when too few jobs carry an LLM score for min_score to mean what the user chose (naukri_bot.cli does the same)."""
    rated = sum(1 for scored in ranked if scored.llm_score is not None)
    coverage = (rated / len(ranked)) if ranked else 0.0
    logger.info("%s: LLM ranking covered %d of %d jobs (%.0f%%)", board.label, rated, len(ranked), coverage * 100)
    if (client is None or dry_run or settings.min_llm_rank_coverage <= 0
            or coverage >= settings.min_llm_rank_coverage):
        return True
    logger.error("%s: only %.0f%% of jobs carry an LLM score, below the required %.0f%%; ranking is effectively "
                 "lexical, so MIN_SCORE means something different and no application will be sent. Re-run when the "
                 "LLM backend is working, or set MIN_LLM_RANK_COVERAGE=0 to accept lexical-only ranking.",
                 board.label, coverage * 100, settings.min_llm_rank_coverage * 100)
    return False


def _resume_for(settings: Settings, client: Any, job: JobPosting, resume_pdf: Optional[Path],
                dry_run: bool) -> Optional[Path]:
    """The PDF to attach for `job`: tailored to the posting when TAILOR_RESUME is on, else the base."""
    from common import resume as resume_module

    if settings.tailor_resume and not dry_run and client is not None and client.available():
        try:
            pdf, notes = resume_module.build_tailored_pdf(settings, client, job)
            for note in notes:
                logger.info("      resume: %s", note)
            return pdf
        except resume_module.ResumeError as exc:
            logger.warning("      resume: %s; applying with the base resume", exc)
    return resume_module.pdf_for_job(settings, job, resume_pdf)


def run_board(
    driver: Any, board: Board, settings: Settings, profile: Profile, ledger: Any, engine: Any, client: Any,
    limit: Optional[int], dry_run: bool, resume_pdf: Optional[Path],
    restart: Optional[Callable[[], Optional[Any]]] = None,
) -> RunSummary:
    """Collect, rank and apply on one board; `restart` opens a new browser when the old one closed."""
    from common import answers as answers_module
    from common import discovery, native_pass
    from common.candidate_history import CandidateHistory, NativeBudgetUnavailable, budget_open, record_collection
    from common import ledger as ledger_module
    from naukri_bot import ranking
    from naukri_bot.cli import _pause_between_applications, _progress_publisher, _summary_record, derive_keywords

    pass_info = native_pass.current()
    if pass_info is not None:
        settings = replace(settings, native_board_only=True, external_apply=False, browser_agent=False)
    dry_run = dry_run or settings.dry_run
    run_settings = replace(settings, target_applications=limit, dry_run=dry_run)
    summary = RunSummary(board=board.name)
    run_id = ledger.start_run()
    publish = _progress_publisher(ledger, run_id, summary, run_settings)
    collection_failed = False
    budget_failed = False
    try:
        if limit is not None and limit <= 0:
            logger.info("%s: application budget %d; skipping applications and pending follow-ups", board.label, limit)
            return summary
        if not safe_get(driver, board.home):
            logger.error("%s: could not open %s", board.label, board.home)
            return summary
        time.sleep(PAGE_WAIT_S)
        if still_signed_out(driver, board, board.home):
            logger.error("%s is signed out in the bot's browser. %s.", board.label, sign_in_hint(settings, board))
            summary.login_required = True
            return summary
        if board.name in _QUESTIONNAIRES and not dry_run:
            finish_pending = importlib.import_module(_QUESTIONNAIRES[board.name]).finish_pending
            try:
                finish_pending(driver, profile, settings, limit=10 if limit is None else min(limit, 10))
            except BROWSER_GONE:
                raise  # Keep the normal browser-recovery path.
            except Exception:
                # A corrupt journal, output error or malformed follow-up must not
                # prevent independent new applications. Existing claims stay held.
                logger.exception('%s questionnaire pass stopped; continuing with new applications', board.label)
            if llm.browser_quota():
                return summary
        try:
            keywords = derive_keywords(profile, settings)
            if pass_info is not None:
                keywords = discovery.search_order(keywords, board.name, pass_info.day, pass_info.top_up)
            jobs = collect(driver, board, keywords, settings.max_candidates,
                           settings.pages_per_keyword, profile.preferred_locations)
        except InvalidSessionIdException as exc:
            collection_failed = True
            raise CandidateCollectionSessionLost() from exc
        fresh = record_collection(ledger, jobs, summary)
        publish("collected")
        jobs, summary.own_company = guardrails.drop_own_company(jobs, profile, source=board.label)
        jobs, summary.too_old = ranking.drop_stale_candidates(jobs, settings, source=board.label)
        facts = answers_module.facts_fingerprint(profile, settings)
        history = CandidateHistory(ledger, facts, settings.max_per_company, summary)
        jobs = history.actionable(jobs)
        if pass_info is not None:
            jobs.sort(key=lambda job: job.job_id not in fresh)
        publish("filtered")
        ranked = ranking.rank(profile, jobs, client, settings, source=board.label) if jobs else []
        ranked = history.record_ranked(jobs, ranked, settings.min_score)
        if ranked and not _llm_ranking_covered(ranked, settings, client, dry_run, board):
            summary.ranking_coverage_blocked = True
            publish("selected")
            return summary
        selected = ranking.select_for_application(ranked, run_settings, ledger.has_applied, source=board.label)
        if pass_info is not None:
            selected.sort(key=lambda scored: (-scored.score, scored.job.job_id not in fresh))
        summary.eligible = len(selected)
        publish("selected")
        target = str(limit) if limit is not None else "all eligible jobs"
        logger.info("%s: %d collected, %d ranked, %d eligible, target: %s", board.label, summary.collected,
                    summary.ranked, summary.eligible, target)
        sent = unconfirmed = blank = 0
        per_company = ledger.open_per_company()
        for scored in selected:
            if llm.browser_quota() or not budget_open(pass_info, dry_run):
                break
            if limit is not None and sent >= limit:
                break
            job = scored.job
            company_key = ledger_module.company_key(job.company)
            if (settings.max_per_company > 0 and company_key
                    and per_company.get(company_key, 0) >= settings.max_per_company):
                logger.info("%s: skipping %s @ %s: %d applications already open at this company (cap %d)",
                            board.label, job.title, job.company, per_company[company_key], settings.max_per_company)
                summary.capped += 1
                continue
            if not browser_alive(driver):
                driver = restart() if restart is not None else None
                if driver is None:
                    logger.error("The browser closed and could not be reopened; stopping %s.", board.label)
                    break
            progress = "%d" % sent if limit is None else "%d of %d" % (sent, limit)
            logger.info("[%s %s %s] %s @ %s (%.0f)", board.label, progress, "previewed" if dry_run else "applied",
                        job.title, job.company or "-", scored.score)
            try:
                pdf = _resume_for(settings, client, job, resume_pdf, dry_run)
                if not history.actionable([job]):
                    continue
                if not budget_open(pass_info, dry_run):
                    break
                result = apply_to(driver, board, job, profile, engine, settings, pdf, dry_run)
            except TimeoutException:
                # One posting whose page stops answering costs that posting, not the board.
                if not browser_alive(driver):
                    raise
                result = _result(job, ApplyStatus.ERROR, "the job page stopped answering")
            logger.info("      -> %s (%s)", result.status, result.detail[:250])
            if pass_info is not None and dry_run:
                sent += 1
                continue
            if result.status == ApplyStatus.OWN_COMPANY:
                _count(summary, result)
                publish("applying")
                continue
            summary.attempted += 1
            if result.status == DRY_RUN:
                sent += 1
                continue
            ledger.record_attempt(result, title=job.title, company=job.company, facts=facts)
            _count(summary, result)
            if result.status == ApplyStatus.SESSION_EXPIRED:
                summary.login_required = True
            publish("applying")
            if result.status in ledger_module.OPEN_STATUSES and company_key:
                per_company[company_key] = per_company.get(company_key, 0) + 1
            blank = blank + 1 if _page_stalled(result) else 0
            if blank == BLANK_PAGES_BEFORE_PAUSE:
                logger.warning("%s: %d job pages in a row came up empty or would not open; waiting %ds in case the "
                               "board is throttling.", board.label, blank, BLANK_PAGE_COOLOFF_S)
                time.sleep(BLANK_PAGE_COOLOFF_S)
            elif blank >= BLANK_PAGES_BEFORE_STOP:
                logger.error("%s: %d job pages in a row came up empty or would not open even after a pause; stopping "
                             "%s for now. Applications already sent are recorded.", board.label, blank, board.label)
                break
            if result.status in (ApplyStatus.APPLIED_PLATFORM, ApplyStatus.APPLIED_EXTERNAL):
                sent += 1
                unconfirmed = 0
                _pause_between_applications(settings)
            if result.status == ApplyStatus.SESSION_EXPIRED:
                logger.error("%s signed out mid-run; stopping.", board.label)
                break
            if llm.out_of_quota():
                logger.error("%s: the model is out of quota (%s); pausing this lane instead of trying every job.",
                             board.label, llm.out_of_quota())
                break
            if result.status == ApplyStatus.ERROR and "submit was clicked" in result.detail.casefold():
                unconfirmed += 1
                if unconfirmed >= UNCONFIRMED_BEFORE_STOP:
                    logger.error("%s: %d applications went through without the board showing Applied; stopping so "
                                 "the bot does not apply blind. Check them on %s.", board.label, unconfirmed, board.home)
                    break
    except NativeBudgetUnavailable:
        budget_failed = True
        raise
    finally:
        record = _summary_record(summary, run_settings)
        if collection_failed:
            record["failed_stage"] = "candidate_collection"
        if budget_failed:
            record["failed_stage"] = "native_budget"
        ledger.finish_run(run_id, record)
    return summary


def _count(summary: RunSummary, result: ApplyResult) -> None:
    if result.status in (ApplyStatus.APPLIED_PLATFORM, ApplyStatus.APPLIED_EXTERNAL):
        summary.applied += 1
    elif result.status == ApplyStatus.ALREADY_APPLIED:
        summary.skipped_already_applied += 1
    elif result.status == ApplyStatus.EXTERNAL_SKIPPED:
        summary.skipped_external += 1
    elif result.status == ApplyStatus.EXTERNAL_MANUAL:
        summary.external_manual += 1
    elif result.status == ApplyStatus.ABSTAINED:
        summary.skipped_abstained += 1
    elif result.status == ApplyStatus.OWN_COMPANY:
        summary.own_company += 1
    else:
        summary.errors += 1
    summary.results.append(result)


# ---------------------------------------------------------------------------
# Profile update
# ---------------------------------------------------------------------------

_PROFILE_TASK = (
    "You start on the candidate's own profile page (if this page is not the profile, find the profile or "
    "edit-profile link). Bring every section in line with the planned profile and the facts, using only "
    "them; never invent anything. Leave already correct values unchanged and verify them after reload. "
    "Do not apply to any job and do not change the password, email or phone number."
)


_CREATE_TASK = (
    "The candidate has no session on this job board. First look for a sign-in: if an account already "
    "exists for the email below, sign in (prefer \"Continue with Google\"; Chrome is signed in to that "
    "Google account) instead of creating a second one. Otherwise create the account with that email, "
    "again preferring Google sign-up, and build the candidate profile from the facts below: headline or "
    "summary, current role and company, skills, total experience, notice period, current and preferred "
    "location, expected salary. Use only the facts; never invent anything. Accept only the board's own "
    "terms; do not subscribe to newsletters or paid plans, and do not apply to any job. If the board "
    "asks for an OTP, a captcha, a password you do not have, or a phone number, stop and report "
    "needs_you. In notes, say whether you created or signed in to the account, give the URL of the "
    "candidate's profile page, and quote the board's confirmation text exactly as shown."
)

_URL = re.compile(r"https?://[^\s\"')\]]+")


def _profile_link(driver: Any, board: Board, notes: str) -> str:
    """The profile URL the agent reported, else the board page it ended on, else ""."""
    for url in _URL.findall(notes or ""):
        if urlparse(url).netloc.endswith(urlparse(board.home).netloc.replace("www.", "")):
            return url.rstrip(".,")
    try:
        current = driver.current_url
    except (AttributeError, WebDriverException):
        current = ""
    if current and urlparse(current).netloc == urlparse(board.home).netloc:
        return current
    return ""


def _remember_profile(driver: Any, board: Board, action: str, notes: str) -> None:
    try:
        link = (_profile_link(driver, board, notes) or memory.load_profiles().get(board.name, {}).get("url")
                or board.profile_url or board.home)
        memory.record_profile(board.name, action, link, notes)
    except OSError as exc:
        logger.warning("%s: could not note the profile in user/memory (%s)", board.label, exc)


def create_profile(driver: Any, board: Board, settings: Settings, profile: Profile,
                   resume_pdf: Optional[Path] = None, dry_run: bool = False) -> bool:
    """Sign in or sign up on the board and build the profile through the browser agent.

    True only when the agent says it finished and the board then shows a session.
    """
    from .accounts import account_email

    if dry_run:
        logger.info("%s: dry run, would create the account and profile; changed nothing.", board.label)
        return True
    if not safe_get(driver, board.home):
        logger.error("%s: could not open %s", board.label, board.home)
        return False
    time.sleep(PAGE_WAIT_S)
    workdir = browser_agent.workdir_for(settings, "%s create profile" % board.label)
    files = browser_agent.stage_files(workdir, (resume_pdf,) if resume_pdf else ())
    instruction = _CREATE_TASK + (" Upload the resume file given where the profile asks for one." if files else "")
    plan = profile_plan.plan_for(profile, settings)
    if plan is not None:
        instruction += "\n\n" + profile_plan.agent_brief(plan)
    prompt = browser_agent.task_prompt(instruction, board.home, browser_agent.facts_text(profile, settings),
                                       account_email(settings), files,
                                       has_password=bool(settings.company_site_password))
    run = browser_agent.run_agent(driver, settings, prompt, workdir, files)
    report = run.report or {}
    if run.problem or report.get("status") != "done":
        logger.error("%s profile not created: %s", board.label,
                     run.problem or report.get("why") or "the agent gave no reason")
        return False
    notes = report.get("notes") or report.get("why") or ""
    if signed_out(driver, board):
        logger.error("%s: the agent finished but the board still shows no session; not counting it.", board.label)
        return False
    created = "created" in notes.casefold()
    _remember_profile(driver, board, memory.PROFILE_CREATED if created else memory.PROFILE_UPDATED, notes)
    logger.info("%s account %s in %.0fs: %s", board.label, "created" if created else "signed in",
                run.seconds, notes)
    return True


def update_profile(driver: Any, board: Board, settings: Settings, profile: Profile,
                   resume_pdf: Optional[Path] = None, dry_run: bool = False, create: bool = False,
                   extra: str = "") -> bool:
    """Refresh the board profile through the browser agent; True only when the agent says it saved.

    `extra` is appended to the agent's task, for what one site needs on top (Naukri, LinkedIn).

    With `create`, a board with no session first gets its account and profile made (create_profile).
    """
    if not board.profile_url:
        logger.warning("%s: no profile page is known; skipping the profile update.", board.label)
        return False
    if not safe_get(driver, board.profile_url):
        logger.error("%s: could not open %s", board.label, board.profile_url)
        return False
    time.sleep(PAGE_WAIT_S)
    if still_signed_out(driver, board, board.profile_url):
        if not create:
            logger.error("%s is signed out. %s (or pass --create-profile), then run again.",
                         board.label, sign_in_hint(settings, board))
            return False
        if not create_profile(driver, board, settings, profile, resume_pdf, dry_run):
            return False
        if dry_run:
            return True
        if not safe_get(driver, board.profile_url):
            logger.error("%s: could not open %s", board.label, board.profile_url)
            return False
        time.sleep(PAGE_WAIT_S)
    if dry_run:
        logger.info("%s: dry run, opened %s and changed nothing.", board.label, board.profile_url)
        return True
    files = (resume_pdf,) if resume_pdf else ()
    instruction = _PROFILE_TASK + (" If the profile has a resume upload, replace the resume with the file given. "
                                   "This is the user's selected resume regardless of its filename, including onboarding.pdf."
                                   if files else "") + (" " + extra if extra else "")
    plan = profile_plan.plan_for(profile, settings)
    if plan is None and profile is not None:
        logger.error("%s: no LLM-written profile plan, so the profile is left as it is (see the error above).",
                     board.label)
        return False
    if plan is not None:
        instruction += "\n\n" + profile_plan.agent_brief(plan)
    saved, notes = profile_agent.run(driver, board, settings, profile, instruction, files, plan, "profile")
    if saved:
        _remember_profile(driver, board, memory.PROFILE_UPDATED, notes)
    return saved


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None, only: Optional[Board] = None) -> argparse.Namespace:
    """The shared flags; `only` is the board of a per-board bot (python3 -m hirist_bot), which has no --site."""
    parser = argparse.ArgumentParser(
        prog="python3 -m %s_bot" % only.name if only else "python3 -m sites_bot.platforms",
        description=("Apply on %s with the same facts, answers, ranking and records as Naukri." % only.label
                     if only else "Apply on several job boards in one run (each board also has its own "
                     "bot: python3 -m hirist_bot, instahyre_bot, cutshort_bot, wellfound_bot)."),
    )
    if not only:
        parser.add_argument("--site", action="append", choices=sorted(BOARDS) + ["all"],
                            help="board to work on; repeat for several (default: PLATFORMS in .env)")
    parser.add_argument("--limit", type=lambda value: int(value) if value.strip() else None, metavar="N",
                        help="applications per board this run (blank or omitted: PLATFORM_LIMIT)")
    parser.add_argument("--dry-run", action="store_true", help="collect, rank and open each job, click nothing")
    parser.add_argument("--ignore-window", action="store_true", help="apply now even outside RUN_WINDOW / RUN_DAYS (default 10:00-18:00 IST, weekdays)")
    parser.add_argument("--update-profile", action="store_true",
                        help="refresh the board profile through the browser agent before applying")
    parser.add_argument("--profile-only", action="store_true",
                        help="refresh the board profile and apply nowhere")
    parser.add_argument("--create-profile", action="store_true",
                        help="when the board shows no session, sign in or create the account and profile first")
    parser.add_argument("--env", metavar="PATH", help="path to a .env file")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be non-negative")
    return args


def chosen_boards(names: Optional[List[str]], settings: Settings) -> List[Board]:
    wanted = names or [name.strip() for name in settings.platforms.split(",") if name.strip()]
    if "all" in wanted:
        return [board for board in BOARDS.values() if not board.risky]
    return [BOARDS[name] for name in wanted if name in BOARDS]


def main(
    argv: Optional[List[str]] = None,
    only: Optional[Board] = None,
    *,
    native_budget: Optional[Callable[[], int]] = None,
) -> int:
    """Run the board loop, optionally with a live native-only budget for one board."""
    from common import browser, browser_lanes, config, ledger as ledger_module, llm, profile as profile_module, report
    from common import resume as resume_module
    from common.answers import AnswerEngine
    from common.candidate_history import NativeBudgetUnavailable
    from common.run import (EXIT_CONFIG, EXIT_FAILED, EXIT_LOGIN, EXIT_OK, EXIT_QUOTA, configure_logging, keep_log,
                            outside_run_window)

    args = parse_args(argv, only)
    configure_logging(args.verbose)
    try:
        settings = config.load_settings(args.env, {"dry_run": True} if args.dry_run else {})
        profile = profile_module.load_profile(settings)
    except Exception as exc:
        logger.error("Could not load settings or profile: %s", exc)
        return EXIT_CONFIG
    dry_run = args.dry_run or settings.dry_run
    if native_budget is not None:
        settings = replace(settings, native_board_only=True, external_apply=False, browser_agent=False)
    if not args.ignore_window and not dry_run and not args.profile_only:
        closed = outside_run_window(settings)
        if closed:
            logger.info("Not applying now: %s. Pass --ignore-window to run anyway.", closed)
            return EXIT_OK
    boards = [only] if only else chosen_boards(args.site, settings)
    if not boards:
        logger.error("No board chosen: pass --site (%s) or set PLATFORMS in .env.", ", ".join(sorted(BOARDS)))
        return EXIT_CONFIG
    if not dry_run and not args.profile_only and any(board.name == "cutshort" for board in boards):
        if _cutshort_verifier() is None:
            logger.error("Cutshort: application confirmation is unavailable; no applications attempted.")
            return EXIT_FAILED
    keep_log(settings, only.name if only else "boards")
    limit = args.limit if args.limit is not None else settings.platform_limit

    def attempt_limit() -> Optional[int]:
        # A full restart reenters run_board with its in-memory count reset.
        if native_budget is None:
            return limit
        remaining = native_budget()
        return remaining if limit is None else min(remaining, limit)

    browser_agent.reset()
    ledger = ledger_module.open_ledger(settings)
    client = llm.build_client(settings)
    engine = AnswerEngine(ledger, client, profile, settings)
    try:
        resume_pdf = resume_module.build_base_pdf(settings)  # type: Optional[Path]
    except resume_module.ResumeError as exc:
        logger.warning("No resume PDF to attach (%s)", exc)
        resume_pdf = None
    totals: Dict[str, RunSummary] = {}
    profiles_failed: List[str] = []
    boards_failed: List[str] = []
    try:
        for board in boards:
            if llm.browser_quota():
                break
            # The board's own browser profile, as the dashboard and the pipeline give it, so a run started
            # by hand never shares a Chrome with Naukri, Studio or another board.
            board_settings = browser_lanes.own_profile(settings, board.name)
            try:
                drivers = [browser.create_driver(board_settings)]
            except BROWSER_GONE as exc:
                logger.error("%s: the browser could not be started: %s", board.label, _reason(exc))
                boards_failed.append(board.label)
                continue

            def restart() -> Optional[Any]:
                if len(drivers) > MAX_BROWSER_RESTARTS:
                    return None
                logger.warning("The browser closed (quit by hand, or it went away); opening a new one and going on.")
                try:
                    drivers[-1].quit()
                except BROWSER_GONE:
                    pass
                try:
                    drivers.append(browser.create_driver(board_settings))
                except BROWSER_GONE as exc:
                    logger.error("A new browser could not be started: %s", _reason(exc))
                    return None
                return drivers[-1]

            try:
                if args.update_profile or args.profile_only or args.create_profile:
                    if not update_profile(drivers[-1], board, board_settings, profile, resume_pdf, dry_run,
                                          create=args.create_profile):
                        if llm.browser_quota():
                            return EXIT_QUOTA
                        profiles_failed.append(board.label)
                if args.profile_only:
                    continue
                summary = attempt_board(board, lambda: run_board(drivers[-1], board, board_settings, profile, ledger,
                                                                 engine, client, attempt_limit(), dry_run, resume_pdf,
                                                                 restart), restart)
                if summary is None:
                    boards_failed.append(board.label)
                else:
                    totals[board.label] = summary
            finally:
                try:
                    drivers[-1].quit()
                except WebDriverException:
                    pass
    except NativeBudgetUnavailable as exc:
        logger.exception("%s", exc)
        return EXIT_FAILED
    finally:
        ledger.close()
    for label, summary in totals.items():
        logger.info("%s: applied %d, tried %d, for you %d, errors %d (collected %d, eligible %d)", label,
                    summary.applied, summary.attempted, summary.external_manual, summary.errors,
                    summary.collected, summary.eligible)
    if not dry_run and not args.profile_only:
        report.update_quietly(settings)
    if any(summary.login_required for summary in totals.values()):
        return EXIT_LOGIN
    if profiles_failed:
        logger.error("Profile updates incomplete or unverified: %s", ", ".join(profiles_failed))
        return EXIT_FAILED
    if boards_failed:
        logger.error("Boards not finished because the browser stopped answering: %s", ", ".join(boards_failed))
        return EXIT_FAILED
    quota = llm.out_of_quota() or llm.browser_quota()
    if quota:
        logger.error("Stopped early: the model is out of quota (%s). The lane resumes when the window resets.",
                     quota)
        return EXIT_QUOTA
    if any(summary.ranking_coverage_blocked for summary in totals.values()):
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
