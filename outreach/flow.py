"""One weekday round of company outreach: email, then LinkedIn.

    python3 -m outreach               the round (needs OUTREACH=true in .env, or --force)
    python3 -m outreach --dry-run     what it would do; opens no browser and sends nothing
    python3 -m outreach --preview     the LinkedIn agent searches and checks, but clicks nothing
    python3 -m outreach --no-email | --no-linkedin | --any-day

1. Email: common.company_outreach writes a pitch to each published hiring address of the
   researched companies, from the resume and the company's best-matching saved job, with the
   resume attached. OUTREACH_SEND_EMAIL=false saves them as Gmail drafts to review; true sends
   them from your Gmail: in the browser signed in through Morrow Connections, or over SMTP
   when GMAIL_APP_PASSWORD is set. At most OUTREACH_EMAILS_PER_DAY are sent a day; with sending off,
   a round drafts for at most that many companies.
2. LinkedIn, in the LinkedIn browser through Claude Code's browser agent (outreach.linkedin):
   a. everyone invited before today is checked: whoever accepted gets one message with the job
      title, job ID, link and the resume; a request pending for OUTREACH_WITHDRAW_AFTER_DAYS is
      withdrawn. Nobody at a company that answered the email is messaged.
   b. new connection requests, without a note, to people at the next companies: emailed ones
      first, then those with a saved job scoring at least MIN_SCORE. At most
      OUTREACH_INVITES_PER_DAY a day and OUTREACH_INVITES_PER_WEEK in any seven days.
   A LinkedIn warning or limit pauses the LinkedIn part for three days.
"""
from __future__ import annotations

import argparse
import logging
import shutil
import time
from contextlib import contextmanager
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from common import company_outreach, company_store
from common.models import Profile, Settings
from common.run import EXIT_CONFIG, EXIT_FAILED, EXIT_LOGIN, EXIT_OK
from sites_bot.browser_agent import browser_policy_problem

from . import linkedin, store

logger = logging.getLogger(__name__)

#: People checked in one agent task: a lost report leaves at most this many uncertain.
FOLLOW_UP_BATCH = 4
#: Days the LinkedIn part rests after LinkedIn warned about invitations or the account.
PAUSE_DAYS = 3
#: Mail providers anyone can use: a reply from one counts only from the exact address emailed.
FREE_MAIL = frozenset(("gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com",
                       "live.com", "icloud.com", "rediffmail.com", "proton.me", "protonmail.com", "zoho.com"))


class NeedsHuman(RuntimeError):
    """LinkedIn wants a person: a security check, or a sign-in nobody finished."""


