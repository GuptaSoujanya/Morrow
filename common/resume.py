"""Use an uploaded PDF, or tailor and compile a LaTeX resume for one job.

Uploaded PDFs are read for grounding and attached unchanged. Tailoring requires
the editable LaTeX source; a PDF never becomes a tailoring template.

The resume at RESUME_PATH (user/resume/base.tex) is the copy the user edits by
hand; the bot never writes to it. For one job, three parts are adjusted: the
one-line subtitle under the name, the Summary paragraph, and the order of the
items inside each Skills category. Nothing else changes, and nothing is
added: every technology, employer or number in a tailored part must already
appear somewhere in the base resume, or the proposal is dropped and the base
text is used instead. A recruiter reading the tailored PDF therefore reads
the user's own claims, in the user's own words, in a different order.

Before anything is edited, the posting is read into a profile (must-have and
nice-to-have requirements, the kind of role, the themes it returns to) and
every bullet and skill item is scored against it on four weighted axes:
direct 40%, transferable 30%, adjacent 20%, impact 10%. That ranking decides
what the tailored resume leads with; requirements nothing in the resume covers
are reported as gaps in tailoring.json rather than papered over.

    python3 -m common.resume                     # compile the base resume
    python3 -m common.resume --tailor jd.txt \\
        --title "Backend Engineer" --company Acme    # tailor to a pasted posting

The apply run tailors and uploads before each application when TAILOR_RESUME
is on, and the profile updater re-uploads the base PDF when
UPLOAD_RESUME_DAILY is on or the compiled PDF changed.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from selenium.common.exceptions import (
    ElementNotInteractableException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from .browser import human_pause, safe_get
from .llm import LLMClient
from .models import JobPosting, Settings
from .profile import ProfileError, extract_resume_text
from . import paths

logger = logging.getLogger(__name__)

PROFILE_URL = "https://www.naukri.com/mnjuser/profile"
#: Naukri rejects larger files ("Supported Formats: doc, docx, rtf, pdf, upto 2 MB").
NAUKRI_MAX_BYTES = 2 * 1024 * 1024

_RESUME_CARD = "#lazyAttachCV"
_RESUME_INPUT = "input#attachCV"
_RESUME_NAME = ".resume-name-inline"
_RESUME_PREVIEW = ".cvPreview"
_RESUME_MESSAGE = "#attachCVMsgBox"
#: Naukri shows "Resume has been successfully uploaded." within a second and clears it after ~5 s.
UPLOAD_WAIT_S = 60

# The three tailored parts, located by the structure of user/resume/base.tex.
_SUBTITLE = re.compile(
    r"(\{\\normalsize\\color\{muted\}\s*)(?P<subtitle>[^\n}]*?)(\s*\}\\\\\[\d+pt\])"
)
_SUMMARY = re.compile(r"(\\section\{Summary\}[ \t]*\n)(?P<summary>.+?)(\n[ \t]*\n)", re.S)
_SKILLS_BLOCK = re.compile(r"(\\section\{Skills\}[ \t]*\n)(?P<block>.+?)(\n[ \t]*\n)", re.S)
_SKILL_LINE = re.compile(
    r"^\{\\bfseries (?P<category>[^}]+?):\}[ \t]*(?P<items>.*?)"
    r"(?P<tail>\\par\\vspace\{\d+pt\})?[ \t]*$"
)
_ITEMIZE = re.compile(r"(\\begin\{itemize\}[^\n]*\n)(?P<body>.*?)(\n[ \t]*\\end\{itemize\})", re.S)
_HEADER_NAME = re.compile(
    r"\\LARGE(?:\\[A-Za-z]+(?:\{[^}]*\})?)*\s+"
    r"(?P<name>[A-Z][A-Z'.-]*(?:\s+[A-Z][A-Z'.-]*)+)\s*\}"
)

_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#.'/-]*%?")
_ALLOWED_COMMANDS = {"&", "%", "#", "_", ";", ",", "cdot", "textbf", "emph", "textit"}
_PRONOUNS = {"i", "i'm", "i've", "i'd", "i'll"}
# Words that mark text as machine-written or salesy; the resume is the user's
# own voice and these are not in it.
_BANNED_WORDS = (
    "passionate",
    "results-driven",
    "results driven",
    "leverage",
    "leveraging",
    "synergy",
    "cutting-edge",
    "cutting edge",
    "delve",
    "seamless",
    "seamlessly",
    "spearheaded",
    "dynamic",
    "innovative",
    "proven track record",
    "guru",
    "ninja",
    "rockstar",
    "thought leader",
    "excited",
    "thrilled",
    "visionary",
    "world-class",
    "best-in-class",
    "game-changing",
    "hit the ground running",
    "team player",
    "fast learner",
    "great fit",
)


class ResumeError(RuntimeError):
    """The resume could not be parsed, compiled, or put on the profile."""


@dataclass
class ResumeSections:
    subtitle: str
    summary: str
    skills: List[Tuple[str, List[str]]]
    # The \item lines of each itemize block, verbatim, in the order they print.
    bullets: List[List[str]] = field(default_factory=list)


@dataclass
class BaseResume:
    path: Path
    tex: str
    sections: ResumeSections
    plain_text: str
    terms: set


@dataclass
class ResumeSource:
    """Grounding text for answers; contains no editable tailoring template."""
    path: Path
    plain_text: str
    terms: set


@dataclass
class ResumeUpload:
    file_name: str
    shown: str
    uploaded: bool


# --- parsing and rendering --------------------------------------------------------


def _split_items(text: str) -> List[str]:
    items = []  # type: List[str]
    current = []  # type: List[str]
    depth = 0
    for character in text:
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        if character == "," and depth == 0:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    items.append("".join(current).strip())
    return [item for item in items if item]


def _bullet_items(body: str) -> List[str]:
    items = []  # type: List[str]
    for line in body.split("\n"):
        if line.lstrip().startswith("\\item") or not items:
            items.append(line)
        else:
            items[-1] += "\n" + line
    return items


def _plain(latex: str) -> str:
    text = re.sub(r"^\s*\\item\s*", "", latex)
    text = text.replace("$\\cdot$", "-")
    text = re.sub(r"\\([&%#_])", r"\1", text)
    text = re.sub(r"\\[A-Za-z]+\*?", " ", text).replace("{", " ").replace("}", " ")
    return " ".join(text.split())


def bullet_headings(tex: str) -> List[str]:
    """What each itemize block sits under: the role or sub-role line just above it."""
    headings = []  # type: List[str]
    for match in _ITEMIZE.finditer(tex):
        before = [line for line in tex[: match.start()].splitlines() if line.strip() and not line.lstrip().startswith("%")]
        headings.append(_plain(before[-1])[:120] if before else "")
    return headings


def parse_sections(tex: str) -> ResumeSections:
    subtitle = _SUBTITLE.search(tex)
    if subtitle is None:
        raise ResumeError("could not find the subtitle line under the name")
    summary = _SUMMARY.search(tex)
    if summary is None:
        raise ResumeError("could not find the Summary paragraph")
    block = _SKILLS_BLOCK.search(tex)
    if block is None:
        raise ResumeError("could not find the Skills section")
    skills = []  # type: List[Tuple[str, List[str]]]
    for line in block.group("block").splitlines():
        match = _SKILL_LINE.match(line)
        if match is not None:
            skills.append((match.group("category"), _split_items(match.group("items"))))
    if not skills:
        raise ResumeError("the Skills section has no '{\\bfseries Category:} items' lines")
    return ResumeSections(
        subtitle=subtitle.group("subtitle").strip(),
        summary=summary.group("summary").strip(),
        skills=skills,
        bullets=[_bullet_items(match.group("body")) for match in _ITEMIZE.finditer(tex)],
    )


def _render_skills_block(block: str, skills: List[Tuple[str, List[str]]]) -> str:
    rendered = []
    index = 0
    for line in block.splitlines():
        match = _SKILL_LINE.match(line)
        if match is None or index >= len(skills):
            rendered.append(line)
            continue
        category, items = skills[index]
        index += 1
        rendered.append(
            "{\\bfseries %s:} %s%s" % (category, ", ".join(items), match.group("tail") or "")
        )
    return "\n".join(rendered)


def render(tex: str, sections: ResumeSections) -> str:
    tex = _SUBTITLE.sub(lambda m: m.group(1) + sections.subtitle + m.group(3), tex, count=1)
    tex = _SUMMARY.sub(lambda m: m.group(1) + sections.summary + m.group(3), tex, count=1)
    if sections.bullets:
        blocks = iter(sections.bullets)

        def _block(m: "re.Match[str]") -> str:
            items = next(blocks, None)
            return m.group(0) if items is None else m.group(1) + "\n".join(items) + m.group(3)

        tex = _ITEMIZE.sub(_block, tex)
    return _SKILLS_BLOCK.sub(
        lambda m: m.group(1) + _render_skills_block(m.group("block"), sections.skills) + m.group(3),
        tex,
        count=1,
    )


def _normalise_percentages(text: str) -> str:
    # Keep the unit when comparing plain text, PDF and LaTeX evidence.
    return re.sub(r"(?<=\d)[ \t]*(?:\\?%|percent\b)", "%", text, flags=re.I)


def _terms(text: str) -> set:
    return {term.lower().strip(".'") for term in _TERM.findall(_normalise_percentages(text))}


def load_source(path: str) -> ResumeSource:
    """Read PDF/text/LaTeX for grounded writing without enabling tailoring."""
    try:
        plain = extract_resume_text(path)
    except ProfileError as exc:
        raise ResumeError(str(exc)) from exc
    if not plain.strip():
        raise ResumeError("The selected resume has no readable text. Choose a readable resume in setup.")
    return ResumeSource(path=Path(path), plain_text=plain, terms=_terms(plain))


def load_base(path: str) -> BaseResume:
    resume_path = Path(path)
    if resume_path.suffix.lower() != ".tex":
        raise ResumeError("Resume tailoring requires the LaTeX source (.tex). Your uploaded PDF can be attached unchanged; turn off tailoring to use it.")
    try:
        tex = resume_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ResumeError("could not read %s: %s" % (path, exc)) from exc
    plain = extract_resume_text(str(resume_path))
    return BaseResume(
        path=resume_path,
        tex=tex,
        sections=parse_sections(tex),
        plain_text=plain,
        terms=_terms(plain),
    )


def pdf_file_name(base: BaseResume, override: str = "") -> str:
    if override.strip():
        name = override.strip()
        return name if name.lower().endswith(".pdf") else name + ".pdf"
    match = _HEADER_NAME.search(base.tex)
    if match is None:
        return "Resume.pdf"
    words = [word.strip(".'-").title() for word in match.group("name").split()]
    return "_".join(word for word in words if word) + "_Resume.pdf"


# --- validation of a proposal -----------------------------------------------------


def _escape_latex(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "`")
    text = text.replace("\u201c", "``").replace("\u201d", "''")
    return re.sub(r"(?<!\\)([&%#_])", r"\\\1", text)


def _unescape(text: str) -> str:
    return re.sub(r"\\([&%#_])", r"\1", text)


def _at_sentence_start(text: str, position: int) -> bool:
    before = text[:position].rstrip()
    return not before or before[-1] in ".!?:"


def _claim_like(term: str, sentence_start: bool) -> bool:
    if any(character.isdigit() for character in term):
        return True
    if any(character in term for character in "+#/"):
        return True
    if "." in term.strip("."):
        return True
    return any(character.isupper() for character in term) and not sentence_start


def ungrounded_terms(text: str, base: Union[BaseResume, ResumeSource], known: frozenset = frozenset()) -> List[str]:
    """Technologies, names and numbers in `text` that neither the resume nor `known` mention."""
    missing = []  # type: List[str]
    text = _normalise_percentages(text)
    for match in _TERM.finditer(text):
        term = match.group(0)
        if not _claim_like(term, _at_sentence_start(text, match.start())):
            continue
        lowered = term.lower().strip(".'")
        if lowered in _PRONOUNS:
            continue
        candidates = {lowered, lowered.rstrip("s")}
        if lowered.endswith("'s"):
            candidates.add(lowered[:-2])
        if not candidates & base.terms and not candidates & known and term not in missing:
            missing.append(term)
    return missing


def _lint(text: str, label: str) -> List[str]:
    problems = []  # type: List[str]
    if "\u2014" in text or "\u2013" in text:
        problems.append("%s uses an em or en dash" % label)
    if "!" in text:
        problems.append("%s uses an exclamation mark" % label)
    if any(ord(character) > 0x2600 for character in text):
        problems.append("%s contains a symbol or emoji" % label)
    lowered = text.lower()
    for word in _BANNED_WORDS:
        if re.search(r"(?<![a-z-])%s(?![a-z-])" % re.escape(word), lowered):
            problems.append("%s uses the word %r" % (label, word))
    for command in re.findall(r"\\([A-Za-z]+|[&%#_;,])", text):
        if command not in _ALLOWED_COMMANDS:
            problems.append("%s uses the LaTeX command \\%s" % (label, command))
    return problems


def _normalise(value: str) -> str:
    return " ".join(value.split()).casefold()


def _accept_skills(
    base: List[Tuple[str, List[str]]], proposed: Any
) -> Tuple[List[Tuple[str, List[str]]], List[str]]:
    """Keep a category's new order only when it is a pure reordering."""
    notes = []  # type: List[str]
    accepted = []  # type: List[Tuple[str, List[str]]]
    for category, items in base:
        new_items = proposed.get(category) if isinstance(proposed, dict) else None
        if not isinstance(new_items, list) or not all(isinstance(i, str) for i in new_items):
            accepted.append((category, items))
            continue
        by_key = {_normalise(item): item for item in items}
        keys = [_normalise(item) for item in new_items]
        if sorted(keys) != sorted(by_key) or len(set(keys)) != len(keys):
            notes.append("skills %s: proposal added or dropped items; kept the base order" % _unescape(category))
            accepted.append((category, items))
            continue
        reordered = [by_key[key] for key in keys]
        if reordered != items:
            notes.append("skills %s: reordered to lead with %s" % (_unescape(category), _unescape(reordered[0])))
        accepted.append((category, reordered))
    return accepted, notes


