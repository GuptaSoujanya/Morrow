from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from common.discovery import search_order
from common.models import JobPosting, Settings
from naukri_bot import sources
from sites_bot import platforms as boards


DAY = date(2026, 12, 31)


def test_rotation_covers_every_first_term_and_preserves_literal_queries():
    terms = ["C++", ".NET", "C#", "C++", "AI / ML"]
    original = terms.copy()
    first = set()
    for delta in range(4):
        day = DAY + timedelta(days=delta)
        baseline = search_order(terms, "naukri", day, False)
        assert baseline == search_order(terms, "naukri", day, False)
        assert sorted(baseline) == sorted(set(original))
        top_up = search_order(terms, "naukri", day, True)
        assert sorted(top_up) == sorted(baseline)
        assert set(top_up[:2]).isdisjoint(baseline[:2])
        first.add(baseline[0])
    assert first == set(original)
    assert terms == original
    assert len({search_order(terms, board, DAY, False)[0] for board in boards.BOARDS}) > 1


@pytest.mark.parametrize("terms,expected", [([], []), ([" "], []), (["C#", "C#"], ["C#"])])
def test_small_orders(terms, expected):
    for top_up in (True, False):
        assert search_order(terms, "hirist", DAY, top_up) == expected


@pytest.mark.parametrize("top_up,empty", [(False, False), (False, True), (True, False), (True, True)])
def test_naukri_full_tab_and_first_term_leave_room_without_losing_backfill(monkeypatch, top_up, empty):
    terms = search_order(["one", "two", "three", "four"], "naukri", DAY, top_up)
    settings = Settings(max_candidates=6, pages_per_keyword=4, max_empty_searches=2, search_experience_years=2)
    tabs, searched = [], []

    def feed(driver, tab_id):
        tabs.append(tab_id)
        return [JobPosting(str(i), f"feed/{i}", title="Original", source=f"recommended:{tab_id}") for i in range(8)]

    def load(driver, url, page):
        query = parse_qs(urlsplit(url).query)
        keyword, = query['k']
        assert query['l'] == ['Pune'] and query['experience'] == ['2'] and query['sort'] == ['f']
        assert 1 <= page <= settings.pages_per_keyword
        if not top_up:
            assert page == 1, 'a full pool needs only a first-page probe'
        searched.append(keyword)
        ids = [0, *range(10 + terms.index(keyword) * 10, 20 + terms.index(keyword) * 10)]
        return '' if empty else ''.join(
            f'<div class="srp-jobtuple-wrapper"><a class="title" href="/job-listings-{i}">Found</a></div>' for i in ids
        )

    monkeypatch.setattr(sources, 'collect_from_recommended', feed)
    monkeypatch.setattr(sources.search_page, 'load_search_page', load)
    monkeypatch.setattr(sources, 'human_pause', lambda: None)
    jobs = sources.collect_candidates(None, settings, terms, location='Pune')

    assert list(dict.fromkeys(searched)) == terms[:2]
    assert len(jobs) == len({j.job_id for j in jobs}) == 6
    assert tabs == ([] if top_up and not empty else [sources.RECOMMENDED_TABS[0]])
    if empty:
        assert [j.job_id for j in jobs] == [str(i) for i in range(6)]
    else:
        provenance = {j.source for j in jobs}
        assert {f'search:{term}' for term in terms[:2]} <= provenance
        if not top_up:
            original, = [j for j in jobs if j.job_id == '0']
            assert (original.title, original.source) == ('Original', 'recommended:' + tabs[0])


@pytest.mark.parametrize('board,empty', [(boards.HIRIST, False), (boards.HIRIST, True), (boards.CUTSHORT, False)])
def test_shared_board_full_feed_only_reserves_space_for_supported_searches(monkeypatch, board, empty):
    opened = []
    monkeypatch.setattr(boards, 'safe_get', lambda d, url, **kw: opened.append(url) or True)
    monkeypatch.setattr(boards, 'PAGE_WAIT_S', 0)
    monkeypatch.setattr(boards, '_scroll', lambda d: None)

    class Page:
        def execute_script(self, script, *args):
            page = len(opened) - 1
            ids = [] if empty and page else [0, *range(1 + 10 * page, 10 + 10 * page)]
            return [dict(href=f'https://board.invalid/j/post-{i}', heading=f'Page {page}') for i in ids]

    jobs = boards.collect(Page(), board, ['one', 'two', 'three'], 6, pages=5)

    assert len(jobs) == len({j.job_id for j in jobs}) == 6
    if board.search:
        assert opened == [board.feeds[0], boards.search_url(board, 'one'), boards.search_url(board, 'two')]
    else:
        assert opened == [board.feeds[0]]
    if board.search and not empty:
        assert {j.source for j in jobs} == {'hirist:feed', 'hirist:search:one', 'hirist:search:two'}
        shared, = [j for j in jobs if j.url.endswith('post-0')]
        assert (shared.title, shared.source) == ('Page 0', 'hirist:feed')
    else:
        assert [j.url.split('-')[-1] for j in jobs] == list('012345')
