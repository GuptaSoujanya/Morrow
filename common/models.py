"""Shared data contracts for the Naukri auto-apply pipeline.

Every other module in this package imports from here. Nothing in this module
imports from the rest of the package, so it can never participate in a cycle.

Python 3.9 compatible: use typing.Optional / List / Dict, never PEP-604 unions.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


@dataclass
class JobPosting:
    """A single job card collected from Naukri, before any ranking."""

    job_id: str
    url: str
    title: str = ""
    company: str = ""
    location: str = ""
    experience: str = ""
    salary: str = ""
    description: str = ""
    tags: List[str] = field(default_factory=list)
    # Raw freshness label as rendered on the card, e.g. "3 days ago", "Just now".
    posted_label: str = ""
    # Parsed from posted_label. None means "unknown", which is NOT the same as 0.
    posted_days_ago: Optional[float] = None
    # Provenance: "search:<keyword>" or "recommended:<tab_id>".
    source: str = ""
    collected_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def text_blob(self) -> str:
        """Everything worth matching against the resume, lowercased."""
        parts = [
            self.title,
            self.company,
            self.location,
            self.experience,
            self.description,
            " ".join(self.tags),
        ]
        return " ".join(p for p in parts if p).lower()


class Verdict:
    STRONG = "strong"
    POSSIBLE = "possible"
    WEAK = "weak"


@dataclass
class ScoredJob:
    """A JobPosting with a relevance score derived from the user's resume."""

    job: JobPosting
    score: float = 0.0           # final blended score, 0-100
    lexical_score: float = 0.0   # cheap skill/title overlap, 0-100
    llm_score: Optional[float] = None  # None when the LLM did not rate this job
    reasons: List[str] = field(default_factory=list)
    verdict: str = Verdict.WEAK
    gaps: List[str] = field(default_factory=list)  # what the job asks that the profile lacks


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------


class ApplyStatus:
    """Outcome of a single apply attempt.

    Only APPLIED counts as an application; any status in MAY_CONSUME_QUOTA can
    still have spent a Naukri slot (see there). EXTERNAL_SKIPPED exists because Naukri's
    "Apply on company site" button navigates off-site and applies to nothing on
    Naukri -- the legacy scripts counted that as success, which is why their
    counters drifted from the real 50/day quota.
    """

    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    EXTERNAL_SKIPPED = "external_skipped"
    #: Submitted on the employer's own site and confirmed there. Uses no
    #: Naukri quota, so it is kept apart from APPLIED on purpose.
    APPLIED_EXTERNAL = "applied_external"
    #: Applied on another job board (Hirist, Instahyre, ...) and shown there as
    #: applied after a reload. Uses no Naukri quota.
    APPLIED_PLATFORM = "applied_platform"
    #: The employer's site needed something the bot does not have (an account,
    #: an unanswered question, a required cover letter); it is listed in
    #: user/inputs/company_sites.md for the user to finish.
    EXTERNAL_MANUAL = "external_manual"
    ABSTAINED = "abstained"
    NO_APPLY_BUTTON = "no_apply_button"
    QUOTA_EXPIRED = "quota_expired"
    SESSION_EXPIRED = "session_expired"
    CHATBOT_TIMEOUT = "chatbot_timeout"
    NAUKRI_APPLY_UNCONFIRMED = "naukri_apply_unconfirmed"
    #: Naukri answered the Apply click with "There was an error while
    #: processing your request". Five in a row ended a run at 46 applications
    #: in 24 hours, so it is how Naukri says the day is over.
    NAUKRI_REFUSED = "naukri_refused"
    #: The posting is from the person's current employer (or a company they
    #: listed under never_apply_to). Refused before any page is opened.
    OWN_COMPANY = "own_company"
    ERROR = "error"

    #: Statuses that mean a Naukri application was really submitted.
    CONSUMES_QUOTA = (APPLIED,)

    #: Statuses a result may carry with quota_consumed=True. Naukri debits its
    #: daily allowance the moment it accepts the Apply click, before the
    #: questionnaire opens, so a questionnaire that was abandoned (ABSTAINED,
    #: CHATBOT_TIMEOUT) or whose outcome could not be read (ERROR) has still
    #: spent the slot. On 2026-11-05, 22 such retries plus 27 applications made
    #: up the whole 50-slot day.
    MAY_CONSUME_QUOTA = (APPLIED, ABSTAINED, CHATBOT_TIMEOUT, NAUKRI_APPLY_UNCONFIRMED, ERROR)

    #: Statuses that mean "stop the run immediately".
    TERMINAL = (QUOTA_EXPIRED, SESSION_EXPIRED)


