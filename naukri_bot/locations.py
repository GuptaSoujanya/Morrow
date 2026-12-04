import re


_ALIASES = {
    "bangalore": "bengaluru", "gurgaon": "gurugram",
    "unknown": "unspecified", "not specified": "unspecified",
    "not disclosed": "unspecified",
}
_MODE = r"(?:hybrid|on[ -]?site|work from office|wfo)"
_MODE_LABEL = re.compile(rf"^{_MODE}\s*[-:]\s*|\s*[-:]\s*{_MODE}$")
_LIST_SEPARATOR = re.compile(r"[,/]|\b(?:or|and)\b")
_REMOTE = r"(?:(?:100%|fully)\s+)?(?:remote|wfh|work from home)(?:[ -]+only)?"


def _clean(text: str) -> str:
    # Parentheses describe a locality, region or work mode, not another list.
    text = re.sub(rf"\(\s*{_REMOTE}\s*\)", " - remote", text, flags=re.I)
    text = re.sub(r"\([^()]*\)", " ", text)
    return re.sub(r"\bn/a\b", "unspecified", " ".join(text.casefold().split()))


def _key(text: str) -> str:
    name = _MODE_LABEL.sub("", text.strip())
    if re.search(rf"^{_REMOTE}\b|\s*[-:]\s*{_REMOTE}$", name):
        return "remote"
    return _ALIASES.get(name, name)


def matches_preferred_location(location: str, preferred: list[str]) -> bool:
    """Return whether the posting lists an explicitly preferred location."""
    # A profile entry is one preference; its state/country is not another choice.
    wanted = {_key(part) for entry in preferred for part in _clean(entry).partition(",")[0].split("/")} - {""}
    listing = _clean(location) if location.strip() else "unspecified"
    return any(_key(part) in wanted for part in _LIST_SEPARATOR.split(listing))
