"""Navigate a single Naukri search page without accepting a redirect's defaults."""

from __future__ import annotations

import logging
import re
from typing import Literal
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import WebDriverWait

from common.browser import safe_get


logger = logging.getLogger(__name__)
CARD_SELECTORS = ("div.srp-jobtuple-wrapper", "div.cust-job-tuple", "article.jobTuple")


def _target(requested: str, landed: str, page: int) -> str | None:
    """Keep the site's canonical path, but never transplant a query to another page."""
    if landed == requested:
        return landed
    original, actual = urlsplit(requested), urlsplit(landed)
    if (actual.scheme, actual.netloc) != (original.scheme, original.netloc):
        return None
    query = dict(parse_qsl(original.query, keep_blank_values=True))
    slug = re.sub(r"[^a-z0-9]+", "-", query["k"].casefold()).strip("-")
    base = re.sub(r"-\d+$", "", actual.path)
    cities = {"india"}
    for location in query.get("l", "").split(","):
        city = re.sub(r"[^a-z0-9]+", "-", location.casefold()).strip("-")
        if city:
            cities.add(city)
    if cities.intersection({"bangalore", "bengaluru"}):
        cities.update(("bangalore", "bengaluru"))
    city_pattern = "|".join(map(re.escape, cities))
    keyword_prefix = re.escape(slug) + "-" if slug else r"(?:[a-z0-9-]+-)?"
    if not re.fullmatch(rf"/{keyword_prefix}jobs(?:-in-(?:{city_pattern}))?", base):
        return None
    params = parse_qs(actual.query)
    suffix = actual.path[len(base):]
    if actual.path == "/jobs-in-india" and "pageNo" in query:
        if params.get("pageNo") != [str(page)]:
            return None
    else:
        if suffix != (f"-{page}" if page > 1 else ""):
            return None
        if "pageNo" in params and params["pageNo"] != [str(page)]:
            return None
        query.pop("pageNo", None)
    supplied = {key: values for key, values in params.items() if key in ("k", "l", "sort", "experience", "pageNo")}
    if supplied == {key: [value] for key, value in query.items()}:
        return landed
    # Replaying k/l on a canonical city path triggers the same redirect again.
    # Drop them only when the path itself names our keyword and a requested city.
    if slug and any(base == f"/{slug}-jobs-in-{name}" for name in cities - {"india"}):
        if re.fullmatch(r"[a-z0-9 -]+", query["k"].casefold()):
            query.pop("k")
        query.pop("l")
    if supplied == {key: [value] for key, value in query.items()}:
        return landed
    return actual._replace(query=urlencode(query, quote_via=quote), fragment="").geturl()


def load_search_page(driver: WebDriver, requested: str, page: int) -> str | None:
    """Allow one canonical repair, then require matching visible controls and cards."""
    query = dict(parse_qsl(urlsplit(requested).query))
    experience = query.get("experience")
    date_sorted = query.get("sort") == "f"

    def ready(browser: WebDriver) -> tuple[str | None, str | None] | Literal[False]:
        landed = browser.current_url
        target = _target(requested, landed, page)
        if target != landed:
            return target, None
        browser.find_element(By.CSS_SELECTOR, ", ".join(CARD_SELECTORS))
        text = browser.find_element(By.TAG_NAME, "body").text
        if date_sorted and browser.find_element(By.ID, "filter-sort").text.strip().casefold() != "date":
            return False
        if experience and not re.search(
            rf"(?im)^[ \t]*Experience[ \t]*\n[ \t]*{re.escape(experience)}[ \t]*$", text
        ):
            return False
        html = browser.page_source
        return (None, html) if browser.current_url == landed else False

    url = requested
    for attempt in range(2):
        if not safe_get(driver, url):
            logger.warning("Could not load search page: %s", url)
            return None
        try:
            target, html = WebDriverWait(
                driver, 20, ignored_exceptions=(StaleElementReferenceException,)
            ).until(ready)
        except TimeoutException:
            logger.warning("Cards or requested filters did not render on %s", url)
            return None
        if html is not None:
            return html
        if not target or attempt:
            logger.warning("Skipping search page %d after redirect to %s", page, urlsplit(driver.current_url).path)
            return None
        logger.info("Restoring search parameters on canonical path %s", urlsplit(target).path)
        url = target
    return None