def _accept_bullets(
    base: List[List[str]], headings: List[str], proposed: Any
) -> Tuple[List[List[str]], List[str]]:
    """Keep a block's new bullet order only when it is a permutation of its own bullets."""
    notes = []  # type: List[str]
    accepted = []  # type: List[List[str]]
    for index, items in enumerate(base):
        order = proposed[index] if isinstance(proposed, list) and index < len(proposed) else None
        if not isinstance(order, list) or sorted(order) != list(range(len(items))):
            if order is not None and order != list(range(len(items))):
                notes.append("bullets under %s: proposal was not a reordering; kept the base order" % (headings[index] or "a role"))
            accepted.append(items)
            continue
        reordered = [items[position] for position in order]
        if reordered != items:
            notes.append(
                "bullets under %s: now lead with \"%s\""
                % (headings[index] or "a role", " ".join(_plain(reordered[0]).split()[:8]))
            )
        accepted.append(reordered)
    return accepted, notes


def _accept_text(
    base: BaseResume,
    label: str,
    proposed: Any,
    current: str,
    words: Tuple[int, int],
    known: frozenset = frozenset(),
) -> Tuple[str, List[str]]:
    if not isinstance(proposed, str) or not proposed.strip():
        return current, []
    text = _escape_latex(" ".join(proposed.split()))
    if _normalise(text) == _normalise(current):
        return current, []
    problems = _lint(text, label)
    count = len(text.split())
    if not words[0] <= count <= words[1]:
        problems.append("%s has %d words; expected %d to %d" % (label, count, words[0], words[1]))
    missing = ungrounded_terms(text, base, known)
    if missing:
        problems.append("%s mentions things not in the resume: %s" % (label, ", ".join(missing)))
    if problems:
        return current, ["%s proposal rejected (%s); kept the base text" % (label, "; ".join(problems))]
    return text, ["%s rewritten" % label]


