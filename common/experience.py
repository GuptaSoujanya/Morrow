"""Resolve screening tenure from explicit years for the exact subject asked."""

import math
import re
from decimal import Decimal
from typing import Final, Mapping, NamedTuple, Optional, Sequence

from .models import Profile, Settings


_NUMBER: Final = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_YEARS: Final = r"(?:years?|yrs?)"
_EXP: Final = r"(?:experience|exp\.?)"
_PREP: Final = r"(?:in|with|on|using)"
_COUNT_START: Final = r"(?:how many|how much|(?:what is|what's) your|(?:please )?(?:enter|provide|specify|share) your)?\s*"
_THRESHOLD: Final = re.compile(
    rf"(?:do you have|have you had) (?:(at least|a minimum of|minimum(?: of)?|more than|over|"
    rf"less than|under|at most|no more than) )?({_NUMBER})\s*(\+)?\s*{_YEARS} (?:of )?"
    rf"(?:(?:hands[- ]on )?{_EXP} {_PREP} (.+)|(.+?) {_EXP})"
)
_COUNTS: Final = tuple(map(re.compile, (
    rf"(?:how many )?{_YEARS}(?: of)?(?: (?:hands[- ]on|relevant))? {_EXP}"
    rf"(?: do you have)? {_PREP} (.+)",
    rf"how many {_YEARS} (?:have you (?:worked {_PREP}|used|been using)|"
    rf"(?:you have|do you have) {_EXP} {_PREP}) (.+)",
    rf"{_COUNT_START}(?:(?:total|overall|relevant|hands[- ]on) )?{_EXP}(?: do you have)? {_PREP} (.+)",
    rf"{_COUNT_START}(?:{_YEARS} of )?(.+?) {_EXP}(?: do you have)?",
    rf"(?:number of )?{_YEARS} (?:of|in|with|using) (.+)",
)))
_TOTAL: Final = re.compile(
    rf"{_COUNT_START}(?:{_YEARS} of )?(?:total|overall)(?: {_YEARS} of)?"
    rf"(?: (?:work|professional))? {_EXP}(?: do you have)?"
)
_TENURE_SIGNAL: Final = re.compile(
    rf"\b(?:how (?:many (?:{_YEARS}|months?)|long) (?:have you|did you|do you|you) "
    rf"(?:worked?|used?|been (?:working|using))\b|(?:{_YEARS}|months?)\s+using\b|yoe\b|"
    rf"^(?:(?:total|overall|relevant) )?{_EXP}(?:\s*[:–—]|\s+(?:of|for)\b)|^relevant {_EXP}\b)"
)
_UNIT: Final = re.compile(rf"\b(?:{_YEARS}|months?|tenure|duration)\b")
_EXPERIENCE: Final = re.compile(rf"\b{_EXP}\b")
_COMPOUND: Final = re.compile(r"[;?!,&]|\b(?:and|or|plus|alongside|with)\b")
_NARRATIVE: Final = re.compile(r"^(?:please )?(?:describe|tell (?:us|me) about|discuss|summarize|explain)\b")

# Only interchangeable names, never broader/narrower technologies or skill families.
_ALIASES: Final = {
    alias: group[0]
    for group in (
        ("node.js", "nodejs", "node js"), ("react", "react.js", "reactjs", "react js"),
        ("next.js", "nextjs", "next js"), ("aws", "amazon web services"),
        ("llm", "llms", "large language model", "large language models", "large language model(s)"),
        ("generative ai", "gen ai", "genai", "generative artificial intelligence"),
        ("artificial intelligence", "ai"), ("machine learning", "ml"),
        ("microservices", "microservice"), ("go", "golang"),
    ) for alias in group
}


def question_key(question: str) -> str:
    """Ignore case, whitespace and a final question mark, but keep meaningful punctuation."""
    return " ".join(question.casefold().split()).removesuffix("?").rstrip()


def _count_label(question: str) -> str:
    """Remove whole-field instructions, not qualifiers attached to a skill."""
    return re.sub(rf"\s*(?:\(in {_YEARS}\)|\(yrs?\)|[:,] in {_YEARS})$", "", question)


