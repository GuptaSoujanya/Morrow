"""Environment-backed runtime configuration."""

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import Settings
from . import paths


logger = logging.getLogger(__name__)


def _env_int(key: str, default: int) -> int:
    """Read an integer environment value, retaining the default if invalid."""
    value = os.getenv(key)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("Invalid integer for %s: %r; using default %r", key, value, default)
        return default


def _env_float(key: str, default: float) -> float:
    """Read a float environment value, retaining the default if invalid."""
    value = os.getenv(key)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError:
        logger.warning("Invalid float for %s: %r; using default %r", key, value, default)
        return default


def _env_application_limit(key: str, default: int) -> Optional[int]:
    value = os.getenv(key, "").strip()
    if value.casefold() == "all":
        return None
    return _env_int(key, default) if value else default


def _env_bool(key: str, default: bool, invalid: Optional[bool] = None) -> bool:
    """Read a conventional boolean environment value.

    ``invalid`` is used for an unrecognised value; it defaults to ``default``.
    """
    value = os.getenv(key)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    fallback = default if invalid is None else invalid
    logger.warning("Invalid boolean for %s: %r; using %r", key, value, fallback)
    return fallback


def _env_list(key: str, default: List[str]) -> List[str]:
    """Read a comma-separated list, retaining the default when missing."""
    value = os.getenv(key)
    if value is None:
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


def _absolute_path(value: str, repo_root: Path) -> str:
    if not value:
        return value
    # user/... and database/... follow MORROW_USER_DIR and MORROW_DATABASE_DIR.
    return str(paths.resolve(value, repo_root).resolve())


