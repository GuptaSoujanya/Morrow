"""The two LinkedIn tasks, done by Claude Code's browser agent in the signed-in LinkedIn browser.

1. invite(): find people who work at the company now (HR or recruiting, and someone who leads
   the job's team) and send each a connection request without a note. Free LinkedIn accounts
   may add a note to three requests a month, so the introduction waits for the message.
2. follow_up(): open each invited person's profile. Pending ones stay pending, or are withdrawn
   when they have waited too long; anyone who accepted gets one message, written here from the
   saved facts and the job, with the resume attached.

The agent only reports; this module checks every report before outreach.flow records it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from common.models import Profile

from . import store

INVITE_ACTIONS = ("invited", "would_invite", "pending", "already_connected", "no_connect")
FOLLOW_UP_RESULTS = ("pending", "withdrawn", "would_withdraw", "messaged", "would_message", "conversation_exists",
                     "not_connected", "unknown")
STOPS = ("limit", "needs_you")

SYSTEM = """You work in a job seeker's own LinkedIn account, in a Chrome window that is already signed in.
You control the browser only through the browser tools.
Rules, in order of importance:
1. Never solve, skip or work around a CAPTCHA, security check or identity verification, and never try
   to get past bot detection. Stop and report status "needs_you".
2. If LinkedIn says you have reached a weekly invitation limit, asks you to confirm you know someone,
   warns about your account or your invitations, or restricts anything, stop at once and report
   status "limit" with LinkedIn's words in "why".
3. Do only what the task says. Never post, comment, like, react, follow, endorse, recommend, apply to
   a job, accept or ignore invitations, or change any setting. Never add a note to an invitation.