@dataclass
class ApplyResult:
    job_id: str
    url: str
    status: str
    detail: str = ""
    quota_consumed: bool = False
    questions_answered: int = 0
    questions_abstained: int = 0
    at: str = field(default_factory=lambda: datetime.now().isoformat())

    @property
    def ok(self) -> bool:
        return self.status == ApplyStatus.APPLIED


# ---------------------------------------------------------------------------
# Screening answers
# ---------------------------------------------------------------------------


class AnswerSource:
    CACHE = "cache"      # previously resolved and stored in the ledger
    LLM = "llm"          # produced this run by the LLM, grounded in the profile
    PROFILE = "profile"  # read straight off a Profile field, no model involved
    DATA = "data"        # the user's own words, from user/inputs/answers.txt


@dataclass
class Answer:
    text: str
    grounded_in: str = ""          # which profile fact justifies this answer
    source: str = AnswerSource.LLM
    confidence: float = 0.0        # 0-1, informational only


@dataclass
class AnswerResolution:
    """Either an answer, or an explicit refusal to guess.

    ``abstained`` is the safety valve: when the model cannot ground an answer in
    the user's facts file we do NOT submit anything. The caller skips the job.
    """

    answer: Optional[Answer] = None
    abstained: bool = False
    reason: str = ""

    @classmethod
    def abstain(cls, reason: str) -> "AnswerResolution":
        return cls(answer=None, abstained=True, reason=reason)

    @classmethod
    def resolved(cls, answer: Answer) -> "AnswerResolution":
        return cls(answer=answer, abstained=False, reason="")


@dataclass
class ChatbotOutcome:
    completed: bool = False     # questionnaire reached a submitted state
    answered: int = 0
    abstained: int = 0
    reason: str = ""


# ---------------------------------------------------------------------------
# User profile
# ---------------------------------------------------------------------------


@dataclass
class Profile:
    """The user's ground truth.

    Resume-derived fields are populated from the resume; the negotiation fields
    (CTC, notice period, work authorization) do NOT appear in any resume and can
    only come from the YAML facts file. They stay Optional on purpose: an absent
    value must cause an abstain, never an inferred guess.
    """

    full_name: str = ""
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""

    current_location: str = ""
    preferred_locations: List[str] = field(default_factory=list)

    total_experience_years: Optional[float] = None
    current_ctc_lpa: Optional[float] = None
    expected_ctc_lpa: Optional[float] = None
    notice_period_days: Optional[int] = None
    serving_notice: Optional[bool] = None
    willing_to_relocate: Optional[bool] = None
    work_authorization: str = ""
    has_passport: Optional[bool] = None
    highest_qualification: str = ""

    skills: List[str] = field(default_factory=list)
    titles: List[str] = field(default_factory=list)
    #: Years of experience per skill, from `skill_years:` in profile.yaml. A
    #: "years in X" question answers from here before any blanket rule.
    skill_years: Dict[str, float] = field(default_factory=dict)

    resume_text: str = ""
    #: Free-form extra facts from the YAML, surfaced to the LLM verbatim.
    extra_facts: Dict[str, Any] = field(default_factory=dict)

    def known_facts(self) -> Dict[str, Any]:
        """Only the facts that are actually known.

        This is what gets sent to the LLM. Absent fields are omitted rather than
        sent as null, so the model is never tempted to fill in a blank.
        """
        candidate: Dict[str, Any] = {
            "full_name": self.full_name,
            "email": self.email,
            "phone": self.phone,
            "current_location": self.current_location,
            "preferred_locations": self.preferred_locations,
            "total_experience_years": self.total_experience_years,
            "current_ctc_lpa": self.current_ctc_lpa,
            "expected_ctc_lpa": self.expected_ctc_lpa,
            "notice_period_days": self.notice_period_days,
            "serving_notice": self.serving_notice,
            "willing_to_relocate": self.willing_to_relocate,
            "work_authorization": self.work_authorization,
            "has_passport": self.has_passport,
            "highest_qualification": self.highest_qualification,
            "skills": self.skills,
            "titles": self.titles,
            "skill_years": self.skill_years,
        }
        known: Dict[str, Any] = {}
        for key, value in candidate.items():
            if value is None:
                continue
            if isinstance(value, (str, list, dict)) and len(value) == 0:
                continue
            known[key] = value
        for key, value in self.extra_facts.items():
            if value is not None:
                known[key] = value
        return known


