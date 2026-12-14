"""Deterministic job ranking before the daily application quota is spent.

The lexical score starts from a 20-point neutral baseline.  It then assigns up
to 40 points for skill overlap (full marks at eight matched profile skills, or
at every skill for a shorter profile), 15 for a preferred-title match, 10 for
experience fit, 5 for location fit, and 10 for freshness.  Clearly wrong
titles receive a 35-point penalty, severe experience mismatches a 10-point
penalty, and non-preferred locations a 3-point penalty.  Unknown freshness is
neutral (5 of 10 points).  Freshness decays from 10 points at 0--1 days to zero
at ``Settings.max_days_old`` (the model default, because the public lexical
scoring contract intentionally has no settings argument).
"""

import logging
import re
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from common import llm
from common.llm import LLMClient
from common.models import JobPosting, Profile, ScoredJob, Settings, Verdict
from .locations import matches_preferred_location


# This module ranks for Naukri, the job boards and the startup bot alike, so its
# lines are not Naukri's: they carry the name of whatever source is being ranked.
logger = logging.getLogger("ranking")


def _who(source: str) -> str:
    return source or "Ranking"


_BASE_SCORE = 20.0
_SKILL_WEIGHT = 40.0
# Matched skills at which the skill component is full. A posting names a
# handful of technologies, not the whole profile: dividing by all 41 listed
# skills gave five matches about 5 of 40 points, and of 5,999 scored jobs none
# reached 80, so the STRONG verdict at 75 was unreachable.
_SKILL_FULL_MARKS = 8
_TITLE_MATCH_BONUS = 15.0
_WRONG_TITLE_PENALTY = 35.0
_EXPERIENCE_FIT_BONUS = 10.0
_EXPERIENCE_MISMATCH_PENALTY = 10.0
_LOCATION_MATCH_BONUS = 5.0
_LOCATION_MISMATCH_PENALTY = 3.0
_FRESHNESS_WEIGHT = 10.0
_UNKNOWN_FRESHNESS_SCORE = 5.0
_LEXICAL_MAX_DAYS_OLD = Settings().max_days_old

_WRONG_TITLES = (
    "sales",
    "bpo",
    "recruiter",
    "hr",
    "manual testing",
    "field",
    "telecaller",
    "insurance",
    "bde",
)
_REMOTE_TERMS = ("remote", "work from home", "wfh")


def _phrase_pattern(phrase: str) -> re.Pattern:
    """Build a case-insensitive, word-bounded pattern for a phrase."""
    return re.compile(r"\b%s\b" % re.escape(phrase.strip()), re.IGNORECASE)


def _parse_experience_range(value: str) -> Optional[Tuple[float, float]]:
    """Parse a Naukri experience label, returning None when it is ambiguous."""
    match = re.search(
        r"(?<!\d)(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*(?:yrs?|years?)\b",
        value,
        re.IGNORECASE,
    )
    if match is None:
        return None
    minimum = float(match.group(1))
    maximum = float(match.group(2))
    if minimum > maximum:
        return None
    return minimum, maximum


