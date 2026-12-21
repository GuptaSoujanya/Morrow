"""Recognize public posting links without resolving hosts or following redirects."""

import re
from urllib.parse import urlsplit


def posting_url(value: str) -> str:
    """Keep a plain HTTPS posting path; discard only known attribution parameters."""
    if not value or len(value) > 2048 or not re.fullmatch(r"[A-Za-z0-9./:?&=_~#%-]+", value):
        return ""
    try:
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.port not in (None, 443):
            return ""
    except ValueError:
        return ""
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::443)?", url.netloc.lower()):
        return ""
    if (not re.fullmatch(r"(?:/[a-zA-Z0-9._~-]+)+/?", url.path)
            or any(part in (".", "..") for part in url.path.split("/"))
            or (url.fragment and url.fragment != "app")
            or (url.query and not all(re.fullmatch(r"(?:utm_\w+|gh_src|source)=[\w.-]*", item)
                                      for item in url.query.split("&")))):
        return ""
    return f"https://{url.hostname}{url.path.rstrip('/')}"


# An ATS domain alone does not make an OAuth, redirect or account URL a job.
_ROLE_PATHS = {
    "greenhouse": r"/[\w-]+/jobs/\d+",
    "lever": r"/[\w-]+/[\da-fA-F-]{32,36}(?:/apply)?",
    "ashby": r"/[\w.-]+/[\da-fA-F-]{32,36}(?:/application)?",
    "workable": r"/[\w-]+/j/[\w-]+(?:/apply)?",
    "smartrecruiters": r"/[\w-]+/\d+[\w-]*",
    "workday": r"/(?:[\w.-]+/)*job/(?:[\w.-]+/)*[\w.-]+",
    "icims": r"/jobs/\d+/[\w-]+/job",
    "bamboohr": r"/careers/\d+",
    "jobvite": r"/(?:[\w-]+/)?job/[\w-]+",
    "oracle": r"/(?:[\w.-]+/)*job/\d+",
}


def career_url(url: str, ats: str) -> str:
    """Return a supported direct job link, never an arbitrary same-host page."""
    pattern = _ROLE_PATHS.get(ats)
    return url if url and pattern and re.fullmatch(pattern, urlsplit(url).path) else ""