def is_skill_tenure(question: str, numeric_field: bool = False) -> bool:
    """Recognize review candidates more broadly than the grammar we can answer."""
    text = question_key(question)
    label = _count_label(text)
    if _TOTAL.fullmatch(label) or any(_TOTAL.fullmatch(label.removesuffix(s)) for s in (" in years", " in yrs")):
        return False
    has_exp = _EXPERIENCE.search(text) is not None
    if not numeric_field and not _UNIT.search(text) and (
        _NARRATIVE.match(text) or text.startswith(("do you have ", "have you had "))
    ):
        return False
    return bool(_TENURE_SIGNAL.search(text) or any(pattern.fullmatch(label) for pattern in _COUNTS)
                or (has_exp and (_UNIT.search(text) or numeric_field)))


class VerifiedYears(NamedTuple):
    amount: Decimal
    grounding: str


def verified_years(question: str, facts: Mapping[str, float]) -> Optional[tuple[VerifiedYears, Optional[bool]]]:
    """Return the stated duration and, for a supported threshold, its truth value."""
    label = _count_label(question_key(question))
    if _NARRATIVE.match(label):
        return None
    threshold = _THRESHOLD.fullmatch(label)
    count = next((match for pattern in _COUNTS if (match := pattern.fullmatch(label))), None)
    if not threshold and not count:
        return None
    subject = (threshold[4] or threshold[5]) if threshold else count[1] if count else ""
    if _COMPOUND.search(subject) or subject.startswith(("total ", "overall ", "relevant ")):
        return None
    # First try the whole label. A trailing bare "in years" is a unit, not another skill.
    matches = []
    for label in (subject, re.sub(rf" in {_YEARS}$", "", subject)):
        canonical = _ALIASES.get(label, label)
        matches = [(name, amount) for name, amount in facts.items()
                   if _ALIASES.get(question_key(name), question_key(name)) == canonical]
        if matches:
            break
    if not matches or any(type(amount) not in (float, int) or not math.isfinite(amount) or amount < 0
                          for _, amount in matches):
        return None
    amounts = {Decimal(str(amount)) for _, amount in matches}
    if len(amounts) != 1:
        return None
    amount = amounts.pop()
    fact = VerifiedYears(amount, "skill_years:" + " / ".join(sorted(name for name, _ in matches)))
    if not threshold:
        return fact, None
    comparator, bound, plus = threshold.group(1, 2, 3)
    if (comparator and plus) or not (comparator or plus):
        # A bare "Do you have 3 years" doesn't specify exact vs minimum.
        return None
    return fact, _compare(amount, comparator or "at least", Decimal(bound))


_COMPARATORS: Final = ("less than", "under", "below", "at most", "no more than", "up to",
                       "more than", "over", "above", "at least", "minimum", "minimum of", "a minimum of")
_EXACT: Final = re.compile(rf"({_NUMBER})(?:\s*{_YEARS})?")
_RANGE: Final = re.compile(rf"({_NUMBER})(?:\s*{_YEARS})?\s*(?:[-–—]|to)\s*({_NUMBER})(?:\s*{_YEARS})?")
_BOUND: Final = re.compile(rf"({'|'.join(_COMPARATORS)})\s*({_NUMBER})(?:\s*{_YEARS})?")
_PLUS: Final = re.compile(rf"({_NUMBER})(?:\s*{_YEARS})?\s*\+(?:\s*{_YEARS})?")


def _compare(amount: Decimal, comparator: str, bound: Decimal) -> bool:
    if comparator in ("more than", "over", "above"):
        return amount > bound
    if comparator in ("less than", "under", "below"):
        return amount < bound
    if comparator in ("at most", "no more than", "up to"):
        return amount <= bound
    return amount >= bound


def _option_contains(option: str, amount: Decimal) -> bool:
    if exact := _EXACT.fullmatch(option):
        return amount == Decimal(exact[1])
    if ranged := _RANGE.fullmatch(option):
        return Decimal(ranged[1]) <= amount <= Decimal(ranged[2])
    if bound := _BOUND.fullmatch(option):
        return _compare(amount, bound[1], Decimal(bound[2]))
    return bool((plus := _PLUS.fullmatch(option)) and amount >= Decimal(plus[1]))


def render(value: str, options: Optional[Sequence[str]], field_type: str) -> Optional[str]:
    """Render explicit numeric or manual values without rounding or fuzzy option matches."""
    text = " ".join(value.casefold().split())
    exact = _EXACT.fullmatch(text)
    if options is not None:
        matches = [option for option in options if (
            _option_contains(" ".join(option.casefold().split()), Decimal(exact[1])) if exact
            else " ".join(option.casefold().split()) == text
        )]
        return matches[0] if len(matches) == 1 else None
    if field_type in ("number", "integer"):
        if not exact:
            return None
        amount = Decimal(exact[1])
        if field_type == "integer" and amount != amount.to_integral_value():
            return None
        return years_text(amount)
    return value if field_type not in ("select", "radio", "checkbox", "multiselect") else None


