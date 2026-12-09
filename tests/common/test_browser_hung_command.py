"""A page that hangs Chrome must not hang the run: a chromedriver command gets a bounded wait."""
import os
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
from selenium.webdriver.remote.command import Command
from selenium.webdriver.remote.remote_connection import RemoteConnection

from common import browser, connections


def _driver(url):
    """A configured driver whose commands go to `url`; the rest of WebDriver is not needed here."""
    driver = SimpleNamespace(command_executor=RemoteConnection(url, keep_alive=False),
                             set_page_load_timeout=lambda seconds: None, implicitly_wait=lambda seconds: None,
                             execute_cdp_cmd=lambda command, params: None)
    return browser._configure_driver(driver)


@pytest.fixture
def silent_chromedriver():
    """A chromedriver that takes the request and never answers, as when the page hung the renderer."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    yield "http://127.0.0.1:%d" % server.getsockname()[1]
    server.close()


def test_a_command_chromedriver_never_answers_ends_as_a_webdriver_error(silent_chromedriver, monkeypatch):
    monkeypatch.setattr(browser, "COMMAND_TIMEOUT_S", 0.2)
    driver = _driver(silent_chromedriver)
    started = time.monotonic()
    with pytest.raises(WebDriverException, match="no answer to getCurrentUrl"):
        driver.command_executor.execute("getCurrentUrl", {"sessionId": "s"})
    assert time.monotonic() - started < 30


def test_a_chromedriver_that_is_gone_still_raises_its_own_error(monkeypatch):
    unused = socket.socket()
    unused.bind(("127.0.0.1", 0))
    port = unused.getsockname()[1]
    unused.close()
    driver = _driver("http://127.0.0.1:%d" % port)
    with pytest.raises(Exception) as raised:
        driver.command_executor.execute("getCurrentUrl", {"sessionId": "s"})
    assert not isinstance(raised.value, WebDriverException)



def test_after_one_command_gets_no_answer_every_later_one_fails_at_once(silent_chromedriver, monkeypatch):
    monkeypatch.setattr(browser, "COMMAND_TIMEOUT_S", 0.2)
    driver = _driver(silent_chromedriver)
    with pytest.raises(InvalidSessionIdException):
        driver.command_executor.execute("findElements", {"sessionId": "s"})
    started = time.monotonic()
    for command in ("getWindowHandles", "getCurrentUrl", "get"):
        with pytest.raises(InvalidSessionIdException, match="stopped answering"):
            driver.command_executor.execute(command, {"sessionId": "s"})
    assert time.monotonic() - started < 0.5


@pytest.mark.skipif(sys.platform == "win32", reason="Windows Chrome keeps no SingletonLock link")
def test_quitting_a_hung_browser_ends_the_chrome_that_holds_its_profile(silent_chromedriver, monkeypatch, tmp_path):
    monkeypatch.setattr(browser, "COMMAND_TIMEOUT_S", 0.2)
    chrome = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    threading.Thread(target=chrome.wait, daemon=True).start()  # reaps it, as chromedriver reaps Chrome
    try:
        os.symlink("%s-%d" % (sorted(connections.local_hostnames())[0], chrome.pid), tmp_path / "SingletonLock")
        driver = _driver(silent_chromedriver)
        driver.capabilities = {"chrome": {"userDataDir": str(tmp_path)}}
        with pytest.raises(InvalidSessionIdException):
            driver.command_executor.execute("getCurrentUrl", {"sessionId": "s"})
        assert chrome.poll() is None  # a hang alone ends nothing
        with pytest.raises(InvalidSessionIdException):
            driver.command_executor.execute(Command.QUIT, {"sessionId": "s"})
        deadline = time.monotonic() + 10
        while chrome.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert chrome.poll() is not None
    finally:
        if chrome.poll() is None:
            chrome.kill()