# ---------------------------------------------------------------------------
# Runtime settings
# ---------------------------------------------------------------------------


class AnswerMode:
    AUTO = "auto"        # submit grounded answers without asking
    PROPOSE = "propose"  # log what would be submitted, then abstain
    ASK = "ask"          # pause for the human on every unknown question


class LLMBackend:
    CLAUDE_CLI = "claude-cli"
    CODEX_CLI = "codex-cli"
    KIRO_CLI = "kiro-cli"
    ANTHROPIC = "anthropic"
    # Any OpenAI-compatible chat API: Ollama or LM Studio here, or OpenAI, Groq, OpenRouter, Gemini.
    OPENAI = "openai"
    OPENCODE_GO = "opencode-go"
    NONE = "none"


#: Title words that mark a posting as the wrong level or the wrong line of work
#: for this profile. Matched word-bounded and case-insensitively; EXCLUDE_TITLES
#: in .env replaces the list, an empty value disables it.
DEFAULT_EXCLUDE_TITLES = (
    "Senior", "Sr", "Lead", "Staff", "Principal", "Head", "Architect",
    "Intern", "QA", "SDET", "Data Analyst",
)

#: Stacks a posting is dropped for when its title or tags name one and the
#: profile does not list it. Generic KEYWORDS ("Software Engineer", "Backend
#: Developer") return every stack, and on 2026-11-03 310 of 892 applied jobs
#: were Java, Spring, .NET, Go, Angular or Django shops the resume could not
#: cover. A description-only mention ("Java a plus") never cuts. EXCLUDE_SKILLS
#: in .env replaces the list, an empty value disables it.
DEFAULT_EXCLUDE_SKILLS = (
    "Java", "Spring", "Spring Boot", ".NET", "C#", "Golang", "Go", "Angular",
    "Django", "Flask", "Ruby", "PHP", "Kotlin", "Swift",
)

#: How long an application counts as open for the per-company cap: with no
#: reply in this many days the role is treated as gone and stops counting.
OPEN_APPLICATION_DAYS = 30


