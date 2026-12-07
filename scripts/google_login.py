"""Sign in to your Google account once inside the bot's own browser profile.

"Sign in with Google" on company career sites can then reuse that session. This opens
ordinary Chrome (not the automated one, which Google refuses to sign in) on the bot's
profile folder, with the same keychain flags ChromeDriver uses; without them the bot
could not read the cookies saved here. Extra arguments open as more tabs.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from common import browser, connections, os_compat  # noqa: E402 - needs ROOT on sys.path
from common.config import load_settings  # noqa: E402


def main(urls: list[str]) -> int:
    os.chdir(ROOT)
    profile = browser.profile_dir_for(load_settings(), "chrome")
    if profile is None:
        print("BROWSER_PROFILE_DIR is empty in .env, so the bot keeps no browser profile to sign in to.",
              file=sys.stderr)
        return 1
    if connections.profile_locked(Path(profile).parent):
        print("The bot's browser profile is in use (a bot run or another window has it open).\n"
              "Wait for the run to finish or quit that Chrome window, then try again.", file=sys.stderr)
        return 1
    chrome = connections.chrome_binary()
    if not chrome:
        print("Google Chrome was not found. Install it, or set CHROME_BINARY in .env to its path.",
              file=sys.stderr)
        return 1
    Path(profile).mkdir(parents=True, exist_ok=True)
    print(f"Opening Chrome on {profile}")
    print("1. Sign in to your Google account in that window.")
    print("2. Sign in with Google on any other tab it opened (job sites given as arguments).")
    print("3. Quit that Chrome window when you are done; the bot needs the profile free.")
    # Detached: the window must stay open after this script, and the run around it, ends.
    os_compat.popen_detached([chrome, f"--user-data-dir={profile}", "--use-mock-keychain",
                              "--password-store=basic", "--no-first-run", "--no-default-browser-check",
                              "https://accounts.google.com/", *urls])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
