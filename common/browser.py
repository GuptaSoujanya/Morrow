"""Browser creation and human-like interaction helpers."""

import logging
import math
import os
import platform
import random
import re
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import List, Optional

from requests.exceptions import RequestException
from selenium import webdriver
from urllib3.exceptions import HTTPError as Urllib3Error, ReadTimeoutError
from selenium.common.exceptions import InvalidSessionIdException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.driver_finder import DriverFinder
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.remote.command import Command
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from webdriver_manager.chrome import ChromeDriverManager
from webdriver_manager.microsoft import EdgeChromiumDriverManager

from . import os_compat
from .models import Settings


logger = logging.getLogger(__name__)


class BrowserError(Exception):
    """Raised when no supported browser driver can be started."""


# One /bin/bash hop in front of chromedriver. On macOS, Chrome started straight
# from chromedriver inside a service tree (dashboard -> run -> chromedriver ->
# Chrome) is refused access to a profile under Desktop, Documents or Downloads;
# it then sits in a "cannot read and write to its data directory" dialog and the
# driver times out. Started through the shell, Chrome gets the user's own file
# access. The same code path from a terminal was never affected.
CHROMEDRIVER_WRAPPER = Path(__file__).resolve().parents[1] / "scripts" / "chromedriver.sh"

# selenium-manager rewrites ~/.cache/selenium/se-metadata.json on every lookup. Five site
# lanes starting together each find a half-written file, discard it and go online for the
# driver again, which has cost 15 minutes per lane; one lookup at a time keeps the file whole.
SELENIUM_CACHE = Path(os.environ.get("SE_CACHE_PATH") or Path.home() / ".cache" / "selenium")
DRIVER_LOOKUP_LOCK = "morrow-driver-lookup.lock"


def find_chromedriver(options: webdriver.ChromeOptions) -> str:
    try:
        SELENIUM_CACHE.mkdir(parents=True, exist_ok=True)
        handle = open(SELENIUM_CACHE / DRIVER_LOOKUP_LOCK, "a")
    except OSError as exc:
        logger.debug("No lock for the chromedriver lookup (%s); looking it up unlocked.", exc)
        return DriverFinder(ChromeService(), options).get_driver_path()
    with handle:
        os_compat.lock(handle)
        try:
            return DriverFinder(ChromeService(), options).get_driver_path()
        finally:
            os_compat.unlock(handle)


def chromedriver_path() -> str:
    """CHROMEDRIVER, else the system driver where Chrome for Testing has none, else webdriver-manager's.

    There is no linux-arm64 chromedriver to download (webdriver-manager would fetch the
    x86-64 one), so ARM Linux uses the distribution's package, as the Docker image does.
    """
    configured = os.environ.get("CHROMEDRIVER")
    if configured:
        return configured
    if sys.platform.startswith("linux") and platform.machine().lower() in ("aarch64", "arm64"):
        system = shutil.which("chromedriver")
        if system:
            return system
    return ChromeDriverManager().install()


def chromedriver_service(
    options: webdriver.ChromeOptions, executable_path: Optional[str] = None
) -> ChromeService:
    """chromedriver Service for `options`; path from the argument, CHROMEDRIVER, or selenium-manager."""
    path = executable_path or os.environ.get("CHROMEDRIVER") or ""
    log_output = os.environ.get("CHROMEDRIVER_LOG") or None
    if sys.platform != "darwin" or os.environ.get("MORROW_CHROMEDRIVER_DIRECT"):
        return ChromeService(path or None, log_output=log_output)
    if not path:
        path = find_chromedriver(options)
    wrapper = CHROMEDRIVER_WRAPPER
    if not os.access(wrapper, os.X_OK):
        try:
            wrapper.chmod(0o755)
        except OSError as exc:
            logger.warning("Cannot make %s executable (%s); starting chromedriver directly.", wrapper, exc)
            return ChromeService(path, log_output=log_output)
    return ChromeService(str(wrapper), log_output=log_output, env={**os.environ, "MORROW_CHROMEDRIVER": path})


# The platform part names the system Chrome really runs on: a Mac user agent from a Linux
# or Windows browser contradicts navigator.platform, which sites read as a bot signal.
# Chrome reports these exact strings on every CPU, ARM included.
_UA_PLATFORM = ("Windows NT 10.0; Win64; x64" if os.name == "nt"
                else "Macintosh; Intel Mac OS X 10_15_7" if sys.platform == "darwin"
                else "X11; Linux x86_64")