@dataclass
class Settings:
    email: str = ""
    password: str = ""

    profile_path: str = "user/inputs/profile.yaml"
    resume_path: str = ""
    db_path: str = "user/db/naukri_bot.db"

    daily_quota: int = 50
    target_applications: Optional[int] = 50
    max_candidates: int = 400
    llm_rank_top_n: int = 150
    # The one score gate. Setup writes it into a fresh .env (local_setup.VOLUME_DEFAULTS) and the
    # dashboard counts applications against it (web.state), so all three read it from here. It was
    # 55 while setup wrote 40 and the dashboard assumed 70; the 2026-11-12 audit found 1768 of 1889
    # applications sent under the bar, and three different bars to be under.
    min_score: float = 65.0
    max_days_old: int = 7
    # A posting whose stated experience minimum (card label, else "N+ years of
    # experience" in the description) exceeds the candidate's years by more than
    # this is dropped before ranking, and a candidate the model flags with such
    # a gap, or with senior/staff-level experience, is dropped after it. The
    # 2026-11-03 run applied to 218 jobs wanting more than 3 years against a
    # 2.9-year profile on a 10-point penalty alone. Negative disables the gate.
    max_years_over: float = 1.0

    # Most applications open at one company at a time, counted from the ledger
    # over the last OPEN_APPLICATION_DAYS across every bot, so one prolific
    # poster's near-duplicate listings cannot take a large share of the day
    # and the same employer is not asked twice on the same morning. 0 disables.
    max_per_company: int = 2
    # Postings whose title carries any of these words are dropped before
    # ranking (see DEFAULT_EXCLUDE_TITLES). Empty disables the filter.
    exclude_titles: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_TITLES))
    # Postings whose title or tags name one of these stacks are dropped before
    # ranking unless the profile lists it (see DEFAULT_EXCLUDE_SKILLS).
    exclude_skills: List[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_SKILLS))
    # When the bots may apply: a "HH:MM-HH:MM" window in run_timezone on
    # run_days ("mon-fri", or a comma list such as "mon,tue,thu"). Outside it a
    # run stops before opening a browser. An empty window allows any time.
    run_window: str = "10:00-18:00"
    run_days: str = "mon-fri"
    run_timezone: str = "Asia/Kolkata"
    # Inboxes the reply scanner reads besides the account's own: "address" uses
    # GMAIL_APP_PASSWORD, "address:app password" its own. REPLY_INBOXES in .env.
    reply_inboxes: List[str] = field(default_factory=list)
    # Years to answer for any "how many years of experience in X" question,
    # whatever X is. The LLM cannot do this: it is told to answer only from
    # the facts and never infer, and it correctly refuses to claim experience
    # in a technology the resume does not mention. 0 disables the rule and
    # those questions go back to abstaining.
    default_skill_experience_years: float = 0.0
    # Narrower than the rule above: a "years in X" question is answered with
    # total_experience_years only when X is a skill listed in the profile, so
    # Python on a three-year resume gets 3 and Kubernetes still abstains.
    skill_years_from_total: bool = False
    # Smallest share of ranked jobs that must carry a real LLM score before
    # any application is sent. A lexical score and a blended score are not
    # the same quantity, so min_score means something different once the LLM
    # drops out, and applying anyway spends quota against a bar the user
    # never chose. 0 allows a fully lexical run.
    min_llm_rank_coverage: float = 0.5
    # Directory for a persistent browser profile, so the Naukri session
    # survives between runs and the login form is not touched at all on most
    # mornings. That form intermittently reports itself as not interactable and
    # has cost two runs. Empty disables it and every run logs in afresh.
    browser_profile_dir: str = "user/browser/naukri"
    # Managed onboarding profiles reuse sign-in only. Expired sessions require
    # reconnecting; automation never falls back to typing stored passwords.
    session_only: bool = False
    # Override the browser's User-Agent header. Empty means send the browser's
    # own, which is the only value guaranteed to agree with what JavaScript
    # reports. A pinned string goes stale: the bot claimed Chrome 131 while
    # running Chrome 154, and navigator.userAgentData reports the real version,
    # so the mismatch was an automation signal rather than a disguise.
    user_agent: str = ""
    # Longest answer submitted to a screening question. The old fixed 600 cut
    # a long-form answer mid-word -- "...dynamic prompt templates with gr" --
    # and sent it to an employer.
    max_answer_chars: int = 1200
    # Years of experience to filter searches by, so Naukri returns only jobs
    # whose range includes it. Measured on 8 October: the unfiltered endpoint
    # returned 40-70% of cards with a range covering three years, the filtered
    # slug returned about 100%, for the same number of page loads. 0 disables.
    search_experience_years: int = 0
    # Random pause between successful applications. Applying back to back is the
    # most machine-like thing the bot does; Naukri's terms do not permit
    # automation at all, so looking like a person browsing matters. 0 disables.
    apply_delay_min_s: float = 10.0
    apply_delay_max_s: float = 30.0
    # Consecutive keyword searches returning nothing before search collection
    # is abandoned. When Naukri's search page is down every search waits the
    # full render timeout and returns nothing, so 21 keywords cost about 14
    # minutes of requests against a failing endpoint. 0 disables the guard.
    max_empty_searches: int = 3
    # Jobs per LLM ranking call. Larger batches mean fewer sequential calls
    # and a much shorter run, at the cost of a bigger prompt per call.
    llm_rank_batch_size: int = 20
    # Ranking calls run side by side. One at a time, 150 jobs took six minutes,
    # which is why most collected jobs were never ranked at all.
    llm_rank_workers: int = 3

    keywords: List[str] = field(default_factory=list)
    location: str = ""
    # Search every city and score them all alike: the profile's preferred
    # locations stop being a bonus or a penalty while ranking.
    any_location: bool = False
    pages_per_keyword: int = 3

    headless: bool = False
    # Legacy BACKGROUND also means a browser with no desktop window. Modern
    # headless Chrome reuses the same profile; a site may still need a visible
    # sign-in to answer a security check. Moving a headed window off-screen
    # cannot prevent tab switches from taking desktop focus.
    background: bool = False
    dry_run: bool = False

    llm_backend: str = LLMBackend.CLAUDE_CLI
    llm_model: str = ""
    # LLM_BACKEND=openai: the server's address (empty: api.openai.com) and its key
    # (empty for a server on this computer such as Ollama).
    llm_base_url: str = ""
    llm_api_key: str = ""
    opencode_go_api_key: str = field(default="", repr=False)
    opencode_go_model: str = ""  # Empty selects the adapter's default.
    llm_timeout_s: int = 90
    answer_mode: str = AnswerMode.AUTO
    # A question no fact answers gets a second, judged pass in auto mode: 0 years
    # for a skill never named, N/A for a premise the facts make false, Other when
    # the list lacks your value. Each judged answer is written to answers.txt.
    # A required long answer on a company form is written from resume + posting.
    judge_answers: bool = True

    # Profile updater (python3 -m naukri_bot.update_profile): memory of which
    # daily slots already ran, where a failure screenshot goes, a random wait
    # before a scheduled run starts, and an optional Telegram bot for failure
    # alerts. Both Telegram values empty disables alerts.
    profile_update_state_path: str = "user/logs/profile_update.json"
    screenshot_dir: str = "user/screenshots"
    max_start_delay_s: int = 0
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Resume tailoring and upload. resume_path (above) must point at the
    # LaTeX source for these to work; the PDFs are compiled from it.
    resume_out_dir: str = "user/resume/out"
    # Recruiter-visible file name. Empty derives "First_Last_Resume.pdf" from
    # the name in the resume header.
    resume_file_name: str = ""
    tex_compiler: str = ""
    tailor_resume: bool = False
    upload_resume_daily: bool = False
    # Everything the user types for the bot lives under data_dir: profile.yaml
    # (facts), answers.txt (their own answers to screening questions, plus the
    # ones the bot could not answer, left there to be filled in) and
    # company_sites.md (employer-site applications waiting for a person).
    data_dir: str = "user/inputs"
    # Apply on the employer's own site when Naukri's button leaves Naukri: fill
    # the form from the facts and answers, attach the resume, and submit only
    # when every required field is answered. Off, such roles only reach the
    # worklist file, as before.
    external_apply: bool = False
    # Employer-site applications attempted per run. Each takes a few minutes
    # and opens a site the bot has never seen, so the number stays small.
    external_apply_limit: Optional[int] = 5
    # The Google account to pick when a career site offers "Continue with
    # Google". Each run with EXTERNAL_APPLY first makes sure the bot's browser
    # is signed in to it: the email is typed, then the password when one is
    # set, and a passkey, phone prompt or code is left to a person.
    google_email: str = ""
    google_password: str = ""
    # Career sites that want an account of their own (Workday, iCIMS, ...) get
    # this email and password. The email falls back to GOOGLE_EMAIL, then
    # NAUKRI_EMAIL; an empty password is generated once and written to env_file.
    company_site_email: str = ""
    company_site_password: str = ""
    # The .env these settings came from, so generated values can be saved back.
    env_file: str = ".env"
    # When the scripted filler stops short on a company site, Claude Code (the
    # local `claude` login) takes over the same Chrome window through a
    # Playwright MCP server attached over CDP, works the form from the same
    # facts, and stops at captchas and emailed codes. Its "submitted" counts only
    # when the confirmation it quotes is on the page. Tasks per run, seconds and
    # dollars per task, and an optional model alias.
    browser_agent: bool = False
    browser_agent_limit: int = 5
    browser_agent_timeout_s: int = 600
    # Optional app-set dollar cap for an application task. 0 omits the cap.
    browser_agent_budget_usd: float = 5.0
    browser_agent_model: str = ""
    # The MCP server command, pinned so a run never waits on a fresh download.
    browser_agent_mcp: str = "npx -y @playwright/mcp@0.0.83"
    #: The profile agent audits, edits and re-reads every section, so it gets more room than an apply task.
    profile_agent_timeout_s: int = 2400
    profile_agent_budget_usd: float = 10.0
    #: Extra agent passes that re-edit only the sections the reloaded page did not show. 0 turns them off.
    profile_repair_passes: int = 1
    #: How often a scheduled Naukri run (--if-due) also reviews the whole profile with the agent, in days
    #: since the last confirmed review. 0 leaves the schedule to the headline toggle only.
    profile_review_days: int = 1
    # Other job boards (python3 -m sites_bot.platforms): which ones a run works
    # on by default, and applications per board per run.
    platforms: str = "hirist,instahyre"
    platform_limit: Optional[int] = 10
    native_board_only: bool = False
    # Startup jobs (python3 -m sites_bot.startup_jobs): YC posts and HN "Who is hiring?".
    startup_jobs: bool = False
    # python3 -m diagnose.autofix: apply the audit's settings and answer fixes and hand the code
    # fixes to a local coding CLI. False keeps the stage as a report of what would change.
    autofix: bool = True
    # Leads (python3 -m leads): recruiter messages on the boards and hiring mail in Gmail.
    # leads_auto_reply lets the bots answer them (board threads through the browser agent,
    # mail through Gmail SMTP); False records every lead and writes drafts only. leads_days is how
    # far back a run looks (yesterday and today by default); leads_limit caps answers per run per source.
    leads_auto_reply: bool = True
    leads_days: int = 2
    leads_limit: int = 10
    # Cold emails (python3 -m sites_bot.cold_email): drafts only, never sent.
    # The sender address (empty: GOOGLE_EMAIL, then NAUKRI_EMAIL), its Gmail app
    # password for putting drafts in Gmail (empty: .eml files only), drafts per run.
    cold_email_from: str = ""
    gmail_app_password: str = ""
    cold_email_limit: int = 10
    # Outreach (python3 -m outreach): each weekday, emails to the researched companies' published
    # hiring addresses, LinkedIn connection requests to their HR and the job's team, and the next
    # day a message with the job and resume to everyone who accepted. Off until outreach is on.
    # outreach_send_email off leaves the emails as Gmail drafts for review; on sends them over
    # Gmail SMTP (gmail_app_password). The limits keep Gmail and LinkedIn from treating the
    # account as a spammer's: LinkedIn restricts accounts that send many requests or use tools.
    outreach: bool = False
    outreach_send_email: bool = False
    outreach_emails_per_day: int = 15
    #: Seconds between two sent emails, varied by half either way.
    outreach_email_gap_s: int = 120
    outreach_invites_per_day: int = 10
    outreach_invites_per_week: int = 50
    outreach_people_per_company: int = 3
    #: A connection request still pending after this many days is withdrawn: pending ones count against you.
    outreach_withdraw_after_days: int = 21
    outreach_weekdays_only: bool = True
    # One Markdown report per day: what ran, what was applied to, what is left.
    report_dir: str = "user/reports"
    # The study site in database/course/; the report names one module of its plan a day.
    course_dir: str = "database/course"
    # YYYY-MM-DD the plan began; empty means the day the first report was written.
    course_start_date: str = ""

    def __post_init__(self) -> None:
        # Normalize before login code decides whether a person can see and
        # interact with the browser. Quiet mode must never wait for invisible
        # manual input merely because it came from the old BACKGROUND flag.
        if self.background:
            self.headless = True

    def validate(self) -> List[str]:
        """Return a list of human-readable problems; empty means usable."""
        problems: List[str] = []
        if not self.session_only and not (self.email and self.password):
            problems.append(
                "no saved Naukri sign-in in this workspace: %s has no connected browser session. "
                "Open the dashboard that belongs to this folder and connect Naukri under Connections, "
                "or set NAUKRI_EMAIL and NAUKRI_PASSWORD in .env" % self.browser_profile_dir
            )
        if self.answer_mode not in (AnswerMode.AUTO, AnswerMode.PROPOSE, AnswerMode.ASK):
            problems.append("unknown answer_mode: %s" % self.answer_mode)
        return problems


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@dataclass
class LoginResult:
    ok: bool = False
    reason: str = ""
    #: True when a human must intervene (captcha / OTP), as opposed to a
    #: recoverable failure such as a slow page.
    needs_manual: bool = False