def summary_bounds(summary: str) -> Tuple[int, int]:
    """Word counts a rewritten summary may have: a little shorter, barely longer."""
    words = len(summary.split())
    return max(30, words - 20), words + 10


# --- reading the posting and matching the resume against it ----------------------
#
# The method follows the truth-preserving tailoring playbook: read the posting
# into a success profile first, score what the resume already says against it,
# and only then decide what to lead with. Four axes, weighted: direct (the
# item's keywords, domain, tech and outcome match a requirement as written),
# transferable (the same capability in another context), adjacent (a related
# tool or problem space) and impact (the kind of achievement the posting
# values). Nothing here invents content; a requirement the resume cannot cover
# is a gap to report, never a claim to add.

MATCH_WEIGHTS = (("direct", 0.4), ("transferable", 0.3), ("adjacent", 0.2), ("impact", 0.1))
MATCH_BANDS = (("DIRECT", 90), ("TRANSFERABLE", 75), ("ADJACENT", 60), ("WEAK", 45), ("GAP", 0))
COVERED_AT = 60  # a requirement counts as covered from the ADJACENT band up
_MAX_REQUIREMENTS = 12


def match_band(score: float) -> str:
    for name, floor in MATCH_BANDS:
        if score >= floor:
            return name
    return "GAP"


@dataclass
class Requirement:
    text: str
    must_have: bool = True
    keywords: List[str] = field(default_factory=list)


@dataclass
class ItemMatch:
    """One bullet or skill item scored against the posting.

    `item` names it: b<block>.<bullet> for a bullet, s<category>.<item> for a
    skill. `covers` lists the requirements (by index) it gives evidence for.
    """

    item: str
    text: str
    direct: int = 0
    transferable: int = 0
    adjacent: int = 0
    impact: int = 0
    covers: List[int] = field(default_factory=list)

    @property
    def score(self) -> float:
        return round(sum(getattr(self, axis) * weight for axis, weight in MATCH_WEIGHTS), 1)

    @property
    def band(self) -> str:
        return match_band(self.score)


@dataclass
class JobProfile:
    """What one posting asks for, and how each resume item measures up."""

    requirements: List[Requirement]
    archetype: str = ""
    themes: List[str] = field(default_factory=list)
    # The posting's term -> the resume's own wording for the same thing.
    terminology: Dict[str, str] = field(default_factory=dict)
    red_flags: List[str] = field(default_factory=list)
    matches: List[ItemMatch] = field(default_factory=list)

    def ranked(self) -> List[ItemMatch]:
        return sorted(self.matches, key=lambda match: (-match.score, match.item))

    def requirement_scores(self) -> List[float]:
        """The best match each requirement has, by requirement index."""
        best = [0.0] * len(self.requirements)
        for match in self.matches:
            for index in match.covers:
                if 0 <= index < len(best):
                    best[index] = max(best[index], match.score)
        return best

    def gaps(self) -> List[Requirement]:
        return [req for req, score in zip(self.requirements, self.requirement_scores()) if score < COVERED_AT]

    def coverage(self) -> Dict[str, Any]:
        scores = self.requirement_scores()
        must = [score for req, score in zip(self.requirements, scores) if req.must_have]
        bands = {name: 0 for name, _ in MATCH_BANDS}
        for score in scores:
            bands[match_band(score)] += 1
        covered = sum(1 for score in scores if score >= COVERED_AT)
        return {
            "requirements": len(scores),
            "covered": covered,
            "percent": int(round(100.0 * covered / len(scores))) if scores else 0,
            "must_have": len(must),
            "must_have_covered": sum(1 for score in must if score >= COVERED_AT),
            "bands": bands,
        }

    def report(self) -> Dict[str, Any]:
        """What tailoring.json keeps: the reading of the posting and the ranking."""
        scores = self.requirement_scores()
        return {
            "archetype": self.archetype,
            "requirements": [
                {"text": req.text, "must_have": req.must_have, "keywords": req.keywords, "best_match": score}
                for req, score in zip(self.requirements, scores)
            ],
            "themes": self.themes,
            "terminology": self.terminology,
            "red_flags": self.red_flags,
            "coverage": self.coverage(),
            "gaps": [req.text for req in self.gaps()],
            "ranking": [
                {"item": match.item, "score": match.score, "band": match.band, "covers": match.covers, "text": match.text}
                for match in self.ranked()
            ],
        }


def match_items(base: BaseResume) -> List[Tuple[str, str]]:
    """Every bullet and skill item, as (id, plain text), in resume order."""
    items = []  # type: List[Tuple[str, str]]
    for block, bullets in enumerate(base.sections.bullets):
        for n, bullet in enumerate(bullets):
            items.append(("b%d.%d" % (block, n), _plain(bullet)))
    for category_index, (category, skills) in enumerate(base.sections.skills):
        for n, skill in enumerate(skills):
            items.append(("s%d.%d" % (category_index, n), "%s: %s" % (_plain(category), _plain(skill))))
    return items


def keyword_hits(text: str, requirements: List[Requirement]) -> List[int]:
    """Indexes of the requirements whose own keywords appear in `text`."""
    lowered = " %s " % " ".join(_plain(text).lower().split())
    hits = []  # type: List[int]
    for index, req in enumerate(requirements):
        for keyword in req.keywords:
            key = " ".join(keyword.lower().split())
            if len(key) >= 2 and key in lowered:
                hits.append(index)
                break
    return hits


