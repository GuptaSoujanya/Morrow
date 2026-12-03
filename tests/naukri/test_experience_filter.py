"""Searches ask Naukri for jobs matching the candidate's experience.

Measured on 8 October: /jobs-in-india?k=AI Engineer&sort=f&experience=3 returned
13 of 20 cards whose range covers 3 years, because the query endpoint redirects
to the canonical slug and drops the filter on the way. Requesting the slug
directly, /ai-engineer-jobs?k=ai engineer&sort=f&experience=3, returned 20 of 20
for the same page load.

Slug landing pages only exist for terms Naukri curates, and a missing one serves
an empty results page rather than a 404 - which is why an earlier attempt at
slug URLs was reverted: niche keywords silently returned nothing. So the
fallback to the query endpoint is the point of these tests, not a detail.
"""

import os
import sys
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from naukri_bot import sources
from common.models import JobPosting, Settings


CARD = """
<div class="srp-jobtuple-wrapper">
  <h2><a class="title" href="/job-listings-%(jid)s">AI Engineer</a></h2>
  <a class="comp-name">Acme</a>
  <span class="expwdth">2-4 Yrs</span>
  <span class="job-post-day">1 Day Ago</span>
</div>
"""


def _page(cards):
    return "<html><body>%s</body></html>" % "".join(
        CARD % {"jid": "%d" % n} for n in cards
    )


class _Driver:
    """Enough of a driver for _collect_pages: it serves pages by URL."""

    def __init__(self, pages_by_url, default="", redirects=None, controls=None):
        self.pages_by_url = pages_by_url
        self.default = default
        self.requested = []
        self.page_source = ""
        self.redirects = redirects or {}
        self.controls = controls or {}

    def get(self, url):
        self.requested.append(url)
        self.current_url = self.redirects.get(url, url)
        self.page_source = self.pages_by_url.get(self.current_url, self.default)

    def find_element(self, by, selector):
        if (by, selector) == (By.TAG_NAME, "body"):
            states = self.controls.get(self.current_url, ["Sort by: Date\nExperience\n3\n0 Yrs"])
            self.rendered = states.pop(0) if len(states) > 1 else states[0]
            return SimpleNamespace(text=self.rendered)
        if (by, selector) == (By.ID, "filter-sort") and "Sort by:" in self.rendered:
            return SimpleNamespace(text=self.rendered.split("Sort by:", 1)[1].splitlines()[0].strip())
        if by == By.CSS_SELECTOR and "srp-jobtuple-wrapper" in self.page_source:
            return SimpleNamespace()
        raise NoSuchElementException(selector)


@pytest.fixture
def no_wait(monkeypatch):
    """Cards are present the moment the page is served, so skip the render wait."""

    class _Wait:
        def __init__(self, driver, timeout, **kwargs):
            self.driver = driver

        def until(self, condition, message=""):
            for _ in range(3):
                try:
                    result = condition(self.driver)
                except NoSuchElementException:
                    continue
                if result:
                    return result
            raise TimeoutException(message)

    monkeypatch.setattr(sources.search_page, "WebDriverWait", _Wait)
    monkeypatch.setattr(sources, "human_pause", lambda *a, **k: None)
    monkeypatch.setattr(sources.search_page, "safe_get", lambda driver, url: bool(driver.get(url) or True))


SLUG_P1 = (
    "https://www.naukri.com/ai-engineer-jobs"
    "?k=ai%20engineer&sort=f&experience=3"
)
# The page number goes in the path. ?pageNo=2 is redirected to this path with
# the query string discarded, which cost nothing visible in the log -- the
# requested URL still read "sort=f&experience=3" -- while page 2 came back
# unfiltered: 0 of 20 cards covering 3 years against 20 of 20 on page 1.
SLUG_P2 = (
    "https://www.naukri.com/ai-engineer-jobs-2"
    "?k=ai%20engineer&sort=f&experience=3"
)
QUERY_P1 = (
    "https://www.naukri.com/ai-engineer-jobs-in-india?k=AI%20Engineer&sort=f"
)
QUERY_P2 = (
    "https://www.naukri.com/ai-engineer-jobs-in-india-2?k=AI%20Engineer&sort=f"
)