# ---------------------------------------------------------------------------
# Run summary
# ---------------------------------------------------------------------------


@dataclass
class RunSummary:
    collected: int = 0
    ranked: int = 0
    attempted: int = 0
    applied: int = 0
    skipped_already_applied: int = 0
    skipped_external: int = 0
    skipped_abstained: int = 0
    applied_external: int = 0
    external_manual: int = 0
    errors: int = 0
    # Where the collected jobs went before any was tried, for the daily report.
    too_old: int = 0
    not_ranked: int = 0
    below_score: int = 0
    already_applied: int = 0
    held_back: int = 0
    # Postings from the current employer, dropped before ranking or refused at apply time.
    own_company: int = 0
    outside_preferred_locations: int = 0
    # Skipped because max_per_company applications were already open at that employer.
    capped: int = 0
    eligible: int = 0
    quota_before: int = 0
    quota_after: int = 0
    results: List[ApplyResult] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now().isoformat())
    finished_at: str = ""
    login_required: bool = False
    ranking_coverage_blocked: bool = False
    fresh: int = 0
    board: str = ""
    phase: str = "started"


__all__ = [
    "Answer",
    "AnswerMode",
    "AnswerResolution",
    "AnswerSource",
    "ApplyResult",
    "ApplyStatus",
    "ChatbotOutcome",
    "JobPosting",
    "LLMBackend",
    "LoginResult",
    "Profile",
    "RunSummary",
    "ScoredJob",
    "Settings",
    "Verdict",
]