def keyword_match(item: str, text: str, requirements: List[Requirement]) -> ItemMatch:
    """A score from keyword overlap alone, for items the model did not rate.

    One shared keyword is only adjacent evidence; each further requirement the
    item names moves it up a band. It never reaches DIRECT on keywords alone.
    """
    hits = keyword_hits(text, requirements)
    level = min(85, 50 + 15 * len(hits)) if hits else 0
    return ItemMatch(item, text, direct=level, transferable=level, adjacent=level, impact=level, covers=hits)


def _clean_strings(value: Any, limit: int, width: int = 160) -> List[str]:
    if not isinstance(value, list):
        return []
    cleaned = []  # type: List[str]
    for entry in value:
        if isinstance(entry, str) and entry.strip():
            text = " ".join(entry.split())[:width]
            if text not in cleaned:
                cleaned.append(text)
    return cleaned[:limit]


def _axis(value: Any) -> int:
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return 0


_PROFILE_SCHEMA = (
    '{"archetype": "individual contributor | people leadership | cross-functional", '
    '"requirements": [{"text": "...", "must_have": true, "keywords": ["..."]}], '
    '"themes": ["..."], "terminology": {"<posting term>": "<resume wording>"}, "red_flags": ["..."], '
    '"matches": [{"item": "b0.0", "direct": 0, "transferable": 0, "adjacent": 0, "impact": 0, "covers": [0]}]}'
)

_PROFILE_PROMPT = (
    "You are reading one job posting for a candidate and matching their resume "
    "against it, as a careful recruiter would. The resume text is the ONLY source "
    "of facts about the candidate; never assume experience it does not state.\n"
    "1. requirements: what the posting asks for, each as one short line, at most "
    "%d and the most important first. must_have is true for what it demands "
    "(required, must, essential, the core stack, years of experience) and false "
    "for what it would like (preferred, nice to have, bonus, a plus). keywords: "
    "1-5 of the posting's own words for it, including tool and domain names.\n"
    "2. archetype: the kind of role: individual contributor, people leadership, "
    "or cross-functional.\n"
    "3. themes: 2-4 short phrases for what the posting keeps coming back to.\n"
    "4. terminology: where the posting and the resume name the same thing with "
    "different words, map the posting's term to the resume's own wording; both "
    "must appear verbatim in their texts. Empty when there are none.\n"
    "5. red_flags: anything in the posting that may not suit the candidate (a "
    "clearance, relocation, a stack the resume never mentions). Empty when none.\n"
    "6. matches: score EVERY resume item below by its id, 0-100 on four axes. "
    "direct: its keywords, domain, tech and outcome match a requirement as "
    "written. transferable: the same capability shown in a different context. "
    "adjacent: a related tool or problem space. impact: the kind of achievement "
    "the posting values. covers: the indexes (into requirements) the item gives "
    "real evidence for, empty when none. Score honestly: an item unrelated to the "
    "posting scores low on every axis.\n"
    "Posting: %s\nResume items: %s\nResume text: %s"
)


def _posting_text(job: JobPosting) -> str:
    return " ".join([job.title or "", job.company or "", " ".join(job.tags or []), job.description or ""]).lower()


def _posting_json(job: JobPosting) -> str:
    return json.dumps(
        {
            "title": job.title,
            "company": job.company,
            "location": job.location,
            "experience": job.experience,
            "tags": job.tags,
            "description": job.description[:3500],
        },
        ensure_ascii=True,
    )


def analyse_posting(client: LLMClient, base: BaseResume, job: JobPosting) -> Optional[JobProfile]:
    """Read `job` into a JobProfile with every resume item scored, or None.

    The model's answer is taken only where it can be checked: requirements
    must be non-empty text, terminology pairs must exist in both texts, axis
    scores are clamped to 0-100, and an item the model skipped is scored by
    keyword overlap so the ranking is always complete.
    """
    if not client.available():
        return None
    items = match_items(base)
    prompt = _PROFILE_PROMPT % (
        _MAX_REQUIREMENTS,
        _posting_json(job),
        json.dumps(["%s: %s" % (item_id, text[:200]) for item_id, text in items], ensure_ascii=True),
        base.plain_text[:5000],
    )
    response = client.complete_json(prompt, _PROFILE_SCHEMA)
    if not isinstance(response, dict) or not isinstance(response.get("requirements"), list):
        return None

    requirements = []  # type: List[Requirement]
    for entry in response["requirements"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str) or not entry["text"].strip():
            continue
        requirements.append(
            Requirement(
                text=" ".join(entry["text"].split())[:200],
                must_have=bool(entry.get("must_have", True)),
                keywords=_clean_strings(entry.get("keywords"), 5, 60),
            )
        )
        if len(requirements) == _MAX_REQUIREMENTS:
            break
    if not requirements:
        return None

    posting = _posting_text(job)
    terminology = {}  # type: Dict[str, str]
    raw_terms = response.get("terminology")
    if isinstance(raw_terms, dict):
        for theirs, ours in raw_terms.items():
            if not (isinstance(theirs, str) and isinstance(ours, str) and theirs.strip() and ours.strip()):
                continue
            theirs, ours = " ".join(theirs.split())[:60], " ".join(ours.split())[:60]
            if theirs.lower() in posting and not ungrounded_terms(ours, base) and len(terminology) < 12:
                terminology[theirs] = ours

    rated = {}  # type: Dict[str, Dict[str, Any]]
    for entry in response.get("matches") or []:
        if isinstance(entry, dict) and isinstance(entry.get("item"), str):
            rated[entry["item"].strip()] = entry
    matches = []  # type: List[ItemMatch]
    for item_id, text in items:
        entry = rated.get(item_id)
        if entry is None:
            matches.append(keyword_match(item_id, text, requirements))
            continue
        covers = sorted(
            {
                int(index)
                for index in (entry.get("covers") if isinstance(entry.get("covers"), list) else [])
                if isinstance(index, (int, float)) and 0 <= int(index) < len(requirements)
            }
            | set(keyword_hits(text, requirements))
        )
        matches.append(
            ItemMatch(
                item_id,
                text,
                direct=_axis(entry.get("direct")),
                transferable=_axis(entry.get("transferable")),
                adjacent=_axis(entry.get("adjacent")),
                impact=_axis(entry.get("impact")),
                covers=covers,
            )
        )

    archetype = response.get("archetype")
    return JobProfile(
        requirements=requirements,
        archetype=" ".join(archetype.split())[:60] if isinstance(archetype, str) else "",
        themes=_clean_strings(response.get("themes"), 4, 80),
        terminology=terminology,
        red_flags=_clean_strings(response.get("red_flags"), 6),
        matches=matches,
    )


