"""A run whose browser closed or hung opens a new one, signed in, instead of failing every job left."""
from types import SimpleNamespace

import pytest

from common import browser
from common.models import Settings
from naukri_bot import auth, cli


class Driver:
    def __init__(self, quit_fails=False):
        self.quits, self.quit_fails = 0, quit_fails

    def quit(self):
        self.quits += 1
        if self.quit_fails:
            raise RuntimeError("the browser is already gone")


@pytest.fixture
def opened(monkeypatch):
    made = []

    def create(settings):
        made.append(Driver())
        return made[-1]

    monkeypatch.setattr(browser, "create_driver", create)
    monkeypatch.setattr(auth, "ensure_logged_in", lambda driver, settings: SimpleNamespace(ok=True))
    return made


def test_a_closed_browser_is_replaced_by_a_new_one_signed_in_to_naukri(opened):
    old = Driver(quit_fails=True)
    assert cli._new_browser(old, Settings(), restarts=0) is opened[0]
    assert old.quits == 1 and len(opened) == 1


def test_after_the_last_allowed_restart_the_run_stops(opened):
    assert cli._new_browser(Driver(), Settings(), restarts=cli.MAX_BROWSER_RESTARTS) is None
    assert opened == []


def test_a_new_browser_signed_out_of_naukri_is_closed_and_ends_the_run(opened, monkeypatch):
    monkeypatch.setattr(auth, "ensure_logged_in", lambda driver, settings: SimpleNamespace(ok=False))
    assert cli._new_browser(Driver(), Settings(), restarts=0) is None
    assert opened[0].quits == 1


def test_a_browser_that_cannot_start_ends_the_run(monkeypatch):
    def locked(settings):
        raise cli.BrowserProfileLocked("the profile is in use")

    monkeypatch.setattr(browser, "create_driver", locked)
    assert cli._new_browser(Driver(), Settings(), restarts=0) is None