_CHROME_USER_AGENT = (
    "Mozilla/5.0 (%s) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36" % _UA_PLATFORM
)
_EDGE_USER_AGENT = _CHROME_USER_AGENT + " Edg/131.0.0.0"
_STEALTH_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
"""


def profile_dir_for(settings: Settings, browser: str) -> Optional[str]:
    """Absolute per-browser profile directory, or None when disabled.

    Chrome and Edge must not share a user-data directory, so each gets its own
    subdirectory under the configured base.
    """
    raw = (settings.browser_profile_dir or "").strip()
    if not raw:
        return None
    return os.path.join(os.path.abspath(os.path.expanduser(raw)), browser)


def _add_common_options(options, user_agent: str, headless: bool,
                        profile: Optional[str] = None, background: bool = False) -> None:
    headless = headless or background
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    if user_agent:
        options.add_argument("--user-agent=%s" % user_agent)
    if os.environ.get("CHROME_WINDOW_SIZE"):
        # A virtual screen (docker/) has no window manager to maximise to, so fill it exactly.
        options.add_argument("--window-position=0,0")
        options.add_argument("--window-size=%s" % os.environ["CHROME_WINDOW_SIZE"])
    else:
        options.add_argument("--window-size=1440,900")
        if not headless:
            # Override a corner position saved by the previous off-screen
            # mode before Chrome can restore it. Centre once after startup.
            options.add_argument("--window-position=0,0")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    if profile:
        # Keeps cookies between runs, so a verified session is reused and the
        # login form is never touched while it holds.
        os.makedirs(profile, exist_ok=True)
        options.add_argument("--user-data-dir=%s" % profile)
    if headless:
        options.add_argument("--headless=new")


def _chrome_options(
    settings: Settings, profile: Optional[str] = None
) -> webdriver.ChromeOptions:
    options = webdriver.ChromeOptions()
    if os.environ.get("CHROME_BINARY"):  # set in the Docker image: Debian's chromium
        options.binary_location = os.environ["CHROME_BINARY"]
    _add_common_options(options, settings.user_agent, settings.headless, profile, settings.background)
    return options


def _edge_options(
    settings: Settings, profile: Optional[str] = None
) -> webdriver.EdgeOptions:
    options = webdriver.EdgeOptions()
    _add_common_options(options, settings.user_agent, settings.headless, profile, settings.background)
    return options


#: How long one chromedriver command may take. Selenium waits forever by default, so a careers page
#: that hung Chrome's renderer (Microsoft's did) stopped a whole run for good. Twice the page-load
#: limit, so a slow page still ends in Chrome's own timeout first.
COMMAND_TIMEOUT_S = 120


def _bound_commands(driver: WebDriver) -> None:
    """Give every command COMMAND_TIMEOUT_S; after one gets no answer, treat the browser as gone.

    urllib3's own timeout error got past every caller, so it becomes InvalidSessionIdException, the
    error of a browser that closed, which every caller already handles (retry, or a new browser).
    Every later command fails at once the same way: the form code catches each failure and tries the
    next command, and at COMMAND_TIMEOUT_S apiece one hung careers page (Microsoft's) held a run for an
    hour. Quitting then ends the hung Chrome, which would otherwise keep its profile locked against the
    new browser. Other connection errors are left exactly as they were.
    """
    executor = getattr(driver, "command_executor", None)
    config = getattr(executor, "_client_config", None)
    if config is None:
        return
    config.timeout = COMMAND_TIMEOUT_S
    send = executor.execute
    hung: List[str] = []

    def execute(command, params):
        if hung:
            if command == Command.QUIT:
                _end_hung_chrome(driver)
            raise InvalidSessionIdException("the browser stopped answering (no answer to %s within %d s); open a "
                                            "new one" % (hung[0], COMMAND_TIMEOUT_S))
        try:
            return send(command, params)
        except Urllib3Error as exc:
            if not isinstance(exc, ReadTimeoutError) and not isinstance(getattr(exc, "reason", None), ReadTimeoutError):
                raise
            hung.append(command)
            raise InvalidSessionIdException("chromedriver gave no answer to %s within %d s; the page may have hung "
                                            "the browser" % (command, COMMAND_TIMEOUT_S)) from exc

    executor.execute = execute


def _end_hung_chrome(driver: WebDriver, wait_s: float = 5.0) -> None:
    """Stop the Chrome a hung page left running, by the PID its profile's SingletonLock names.

    chromedriver still waits on the hung page, so it cannot close Chrome itself. Windows Chrome keeps
    no SingletonLock link, so there the browser is left to chromedriver's own shutdown.
    """
    folder = ((getattr(driver, "capabilities", None) or {}).get("chrome") or {}).get("userDataDir") or ""
    try:
        owner = re.fullmatch(r"(.+)-([1-9][0-9]{0,9})", os.readlink(os.path.join(folder, "SingletonLock")))
    except (OSError, ValueError):
        return
    from .connections import local_hostnames

    if not owner or owner[1].casefold() not in local_hostnames():
        return
    pid = int(owner[2])
    logger.warning("Ending the browser a page hung (PID %d) so a new one can open on its profile.", pid)
    for sig in (signal.SIGTERM, os_compat.SIGKILL):
        try:
            os.kill(pid, sig)
        except OSError:
            return
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.2)


def _configure_driver(driver: WebDriver) -> WebDriver:
    _bound_commands(driver)
    driver.set_page_load_timeout(60)
    driver.implicitly_wait(0)
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": _STEALTH_SCRIPT},
        )
    except (AttributeError, WebDriverException) as exc:
        logger.warning(
            "Could not install the browser anti-detection script (%s): %s",
            type(exc).__name__,
            exc,
        )
    return driver


def _discard_driver(driver: WebDriver) -> None:
    try:
        driver.quit()
    except WebDriverException as exc:
        logger.warning(
            "Could not close a failed browser session (%s): %s",
            type(exc).__name__,
            exc,
        )


def create_driver(settings: Settings) -> webdriver.Remote:
    """Create a stealth-configured Chrome or Edge WebDriver.

    Tries the persistent profile first and falls back to a throwaway session if
    that fails, because a profile directory already held open by another Chrome
    window cannot be reused and must not block the morning run.
    """
    if settings.session_only:
        from .connections import create_driver as managed_driver
        return _register_preview(managed_driver(settings, run_lease=True))
    if settings.background:
        settings.headless = True
    if profile_dir_for(settings, "chrome") is None:
        return _register_preview(_position_visible_window(_try_create_driver(settings, use_profile=False), settings))
    try:
        return _register_preview(_position_visible_window(_try_create_driver(settings, use_profile=True), settings))
    except BrowserError as exc:
        logger.warning(
            "Could not start a browser with the persistent profile (%s). Close "
            "any Chrome window using it. Continuing without it, so this run "
            "will log in from scratch.",
            exc,
        )
        return _register_preview(_position_visible_window(_try_create_driver(settings, use_profile=False), settings))


def _register_preview(driver):
    from .browser_preview import register
    register(driver)
    return driver


def _position_visible_window(driver: webdriver.Remote, settings: Settings) -> webdriver.Remote:
    """Place an intentional visible window once; never move it between tabs."""
    if settings.headless or settings.background or os.environ.get("CHROME_WINDOW_SIZE"):
        return driver
    try:
        screen = driver.execute_script(
            "return {width: screen.availWidth, height: screen.availHeight, "
            "left: screen.availLeft ?? 0, top: screen.availTop ?? 0};"
        )
        if not isinstance(screen, dict):
            return driver

        def number(value) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

        available_width, available_height = screen.get("width"), screen.get("height")
        if not all(number(value) and value >= 1 for value in (available_width, available_height)):
            return driver
        left, top = screen.get("left", 0), screen.get("top", 0)
        if not all(number(value) for value in (left, top)):
            return driver
        width, height = int(min(1440, available_width)), int(min(900, available_height))
        driver.set_window_rect(
            x=int(left + (available_width - width) / 2),
            y=int(top + (available_height - height) / 2),
            width=width, height=height,
        )
    except (AttributeError, TypeError, ValueError, WebDriverException) as exc:
        # Startup arguments still leave a usable window near the origin when
        # a remote driver or desktop cannot report its screen geometry.
        logger.debug("Could not centre the browser window: %s", exc)
    return driver


def _try_create_driver(settings: Settings, use_profile: bool) -> webdriver.Remote:
    if settings.headless:
        logger.info("Browser is running in the background without a window.")

    failures: List[str] = []
    driver = None
    try:
        options = _chrome_options(settings, profile_dir_for(settings, "chrome") if use_profile else None)
        driver = webdriver.Chrome(
            service=chromedriver_service(options, chromedriver_path()),
            options=options,
        )
        configured = _configure_driver(driver)
        logger.info(
            "Using Chrome with webdriver-manager%s",
            " and the persistent profile" if use_profile else "",
        )
        return configured
    except (WebDriverException, RequestException, OSError) as exc:
        failures.append("Chrome/webdriver-manager: %s" % type(exc).__name__)
        logger.warning(
            "Chrome via webdriver-manager failed (%s): %s",
            type(exc).__name__,
            exc,
        )
        if driver is not None:
            _discard_driver(driver)

    driver = None
    try:
        driver = webdriver.Edge(
            service=EdgeService(EdgeChromiumDriverManager().install()),
            options=_edge_options(
                settings, profile_dir_for(settings, "edge") if use_profile else None
            ),
        )
        configured = _configure_driver(driver)
        logger.info("Using Edge with webdriver-manager")
        return configured
    except (WebDriverException, RequestException, OSError) as exc:
        failures.append("Edge/webdriver-manager: %s" % type(exc).__name__)
        logger.warning(
            "Edge via webdriver-manager failed (%s): %s",
            type(exc).__name__,
            exc,
        )
        if driver is not None:
            _discard_driver(driver)

    driver = None
    try:
        driver = webdriver.Chrome(
            options=_chrome_options(
                settings, profile_dir_for(settings, "chrome") if use_profile else None
            )
        )
        configured = _configure_driver(driver)
        logger.info("Using Chrome with Selenium Manager")
        return configured
    except (WebDriverException, OSError) as exc:
        failures.append("Chrome/Selenium Manager: %s" % type(exc).__name__)
        logger.error(
            "Chrome via Selenium Manager failed (%s): %s",
            type(exc).__name__,
            exc,
        )
        if driver is not None:
            _discard_driver(driver)

    raise BrowserError(
        "Could not start Chrome or Edge. Install a supported browser, check network "
        "access for webdriver-manager, and ensure Selenium Manager can write its "
        "driver cache. Attempts: %s" % "; ".join(failures)
    )


def human_pause(low: float = 0.8, high: float = 2.4) -> None:
    """Pause for a random human-like interval."""
    time.sleep(random.uniform(low, high))


def human_type(
    element: WebElement,
    text: str,
    min_delay: float = 0.04,
    max_delay: float = 0.14,
) -> None:
    """Type text character by character with a randomized delay."""
    for character in text:
        element.send_keys(character)
        time.sleep(random.uniform(min_delay, max_delay))


def _origin(url: str) -> str:
    parts = url.split("/", 3)
    return "/".join(parts[:3]).lower() if len(parts) >= 3 else url.lower()


def rendered_despite_timeout(driver: WebDriver, url: str) -> bool:
    """Whether a navigation that ran out of time still left the page on the site, drawn and usable.

    Boards such as Hirist keep a tracker or a long poll open after the page is on screen, so the
    load event never comes and Chrome reports a renderer timeout for a page a person can read. The
    bot stops the loading and goes on when the browser is on the wanted site with a parsed document.
    """
    try:
        current = driver.current_url or ""
        if _origin(current) != _origin(url):
            return False
        state = driver.execute_script("return document.readyState") or ""
        if state == "loading":
            return False
        driver.execute_script("window.stop();")
        return True
    except WebDriverException:
        return False


def safe_get(driver: WebDriver, url: str, attempts: int = 3) -> bool:
    """Navigate with bounded retries and exponential jittered backoff."""
    for attempt in range(attempts):
        try:
            driver.get(url)
            return True
        except TimeoutException as exc:
            if rendered_despite_timeout(driver, url):
                logger.warning("Navigation to %s ran out of time but the page is on screen; going on with it.", url)
                return True
            logger.warning("Navigation to %s failed on attempt %d/%d (%s): %s", url, attempt + 1, attempts,
                           type(exc).__name__, str(exc).splitlines()[0])
            if attempt + 1 < attempts:
                time.sleep((2.0 ** attempt) + random.uniform(0.0, 0.75))
        except WebDriverException as exc:
            logger.warning(
                "Navigation to %s failed on attempt %d/%d (%s): %s",
                url,
                attempt + 1,
                attempts,
                type(exc).__name__,
                exc,
            )
            if attempt + 1 < attempts:
                delay = (2.0 ** attempt) + random.uniform(0.0, 0.75)
                time.sleep(delay)
    return False