def _profile_prompt(profile: Optional[JobProfile]) -> str:
    """The reading of the posting, as the tailoring prompt presents it."""
    if profile is None:
        return ""
    lines = ["What the posting asks for, read before editing:"]
    if profile.archetype:
        lines.append("role archetype: %s" % profile.archetype)
    lines.append("must-have: %s" % json.dumps([req.text for req in profile.requirements if req.must_have], ensure_ascii=True))
    nice = [req.text for req in profile.requirements if not req.must_have]
    if nice:
        lines.append("nice-to-have: %s" % json.dumps(nice, ensure_ascii=True))
    if profile.themes:
        lines.append("themes: %s" % json.dumps(profile.themes, ensure_ascii=True))
    if profile.terminology:
        lines.append(
            "the posting's terms and the resume's own wording for them; prefer the "
            "resume's wording, and use the posting's only where the resume already "
            "contains that word: %s" % json.dumps(profile.terminology, ensure_ascii=True)
        )
    lines.append(
        "resume items scored against the posting, best first (b<block>.<bullet>, "
        "s<category>.<item>; 90+ DIRECT, 75-89 TRANSFERABLE, 60-74 ADJACENT, 45-59 "
        "WEAK, under 45 GAP): %s"
        % json.dumps(["%s %s %s" % (m.item, m.band, m.text[:80]) for m in profile.ranked()[:40]], ensure_ascii=True)
    )
    gaps = profile.gaps()
    if gaps:
        lines.append(
            "requirements nothing in the resume covers: %s. Do not pretend to cover "
            "them; leave them out rather than stretch a claim." % json.dumps([req.text for req in gaps], ensure_ascii=True)
        )
    lines.append(
        "Lead the subtitle and summary with the DIRECT and TRANSFERABLE items. Within "
        "each bullet block and skills category, put higher-scored items first unless "
        "an item is the natural lead for its role."
    )
    return "\n".join(lines) + "\n"


def _profile_notes(profile: Optional[JobProfile]) -> List[str]:
    if profile is None:
        return []
    coverage = profile.coverage()
    bands = coverage["bands"]
    notes = [
        "posting read%s: %d must-have and %d nice-to-have requirements; %d of %d covered (%d%%): "
        "%d direct, %d transferable, %d adjacent"
        % (
            " as %s role" % profile.archetype if profile.archetype else "",
            coverage["must_have"],
            coverage["requirements"] - coverage["must_have"],
            coverage["covered"],
            coverage["requirements"],
            coverage["percent"],
            bands["DIRECT"],
            bands["TRANSFERABLE"],
            bands["ADJACENT"],
        )
    ]
    gaps = profile.gaps()
    if gaps:
        notes.append("gaps the resume does not cover: %s" % "; ".join(req.text for req in gaps[:6]))
    if profile.red_flags:
        notes.append("posting flags: %s" % "; ".join(profile.red_flags[:4]))
    return notes


# --- editing the resume ------------------------------------------------------------


_TAILOR_SCHEMA = (
    '{"subtitle": "...", "summary": "...", "skills": {"<category exactly as given>": ["..."]}, '
    '"bullets": [[0, 1, 2]], "notes": "..."}'
)


def tailor(
    client: LLMClient,
    base: BaseResume,
    job: JobPosting,
    profile: Optional[JobProfile] = None,
    analyse: bool = True,
) -> Tuple[ResumeSections, List[str]]:
    """Return sections adjusted for `job`, plus notes on what changed or was refused.

    The posting is read into a JobProfile first (pass one in, or `analyse`
    does it here); its ranking of the resume's own items steers what the
    edits lead with. Without a profile, the edit still runs on the posting
    text alone.
    """
    sections = base.sections
    if not client.available():
        return sections, ["LLM unavailable; resume left as is"]
    if profile is None and analyse:
        profile = analyse_posting(client, base, job)

    target_words = len(sections.summary.split())
    prompt = (
        "You are editing a software engineer's own resume for one job posting. "
        "The resume text below is the ONLY source of facts. Three things may change:\n"
        "1. subtitle: the one-line role description under the name. Reword it toward "
        "the posting's role, using only areas the resume already shows. Keep the "
        "LaTeX separators exactly as in the current subtitle (the \\;$\\cdot$\\; "
        "between parts) and under 90 characters.\n"
        "2. summary: rewrite the paragraph so the experience most relevant to this "
        "posting comes first. Keep the first-person, plain voice of the current "
        "summary and reuse its own sentences and phrases wherever possible; about "
        "%d words and never more than %d, because the resume must stay on one page; "
        "no new tools, employers, numbers or claims that the resume "
        "does not contain; no buzzwords (passionate, leverage, cutting-edge, "
        "seamless, dynamic, innovative, results-driven); no em dashes; no "
        "exclamation marks. Write & as \\& and %% as \\%%.\n"
        "3. skills: for each category, return the SAME items reordered so the ones "
        "the posting asks for come first. Never add, drop, rename or merge an item; "
        "copy each item exactly as given, including any parentheses.\n"
        "4. bullets: a list with one entry per bullet block, in block order. Each "
        "entry lists that block's bullet numbers in the order they should print, the "
        "bullet most relevant to the posting first; every number exactly once. The "
        "bullets' words never change. Always return this list, even when no order "
        "changes.\n"
        "If a part is already right for the posting, return it unchanged. "
        "Reframe, never invent: the same facts may lead with a different "
        "outcome or use a term the resume already has, but no new claim.\n"
        "notes: one sentence on what you changed and why.\n"
        "%sPosting: %s\nCurrent subtitle: %s\nCurrent summary: %s\nCurrent skills: %s\n"
        "Bullet blocks: %s\nResume text: %s"
    ) % (
        target_words,
        target_words + 10,
        _profile_prompt(profile),
        _posting_json(job),
        sections.subtitle,
        sections.summary,
        json.dumps({category: items for category, items in sections.skills}, ensure_ascii=True),
        json.dumps(
            [
                {"block": index, "under": heading, "bullets": ["%d: %s" % (n, _plain(item)) for n, item in enumerate(items)]}
                for index, (heading, items) in enumerate(zip(bullet_headings(base.tex), sections.bullets))
            ],
            ensure_ascii=True,
        ),
        base.plain_text[:5000],
    )
    response = client.complete_json(prompt, _TAILOR_SCHEMA)
    if response is None:
        return sections, _profile_notes(profile) + ["LLM gave no usable proposal; resume left as is"]

    notes = _profile_notes(profile)
    # The subtitle is the one line meant to echo the posting's role, so the
    # words of the job title count as grounded there and nowhere else.
    subtitle, subtitle_notes = _accept_text(
        base,
        "subtitle",
        response.get("subtitle"),
        sections.subtitle,
        (2, 16),
        frozenset(_terms(job.title or "")),
    )
    summary, summary_notes = _accept_text(
        base, "summary", response.get("summary"), sections.summary, summary_bounds(sections.summary)
    )
    skills, skill_notes = _accept_skills(sections.skills, response.get("skills"))
    bullets, bullet_notes = _accept_bullets(sections.bullets, bullet_headings(base.tex), response.get("bullets"))
    notes.extend(subtitle_notes + summary_notes + skill_notes + bullet_notes)
    if isinstance(response.get("notes"), str) and response["notes"].strip():
        notes.append("model: %s" % " ".join(response["notes"].split())[:300])
    return ResumeSections(subtitle=subtitle, summary=summary, skills=skills, bullets=bullets), notes


# --- compiling --------------------------------------------------------------------