_DESCRIPTION_YEARS = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d+(?:\.\d+)?))?\s*(?:years?|yrs?)"
    r"\s*(?:of\s+)?(?:[\w-]+\s+){0,3}?(?:experience|exp\b)",
    re.IGNORECASE,
)
# "Experience: 1 to 3 years", "Experience Required: 2-4 Yrs": the label first, then the figure.
_LABELLED_YEARS = re.compile(
    r"\bexperience(?:\s+required)?\s*[:\-–]\s*(\d+(?:\.\d+)?)\s*(?:\+|plus)?\s*"
    r"(?:(?:-|–|to)\s*\d+(?:\.\d+)?)?\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_BOILERPLATE_YEARS = 15.0
_LEVEL_GAP = re.compile(r"\b(senior|staff|lead|principal|director)[\s-]*level\b", re.IGNORECASE)
_GAP_YEARS = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*\+?\s*(?:(?:-|–|to)\s*\d+(?:\.\d+)?)?\s*(?:years?|yrs?)", re.IGNORECASE)


def required_years(job: JobPosting) -> Optional[float]:
    """The fewest years the posting asks for: the card's range, else the first
    "N+ years of experience" the description states. Figures past 15 are a
    company's age, not a requirement, and are skipped."""
    labelled = _parse_experience_range(job.experience)
    if labelled is not None:
        return labelled[0]
    # The smallest figure, not the first: "With 12 years of experience in fintech, Acme
    # wants 0-2 years" is about the company first and the candidate second.
    text = job.description or ""
    stated = [float(match.group(1)) for pattern in (_DESCRIPTION_YEARS, _LABELLED_YEARS)
              for match in pattern.finditer(text)]
    return min((years for years in stated if years <= _BOILERPLATE_YEARS), default=None)


def years_bound(profile: Profile, settings: Settings) -> Optional[float]:
    if profile.total_experience_years is None or settings.max_years_over < 0:
        return None
    return profile.total_experience_years + settings.max_years_over


def drop_over_experienced(
    jobs: List[JobPosting], profile: Profile, settings: Settings, source: str = ""
) -> Tuple[List[JobPosting], int]:
    """Remove postings that ask for more years than the candidate can claim.

    A hard cut, like EXCLUDE_TITLES: the 10-point lexical penalty and the
    model's "penalise" instruction let 218 jobs wanting more than 3 years
    through on 2026-11-03 against a 2.9-year profile.
    """
    bound = years_bound(profile, settings)
    if bound is None:
        return list(jobs), 0
    kept: List[JobPosting] = []
    dropped = 0
    for job in jobs:
        minimum = required_years(job)
        if minimum is not None and minimum > bound:
            dropped += 1
        else:
            kept.append(job)
    if dropped:
        logger.info(
            "%s: dropped %d of %d postings asking for more than %g years (MAX_YEARS_OVER=%g)",
            _who(source),
            dropped,
            len(jobs),
            bound,
            settings.max_years_over,
        )
    return kept, dropped


def experience_gap(gaps: List[str], bound: Optional[float]) -> Optional[str]:
    """The model-reported gap that rules the job out: a years figure over the
    bound, or a senior/staff-level requirement. None when the gaps are survivable."""
    if bound is None:
        return None
    for gap in gaps:
        if not isinstance(gap, str):
            continue
        if _LEVEL_GAP.search(gap):
            return gap
        match = _GAP_YEARS.search(gap)
        if match and float(match.group(1)) > bound:
            return gap
    return None


#: Title words that put a role above the profile's level. Such postings are still
#: applied to since the net was widened on 2026-11-11; the daily report marks them as
#: long shots so a silence from that employer reads as expected, and a call back
#: from one says the bar can move.
SENIOR_TITLE_WORDS = ("Senior", "Sr", "Lead", "Staff", "Principal", "Head", "Architect", "Director")


def long_shot_reason(job: JobPosting, total_years: Optional[float]) -> str:
    """Why an application to `job` has lower odds: it asks for more years than the
    profile has, its title is senior-level, or both. Empty when the posting is in reach."""
    reasons: List[str] = []
    minimum = required_years(job)
    if total_years is not None and minimum is not None and minimum > total_years:
        reasons.append("asks %g+ years, profile has %g" % (minimum, total_years))
    words = [word for word in SENIOR_TITLE_WORDS if _phrase_pattern(word).search(job.title or "")]
    if words:
        reasons.append("senior title (%s)" % ", ".join(words))
    return "; ".join(reasons)


def _is_remote(value: str) -> bool:
    normalised = " ".join(value.casefold().split())
    return any(term in normalised for term in _REMOTE_TERMS)


def lexical_score(profile: Profile, job: JobPosting) -> Tuple[float, List[str]]:
    """Score one job without network access and explain every component."""
    score = _BASE_SCORE
    reasons: List[str] = []
    text = job.text_blob()

    unique_skills = list(
        dict.fromkeys(skill.strip() for skill in profile.skills if skill.strip())
    )
    matched_skills = [skill for skill in unique_skills if _term_pattern(skill).search(text)]
    if unique_skills:
        full_marks = min(len(unique_skills), _SKILL_FULL_MARKS)
        score += _SKILL_WEIGHT * min(1.0, len(matched_skills) / full_marks)
    if matched_skills:
        reasons.append(
            "%d skill matches: %s" % (len(matched_skills), ", ".join(matched_skills))
        )
    else:
        reasons.append("no profile skill matches")

    title_matches = [
        title.strip()
        for title in profile.titles
        if title.strip() and _phrase_pattern(title).search(job.title)
    ]
    wrong_titles = [title for title in _WRONG_TITLES if _phrase_pattern(title).search(job.title)]
    # A preferred-title match is the stronger signal and wins. The penalty list
    # mixes role words that genuinely disqualify, like telecaller, with domain
    # words like insurance or hr, and an AI Engineer at an insurance company is
    # exactly the kind of job wanted. Previously the penalty fired and the bonus
    # was skipped, so "Senior AI Engineer (Insurance Domain)" scored 17 where the
    # same job titled "AI Engineer" scored 67, and it was rejected even when the
    # model rated it 80 out of 100.
    if title_matches:
        score += _TITLE_MATCH_BONUS
        if wrong_titles:
            reasons.append(
                "title matches preferred role '%s'; '%s' treated as a domain, "
                "not the role" % (title_matches[0], wrong_titles[0])
            )
        else:
            reasons.append("title matches preferred role '%s'" % title_matches[0])
    elif wrong_titles:
        score -= _WRONG_TITLE_PENALTY
        reasons.append("title contains '%s' (penalty)" % wrong_titles[0])
    else:
        reasons.append("no preferred title match")

    experience_range = _parse_experience_range(job.experience)
    years = profile.total_experience_years
    if years is None:
        reasons.append("candidate experience is unknown (neutral)")
    elif experience_range is None:
        reasons.append("experience range '%s' is unparseable (neutral)" % job.experience)
    else:
        minimum, maximum = experience_range
        if minimum <= years <= maximum:
            score += _EXPERIENCE_FIT_BONUS
            reasons.append("experience %s fits %g yrs" % (job.experience, years))
        elif minimum - years > 1.5 or years - maximum > 3.0:
            score -= _EXPERIENCE_MISMATCH_PENALTY
            reasons.append("experience %s mismatches %g yrs (penalty)" % (job.experience, years))
        else:
            reasons.append("experience %s is near %g yrs (neutral)" % (job.experience, years))

    preferred_locations = [location.strip() for location in profile.preferred_locations if location.strip()]
    location_casefold = job.location.casefold()
    location_matches = [
        location
        for location in preferred_locations
        if (matches_preferred_location(job.location, [location])
            if job.source.startswith(("search:", "recommended:"))
            else location.casefold() in location_casefold or (_is_remote(location) and _is_remote(job.location)))
    ]
    if not preferred_locations:
        reasons.append("no preferred locations supplied (neutral)")
    elif location_matches:
        score += _LOCATION_MATCH_BONUS
        reasons.append("location matches '%s'" % location_matches[0])
    else:
        score -= _LOCATION_MISMATCH_PENALTY
        reasons.append("location '%s' is outside preferences (penalty)" % job.location)

    days = job.posted_days_ago
    if days is None:
        score += _UNKNOWN_FRESHNESS_SCORE
        reasons.append("posting age is unknown (neutral)")
    elif days <= 1.0:
        score += _FRESHNESS_WEIGHT
        reasons.append("posted %g day%s ago" % (days, "" if days == 1 else "s"))
    else:
        decay_span = max(1.0, float(_LEXICAL_MAX_DAYS_OLD) - 1.0)
        freshness = _FRESHNESS_WEIGHT * max(
            0.0, 1.0 - (days - 1.0) / decay_span
        )
        score += freshness
        reasons.append("posted %g days ago" % days)

    return round(max(0.0, min(100.0, score)), 2), reasons


def prefilter(profile: Profile, jobs: List[JobPosting], limit: int, source: str = "") -> List[ScoredJob]:
    """Lexically score every job and return the highest-scoring candidates.

    When this cuts, it cuts on lexical score alone, and the final score is
    0.4 lexical + 0.6 LLM -- so a job the lexical rules treat harshly can still
    clear min_score once the model has seen it. A job cut here never gets that
    chance, and the cut was silent, so say when it happens and how good the
    best dropped job looked.
    """
    scored: List[ScoredJob] = []
    for job in jobs:
        score, reasons = lexical_score(profile, job)
        scored.append(
            ScoredJob(job=job, score=score, lexical_score=score, reasons=reasons)
        )
    scored.sort(key=lambda candidate: candidate.score, reverse=True)
    keep = max(0, limit)
    if len(scored) > keep:
        dropped = scored[keep:]
        logger.warning(
            "%s: LLM_RANK_TOP_N=%d cut %d of %d candidates before ranking; the best "
            "one dropped scored %.1f lexically against %.1f for the last one "
            "kept. Raise LLM_RANK_TOP_N if those are close.",
            _who(source),
            limit,
            len(dropped),
            len(scored),
            dropped[0].score,
            scored[keep - 1].score if keep else 0.0,
        )
    return scored[:keep]


def rank(
    profile: Profile,
    jobs: List[JobPosting],
    client: LLMClient,
    settings: Settings,
    source: str = "",
) -> List[ScoredJob]:
    """Rank the lexical shortlist, blending optional LLM scores when available."""
    who = _who(source)
    jobs, _ = drop_excluded_titles(jobs, settings, source)
    jobs, _ = drop_over_experienced(jobs, profile, settings, source)
    jobs, _ = drop_foreign_stacks(jobs, profile, settings, source)
    if settings.any_location and profile.preferred_locations:
        logger.info(
            "%s: ANY_LOCATION is on, so every city scores alike and the preferred "
            "locations (%s) are ignored",
            who,
            ", ".join(profile.preferred_locations),
        )
        profile = replace(profile, preferred_locations=[])
    shortlist = prefilter(profile, jobs, settings.llm_rank_top_n, source)
    llm_results: Dict[str, Dict[str, Any]] = {}
    try:
        client_available = client.available()
        if client_available:
            llm_results = llm.score_jobs(client, profile, [item.job for item in shortlist])
    except Exception as error:  # noqa: BROAD_EXCEPT_OK - optional boundary must not stop applications
        logger.warning("%s: LLM ranking failed; ranking is lexical-only: %s", who, error)
        client_available = False
        llm_results = {}

    if not client_available:
        logger.warning("%s: LLM unavailable; ranking is lexical-only", who)
    elif not llm_results:
        logger.warning("%s: LLM returned no scores; ranking is lexical-only", who)

    bound = years_bound(profile, settings)
    ruled_out: List[ScoredJob] = []
    for candidate in shortlist:
        llm_result = llm_results.get(candidate.job.job_id)
        if llm_result is not None:
            raw_score = llm_result.get("score")
            try:
                llm_score = max(0.0, min(100.0, float(raw_score)))
            except (TypeError, ValueError):
                llm_score = None
            if llm_score is not None:
                candidate.llm_score = llm_score
                candidate.score = round(0.4 * candidate.lexical_score + 0.6 * llm_score, 2)
                candidate.gaps = list(llm_result.get("gaps") or [])
                raw_reasons = llm_result.get("reasons")
                if isinstance(raw_reasons, list):
                    candidate.reasons.extend(
                        "LLM: %s" % reason
                        for reason in raw_reasons
                        if isinstance(reason, str)
                    )
                gap = experience_gap(candidate.gaps, bound)
                if gap is not None:
                    candidate.reasons.append("ruled out: the model reports '%s'" % gap)
                    ruled_out.append(candidate)
                    continue

        if candidate.score >= 75.0:
            candidate.verdict = Verdict.STRONG
        elif candidate.score >= settings.min_score:
            candidate.verdict = Verdict.POSSIBLE
        else:
            candidate.verdict = Verdict.WEAK

    if ruled_out:
        logger.info(
            "%s: dropped %d of %d ranked jobs whose reported gaps exceed %g years or ask for a senior level: %s",
            who,
            len(ruled_out),
            len(shortlist),
            bound,
            "; ".join("%s (%s)" % (item.job.title, item.reasons[-1]) for item in ruled_out[:10]),
        )
        dropped_ids = {id(candidate) for candidate in ruled_out}
        shortlist = [candidate for candidate in shortlist if id(candidate) not in dropped_ids]
    shortlist.sort(
        key=lambda candidate: (
            -candidate.score,
            candidate.job.posted_days_ago is None,
            candidate.job.posted_days_ago
            if candidate.job.posted_days_ago is not None
            else float("inf"),
        )
    )
    return shortlist


def excluded_title(title: str, settings: Settings) -> Optional[str]:
    """The matching EXCLUDE_TITLES term, or None when the title may be ranked."""
    for word in settings.exclude_titles:
        word = word.strip()
        if not word:
            continue
        terms = (word, "Internship") if word.casefold() == "intern" else (word,)
        if any(_phrase_pattern(term).search(title or "") for term in terms):
            return word
    return None


def drop_excluded_titles(
    jobs: List[JobPosting], settings: Settings, source: str = ""
) -> Tuple[List[JobPosting], int]:
    """Remove postings whose title names a level or line of work the user ruled out.

    A penalty is not enough: a Senior role with every skill on the resume still
    clears min_score, and the 2026-11-03 run applied to Senior, Lead and QA
    postings that way. This is a hard cut, taken before ranking, so none of
    those reach the LLM or the apply loop.
    """
    kept: List[JobPosting] = []
    dropped: Dict[str, int] = {}
    for job in jobs:
        word = excluded_title(job.title, settings)
        if word is None:
            kept.append(job)
        else:
            dropped[word] = dropped.get(word, 0) + 1
    if dropped:
        logger.info(
            "%s: dropped %d of %d postings for EXCLUDE_TITLES (%s)",
            _who(source),
            sum(dropped.values()),
            len(jobs),
            ", ".join("%s %d" % item for item in sorted(dropped.items())),
        )
    return kept, sum(dropped.values())


# Terms that name the same stack: a profile listing one has the other.
_SAME_STACK = {"go": ("golang",), "golang": ("go",)}


def _term_pattern(term: str) -> re.Pattern:
    """Like _phrase_pattern, but for terms that start or end with punctuation
    (".NET", "C#"), where \\b never matches.

    A term that starts with punctuation may follow a word, so ".NET" is found in
    "ASP.NET" and "VB.NET". "-to" never continues a term: "Go-to-market" is not Go.
    """
    term = term.strip()
    before = r"(?<!\w)" if term[:1].isalnum() else ""
    return re.compile(r"%s%s(?!\w)(?!-to\b)" % (before, re.escape(term)), re.IGNORECASE)


def foreign_stack(job: JobPosting, profile: Profile, settings: Settings) -> Optional[str]:
    """The EXCLUDE_SKILLS term the title or tags name that the profile does not list."""
    named = " | ".join([job.title or ""] + list(job.tags or []))
    listed = " | ".join(skill for skill in profile.skills if skill.strip())
    for term in settings.exclude_skills:
        if not term.strip():
            continue
        same = [term] + list(_SAME_STACK.get(term.strip().casefold(), ()))
        if _term_pattern(term).search(named) and not any(_term_pattern(name).search(listed) for name in same):
            return term.strip()
    return None


def drop_foreign_stacks(
    jobs: List[JobPosting], profile: Profile, settings: Settings, source: str = ""
) -> Tuple[List[JobPosting], int]:
    """Remove postings built on a stack the profile does not list.

    Generic KEYWORDS return every stack, and a Java or .NET posting still
    clears min_score on Git, REST, SQL and Docker plus title and freshness:
    310 of the 892 applied jobs with gaps on 2026-11-03 were such shops.
    """
    kept: List[JobPosting] = []
    dropped: Dict[str, int] = {}
    for job in jobs:
        term = foreign_stack(job, profile, settings)
        if term is None:
            kept.append(job)
        else:
            dropped[term] = dropped.get(term, 0) + 1
    if dropped:
        logger.info(
            "%s: dropped %d of %d postings for EXCLUDE_SKILLS the profile does not list (%s)",
            _who(source),
            sum(dropped.values()),
            len(jobs),
            ", ".join("%s %d" % item for item in sorted(dropped.items())),
        )
    return kept, sum(dropped.values())


def drop_stale_candidates(
    jobs: List[JobPosting], settings: Settings, source: str = ""
) -> Tuple[List[JobPosting], int]:
    """Remove jobs too old to be applied to, before they are sent to the LLM.

    Age is a hard gate, so applying it here rather than after ranking keeps the
    LLM budget on jobs that can actually be applied to: on 25 September that was
    556 of 900 postings scored and then discarded. Because max_candidates is a
    hard cap, those postings also displaced fresher ones from the pool.

    Jobs whose age could not be parsed are kept, because selection treats an
    unknown age as acceptable and a large share of selected jobs have no
    readable age.
    """
    limit = settings.max_days_old
    kept = [
        job
        for job in jobs
        if job.posted_days_ago is None or job.posted_days_ago <= limit
    ]
    dropped = len(jobs) - len(kept)
    if dropped:
        logger.info(
            "%s: dropped %d of %d candidates older than %d days before ranking; "
            "%d go to the LLM",
            _who(source),
            dropped,
            len(jobs),
            limit,
            len(kept),
        )
    return kept, dropped


def select_for_application(
    ranked: List[ScoredJob], settings: Settings, is_already_applied, source: str = ""
) -> List[ScoredJob]:
    """Return every applicable candidate, best score first.

    One rule: clear min_score and be no older than max_days_old. The caller
    stops once target_applications have been *submitted*, so this returns
    everything acceptable rather than a fixed slice -- company-site redirects
    and unanswerable questionnaires are only discoverable with a job page open,
    so the queue has to be longer than the target.

    This replaced a three-tier scheme that preferred fresher jobs over
    higher-scoring stale ones. It was removed because the orders it produced
    were identical to plain score ordering, and because freshness already earns
    up to ten points inside the score, so the tiers were counting it twice.
    """
    selected: List[ScoredJob] = []
    dropped_applied = 0
    dropped_score = 0
    dropped_stale = 0

    for candidate in ranked:
        if is_already_applied(candidate.job.job_id):
            dropped_applied += 1
            continue
        if candidate.score < settings.min_score:
            dropped_score += 1
            continue
        days = candidate.job.posted_days_ago
        if days is not None and days > settings.max_days_old:
            dropped_stale += 1
            continue
        selected.append(candidate)

    selected.sort(key=lambda candidate: candidate.score, reverse=True)

    who = _who(source)
    target = settings.target_applications
    target_suffix = " (no personal target)" if target is None else " for a target of %d" % target
    logger.info(
        "%s: selection dropped %d already applied, %d scoring under "
        "%.0f, and %d older than %d days; %d eligible%s",
        who,
        dropped_applied,
        dropped_score,
        settings.min_score,
        dropped_stale,
        settings.max_days_old,
        len(selected),
        target_suffix,
    )
    _report_near_misses(ranked, settings, is_already_applied, source=source)

    if target is not None and len(selected) < target:
        logger.warning(
            "%s: only %d jobs are eligible, short of the target of %d. Every one "
            "would have to be applicable to reach it, so expect fewer. Lower "
            "MIN_SCORE or raise MAX_DAYS_OLD to widen the pool.",
            who,
            len(selected),
            target,
        )
    return selected


def _report_near_misses(
    ranked: List[ScoredJob], settings: Settings, is_already_applied, margin: float = 10.0,
    source: str = "",
) -> None:
    """Log the jobs that only just failed the score bar.

    Selection reports how many jobs it dropped but never which, so a run that
    rejected 79 of 121 left no way to tell whether anything good was lost. These
    are the ones worth a human glance, and the reasons show which component sank
    each of them.
    """
    bar = settings.min_score
    near = [
        candidate
        for candidate in ranked
        if candidate.score < bar
        and candidate.score >= bar - margin
        and not is_already_applied(candidate.job.job_id)
    ]
    if not near:
        return
    logger.info(
        "--- %s: %d job(s) within %.0f points below the bar of %.0f, best first ---",
        _who(source),
        len(near),
        margin,
        bar,
    )
    for candidate in near[:20]:
        logger.info(
            "    [%5.1f] %s @ %s (%s)",
            candidate.score,
            candidate.job.title or "<no title>",
            candidate.job.company or "<no company>",
            candidate.job.posted_label or "age unknown",
        )
        logger.info("        %s", "; ".join(
            " ".join(reason.split()) for reason in candidate.reasons
        )[:400])
    if len(near) > 20:
        logger.info("    ... and %d more", len(near) - 20)


def explain(scored: ScoredJob) -> str:
    """Return a one-line summary suitable for the run log."""
    reasons = "; ".join(" ".join(reason.split()) for reason in scored.reasons)
    company = " at %s" % scored.job.company if scored.job.company else ""
    return "%s%s: %.1f/100 (%s) - %s" % (
        scored.job.title or scored.job.job_id,
        company,
        scored.score,
        scored.verdict,
        reasons,
    )