def test_the_fallback_endpoint_keeps_its_sort_on_every_page():
    """/jobs-in-india?k=... is redirected and loses sort=f, page 1 included.

    Measured on Machine Learning Engineer: the query form gave 6 of 20 cards
    within 4 days and a 21-day-old oldest card, the path form 20 of 20 posted
    today, and the same on pages 2 and 3.
    """
    assert sources._search_url("AI Engineer", "", 1, True) == QUERY_P1
    assert sources._search_url("AI Engineer", "", 2, True) == QUERY_P2
    assert "pageNo" not in sources._search_url("AI Engineer", "", 2, True)
    assert sources._search_url("AI Engineer", "", 3, True).startswith(
        "https://www.naukri.com/ai-engineer-jobs-in-india-3?"
    )


def test_a_keyword_with_no_sluggable_characters_still_searches():
    """"++" has no path to build from, so take the redirect over "/-jobs-in-india"."""
    url = sources._search_url("++", "", 2, True)

    assert url.startswith("https://www.naukri.com/jobs-in-india?")
    assert "pageNo=2" in url


def test_filter_is_opt_in_for_both_endpoints():
    assert "experience=3" in sources._slug_search_url("AI Engineer", "", 1, True, 3)
    assert "experience" not in sources._search_url("AI Engineer", "", 1, True)
    assert "experience=3" in sources._search_url("AI Engineer", "", 1, True, 3)


def test_the_slug_url_is_the_one_measured_to_work():
    assert sources._slug_search_url("AI Engineer", "", 1, True, 3) == SLUG_P1


def test_the_page_number_goes_in_the_path_not_the_query():
    """?pageNo= is redirected to the path form and the filter is lost with it."""
    url = sources._slug_search_url("AI Engineer", "", 2, True, 3)

    assert url == SLUG_P2
    assert "pageNo" not in url
    assert sources._slug_search_url("AI Engineer", "", 3, True, 3).startswith(
        "https://www.naukri.com/ai-engineer-jobs-3?"
    )


def test_page_one_has_no_page_suffix():
    """/ai-engineer-jobs-1 is not a page Naukri serves."""
    assert "-jobs?" in sources._slug_search_url("AI Engineer", "", 1, True, 3)


def test_every_page_of_a_keyword_stays_filtered(no_wait):
    """Page 2 onwards must carry the filter too, or most results are unfiltered."""
    driver = _Driver({SLUG_P1: _page([1, 2]), SLUG_P2: _page([3, 4])})

    jobs = sources.collect_from_search(
        driver, "AI Engineer", pages=2, experience=3
    )

    assert driver.requested == [SLUG_P1, SLUG_P2]
    assert len(jobs) == 4
    assert all("experience=3" in url for url in driver.requested)


def test_a_keyword_with_no_slug_page_falls_back_instead_of_vanishing(no_wait):
    """The failure that had slug URLs reverted: zero cards, no error, keyword lost."""
    fallback = QUERY_P1 + "&experience=3"
    driver = _Driver({fallback: _page([1, 2, 3])}, default="<html><body></body></html>")

    jobs = sources.collect_from_search(
        driver, "AI Engineer", pages=1, experience=3
    )

    assert driver.requested == [SLUG_P1, fallback]
    assert [job.job_id for job in jobs] == [
        sources.job_id_from_url("/job-listings-%d" % n) for n in (1, 2, 3)
    ]


def test_a_working_slug_is_not_searched_twice(no_wait):
    """Falling back after a successful slug would double every keyword's traffic."""
    driver = _Driver({SLUG_P1: _page([1])})

    sources.collect_from_search(driver, "AI Engineer", pages=1, experience=3)

    assert QUERY_P1 not in driver.requested


def test_zero_experience_uses_the_query_endpoint(no_wait):
    """Unset means unfiltered: no slug request, so no slug-404 risk at all."""
    driver = _Driver({QUERY_P1: _page([1])})

    sources.collect_from_search(driver, "AI Engineer", pages=1, experience=0)

    assert driver.requested == [QUERY_P1]