LONG_ANSWER_MAX_CHARS = 700
_LONG_ANSWER_SCHEMA = '{"can_answer": true, "answer": ""}'
_LONG_ANSWER_PROMPT = (
    "Write the candidate's answer to one question on a job application form, as "
    "they would type it themselves: first person, plain and specific, %s, "
    "under %d characters, one paragraph. Use only facts from their "
    "resume below; you may name the company, the role and what the posting says "
    "the team works on. Never invent a project, number, employer, date, feeling "
    "or plan the resume does not state. Select from what is true, never add: "
    "lead with the strongest relevant evidence and its number rather than "
    "chronology, prefer a concrete situation over an adjective, say so when "
    "the candidate contributed rather than owned the work, and never describe "
    "adjacent work in the posting's exact terms. Every sentence must survive "
    "an interview without backtracking. Where it fits the question, end by "
    "connecting that evidence to what the posting says this team works on. "
    "No buzzwords, no em or en dashes, no "
    "exclamation marks, no lists, no greeting or sign-off. If the resume cannot "
    "answer it (a reference, a date, a legal or personal fact), set can_answer "
    "to false.%s\n\nTHE CANDIDATE'S RESUME\n%s\n\nTHE JOB\n%s at %s\n%s\n\nQUESTION\n%s"
)


def write_long_answer(
    client: LLMClient,
    base: Union[BaseResume, ResumeSource],
    job: JobPosting,
    question: str,
    max_chars: int = LONG_ANSWER_MAX_CHARS,
) -> Optional[str]:
    """The candidate's answer to a form's long question, from the resume and the posting only.

    None when the model declines, or when after two tries the text still names
    something neither source mentions or trips the same lint as the summary.
    """
    if not client.available():
        return None
    known = frozenset(_terms(" ".join(part or "" for part in (job.title, job.company, job.location, job.description, question))))
    # A chat box takes one short sentence; a form's text area takes a paragraph.
    shape, min_words = ("one sentence", 8) if max_chars < 200 else ("2 to 4 sentences", 15)
    problems = []  # type: List[str]
    for _ in range(2):
        feedback = ""
        if problems:
            feedback = "\nYour last draft was refused; fix these: %s." % "; ".join(problems)
        prompt = _LONG_ANSWER_PROMPT % (
            shape,
            max_chars,
            feedback,
            base.plain_text[:8000],
            job.title or "a role",
            job.company or "the company",
            (job.description or "")[:3000],
            question,
        )
        response = client.complete_json(prompt, _LONG_ANSWER_SCHEMA)
        if response is None or response.get("can_answer") is False:
            return None
        answer = response.get("answer")
        if not isinstance(answer, str):
            return None
        answer = " ".join(answer.split())
        problems = _lint(answer, "the answer")
        problems += ["it names %s, which neither the resume nor the posting does" % term
                     for term in ungrounded_terms(answer, base, known)]
        if len(answer) > max_chars:
            problems.append("it runs to %d characters, over %d" % (len(answer), max_chars))
        if len(answer.split()) < min_words:
            problems.append("it is too short to answer the question")
        if not problems:
            return answer
    logger.info("No long answer for %r: %s", question, "; ".join(problems))
    return None


#: TeX primitives that run programs or read files other than the resume itself.
_UNSAFE_TEX = re.compile(
    r"\\(write18|ShellEscape|directlua|input|include|InputIfFileExists|openin|openout|read|immediate|csname)(?![A-Za-z])"
)


def unsafe_tex(tex: str) -> Optional[str]:
    """The first command in the LaTeX that could run a program or read another file, or None."""
    match = _UNSAFE_TEX.search(tex)
    return match.group(0) if match else None


def find_compiler(preferred: str = "") -> Optional[Tuple[str, str]]:
    """(name, path) of the first LaTeX compiler on PATH, or None."""
    names = [preferred.strip()] if preferred.strip() else ["tectonic", "pdflatex", "xelatex", "lualatex"]
    for name in names:
        found = shutil.which(name)
        if found:
            return name, found
    return None


def compile_pdf(tex_path: Path, out_dir: Path, compiler: str = "", timeout_s: int = 240) -> Path:
    found = find_compiler(compiler)
    if found is None:
        raise ResumeError(
            "no LaTeX compiler found; install one with `brew install tectonic` "
            "(or set TEX_COMPILER to pdflatex/xelatex)"
        )
    name, path = found
    # The compiler runs inside the .tex directory (so \input and images resolve),
    # which would misplace a relative out_dir.
    tex_path = tex_path.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if name == "tectonic":
        command = [path, "--outdir", str(out_dir), str(tex_path)]
    else:
        # The .tex may carry model-written lines; never let it run shell commands (\write18).
        command = [
            path,
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "-output-directory=%s" % out_dir,
            str(tex_path),
        ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(tex_path.parent),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        raise ResumeError("%s took longer than %d seconds" % (name, timeout_s)) from exc
    except OSError as exc:
        raise ResumeError("could not run %s: %s" % (name, exc)) from exc

    pdf = out_dir / (tex_path.stem + ".pdf")
    if completed.returncode != 0 or not pdf.exists():
        output = (completed.stdout or "") + (completed.stderr or "")
        tail = "\n".join(output.strip().splitlines()[-15:])
        raise ResumeError("%s failed on %s:\n%s" % (name, tex_path.name, tail))
    size = pdf.stat().st_size
    if size == 0:
        raise ResumeError("%s wrote an empty PDF" % name)
    if size > NAUKRI_MAX_BYTES:
        raise ResumeError(
            "the PDF is %d bytes; Naukri accepts at most %d" % (size, NAUKRI_MAX_BYTES)
        )
    return pdf


_PAGE_OBJECT = re.compile(rb"/Type\s*/Page(?!s)")
_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)


def pdf_page_count(path: Path) -> int:
    """Pages in a PDF; tectonic keeps page objects inside compressed object streams."""
    data = Path(path).read_bytes()
    count = len(_PAGE_OBJECT.findall(data))
    for match in _STREAM.finditer(data):
        try:
            count += len(_PAGE_OBJECT.findall(zlib.decompress(match.group(1))))
        except zlib.error:
            continue
    return count


def _slug(value: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:limit].strip("-") or "job"


def _is_fresh(pdf: Path, *sources: Path) -> bool:
    if not pdf.exists():
        return False
    built = pdf.stat().st_mtime
    return all(source.stat().st_mtime <= built for source in sources if source.exists())


def _publish(pdf: Path, file_name: str) -> Path:
    target = pdf.with_name(file_name)
    if target != pdf:
        shutil.copyfile(str(pdf), str(target))
    return target


def _compile_sections(tex_path: Path, base: BaseResume, sections: ResumeSections, settings: Settings) -> Path:
    tex_path.write_text(render(base.tex, sections), encoding="utf-8")
    return compile_pdf(tex_path, tex_path.parent, settings.tex_compiler)


