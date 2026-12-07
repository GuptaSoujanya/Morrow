"""One scheduled run, as the Linux systemd timers and Windows tasks of schedule.py start it.

Usage: run_job.py {profile|linkedin}. Sets what scripts/run_profile_update.sh and
run_linkedin_post.sh set for launchd on macOS; the job itself (--if-due) decides
whether anything is due.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
# job: (module, log file under user/logs)
JOBS = {"profile": ("naukri_bot.update_profile", "profile_update.log"),
        "linkedin": ("linkedin_bot", "linkedin.log")}


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in JOBS:
        print("Usage: run_job.py {profile|linkedin}", file=sys.stderr)
        return 2
    module, log = JOBS[argv[0]]
    # Naukri answers headless Chrome with an "access denied" page, so scheduled runs open
    # a real window; .env's BACKGROUND/HEADLESS do not override the environment.
    env = dict(os.environ, BACKGROUND="false", HEADLESS="false")
    if argv[0] == "profile":
        # Spread the start over 0-10 minutes so daily updates do not land on the exact slot minute.
        env.setdefault("MAX_START_DELAY_SECONDS", "600")
    if os.name == "nt":
        # UTF-8 mode: files and pipes in UTF-8, as on macOS and Linux, not the ANSI code page.
        env["PYTHONUTF8"] = "1"
    else:
        # Timers start jobs with a minimal PATH; add where claude, tectonic and npx usually live.
        env["PATH"] = os.pathsep.join((str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin",
                                       "/usr/local/bin", env.get("PATH", "")))
    logs = ROOT / "user" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / log).open("ab") as output:
        return subprocess.run([sys.executable, "-m", module, "--if-due"], cwd=ROOT, env=env,
                              stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