def test_page_two_repairs_only_after_a_multi_city_redirect(no_wait):
    base = "https://www.naukri.com/ai-research-engineer-jobs"
    query = "?k=ai%20research%20engineer&l=Bengaluru%2C%20Pune&sort=f&experience=3"
    redirected = base + "-in-bengaluru-2"
    repaired = redirected + "?sort=f&experience=3"
    driver = _Driver(
        {base + query: _page([1]), redirected: _page([99]), repaired: _page([2])},
        redirects={base + "-2" + query: redirected},
        controls={repaired: ["Loading", "Sort by: Date\nExperience\n3\n0 Yrs"]},
    )
    jobs = sources.collect_from_search(driver, "AI Research Engineer", "Bengaluru, Pune", 2, True, 3)
    assert [job.job_id for job in jobs] == ["1", "2"]
    assert driver.requested == [base + query, base + "-2" + query, repaired]


@pytest.mark.parametrize("controls", [
    "Sort by: Relevance\nDate\nExperience\n3\n0 Yrs",
    "Sort by: Date\nExperience\n30\n0 Yrs",
    "Sort by: Date\nAI Engineer\n3 years of experience",
])
def test_correct_url_is_insufficient_if_page_two_controls_disagree(no_wait, controls):
    driver = _Driver({SLUG_P1: _page([1]), SLUG_P2: _page([99])}, controls={SLUG_P2: [controls]})
    jobs = sources.collect_from_search(driver, "AI Engineer", pages=2, experience=3)
    assert [job.job_id for job in jobs] == ["1"]


@pytest.mark.parametrize("landing", [SLUG_P1, "https://other.example/ai-engineer-jobs-2", "https://www.naukri.com/login"])
def test_wrapped_or_non_search_pages_do_not_count(no_wait, landing):
    driver = _Driver({landing: _page([99]), SLUG_P1: _page([1])}, redirects={SLUG_P2: landing})
    jobs = sources.collect_from_search(driver, "AI Engineer", pages=3, experience=3)
    assert [job.job_id for job in jobs] == ["1"]
    assert driver.requested == [SLUG_P1, SLUG_P2]


def test_filtered_fallback_stops_if_the_site_strips_the_repair_again(no_wait):
    keyword = "C++ RAG"
    query = "?k=C%2B%2B%20RAG&l=Pune&sort=f&experience=3"
    generic = "https://www.naukri.com/c-rag-jobs-in-india" + query
    canonical = "https://www.naukri.com/c-rag-jobs-in-pune"
    repaired = canonical + "?k=C%2B%2B%20RAG&sort=f&experience=3"
    driver = _Driver({canonical: _page([99])}, redirects={generic: canonical, repaired: canonical})
    jobs = sources.collect_from_search(driver, keyword, "Pune", pages=1, experience=3)
    assert jobs == []
    assert driver.requested[1:] == [generic, repaired]


def test_repeated_results_stop_pagination_even_if_url_does_not_wrap(no_wait):
    driver = _Driver({SLUG_P1: _page([1, 2]), SLUG_P2: _page([2, 1])})
    jobs = sources.collect_from_search(driver, "AI Engineer", pages=3, experience=3)
    assert [job.job_id for job in jobs] == ["1", "2"]
    assert driver.requested == [SLUG_P1, SLUG_P2]


@pytest.mark.parametrize("location", ["", "Pune"])
def test_redirect_to_an_unrequested_city_is_not_a_repair_target(no_wait, location):
    query = QUERY_P1 if not location else QUERY_P1.replace("&sort=", "&l=Pune&sort=")
    other_city = "https://www.naukri.com/ai-engineer-jobs-in-hyderabad"
    driver = _Driver({other_city: _page([99])}, redirects={query: other_city})
    assert sources.collect_from_search(driver, "AI Engineer", location, pages=1) == []
    assert driver.requested == [query]


def test_collect_candidates_passes_the_configured_experience(monkeypatch):
    """The setting is dead weight unless the collection loop forwards it."""
    seen = {}

    def _search(driver, keyword, location="", pages=1, sort_by_date=True, experience=0):
        seen[keyword] = experience
        return [JobPosting(job_id=keyword, url="u", title="t", company="c")]

    monkeypatch.setattr(sources, "RECOMMENDED_TABS", [])
    monkeypatch.setattr(sources, "collect_from_search", _search)

    settings = Settings(
        email="t@example.com",
        password="secret",
        search_experience_years=3,
        pages_per_keyword=2,
        max_candidates=50,
    )
    sources.collect_candidates(object(), settings, ["AI Engineer"])

    assert seen == {"AI Engineer": 3}