def job_for(settings: Settings, company: Dict[str, Any], email: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The job to name: the one the email was about, else the company's best saved job at MIN_SCORE or above."""
    data = (email or {}).get("data") or {}
    if data.get("job_url") and data.get("title"):
        return {"job_id": data.get("job_id") or "", "title": data["title"], "url": data["job_url"]}
    jobs = [job for job in company.get("jobs") or [] if job.get("title") and job.get("url")]
    jobs.sort(key=lambda job: float(job.get("score") or 0), reverse=True)
    if jobs and (email or float(jobs[0].get("score") or 0) >= settings.min_score):
        best = jobs[0]
        return {"job_id": str(best.get("job_id") or ""), "title": best["title"], "url": best["url"],
                "score": best.get("score")}
    return None


def _emails(settings: Settings) -> Dict[str, Dict[str, Any]]:
    """The first email (or draft) per company, by company id."""
    found: Dict[str, Dict[str, Any]] = {}
    for row in sorted(company_outreach.records(settings.db_path, company_outreach.sender_for(settings)),
                      key=lambda row: row["data"].get("written_at") or 0):
        if row["state"] in ("gmail", "sent", "sending", "local", "existing", "needs_review"):
            found.setdefault(row["company_id"], row)
    return found


def targets(settings: Settings, profile: Profile) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """(company, job) pairs whose people get connection requests next, emailed companies first."""
    emails = _emails(settings)
    chosen = []
    for company in company_store.catalog(settings.db_path):
        state = store.company(settings.db_path, company["company_id"])
        if state and (state["state"] != "failed" or state["attempts"] >= 2):
            continue
        if company_outreach.own_employer(profile, company):
            continue
        email = emails.get(company["company_id"])
        job = job_for(settings, company, email)
        if job is None and email is None:
            continue
        chosen.append((company, job or {}, email is not None))
    chosen.sort(key=lambda item: (not item[2], -float(item[1].get("score") or 0)))
    return [(company, job) for company, job, _ in chosen]


def replied_companies(settings: Settings) -> set:
    """Companies that answered an email: a mail lead from an address (or company domain) they were emailed at."""
    from leads import store as leads_store

    by_address, by_domain = {}, {}
    for row in company_outreach.records(settings.db_path, company_outreach.sender_for(settings)):
        if row["state"] in ("sent", "gmail", "needs_review"):
            address = row["recipient"].lower()
            by_address[address] = row["company_id"]
            domain = address.rpartition("@")[2]
            if domain not in FREE_MAIL:
                by_domain[domain] = row["company_id"]
    answered = set()
    for lead in leads_store.load(settings).values():
        if lead.get("source") != "mail":
            continue
        address = parseaddr(str(lead.get("sender") or ""))[1].lower()
        company = by_address.get(address) or by_domain.get(address.rpartition("@")[2])
        if company:
            answered.add(company)
    return answered


def _resume(settings: Settings) -> Optional[Path]:
    path = Path(settings.resume_path)
    try:
        return path if path.is_file() and path.read_bytes()[:5] == b"%PDF-" else None
    except OSError:
        return None


def _location(profile: Profile) -> str:
    return ", ".join(profile.preferred_locations[:3]) or profile.current_location


def follow_ups(settings: Settings, profile: Profile, now: float) -> List[Dict[str, Any]]:
    """Everyone due a check, as follow-up entries: invited before today, or connected and not yet messaged."""
    today = company_outreach.day_start(now)
    withdraw = now - settings.outreach_withdraw_after_days * 86400
    answered = replied_companies(settings)
    due = []
    for person in store.people(settings.db_path, states=store.FOLLOW_UP):
        if person["company_id"] in answered:
            store.set_state(settings.db_path, person["person_id"], "company_replied",
                            "The company answered your email, so this person is not messaged. Reply to them yourself.", now=now)
            continue
        if person["state"] == "invited" and person["invited_at"] >= today:
            continue  # Asked today: checked from tomorrow.
        job = {"job_id": person["job_id"], "title": person["job_title"], "url": person["job_url"]}
        due.append(dict(person, message=linkedin.message(profile, person, person["company"], job),
                        withdraw=person["state"] == "invited" and person["invited_at"] < withdraw))
    return due


def _invite_room(settings: Settings, now: float) -> int:
    day = settings.outreach_invites_per_day - store.invites_since(settings.db_path, company_outreach.day_start(now))
    week = settings.outreach_invites_per_week - store.invites_since(settings.db_path, now - 7 * 86400)
    return max(0, min(day, week))


# ---------------------------------------------------------------------------
# The two LinkedIn steps
# ---------------------------------------------------------------------------


def _stop(settings: Settings, status: str, why: str, now: float) -> None:
    if status == "limit":
        store.pause(settings.db_path, PAUSE_DAYS, "LinkedIn warned: %s" % (why or "invitation limit"), now=now)
        logger.warning("Outreach: LinkedIn warned (%s). The LinkedIn part rests for %d days.", why, PAUSE_DAYS)
    elif status == "needs_you":
        raise NeedsHuman(why or "LinkedIn wants a security check")


def check_and_message(driver: Any, settings: Settings, profile: Profile, due: List[Dict[str, Any]], preview: bool,
                      now: float, task: Callable = linkedin.run_task) -> Dict[str, int]:
    """Check everyone due; message whoever accepted. Returns counts by result."""
    from common.llm import out_of_quota

    counts: Dict[str, int] = {}
    resume = _resume(settings)
    if resume is None:
        logger.warning("Outreach: RESUME_PATH is not a readable PDF, so the messages go without a resume.")
    for start in range(0, len(due), FOLLOW_UP_BATCH):
        if out_of_quota():
            logger.warning("Outreach: the model is out of quota; the remaining follow-ups wait for the next run.")
            break
        batch = due[start:start + FOLLOW_UP_BATCH]
        if not preview:
            # Leased: when the report is lost, nobody in the batch is messaged a second time.
            for person in batch:
                store.set_state(settings.db_path, person["person_id"], "messaging", now=now)
        report, problem, workdir = task(driver, settings, "follow-up", lambda path: linkedin.follow_up_prompt(
            batch, path, preview), resume)
        status, results = linkedin.follow_up_results(report)
        for person in batch:
            found = results.get(person["person_id"], {"result": "unknown", "why": problem or "Not in the agent's report."})
            result = found["result"]
            counts[result] = counts.get(result, 0) + 1
            if preview:
                logger.info("Outreach preview: %s (%s): %s", person["name"], person["company"], result)
                continue
            data = dict(person.get("data") or {}, workdir=str(workdir))
            if result == "messaged":
                store.set_state(settings.db_path, person["person_id"], "messaged", found["why"],
                                dict(data, message=person["message"]), now=now)
            elif result in ("pending", "would_withdraw", "would_message"):
                store.set_state(settings.db_path, person["person_id"], person["state"], found["why"], data, now=now)
            elif result == "withdrawn":
                store.set_state(settings.db_path, person["person_id"], "withdrawn", found["why"], data, now=now)
            elif result == "not_connected":
                store.set_state(settings.db_path, person["person_id"], "not_connected", found["why"], data, now=now)
            elif result == "conversation_exists":
                store.set_state(settings.db_path, person["person_id"], "conversation",
                                "A conversation with them already exists; answer it yourself.", data, now=now)
            else:
                store.set_state(settings.db_path, person["person_id"], "uncertain",
                                "The message may or may not have gone; check the conversation. It is not sent again. "
                                + found["why"], data, now=now)
        if status in linkedin.STOPS:
            _stop(settings, status, str((report or {}).get("why") or ""), now)
            break
    return counts


def invite(driver: Any, settings: Settings, profile: Profile, room: int, preview: bool, now: float,
           task: Callable = linkedin.run_task) -> Dict[str, int]:
    """Connection requests at the next companies, up to `room`. Returns counts."""
    from common.llm import out_of_quota

    counts = {"companies": 0, "invited": 0, "connected": 0, "would_invite": 0}
    for company, job in targets(settings, profile):
        if room <= 0 or out_of_quota():
            break
        per_company = max(1, settings.outreach_people_per_company)
        skip = store.people(settings.db_path, company["company_id"])
        report, problem, _ = task(driver, settings, company["name"], lambda _path: linkedin.invite_prompt(
            company, job, min(per_company, room), per_company, skip, _location(profile), preview))
        status, found = linkedin.invited_people(report, company)
        counts["companies"] += 1
        for person in found:
            action = person["action"]
            if preview:
                counts["would_invite"] += action == "would_invite"
                room -= action == "would_invite"
                logger.info("Outreach preview: %s, %s at %s: %s", person["name"], person["title"], company["name"], action)
                continue
            state = {"invited": "invited", "pending": "invited", "already_connected": "connected",
                     "no_connect": "no_connect"}.get(action)
            if state and store.add(settings.db_path, company, job, person, state, now=now):
                counts["invited"] += action == "invited"
                counts["connected"] += action == "already_connected"
            room -= action == "invited"
        why = str((report or {}).get("why") or problem or "")
        if not preview:
            if status == "not_found":
                store.set_company(settings.db_path, company, "not_found", why, now=now)
            elif status in ("done", "limit") and found:
                store.set_company(settings.db_path, company, "done", why, now=now)
            elif status == "done":
                store.set_company(settings.db_path, company, "no_people", why, now=now)
            elif status != "needs_you":
                store.set_company(settings.db_path, company, "failed", why or "The agent gave no report.", now=now)
        if status in linkedin.STOPS:
            _stop(settings, status, why, now)
            break
    return counts


# ---------------------------------------------------------------------------
# The round
# ---------------------------------------------------------------------------


@contextmanager
def linkedin_browser(settings: Settings) -> Iterator[Any]:
    """The LinkedIn browser, signed in (waiting for a person at a security check)."""
    from linkedin_bot import cli
    from linkedin_bot import config as linkedin_config

    try:
        with cli.signed_in_browser(linkedin_config.load_settings(settings.env_file)) as driver:
            yield driver
    except cli._NeedsHuman as exc:
        raise NeedsHuman("LinkedIn sign-in needs you: %s" % exc) from None


def sessions(settings: Settings) -> Dict[str, str]:
    """The saved sign-ins the round would use, read from Morrow Connections without opening a browser."""
    from common import connections
    from linkedin_bot import config as linkedin_config

    gmail = company_outreach.public_status(settings)
    profile_dir = linkedin_config.load_settings(settings.env_file).browser_profile_dir
    signed_in = (connections.read_metadata(Path(profile_dir)).get("linkedin", {}).get("state", "")
                 if connections.managed_profile(profile_dir) else "")
    return {"gmail": {"browser": "signed-in browser", "imap": "app password"}.get(gmail["gmail_method"], "not connected"),
            "linkedin": "signed-in browser" if signed_in == "connected" else "not connected"}


def status(settings: Settings, now: Optional[float] = None) -> Dict[str, Any]:
    """The dashboard's Outreach page: today's counts against the limits, the sign-ins, everyone reached and
    every email. Reads only: no browser, no table created."""
    now = time.time() if now is None else now
    saved = store.read(settings.db_path)
    today, week = company_outreach.day_start(now), now - 7 * 86400
    invited = [person["invited_at"] for person in saved["people"] if person["invited_at"]]
    pause = saved["pause"] if saved["pause"] and saved["pause"]["until"] > now else None
    names = {company["company_id"]: company["name"] for company in company_store.catalog(settings.db_path)}
    root = Path(settings.report_dir).resolve()
    emails = [dict(company_outreach.public_row(row, root), company=names.get(row["company_id"], ""),
                   written_at=row["data"].get("written_at") or 0)
              for row in company_outreach.records(settings.db_path, company_outreach.sender_for(settings))]
    people = [dict({key: person[key] for key in ("person_id", "company_id", "company", "name", "title", "profile_url",
                                                 "group", "state", "why", "job_id", "job_title", "job_url",
                                                 "invited_at", "accepted_at", "messaged_at", "updated_at")},
                   message=(person["data"] or {}).get("message", ""))
              for person in reversed(saved["people"])]
    return {
        "enabled": settings.outreach, "send_email": settings.outreach_send_email,
        "rest_day": settings.outreach_weekdays_only and time.localtime(now).tm_wday >= 5,
        "sessions": sessions(settings), "browser_agent": shutil.which("claude") is not None,
        "paused": pause["why"] if pause else "", "paused_until": pause["until"] if pause else 0,
        "limits": {"emails_per_day": settings.outreach_emails_per_day, "email_gap_s": settings.outreach_email_gap_s,
                   "invites_per_day": settings.outreach_invites_per_day,
                   "invites_per_week": settings.outreach_invites_per_week,
                   "people_per_company": settings.outreach_people_per_company,
                   "withdraw_after_days": settings.outreach_withdraw_after_days},
        "today": {"emails": company_outreach.emails_today(settings, now), "invites": sum(at >= today for at in invited),
                  "invites_week": sum(at >= week for at in invited)},
        "people": people,
        "emails": emails,
    }


def send_email(settings: Settings, profile: Profile, client: Any, dry_run: bool) -> Dict[str, Any]:
    send = settings.outreach_send_email
    if send and not company_outreach.public_status(settings)["gmail_configured"]:
        logger.warning("Outreach: OUTREACH_SEND_EMAIL is on but Gmail is not connected (sign in to Google in "
                       "Morrow Connections with the address in your profile), so today's emails are only written, "
                       "not sent.")
        send = False
    room = settings.outreach_emails_per_day - company_outreach.emails_today(settings)
    if room <= 0:
        return {"skipped": "today's email limit is reached"}
    # Research belongs to the pipeline's research:companies stage; this round uses what it found.
    result = company_outreach.run(settings, profile, client, limit=min(50, room), automatic=True,
                                  research=False, dry_run=dry_run, send=send)
    result["mode"] = "send" if send else "drafts"
    return result


def run(settings: Settings, profile: Profile, client: Any, *, dry_run: bool = False, preview: bool = False,
        email: bool = True, linkedin_part: bool = True, any_day: bool = False, now: Optional[float] = None,
        browser: Callable[[Settings], Any] = linkedin_browser) -> Dict[str, Any]:
    now = time.time() if now is None else now
    summary: Dict[str, Any] = {"dry_run": dry_run, "preview": preview}
    weekday = time.localtime(now).tm_wday
    if settings.outreach_weekdays_only and weekday >= 5 and not any_day:
        summary["skipped"] = "it is the weekend (OUTREACH_WEEKDAYS_ONLY)"
        if not dry_run:
            return summary
    company_outreach.initialize(settings.db_path)
    store.initialize(settings.db_path)
    if dry_run:
        summary["sessions"] = sessions(settings)
    if email and not preview:
        try:
            summary["email"] = send_email(settings, profile, client, dry_run)
        except Exception as exc:  # the email part failing must not cost the day's LinkedIn follow-ups
            logger.warning("Outreach: the email part stopped (%s: %s); LinkedIn goes on.", type(exc).__name__, exc)
            summary["email"] = {"failed": str(exc)[:400] if isinstance(exc, ValueError) else type(exc).__name__}
    if not linkedin_part:
        return summary
    if not dry_run and (problem := browser_policy_problem()):
        summary["linkedin"] = {"skipped": problem}
        return summary
    paused = store.paused(settings.db_path, now)
    due = follow_ups(settings, profile, now) if not dry_run else [
        person for person in store.people(settings.db_path, states=store.FOLLOW_UP)
        if person["state"] == "connected" or person["invited_at"] < company_outreach.day_start(now)]
    room = _invite_room(settings, now)
    if dry_run:
        upcoming = targets(settings, profile)
        summary["linkedin"] = {"paused": paused, "follow_ups": len(due), "invites_left": room,
                               "next_companies": [{"company": company["name"], "job": job.get("title", "")}
                                                  for company, job in upcoming[:max(1, -(-room // max(1, settings.outreach_people_per_company)))]],
                               "companies_left": len(upcoming)}
        return summary
    if paused:
        summary["linkedin"] = {"skipped": paused}
        return summary
    if shutil.which("claude") is None:
        summary["linkedin"] = {"skipped": "the LinkedIn part is Claude Code's browser agent: install claude"}
        return summary
    if not due and room <= 0:
        summary["linkedin"] = {"skipped": "nobody to check and no requests left today"}
        return summary
    with browser(settings) as driver:
        checked = check_and_message(driver, settings, profile, due, preview, now) if due else {}
        invited = (invite(driver, settings, profile, room, preview, now)
                   if room > 0 and not store.paused(settings.db_path, now) else {})
    summary["linkedin"] = {"follow_ups": checked, "invites": invited}
    return summary


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python3 -m outreach", description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="what the round would do; no browser, nothing sent")
    parser.add_argument("--preview", action="store_true",
                        help="the LinkedIn agent finds people and checks requests but clicks nothing; no email")
    parser.add_argument("--no-email", action="store_true", help="skip the email part")
    parser.add_argument("--no-linkedin", action="store_true", help="skip the LinkedIn part")
    parser.add_argument("--any-day", action="store_true", help="run on a weekend too")
    parser.add_argument("--force", action="store_true", help="run although OUTREACH is off in .env")
    parser.add_argument("--env", default=None, help="path to the .env file")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    from common import config, llm, profile as profiles
    from common.run import configure_logging, keep_log

    args = parse_args(argv)
    configure_logging(args.verbose)
    try:
        settings = config.load_settings(args.env)
        profile = profiles.load_profile(settings)
    except Exception as exc:
        logger.error("Outreach: could not load settings or profile: %s", exc)
        return EXIT_CONFIG
    if not settings.outreach and not (args.force or args.dry_run or args.preview):
        logger.info("Outreach is off (OUTREACH=false in .env). --dry-run shows what a round would do.")
        return EXIT_OK
    keep_log(settings, "outreach")
    try:
        # DRY_RUN in .env previews outreach like every bot; the dashboard sets it for each run.
        summary = run(settings, profile, llm.build_client(settings), dry_run=args.dry_run or settings.dry_run,
                      preview=args.preview,
                      email=not args.no_email, linkedin_part=not args.no_linkedin, any_day=args.any_day)
    except NeedsHuman as exc:
        logger.error("Outreach: %s", exc)
        return EXIT_LOGIN
    except (ValueError, OSError) as exc:
        logger.error("Outreach: %s", exc)
        return EXIT_FAILED
    logger.info("Outreach: %s", summary)
    return EXIT_OK
