from functools import partial
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from selenium.common.exceptions import ElementClickInterceptedException, TimeoutException

from common.models import Settings
from naukri_bot import sources


HANDPICKED = "RecoCID_recommended"
PEERS = "RecoCID_peersFavorite"
CURRENT_TABS = (HANDPICKED, PEERS, "apply", "preference", "similar_jobs")


class Listing:
    current_url = sources.RECOMMENDED_URL

    def __init__(self, tabs=CURRENT_TABS):
        self.tabs = tabs
        self.active = tabs[0]
        self.ids = [self.active + "-job"]
        self.transitions = {}
        self.pending = []

    @property
    def page_source(self):
        buttons = []
        for tab in self.tabs:
            active = " active" if self.active == tab else ""
            if tab.startswith("RecoCID_"):
                buttons.append(f'<button id="{tab}" class="tab-list-item{active}"></button>')
            else:
                buttons.append(f'<div id="{tab}"><span class="tab-list-item{active}"></span></div>')
        cards = [f'<article class="jobTuple" data-job-id="{i}"><p class="title">Dev</p></article>' for i in self.ids]
        return '<div class="tab-list">' + ''.join(buttons) + '</div>' + ''.join(cards)

    def find_elements(self, by, selector):
        matches = BeautifulSoup(self.page_source, 'html.parser').select(selector)
        return [SimpleNamespace(click=partial(self.click, (el.get('id') or el.parent.get('id')))) for el in matches]

    def click(self, tab):
        steps = self.transitions.get(tab, [(tab, [tab + "-job"])])
        if isinstance(steps, Exception):
            raise steps
        self.pending = list(steps)
        self.tick()

    def tick(self):
        if self.pending:
            self.active, self.ids = self.pending.pop(0)

    def execute_script(self, script, *args):
        if args:
            return self.active


class PollingWait:
    def __init__(self, driver, timeout):
        self.driver = driver

    def until(self, condition):
        for _ in range(8):
            result = condition(self.driver)
            if result:
                return result
            self.driver.tick()
        raise TimeoutException()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(sources, "human_pause", lambda: None)
    monkeypatch.setattr(sources, "WebDriverWait", PollingWait)


@pytest.mark.parametrize('tabs', [CURRENT_TABS, ('profile', 'top_candidate', 'apply')])
def test_collect_candidates_attributes_only_present_feeds(tabs):
    jobs = sources.collect_candidates(Listing(tabs), Settings(email='e', password='p'), [])
    assert {j.job_id: j.source for j in jobs} == {t + '-job': 'recommended:' + t for t in tabs}


@pytest.mark.parametrize('failure', ['missing', 'blocked', 'inactive', 'stale'])
def test_unverified_transition_never_returns_default_cards(failure):
    driver = Listing()
    tab = 'absent' if failure == 'missing' else 'apply'
    driver.transitions[tab] = {
        'missing': [], 'blocked': ElementClickInterceptedException(),
        'inactive': [(HANDPICKED, ['other-job'])], 'stale': [('apply', driver.ids)],
    }[failure]
    assert sources.collect_from_recommended(driver, tab, max_pages=0) == []


def test_waits_through_old_active_old_cards_and_empty_render():
    driver = Listing()
    expected = [str(i) for i in range(75)]
    driver.transitions[PEERS] = [
        (HANDPICKED, driver.ids), (PEERS, driver.ids), (PEERS, []), (PEERS, expected),
    ]
    jobs = sources.collect_from_recommended(driver, PEERS, max_pages=0)
    assert [(j.job_id, j.source) for j in jobs] == [(i, 'recommended:' + PEERS) for i in expected]


def test_mixed_render_does_not_relabel_leftover_cards():
    driver = Listing()
    driver.transitions[PEERS] = [(PEERS, driver.ids + ['fresh'])]
    jobs = sources.collect_from_recommended(driver, PEERS, max_pages=0)
    assert [(j.job_id, j.source) for j in jobs] == [('fresh', 'recommended:' + PEERS)]


def test_handpicked_cards_reappearing_after_empty_render_are_not_peer_cards():
    driver = Listing()
    driver.transitions[PEERS] = [(PEERS, []), (PEERS, driver.ids), (PEERS, ['actual-peer'])]
    jobs = sources.collect_from_recommended(driver, PEERS, max_pages=0)
    assert [(j.job_id, j.source) for j in jobs] == [('actual-peer', 'recommended:' + PEERS)]