def load_settings(
    env_path: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> Settings:
    """Load settings from dotenv, the environment, and final CLI overrides."""
    try:
        from dotenv import load_dotenv
    except ImportError as exc:
        raise ImportError(
            "python-dotenv is required to load settings; install it with "
            "`pip install python-dotenv`."
        ) from exc

    if env_path is None:
        load_dotenv()
    else:
        load_dotenv(dotenv_path=env_path)

    defaults = Settings()
    values: Dict[str, Any] = {
        "email": os.getenv("NAUKRI_EMAIL", defaults.email),
        "password": os.getenv("NAUKRI_PASSWORD", defaults.password),
        "profile_path": os.getenv("PROFILE_PATH", defaults.profile_path),
        "resume_path": os.getenv("RESUME_PATH", defaults.resume_path),
        "db_path": os.getenv("DB_PATH") or defaults.db_path,
        "daily_quota": _env_int("DAILY_QUOTA", defaults.daily_quota),
        "target_applications": _env_application_limit(
            "TARGET_APPLICATIONS", Settings.target_applications
        ),
        "max_candidates": _env_int("MAX_CANDIDATES", defaults.max_candidates),
        "llm_rank_top_n": _env_int("LLM_RANK_TOP_N", defaults.llm_rank_top_n),
        "min_score": _env_float("MIN_SCORE", defaults.min_score),
        "max_days_old": _env_int("MAX_DAYS_OLD", defaults.max_days_old),
        "max_years_over": _env_float("MAX_YEARS_OVER", defaults.max_years_over),
        "max_per_company": _env_int("MAX_PER_COMPANY", defaults.max_per_company),
        "exclude_titles": _env_list("EXCLUDE_TITLES", defaults.exclude_titles),
        "exclude_skills": _env_list("EXCLUDE_SKILLS", defaults.exclude_skills),
        "run_window": os.getenv("RUN_WINDOW", defaults.run_window),
        "run_days": os.getenv("RUN_DAYS", defaults.run_days),
        "run_timezone": os.getenv("RUN_TIMEZONE", defaults.run_timezone),
        "reply_inboxes": _env_list("REPLY_INBOXES", defaults.reply_inboxes),
        "max_empty_searches": _env_int(
            "MAX_EMPTY_SEARCHES", defaults.max_empty_searches
        ),
        "user_agent": os.getenv("USER_AGENT", defaults.user_agent),
        "search_experience_years": _env_int(
            "SEARCH_EXPERIENCE_YEARS", defaults.search_experience_years
        ),
        "max_answer_chars": _env_int(
            "MAX_ANSWER_CHARS", defaults.max_answer_chars
        ),
        "browser_profile_dir": os.getenv(
            "BROWSER_PROFILE_DIR", defaults.browser_profile_dir
        ),
        "apply_delay_min_s": _env_float(
            "APPLY_DELAY_MIN_S", defaults.apply_delay_min_s
        ),
        "apply_delay_max_s": _env_float(
            "APPLY_DELAY_MAX_S", defaults.apply_delay_max_s
        ),
        "min_llm_rank_coverage": _env_float(
            "MIN_LLM_RANK_COVERAGE", defaults.min_llm_rank_coverage
        ),
        "default_skill_experience_years": _env_float(
            "DEFAULT_SKILL_EXPERIENCE_YEARS",
            defaults.default_skill_experience_years,
        ),
        "skill_years_from_total": _env_bool("SKILL_YEARS_FROM_TOTAL", defaults.skill_years_from_total),
        "llm_rank_batch_size": _env_int(
            "LLM_RANK_BATCH_SIZE", defaults.llm_rank_batch_size
        ),
        "llm_rank_workers": _env_int("LLM_RANK_WORKERS", defaults.llm_rank_workers),
        "keywords": _env_list("KEYWORDS", defaults.keywords),
        "location": os.getenv("LOCATION", defaults.location),
        "any_location": _env_bool("ANY_LOCATION", defaults.any_location),
        "pages_per_keyword": _env_int(
            "PAGES_PER_KEYWORD", defaults.pages_per_keyword
        ),
        "headless": _env_bool("HEADLESS", defaults.headless),
        "background": _env_bool("BACKGROUND", defaults.background),
        # A typo must not turn a dry run into a live one.
        "dry_run": _env_bool("DRY_RUN", defaults.dry_run, invalid=True),
        "llm_backend": os.getenv("LLM_BACKEND", defaults.llm_backend),
        "llm_model": os.getenv("LLM_MODEL", defaults.llm_model),
        "llm_base_url": os.getenv("LLM_BASE_URL", defaults.llm_base_url),
        "llm_api_key": os.getenv("LLM_API_KEY", defaults.llm_api_key),
        "opencode_go_api_key": os.getenv("OPENCODE_GO_API_KEY", defaults.opencode_go_api_key),
        "opencode_go_model": os.getenv("OPENCODE_GO_MODEL", defaults.opencode_go_model),
        "llm_timeout_s": _env_int("LLM_TIMEOUT_S", defaults.llm_timeout_s),
        "answer_mode": os.getenv("ANSWER_MODE", defaults.answer_mode),
        "judge_answers": _env_bool("JUDGE_ANSWERS", defaults.judge_answers),
        "profile_update_state_path": os.getenv(
            "PROFILE_UPDATE_STATE_PATH", defaults.profile_update_state_path
        ),
        "screenshot_dir": os.getenv("SCREENSHOT_DIR", defaults.screenshot_dir),
        "max_start_delay_s": _env_int(
            "MAX_START_DELAY_SECONDS", defaults.max_start_delay_s
        ),
        "telegram_bot_token": os.getenv(
            "TELEGRAM_BOT_TOKEN", defaults.telegram_bot_token
        ),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", defaults.telegram_chat_id),
        "resume_out_dir": os.getenv("RESUME_OUT_DIR", defaults.resume_out_dir),
        "resume_file_name": os.getenv("RESUME_FILE_NAME", defaults.resume_file_name),
        "tex_compiler": os.getenv("TEX_COMPILER", defaults.tex_compiler),
        "tailor_resume": _env_bool("TAILOR_RESUME", defaults.tailor_resume),
        "upload_resume_daily": _env_bool(
            "UPLOAD_RESUME_DAILY", defaults.upload_resume_daily
        ),
        "data_dir": os.getenv("DATA_DIR", defaults.data_dir),
        "external_apply": _env_bool("EXTERNAL_APPLY", defaults.external_apply),
        "external_apply_limit": _env_application_limit(
            "EXTERNAL_APPLY_LIMIT", Settings.external_apply_limit
        ),
        "google_email": os.getenv("GOOGLE_EMAIL", defaults.google_email),
        "google_password": os.getenv("GOOGLE_PASSWORD", defaults.google_password),
        "company_site_email": os.getenv("COMPANY_SITE_EMAIL", defaults.company_site_email),
        "company_site_password": os.getenv("COMPANY_SITE_PASSWORD", defaults.company_site_password),
        "env_file": env_path or defaults.env_file,
        "browser_agent": _env_bool("BROWSER_AGENT", defaults.browser_agent),
        "browser_agent_limit": _env_int("BROWSER_AGENT_LIMIT", defaults.browser_agent_limit),
        "browser_agent_timeout_s": _env_int("BROWSER_AGENT_TIMEOUT_S", defaults.browser_agent_timeout_s),
        "browser_agent_budget_usd": _env_float("BROWSER_AGENT_BUDGET_USD", defaults.browser_agent_budget_usd),
        "browser_agent_model": os.getenv("BROWSER_AGENT_MODEL", defaults.browser_agent_model),
        "browser_agent_mcp": os.getenv("BROWSER_AGENT_MCP", defaults.browser_agent_mcp) or defaults.browser_agent_mcp,
        "profile_agent_timeout_s": _env_int("PROFILE_AGENT_TIMEOUT_S", defaults.profile_agent_timeout_s),
        "profile_agent_budget_usd": _env_float("PROFILE_AGENT_BUDGET_USD", defaults.profile_agent_budget_usd),
        "profile_repair_passes": _env_int("PROFILE_REPAIR_PASSES", defaults.profile_repair_passes),
        "profile_review_days": _env_int("PROFILE_REVIEW_DAYS", defaults.profile_review_days),
        "platforms": os.getenv("PLATFORMS", defaults.platforms),
        "platform_limit": _env_application_limit("PLATFORM_LIMIT", Settings.platform_limit),
        "startup_jobs": _env_bool("STARTUP_JOBS", defaults.startup_jobs),
        "autofix": _env_bool("AUTOFIX", defaults.autofix),
        "leads_auto_reply": _env_bool("LEADS_AUTO_REPLY", defaults.leads_auto_reply),
        "leads_days": _env_int("LEADS_DAYS", defaults.leads_days),
        "leads_limit": _env_int("LEADS_LIMIT", defaults.leads_limit),
        "cold_email_from": os.getenv("COLD_EMAIL_FROM", defaults.cold_email_from),
        "gmail_app_password": os.getenv("GMAIL_APP_PASSWORD", defaults.gmail_app_password).replace(" ", ""),
        "cold_email_limit": _env_int("COLD_EMAIL_LIMIT", defaults.cold_email_limit),
        "outreach": _env_bool("OUTREACH", defaults.outreach),
        "outreach_send_email": _env_bool("OUTREACH_SEND_EMAIL", defaults.outreach_send_email),
        "outreach_emails_per_day": _env_int("OUTREACH_EMAILS_PER_DAY", defaults.outreach_emails_per_day),
        "outreach_email_gap_s": _env_int("OUTREACH_EMAIL_GAP_S", defaults.outreach_email_gap_s),
        "outreach_invites_per_day": _env_int("OUTREACH_INVITES_PER_DAY", defaults.outreach_invites_per_day),
        "outreach_invites_per_week": _env_int("OUTREACH_INVITES_PER_WEEK", defaults.outreach_invites_per_week),
        "outreach_people_per_company": _env_int("OUTREACH_PEOPLE_PER_COMPANY", defaults.outreach_people_per_company),
        "outreach_withdraw_after_days": _env_int("OUTREACH_WITHDRAW_AFTER_DAYS", defaults.outreach_withdraw_after_days),
        "outreach_weekdays_only": _env_bool("OUTREACH_WEEKDAYS_ONLY", defaults.outreach_weekdays_only),
        "report_dir": os.getenv("REPORT_DIR", defaults.report_dir),
        "course_dir": os.getenv("COURSE_DIR", defaults.course_dir),
        "course_start_date": os.getenv("COURSE_START_DATE", defaults.course_start_date),
    }
    if overrides:
        values.update(overrides)

    for limit_key in ("target_applications", "platform_limit", "external_apply_limit"):
        limit = values[limit_key]
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError(f"{limit_key.upper()} must be a non-negative integer or 'all'")

    repo_root = Path(__file__).resolve().parent.parent
    for path_key in (
        "env_file",
        "browser_profile_dir",
        "profile_path",
        "resume_path",
        "db_path",
        "profile_update_state_path",
        "screenshot_dir",
        "resume_out_dir",
        "data_dir",
        "report_dir",
        "course_dir",
    ):
        path_value = values[path_key]
        if not isinstance(path_value, str):
            raise TypeError("%s override must be a string" % path_key)
        values[path_key] = _absolute_path(path_value, repo_root)
    from .connections import managed_profile, read_metadata
    if managed_profile(values["browser_profile_dir"]):
        values["session_only"] = True
        google = read_metadata(Path(values["browser_profile_dir"])).get("google", {})
        if isinstance(google, dict) and google.get("state") == "connected":
            # An optional blank hint must not revive a different account from
            # the old .env. The managed runtime verifies the saved session.
            values["google_email"] = google.get("verified_account") or ""
    return Settings(**values)


def write_env_value(env_file: str, key: str, value: str) -> None:
    """Set KEY=value in the .env file, replacing an existing line or adding one."""
    path = Path(env_file)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    entry = "%s=%s" % (key, value)
    for index, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == key:
            lines[index] = entry
            break
    else:
        lines.append(entry)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[key] = value