def build_base_pdf(settings: Settings) -> Path:
    """Attach an uploaded PDF unchanged, or compile the configured LaTeX source."""
    source = Path(settings.resume_path)
    if source.suffix.lower() == ".pdf":
        try:
            extract_resume_text(str(source))
        except ProfileError as exc:
            raise ResumeError(str(exc)) from exc
        return source.resolve()
    base = load_base(settings.resume_path)
    out_dir = Path(settings.resume_out_dir) / "base"
    target = out_dir / pdf_file_name(base, settings.resume_file_name)
    if _is_fresh(target, base.path):
        return target
    pdf = compile_pdf(base.path, out_dir, settings.tex_compiler)
    logger.info("Compiled %s -> %s (%d KB)", base.path.name, target, pdf.stat().st_size // 1024)
    return _publish(pdf, target.name)


def _folder_name(value: str, limit: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 .&()+-]+", " ", value)
    return " ".join(cleaned.split()).strip(" .")[:limit].strip(" .")


def _recorded(record: Path) -> dict:
    try:
        loaded = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def tailored_dir(settings: Settings, job: JobPosting) -> Path:
    """RESUME_OUT_DIR/tailored/<Company - Title>/: one folder per posting, named for it."""
    company = _folder_name(job.company or "") or "Unknown company"
    title = _folder_name(job.title or "") or "Role"
    root = Path(settings.resume_out_dir) / "tailored"
    folder = root / ("%s - %s" % (company, title))
    recorded_id = _recorded(folder / "tailoring.json").get("job_id")
    if recorded_id and recorded_id != job.job_id:
        folder = root / ("%s - %s (%s)" % (company, title, _slug(job.job_id, 16)))
    return folder


def tailored_artifact_paths(settings: Settings, filename: str) -> List[Path]:
    """Read legacy and isolated run artifacts without sharing their output folders."""
    output = Path(settings.resume_out_dir or paths.user("resume/out")).resolve()
    library = Path(os.environ.get("MORROW_RESUME_LIBRARY_DIR") or output).resolve()
    roots = {output, library}
    roots.update(path for path in (library / "runs").glob("*") if path.is_dir())
    roots.update(path for root in list(roots) for path in (root / "lanes").glob("*") if path.is_dir())
    return sorted({path for root in roots for path in (root / "tailored").glob("*/%s" % filename)
                   if path.is_file()})


def uploaded_pdf(settings: Settings) -> Optional[Path]:
    """The resume the user uploaded, when RESUME_PATH is a PDF that exists; else None."""
    source = Path(settings.resume_path or "")
    if source.suffix.lower() == ".pdf" and source.is_file():
        return source.resolve()
    return None


def _newest_first(paths: List[Path]) -> List[Path]:
    return sorted(paths, key=lambda path: path.stat().st_mtime, reverse=True)


def _sent_from(pdf: Path) -> bool:
    """Whether `pdf` is a resume a run sent from its tailored folder.

    The folder also holds tailored.pdf, the compiled draft, which stays there when the
    tailored version ran past the base's page count and the base resume went out instead.
    tailoring.json records the PDF that was sent, so when it exists only that one counts.
    """
    record = pdf.parent / "tailoring.json"
    if not record.is_file():
        return pdf.name != "tailored.pdf"
    sent = Path(str(_recorded(record).get("resume") or ""))
    return sent.name == pdf.name and sent.parent.name == pdf.parent.name


def tailored_pdfs_for(settings: Settings, job: JobPosting) -> List[Path]:
    """PDFs already tailored for this posting, then any for the same company; newest first within each."""
    folder = saved_tailoring_dir(settings, job)
    own = _newest_first([path for path in folder.glob("*.pdf") if path.is_file() and _sent_from(path)]) if folder else []
    company = _folder_name(job.company or "")
    if not company:
        return own
    prefix = ("%s - " % company).casefold()
    same_company = [path for path in tailored_artifact_paths(settings, "*.pdf")
                    if path.parent.name.casefold().startswith(prefix) and path not in own and _sent_from(path)]
    return own + _newest_first(same_company)


def pdf_for_job(settings: Settings, job: JobPosting, fallback: Optional[Path]) -> Optional[Path]:
    """The resume to attach for `job`: one tailored for it or its company when one exists, else `fallback`.

    The 2026-11-03 run sent onboarding.pdf to every company site while 27 tailored
    PDFs sat unused under RESUME_OUT_DIR/tailored/; the upload step now looks there first.
    """
    for pdf in tailored_pdfs_for(settings, job):
        logger.info("      resume: attaching %s (tailored, from %s)", pdf.name, pdf.parent.name)
        return pdf
    return fallback


def saved_tailoring_dir(settings: Settings, job: JobPosting) -> Optional[Path]:
    """Find an existing posting by exact ID or URL, including previous runs."""
    current = tailored_dir(settings, job)
    if current.is_dir():
        return current
    matches = []
    for path in tailored_artifact_paths(settings, "tailoring.json"):
        record = _recorded(path)
        if ((job.job_id and record.get("job_id") == job.job_id)
                or (job.url and record.get("url") == job.url)):
            matches.append(path)
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_mtime).parent


def _write_posting(path: Path, job: JobPosting) -> None:
    lines = [
        "Title: %s" % (job.title or ""),
        "Company: %s" % (job.company or ""),
        "Location: %s" % (job.location or ""),
        "Experience: %s" % (job.experience or ""),
        "Salary: %s" % (job.salary or ""),
        "Posted: %s" % (job.posted_label or ""),
        "URL: %s" % (job.url or ""),
        "Saved: %s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
        "",
        job.description or "",
    ]
    try:
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not write %s: %s", path, exc)