4. Stay on linkedin.com in the tab you were given. Never close it.
5. Report exactly what happened. When you are not sure whether something was sent, say "unknown"."""


def _first_name(name: str) -> str:
    first = re.split(r"[\s,]+", str(name or "").strip())[0] if str(name or "").strip() else ""
    return first if re.fullmatch(r"[^\W\d_][^\W\d_'.-]{0,30}", first) else ""


def _about(profile: Profile) -> str:
    """Who they are, from saved facts only: '<title> with N years of experience in A, B and C'."""
    parts = []
    if profile.titles:
        parts.append(profile.titles[0])
    years = profile.total_experience_years
    if years:
        parts.append("with %g years of experience" % years)
    skills = [skill for skill in profile.skills[:3] if skill]
    if skills:
        listed = skills[0] if len(skills) == 1 else "%s and %s" % (", ".join(skills[:-1]), skills[-1])
        parts.append(("in " if years else "skilled in ") + listed)
    return " ".join(parts)


def message(profile: Profile, person: Dict[str, Any], company: str, job: Dict[str, Any]) -> str:
    """The message to someone who accepted: filled in from saved facts, never written by a model."""
    first = _first_name(person.get("name", ""))
    about = _about(profile)
    lines = ["Hi %s, thank you for connecting!" % first if first else "Hi, thank you for connecting!", ""]
    intro = "I'm %s" % profile.full_name if profile.full_name else "I'm reaching out"
    lines.append(intro + (", %s." % about if about else "."))
    if job.get("title") and job.get("url"):
        wanted = "I'm interested in the %s role at %s" % (job["title"], company)
        lines.append(wanted + (" (job ID %s): %s" % (job["job_id"], job["url"]) if job.get("job_id") else ": %s" % job["url"]))
    else:
        lines.append("I'm interested in opportunities at %s that fit my background." % company)
    lines += ["", "I've attached my resume. Would you be open to taking a look, or pointing me to the right "
              "person for this role? Thank you for your time.", "", profile.full_name or ""]
    return "\n".join(lines).strip()


def _wanted(per_company: int) -> Tuple[int, int]:
    """(HR people, team people): two recruiters and one team lead at three, one of each at two."""
    team = 1 if per_company >= 2 else 0
    return per_company - team, team


def invite_prompt(company: Dict[str, Any], job: Dict[str, Any], limit: int, per_company: int,
                  skip: Sequence[Dict[str, Any]], location: str, preview: bool) -> str:
    fields = company.get("fields") or {}

    def first(key: str) -> str:
        found = fields.get(key) or []
        return str(found[0].get("value", "")) if found and isinstance(found[0], dict) else ""

    hr, team = _wanted(per_company)
    page = first("linkedin") if "linkedin.com/company/" in first("linkedin") else ""
    role = job.get("title") or ""
    act = ("This is a PREVIEW. Do NOT click Connect for anyone. Choose the people exactly as you would, "
           "and report each with action \"would_invite\"." if preview else
           "On each chosen person's profile: when there is a Connect button (it may be under \"More\"), click it, then "
           "choose \"Send without a note\" and check the button now reads Pending: report \"invited\". When the profile "
           "shows Pending, report \"pending\"; when it shows Message and \"1st\", they are already a connection: report "
           "\"already_connected\"; when it offers only Follow, report \"no_connect\". In those three cases click nothing.")
    lines = [
        "Company: %s" % company["name"],
        "Its website: %s" % first("website") if first("website") else None,
        "Its LinkedIn page: %s" % page if page else None,
        "The job the candidate wants there: %s" % role if role else None,
        "",
        "Task:",
        "1. Open the company's LinkedIn page%s. Make sure it is this company (name, website, industry); if you "
        "cannot find a page that clearly is, stop and report status \"not_found\"." % (
            " above" if page else " (search LinkedIn for it under Companies)"),
        "2. On its People tab, search for people who work at %s NOW (their current position is there):" % company["name"],
        "   - up to %d in recruiting: recruiter, talent acquisition, HR, people team;" % hr,
        "   - up to %d who manages or leads the team the job%s belongs to (for example an engineering manager or "
        "team lead)." % (team, ' "%s"' % role if role else "") if team else None,
        "   Prefer people in %s. Skip anyone listed under \"Already reached\"." % location if location else
        "   Skip anyone listed under \"Already reached\".",
        "3. " + act,
        "4. Choose at most %d people in total and send at most %d connection requests, then stop." % (per_company, limit),
        "",
        "Already reached at this company (skip them): %s" % (
            "; ".join("%s (%s)" % (p.get("name"), p.get("profile_url")) for p in skip) or "nobody yet"),
        "",
        "When you finish or stop, reply with ONE JSON object and nothing else:",
        '{"status": "done|not_found|limit|needs_you|failed", "why": "one or two sentences", '
        '"company_page": "https://www.linkedin.com/company/...", "people": [{"name": "", '
        '"title": "their current title as shown", "profile_url": "https://www.linkedin.com/in/...", '
        '"group": "hr|team", "action": "%s"}]}' % "|".join(INVITE_ACTIONS),
    ]
    return "\n".join(line for line in lines if line is not None)


def follow_up_prompt(people: Sequence[Dict[str, Any]], resume: Optional[Path], preview: bool) -> str:
    steps = []
    for number, person in enumerate(people, 1):
        steps.append("Person %d: %s, %s\nProfile: %s" % (number, person["name"], person["company"], person["profile_url"]))
        if person.get("withdraw"):
            steps.append("If still Pending: their request has waited too long. %s" % (
                "PREVIEW: do not withdraw; report \"would_withdraw\"." if preview else
                "Click Pending, then Withdraw, confirm, and report \"withdrawn\"."))
        if person.get("message"):
            steps.append("If they are a connection, the message for them, between the lines, exactly as written:\n"
                         "-----\n%s\n-----" % person["message"])
    send = ("PREVIEW: do NOT send anything. When you would send the message, report \"would_message\" instead."
            if preview else
            "Click Message. If the conversation already has any message in it, from them or from you, send nothing "
            "and report \"conversation_exists\". Otherwise type the given message exactly as written%s, click Send, and "
            "check that the message%s now show in the conversation. Report \"messaged\". Send it once only; if you "
            "cannot tell whether it went, do not send it again and report \"unknown\"." % (
                ", attach the file %s with the attach (paperclip) button and the file upload tool, wait until it has "
                "finished uploading" % resume if resume else "",
                " and the attachment" if resume else ""))
    return "\n".join([
        "For each person below, in order, open their profile and look at the buttons under their name:",
        "- Pending: they have not accepted yet. Report \"pending\" unless their entry says otherwise.",
        "- Message, and the profile shows \"1st\": they accepted. " + send,
        "- Connect: the request is gone (declined or expired). Click nothing; report \"not_connected\".",
        "Only a person with a message given below may be messaged.",
        "",
        "\n\n".join(steps),
        "",
        "When you finish or stop, reply with ONE JSON object and nothing else:",
        '{"status": "done|limit|needs_you|failed", "why": "one or two sentences", "people": '
        '[{"profile_url": "https://www.linkedin.com/in/...", "result": "%s", "why": ""}]}' % "|".join(FOLLOW_UP_RESULTS),
    ])


def _status(report: Optional[Dict[str, Any]], allowed: Sequence[str]) -> str:
    status = str((report or {}).get("status") or "")
    return status if status in allowed else ""


def invited_people(report: Optional[Dict[str, Any]], company: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """(status, people) from an invite report; people without a real profile link or a known action are dropped."""
    status = _status(report, ("done", "not_found", "limit", "needs_you", "failed"))
    found: List[Dict[str, Any]] = []
    seen = set()
    for item in (report or {}).get("people") or []:
        if not isinstance(item, dict):
            continue
        url = store.profile_url(item.get("profile_url"))
        action = str(item.get("action") or "")
        name = " ".join(str(item.get("name") or "").split())
        if not url or url in seen or action not in INVITE_ACTIONS or not name:
            continue
        seen.add(url)
        group = item.get("group") if item.get("group") in ("hr", "team") else ""
        found.append({"name": name[:200], "title": " ".join(str(item.get("title") or "").split())[:300],
                      "profile_url": url, "group": group, "action": action})
    return status, found


def follow_up_results(report: Optional[Dict[str, Any]]) -> Tuple[str, Dict[str, Dict[str, str]]]:
    """(status, {profile_url: {"result", "why"}}) from a follow-up report."""
    status = _status(report, ("done", "limit", "needs_you", "failed"))
    results: Dict[str, Dict[str, str]] = {}
    for item in (report or {}).get("people") or []:
        if not isinstance(item, dict):
            continue
        url = store.profile_url(item.get("profile_url"))
        result = str(item.get("result") or "")
        if url and result in FOLLOW_UP_RESULTS:
            results[url] = {"result": result, "why": " ".join(str(item.get("why") or "").split())[:400]}
    return status, results


def run_task(driver: Any, settings: Any, label: str, prompt: Callable[[Optional[Path]], str],
             resume: Optional[Path] = None) -> Tuple[Optional[Dict[str, Any]], str, Path]:
    """One agent task in the LinkedIn browser: (report, problem, workdir). The report and prompt are kept.

    prompt(path) builds the task; path is the resume's copy in the task's own folder, the only place
    the browser may upload from (browser_agent.stage_files), or None without a resume.
    """
    from common.shared_files import atomic_write_text
    from sites_bot import browser_agent

    workdir = browser_agent.workdir_for(settings, "outreach %s" % label)
    copy = (workdir / resume.name).resolve() if resume is not None else None
    run = browser_agent.run_agent(driver, settings, prompt(copy), workdir, (resume,) if resume else (), system=SYSTEM)
    workdir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(workdir / "outreach-report.json",
                      json.dumps({"label": label, "report": run.report, "problem": run.problem,
                                  "seconds": run.seconds, "cost_usd": run.cost_usd}, indent=2, ensure_ascii=False))
    return run.report, run.problem, workdir