def years_text(amount: Decimal) -> str:
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


_LEGACY_YEARS: Final = re.compile(r"how many years|(?:years|yrs) of (?:experience|exp)\b|relevant experience|experience in years")
_LEGACY_SUBJECT: Final = re.compile(r"(?<![\w-])(?:in|with|on|using)\s+([^?]+?)\s*(?:\?|\.|$)")
_LEGACY_FILLER: Final = frozenset((
    "a an the any in of for with using hands-on hands on relevant experience exp years year yrs skills skill "
    "architecture engineer engineering development developer domain framework frameworks technology technologies "
    "tool tools stack programming language languages integration integrations"
).split())
_GENERATIVE: Final = ("generative ai", "gen ai", "genai", "llm", "llms", "large language model", "large language models")
_AGENTS: Final = ("agent to agent", "a2a", "agentic ai", "ai agents", "agents", "agent", "multi-agent", "multi agent")
_LEGACY_ALIASES: Final = {
    name: aliases for names, aliases in (
        (_GENERATIVE + ("generative artificial intelligence",), _GENERATIVE),
        (("artificial intelligence", "ai", "aiml", "ai ml", "ai/ml"),
         ("artificial intelligence", "ai", "aiml", "machine learning", "ml", "llm", "nlp")),
        (("machine learning", "ml"), ("machine learning", "ml")),
        (_AGENTS, _AGENTS),
        (("aws", "amazon web services"), ("aws", "amazon web services")),
        (("react", "reactjs"), ("react", "react.js", "reactjs")),
        (("node", "nodejs"), ("node", "node.js", "nodejs")),
        (("next", "nextjs"), ("next", "next.js", "nextjs")),
        (("microservice", "microservices"), ("microservice", "microservices")),
    ) for name in names
}


def _legacy_subjects(question: str) -> list[str]:
    match = _LEGACY_SUBJECT.search(question)
    if not match:
        return []
    subject = re.sub(r"[()]", " ", re.sub(r"\(s\)", "s", match[1]))
    subjects = []
    for part in re.split(r"\s*(?:,|&|\band\b|\bor\b|\bplus\b|\bwith\b)\s*", subject):
        words = part.split()
        while words and words[0] in _LEGACY_FILLER:
            words.pop(0)
        phrase = " ".join(words)
        known = next((form for form in (phrase, phrase.removesuffix("s")) if form in _LEGACY_ALIASES), None)
        if cleaned := known or " ".join(word for word in words if word not in _LEGACY_FILLER):
            subjects.append(cleaned)
    return subjects


def _legacy_contains(needle: str, text: str) -> bool:
    return len(needle) >= 2 and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(needle), text) is not None


def _legacy_matches(question: str, names: Sequence[str]) -> list[str]:
    skills = [(name, " ".join(name.casefold().split())) for name in names]
    subjects = _legacy_subjects(question)
    if not subjects:
        name = next((name for name, token in skills if _legacy_contains(token, question)), None)
        return [name] if name else []
    found = []
    for subject in subjects:
        terms = (subject,) + _LEGACY_ALIASES.get(subject, ())
        name = next((name for name, token in skills for term in terms
                     if _legacy_contains(term, token) or _legacy_contains(token, term)), None)
        if name is None:
            return []
        if name not in found:
            found.append(name)
    return found


def legacy_years(question: str, profile: Profile, settings: Settings) -> Optional[tuple[float, str]]:
    """Preserve the old standalone multi-skill and configured fallback rules."""
    question = " ".join(question.casefold().split())
    if not _LEGACY_YEARS.search(question):
        return None
    stated = _legacy_matches(question, list(profile.skill_years))
    if stated:
        amount = min(float(profile.skill_years[name]) for name in stated)
        if amount > 0:
            return amount, "skill_years:" + " + ".join(stated)
    elif settings.default_skill_experience_years > 0:
        return settings.default_skill_experience_years, "default_skill_experience_years"
    if settings.skill_years_from_total and profile.total_experience_years:
        listed = _legacy_matches(question, profile.skills)
        if listed:
            return float(profile.total_experience_years), "skills:%s + total_experience_years" % " + ".join(listed)
    return None