def _write_record(
    record: Path, job: JobPosting, pdf: Path, notes: List[str], profile: Optional[JobProfile] = None
) -> None:
    try:
        record.write_text(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "title": job.title,
                    "company": job.company,
                    "location": job.location,
                    "url": job.url,
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "resume": str(pdf),
                    "notes": notes,
                    "analysis": profile.report() if profile is not None else None,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("Could not write %s: %s", record, exc)


def build_tailored_pdf(
    settings: Settings, client: LLMClient, job: JobPosting
) -> Tuple[Path, List[str]]:
    """The PDF to apply with for `job`: tailored when possible, else the base.

    Every posting gets its own folder, RESUME_OUT_DIR/tailored/<Company - Title>/,
    holding posting.txt, the tailored .tex, the PDF that was sent (under the
    recruiter-visible file name) and a tailoring.json that records what changed,
    so a submitted resume can always be read back.
    """
    base = load_base(settings.resume_path)
    file_name = pdf_file_name(base, settings.resume_file_name)
    out_dir = tailored_dir(settings, job)
    target = out_dir / file_name
    record = out_dir / "tailoring.json"
    if _is_fresh(target, base.path):
        notes = list(_recorded(record).get("notes") or [])
        return target, ["reused the tailored resume built earlier"] + notes

    out_dir.mkdir(parents=True, exist_ok=True)
    _write_posting(out_dir / "posting.txt", job)
    profile = analyse_posting(client, base, job)
    sections, notes = tailor(client, base, job, profile, analyse=False)
    base_pdf = build_base_pdf(settings)
    base_pages = pdf_page_count(base_pdf)
    tailored_tex = out_dir / "tailored.tex"
    result = None  # type: Optional[Path]
    try:
        pdf = _compile_sections(tailored_tex, base, sections, settings)
        if pdf_page_count(pdf) > base_pages and sections.summary != base.sections.summary:
            notes.append("the rewritten summary ran past page %d; kept the base summary" % base_pages)
            sections = ResumeSections(sections.subtitle, base.sections.summary, sections.skills)
            pdf = _compile_sections(tailored_tex, base, sections, settings)
        if pdf_page_count(pdf) > base_pages:
            notes.append("tailored resume ran past page %d; used the base resume" % base_pages)
        else:
            result = _publish(pdf, file_name)
    except ResumeError as exc:
        logger.warning("Tailored resume did not compile (%s); applying with the base resume", exc)
        notes.append("tailoring failed to compile; used the base resume")
    if result is None:
        result = base_pdf
    _write_record(record, job, result, notes, profile)
    return result, notes


# --- the Naukri profile -----------------------------------------------------------


def _wait(driver: Any, condition: Callable[[Any], Any], timeout: float, what: str) -> Any:
    try:
        return WebDriverWait(driver, timeout).until(condition)
    except TimeoutException as exc:
        raise ResumeError("timed out waiting for %s" % what) from exc


def _visible(driver: Any, selector: str) -> Optional[Any]:
    try:
        for element in driver.find_elements(By.CSS_SELECTOR, selector):
            if element.is_displayed():
                return element
    except (StaleElementReferenceException, WebDriverException):
        return None
    return None


def shown_resume(driver: Any) -> Tuple[str, str]:
    """(file name, preview text such as 'Uploaded on Oct 10, 2026') from the profile."""
    name = _visible(driver, _RESUME_NAME)
    preview = _visible(driver, _RESUME_PREVIEW)
    return (
        " ".join(name.text.split()) if name is not None else "",
        " ".join(preview.text.split()) if preview is not None else "",
    )


def _today_labels() -> List[str]:
    now = datetime.now()
    labels = [now.strftime("%b %d, %Y")]
    labels.append("%s %d, %d" % (now.strftime("%b"), now.day, now.year))
    return labels


def _shows_upload(driver: Any, file_name: str) -> bool:
    """True when the card shows a resume uploaded today.

    Naukri rewrites file names on upload (spaces, brackets, length), so a name
    comparison reported a successful upload as a failure; today's upload date
    on any shown resume is the evidence that counts.
    """
    name, preview = shown_resume(driver)
    if not name or not any(label in preview for label in _today_labels()):
        return False
    if name != file_name:
        logger.debug("Profile shows %s for today's upload of %s", name, file_name)
    return True


def _upload_message(driver: Any) -> str:
    box = _visible(driver, _RESUME_MESSAGE)
    return " ".join(box.text.split()) if box is not None else ""


def _upload_error(driver: Any) -> str:
    text = _upload_message(driver)
    return "" if not text or "success" in text.lower() else text


def upload_resume(driver: Any, pdf_path: Path, dry_run: bool = False) -> ResumeUpload:
    """Put `pdf_path` on the profile and verify it is shown, before and after a reload."""
    pdf_path = Path(pdf_path).resolve()
    if not pdf_path.is_file():
        raise ResumeError("resume PDF not found: %s" % pdf_path)
    if not safe_get(driver, PROFILE_URL):
        raise ResumeError("could not open the profile page")
    _wait(driver, lambda d: _visible(d, _RESUME_CARD), 20, "the resume card")
    before_name, before_preview = shown_resume(driver)
    logger.info("Profile resume now: %s (%s)", before_name or "none", before_preview or "-")
    if dry_run:
        logger.info("Dry run: would upload %s. Nothing was changed.", pdf_path.name)
        return ResumeUpload(file_name=before_name, shown=before_preview, uploaded=False)
    # Every upload of the same file name on the same day leaves the card exactly as
    # it was, so then only Naukri's own success message proves the new file landed.
    card_already_matches = _shows_upload(driver, pdf_path.name)

    try:
        control = driver.find_element(By.CSS_SELECTOR, _RESUME_INPUT)
    except WebDriverException as exc:
        raise ResumeError("the resume upload control is missing (%s)" % type(exc).__name__) from exc
    try:
        control.send_keys(str(pdf_path))
    except ElementNotInteractableException:
        # Naukri hides the file input behind a styled button; a hidden input
        # still accepts a path once it is displayed.
        driver.execute_script(
            "arguments[0].style.display='block'; arguments[0].style.visibility='visible';",
            control,
        )
        control.send_keys(str(pdf_path))

    def _done(d: Any) -> bool:
        if _upload_message(d):
            return True
        return not card_already_matches and _shows_upload(d, pdf_path.name)

    _wait(driver, _done, UPLOAD_WAIT_S, "Naukri to confirm the upload")
    error = _upload_error(driver)
    if error:
        raise ResumeError("Naukri refused the upload: %s" % error)
    message = _upload_message(driver)
    if message:
        logger.info("Naukri says: %s", message)
    human_pause(2.0, 4.0)

    if not safe_get(driver, PROFILE_URL):
        raise ResumeError("could not reload the profile page to verify the upload")
    _wait(driver, lambda d: _visible(d, _RESUME_CARD), 20, "the resume card after reload")
    if not _shows_upload(driver, pdf_path.name):
        name, preview = shown_resume(driver)
        raise ResumeError(
            "after reload the profile shows %r (%s), not a resume uploaded today (%s)"
            % (name, preview, pdf_path.name)
        )
    name, preview = shown_resume(driver)
    logger.info("Profile resume is now %s (%s)", name, preview)
    return ResumeUpload(file_name=name, shown=preview, uploaded=True)


def file_digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- command line -----------------------------------------------------------------


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python3 -m common.resume",
        description="Use a saved PDF, compile LaTeX, or tailor a LaTeX resume to a job posting.",
    )
    parser.add_argument("--tailor", metavar="JD_FILE", help="text file with the job description")
    parser.add_argument("--title", default="", help="job title (with --tailor)")
    parser.add_argument("--company", default="", help="company name (with --tailor)")
    parser.add_argument(
        "--upload",
        action="store_true",
        help="also put the selected or compiled PDF on the Naukri profile and verify it is shown",
    )
    parser.add_argument("--headless", action="store_true", help="run the browser without a window")
    parser.add_argument("--env", metavar="PATH", help="path to a .env file")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    from .run import EXIT_CONFIG, EXIT_FAILED, EXIT_LOGIN, EXIT_OK, configure_logging, keep_log
    from . import config, llm

    args = parse_args(argv)
    configure_logging(args.verbose)
    try:
        settings = config.load_settings(args.env, {"headless": True} if args.headless else {})
    except Exception as exc:
        logger.error("Could not load settings: %s", exc)
        return EXIT_CONFIG
    keep_log(settings, "resume")
    if args.upload:
        problems = settings.validate()
        if problems:
            for problem in problems:
                logger.error("Config: %s", problem)
            return EXIT_CONFIG

    try:
        if args.tailor:
            description = Path(args.tailor).read_text(encoding="utf-8")
            job = JobPosting(
                job_id="manual-%s" % datetime.now().strftime("%Y%m%d-%H%M%S"),
                url="",
                title=args.title,
                company=args.company,
                description=description,
            )
            pdf, notes = build_tailored_pdf(settings, llm.build_client(settings), job)
            for note in notes:
                logger.info("  - %s", note)
        else:
            pdf = build_base_pdf(settings)
    except (ResumeError, OSError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILED
    logger.info("Resume PDF: %s (%d KB)", pdf, pdf.stat().st_size // 1024)
    if not args.upload:
        return EXIT_OK

    from naukri_bot import update_profile

    try:
        result = update_profile.with_session(settings, lambda driver: upload_resume(driver, pdf))
    except update_profile._NeedsHuman as exc:
        logger.error("Login needs a human: %s", exc)
        return EXIT_LOGIN
    except (ResumeError, update_profile.ProfileUpdateError) as exc:
        logger.error("%s", exc)
        return EXIT_FAILED
    update_profile.mark_resume(Path(settings.profile_update_state_path), pdf)
    logger.info("Profile shows %s (%s).", result.file_name, result.shown)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
