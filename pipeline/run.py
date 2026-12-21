"""The morning pipeline: one command that does the whole day, and continues where it stopped.

    python3 -m pipeline              # run (or continue) today
    python3 -m pipeline continue     # resume the saved stage selection
    python3 -m pipeline status       # today's checkpoint
    python3 -m pipeline learn [--done]
    python3 -m pipeline onboard      # the first run: your resume and facts into user/ (common/onboard.py)

A first full run without user/inputs/profile.yaml stops with a pointer to onboarding.

Stages, in order. Each is recorded in user/memory/ the moment it ends; a second run
the same day skips the done ones and retries the rest.

0. inbox:<site>         yesterday's and today's recruiter threads in the site's own inbox (Naukri
                        NVites, Hirist chats, Instahyre inbox, Cutshort conversations, Wellfound
                        messages), recorded as leads and answered by the browser agent (leads.boards);
   leads:mail           the same for hiring mail in Gmail, All Mail and Spam (leads.mail; IMAP with an
                        app password, else the signed-in browser after the lanes finish)
1. profile:naukri       the Naukri headline toggle, then the Playwright agent reviews the whole
                        profile (naukri_bot.update_profile --review)
2. profile:<board>      each configured board's profile via its own bot (<board>_bot.update_profile, Playwright agent);
                        creates the account and profile first when the board has none
3. apply:naukri and apply:<board>  native applications against today's per-board targets
4. research:resume      any missing user/research/resume-learning file, written by the AI CLI
5. brief:<agent>        goal, system-design, papers, tech-news, companies, repositories
6. Host stages          apply:careers, browser mail if configured, research:companies, optional
                        outreach, then diagnose and the cumulative tracker workbook

Every site runs at the same time, each site's profile then apply stage in its own
process and Chrome profile (pipeline/lanes.py). --bots N (or PIPELINE_BOTS=N) caps
that at N sites at once; --bots 1 runs the browser stages one after another in this
process. A site never runs twice at once: its stages share one account and one login.
With --containers (or PIPELINE_CONTAINERS=1) every site runs in its own Docker
container (docker-compose.yml), and a page showing all their screens opens
(user/docker/watch.html).

The browser stages start right away. `learn` (today's study day from the 90-day
plan) runs next to them, and the briefing agents wait for it because they are told
today's topics. The agents then run in parallel with each other and with the browser
stages (--agents N at a time, default one worker per agent), each writing its file to
user/research/daily/<date>/ as soon as it is done; see pipeline/briefing.py.

A stage counts as done only when its tool exits 0 and the files it wrote are still
there. When every stage is done the day is marked done in user/memory/ and another run
that day only prints the checkpoint (--fresh starts over). Boards come from PLATFORMS
in .env. Runs that include bots inherit DRY_RUN from settings; --dry-run always
previews, and previews never complete a checkpoint. Study-only runs keep saving
their lessons and progress independently of the application setting.
Study, briefing and resume research use Codex with built-in web search.
Legacy --cli flags are accepted for checkpoint replay and select Codex.
"""

import argparse
import importlib
import logging
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from common import config, memory as memory_module
from common.browser_lanes import BOARD_LANES
from common.pipeline_diagnostics import StageDiagnostics, sanitize_detail
from common.run import (EXIT_BROWSER_LOCKED, EXIT_CONFIG, EXIT_FAILED, EXIT_OK, EXIT_QUOTA, configure_logging,
                        outside_run_window)

from . import briefing, content, daily_boards, daily_careers, daily_reporting, lanes as lanes_module, learning, native_budget
from common import os_compat, paths

logger = logging.getLogger(__name__)

MEMORY_DIR = memory_module.MEMORY_DIR
WATCH_PAGE = paths.user_dir() / "docker" / "watch.html"
AGENTS_AT_ONCE = 6  # cap concurrent research work; additional briefing stages queue
_day_environment_lock = threading.RLock()
_BUDGET_ERRORS = (OSError, ValueError, sqlite3.Error, RuntimeError)


class Stage(NamedTuple):
    name: str
    work: Callable[[], int]
    parallel: bool = False  # an AI agent: runs in the pool, next to the browser stages
    outputs: Sequence[Path] = ()  # files the stage writes; a done stage whose file is gone runs again
    command: Sequence[str] = ()  # the same work as `python3 -m <command>`, for --bots N (pipeline/lanes.py)
    final: bool = False  # runs after all browser and research workers have finished


def _native(stage: Stage) -> bool:
    return (len(stage.command) >= 4 and stage.command[0] == 'pipeline.daily_boards'
            and stage.name == f'apply:{stage.command[1]}' and stage.command[2] == '--target')


def _remaining(snapshot: native_budget.NativeSnapshot, scope: dict[str, Stage]) -> int:
    selected = sum(int(stage.command[3]) - snapshot.count(board) for board, stage in scope.items())
    return max(0, min(native_budget.DAILY_TARGET - snapshot.total, selected))


def _company_research(args):
    from common import company_research, config
    result = company_research.run(config.load_settings(args.env).db_path,
                                  cli=args.cli, dry_run=args.dry_run)
    # A company whose evidence could not be reached is already stored as failed and retried on the
    # next run, so one of twenty must not fail the stage; only a round that researched nothing did.
    return EXIT_FAILED if result['failed'] and not result['completed'] else EXIT_OK


def _companies_left(args):
    from common import company_store, config
    return sum(row['status'] in ('pending', 'researching', 'failed')
               for row in company_store.catalog(config.load_settings(args.env).db_path))


def _bot(name: str, module: str, flags: List[str], work: Callable[[], int]) -> Stage:
    return Stage(name, work, command=(module, *flags))


def _naukri_profile(flags: List[str]) -> int:
    from naukri_bot import update_profile

    return update_profile.main(flags)


def _startup_jobs_on(env: Optional[str]) -> bool:
    from common import config

    return config.load_settings(env).startup_jobs


def _startup_bot(flags: List[str]) -> int:
    from startup_bot import cli

    return cli.main(flags)


def _outreach_on(env: Optional[str]) -> bool:
    from common import config

    return config.load_settings(env).outreach


def _outreach(flags: List[str]) -> int:
    from outreach import flow

    return flow.main(flags)


def _replies_on(env: Optional[str]) -> str:
    """How Gmail can be read: "imap" with an app password, "browser" through a signed-in profile, "" neither."""
    from common import config
    from sites_bot.accounts import account_email
    from sites_bot.replies import inboxes

    settings = config.load_settings(env)
    if settings.gmail_app_password or any(password for _, password in inboxes(settings, account_email(settings))):
        return "imap"
    from diagnose import gmail_browser

    return "browser" if gmail_browser.candidate_profiles(settings) else ""


def _employer_replies(flags: List[str]) -> int:
    from sites_bot import replies

    return replies.main(flags)


def _mail_leads(flags: List[str]) -> int:
    from leads import mail

    return mail.main(flags)


def _board_inbox(flags: List[str]) -> int:
    from leads import boards

    return boards.main(flags)


def _board_bot(name: str, tool: str, flags: List[str]) -> int:
    """Run one board's own bot: <name>_bot.cli (apply) or <name>_bot.update_profile."""
    return importlib.import_module("%s_bot.%s" % (name, tool)).main(flags)


def base_profile(env: Optional[str] = None) -> str:
    from common import config

    return config.load_settings(env).browser_profile_dir


def isolated_lanes(args: argparse.Namespace, browser: List[Stage]) -> List[List[Stage]]:
    """The browser stages as one lane per site, each stage run in its own process (see lanes.py)."""
    containers = bool(getattr(args, "containers", False))
    # In a container each site already has its own profile (docker-compose.yml).
    base = "" if containers else base_profile(args.env)
    lanes = []
    for names in lanes_module.group([s.name for s in browser]):
        lane = lanes_module.lane_of(names[0])
        env = {} if containers else lanes_module.prepare(lane, base)
        stages = []
        for stage in (s for s in browser if s.name in names):
            if stage.command:
                stage = stage._replace(work=lambda lane=lane, command=stage.command, env=env:
                                       lanes_module.run_isolated(lane, command, env, containers))
            stages.append(stage)
        lanes.append(stages)
    return lanes


def _in_lane_profile(env: Optional[str], lane: str, work: Callable[[], int]) -> int:
    overrides = lanes_module.prepare(lane, base_profile(env))
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        return work()
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def own_profile_stages(args: argparse.Namespace, browser: List[Stage]) -> List[Stage]:
    """--bots 1: the sites still run here one after another, but each board gets its own Chrome profile.

    A single-process run used to open every board in the Naukri profile folder, so
    two bots in one hour fought over one profile lock and a board's Google sign-in
    changed what Naukri saw next morning. Only bot stages (those with a command)
    for board lanes are redirected; Naukri keeps its own profile.
    """
    stages = []
    for stage in browser:
        lane = lanes_module.lane_of(stage.name)
        if stage.command and lane in BOARD_LANES:
            stage = stage._replace(work=lambda lane=lane, work=stage.work: _in_lane_profile(args.env, lane, work))
        stages.append(stage)
    return stages


def board_names(env: Optional[str] = None) -> List[str]:
    from common import config
    from sites_bot import platforms

    # Raises on a bad .env: returning [] here planned a day without the boards
    # and then marked it done.
    settings = config.load_settings(env)
    return [board.name for board in platforms.chosen_boards(None, settings)]


QUOTA_DETAIL = ("The model is out of quota (session or usage limit); the lane paused here and "
                "`python3 -m pipeline continue` picks it up once the window resets.")


def _ai_stage(work: Callable[[], object]) -> int:
    from common.ai_cli import AIError, QuotaError

    try:
        work()
    except QuotaError as exc:
        logger.warning("AI CLI: %s", exc)
        return EXIT_QUOTA
    except AIError as exc:
        logger.error("AI CLI: %s", exc)
        return EXIT_FAILED
    return EXIT_OK


def build_stages(args: argparse.Namespace, boards: List[str], saved_scope: Sequence[str] = ()) -> List[Stage]:
    common = (["--env", args.env] if args.env else []) + (["-v"] if args.verbose else [])
    dry = ["--dry-run"] if args.dry_run else []
    team = learning.researchers(args.cli)
    ask = next(iter(team.values()))
    day = args.today or date.today()
    requested = {*args.only, *saved_scope}
    stages = [Stage("learn", lambda: _ai_stage(lambda: learning.write_today(ask, today=day)), False,
                    (learning.content_root(learning.LEARNING) / "daily" / ("%s.md" % day.isoformat()),))]
    # Leads first: a recruiter's questionnaire or reply from yesterday is worth more than any new
    # apply, and each site's inbox is read in that site's own lane before its profile and apply stages.
    for name in ["naukri", *boards]:
        inbox_flags = dry + common + ["--board", name]
        stages.append(_bot("inbox:%s" % name, "leads.boards", inbox_flags,
                           lambda inbox_flags=inbox_flags: _board_inbox(inbox_flags)))
    naukri_flags = dry + common + ["--review"]
    stages.append(_bot("profile:naukri", "naukri_bot.update_profile", naukri_flags,
                       lambda: _naukri_profile(naukri_flags)))
    board_flags = dry + common + ["--create-profile"]
    for name in boards:
        stages.append(_bot("profile:%s" % name, "%s_bot.update_profile" % name, board_flags,
                           lambda name=name: _board_bot(name, "update_profile", board_flags)))
    # --ignore-window reaches the bots too, or each would check the window again and stop.
    apply_flags = dry + common + (["--ignore-window"] if getattr(args, "ignore_window", False) else [])
    for name, target in daily_boards.allocate(boards).items():
        flags = [name, "--target", str(target), *apply_flags]
        stages.append(_bot(f"apply:{name}", "pipeline.daily_boards", flags,
                           lambda flags=flags: daily_boards.main(flags)))
    if "apply:startups" in requested and _startup_jobs_on(args.env):
        # Compatibility for an explicitly requested startup run, never part of the daily budget.
        stages.append(_bot("apply:startups", "startup_bot", apply_flags, lambda: _startup_bot(apply_flags)))
    stages.append(Stage("research:resume", lambda: _ai_stage(lambda: learning.fill_resume_learning(ask)), True))
    for agent in briefing.AGENTS:
        stages.append(Stage(
            "brief:%s" % agent.key,
            lambda agent=agent: _ai_stage(lambda: briefing.run_agent(agent, team, day, briefing.context(day))),
            True, (briefing.output_of(agent, day),)))
    careers_flags = apply_flags + ["--date", day.isoformat()]
    stages.append(Stage("apply:careers", lambda: daily_careers.main(careers_flags), final=True))
    gmail_via = _replies_on(args.env)
    if gmail_via == "imap":
        # IMAP only, no browser: hiring mail in All Mail and Spam becomes leads and is answered
        # (LEADS_AUTO_REPLY), then the older reader drafts answers to mail linked to applications.
        stages.append(Stage("leads:mail", lambda: _mail_leads(dry + common), True))
        stages.append(Stage("read:replies", lambda: _employer_replies(dry + common), True))
    elif gmail_via == "browser":
        # No app password: leads:mail reads Gmail through the signed-in browser profile, so it runs
        # after the lanes have released the browser and before the audit counts what it answered.
        stages.append(Stage("leads:mail", lambda: _mail_leads(dry + common), final=True))
    stages.append(Stage('research:companies', lambda: _company_research(args), final=True))
    if _outreach_on(args.env):
        stages.append(Stage("outreach", lambda: _outreach(dry + common), final=True))
    # Neither CLI has a no-write preview: even autofix --dry-run publishes a report.
    stages.append(Stage("diagnose", lambda: EXIT_OK if dry else _diagnose(common + ["--skip-browser"]), final=True))
    if "autofix" in requested:
        stages.append(Stage("autofix", lambda: EXIT_OK if dry else _autofix(common), final=True))
    stages.append(Stage("tracker", lambda: daily_reporting.refresh_tracker(args.env, dry_run=args.dry_run), final=True))
    return stages


def _diagnose(flags: List[str]) -> int:
    from diagnose import cli

    return cli.main(flags)


def _autofix(flags: List[str]) -> int:
    from diagnose import autofix

    return autofix.main(flags)


def selected(stages: List[Stage], only: List[str], skip: List[str]) -> List[Stage]:
    """Stages named (or grouped, as 'apply' or 'profile') by --only, minus --skip."""
    def hit(name: str, patterns: List[str]) -> bool:
        study = ('learn', 'brief:papers', 'brief:tech-news', 'brief:repositories')
        return any(name == p or name.split(":")[0] == p or p == 'study' and name in study for p in patterns)

    return [s for s in stages if (not only or hit(s.name, only)) and not hit(s.name, skip)]


def sync_applied(mem: memory_module.Memory, env: Optional[str]) -> None:
    from common import config, ledger as ledger_module

    try:
        ledger = ledger_module.open_ledger(config.load_settings(env))
    except Exception as exc:
        logger.warning("Could not read the ledger for today's companies: %s", exc)
        return
    try:
        mem.sync_applied(ledger.applications_between(*memory_module.day_bounds_utc(mem.day)))
    except sqlite3.Error as exc:
        logger.warning("Could not read the ledger for today's companies: %s", exc)
    finally:
        ledger.close()


def _run(name: str, work: Callable[[], int]) -> Tuple[int, str]:
    with StageDiagnostics() as diagnostics:
        try:
            code = work()
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else EXIT_FAILED
            if exc.code and not isinstance(exc.code, int):
                diagnostics.add(str(exc.code), logging.ERROR)
        except Exception as exc:  # one broken stage must not stop the rest of the day
            logger.exception("[pipeline] %s crashed", name)
            return EXIT_FAILED, sanitize_detail("crashed: %s" % exc)
        code = code or EXIT_OK
        return code, "" if code == EXIT_OK else diagnostics.summary(code)


def write_index(mem: memory_module.Memory) -> None:
    try:
        # Different dashboard runs can finish different agents together. Hold
        # the checkpoint lock only while publishing the small derived index,
        # and reload under it so a late writer cannot restore older statuses.
        mem.folder.mkdir(parents=True, exist_ok=True)
        with (mem.folder / ".lock").open("a") as handle:
            os_compat.lock(handle)
            try:
                current = memory_module.Memory(mem.folder, mem.day)
                briefing.write_index(current.day, {name: current.stage(name) for name in current.planned()},
                                     current.history(), current.today["applied"])
            finally:
                os_compat.unlock(handle)
    except OSError as exc:
        logger.warning("Could not write the briefing index: %s", exc)


def run_day(args: argparse.Namespace, stages: List[Stage], mem: memory_module.Memory,
            planned: Optional[List[str]] = None) -> int:
    """Run the selected stages not done yet and retain a continued workflow's scope.

    `planned` remains accepted for older callers, but the full stage catalogue
    must never add unselected work to a new workflow's resumable checkpoint.
    """
    marker = 'MORROW_DAILY_CODEX'
    with _day_environment_lock:
        previous = os.environ.get(marker)
        try:
            os.environ[marker] = '1'
            return _run_day(args, stages, mem)
        finally:
            if previous is None:
                os.environ.pop(marker, None)
            else:
                os.environ[marker] = previous


def _run_day(args: argparse.Namespace, stages: List[Stage], mem: memory_module.Memory) -> int:
    native = {s.command[1]: s for s in stages if _native(s) and not args.dry_run}
    if not native or mem.day != date.today():
        return _run_selected(args, stages, mem, {})
    # Take admission before even --fresh/--redo changes the active coordinator's checkpoint.
    try:
        with native_budget.admission(args.env) as admitted:
            if not admitted:
                logger.error('[pipeline] Native admission unavailable; no work started. Retry after the active run.')
                return EXIT_FAILED
            return _run_selected(args, stages, mem, native)
    except _BUDGET_ERRORS as exc:
        logger.error('[pipeline] Native workflow stopped: %s', sanitize_detail(str(exc)))
        return EXIT_FAILED


def _run_selected(args: argparse.Namespace, stages: List[Stage], mem: memory_module.Memory,
                  native: dict[str, Stage]) -> int:
    def log_native_total() -> int:
        if not native:
            return EXIT_OK
        try:
            total = native_budget.read_snapshot(args.env, mem.day).total
        except _BUDGET_ERRORS as exc:
            logger.error('[pipeline] Native total and shortfall unavailable for %s: %s', mem.day, sanitize_detail(str(exc)))
            return EXIT_FAILED
        target = native_budget.DAILY_TARGET
        logger.info('[pipeline] Native applications for %s (all boards today): %d/%d confirmed; shortfall %d',
                    mem.day, total, target, max(0, target - total))
        return EXIT_OK

    if args.fresh and not args.dry_run:
        mem.reset_day()
    run_options = {"cli": getattr(args, "cli", None) or learning.DAILY_CLI,
                   "agents": args.agents, "bots": args.bots,
                   "containers": bool(getattr(args, "containers", False))}
    if not args.dry_run:
        names = [s.name for s in stages]
        saved_plan = mem.planned()
        continuing = getattr(args, "command", None) in ("continue", "study") and bool(saved_plan)
        # A dashboard resume selects the unfinished stages of an existing
        # workflow. Do not silently add today's entire stage catalogue to that
        # historical plan when build_stages() contains additional stages.
        day_plan = list(dict.fromkeys([*saved_plan, *names])) if continuing else names
        mem.plan(day_plan, run_options,
                 replace_options=not continuing)
        if args.redo:
            # Run these stages again; the rest of the day's checkpoint stays as it is.
            for stage in stages:
                mem.mark(stage.name, memory_module.PENDING, "redo")
        # New jobs can appear after an earlier company batch completed on the same day.
        if any(s.name == 'research:companies' for s in stages) and (
                _companies_left(args) or any(s.name.startswith('apply:') and not mem.is_done(s.name) for s in stages)):
            mem.mark('research:companies', memory_module.PENDING, 'Research remaining employers after applications')
        upstream_pending = any(not mem.is_done(s.name) for s in native.values())
        for stage in stages:
            if not mem.is_done(stage.name):
                upstream_pending = True
            elif upstream_pending and stage.name in ("diagnose", "tracker"):
                mem.mark(stage.name, memory_module.PENDING, "Refresh after earlier work")
        if all(mem.is_done(s.name) for s in stages):
            if mem.day_status() == memory_module.DAY_DONE:
                logger.info("[pipeline] today is already done (finished %s); nothing to run. "
                            "Use --fresh to run it again.", mem.today.get("completed_at", "?"))
            else:
                logger.info("[pipeline] those stages are already done today; left: %s.", ", ".join(mem.left()))
            print(mem.markdown(), end="")
            return log_native_total()
    failed = []
    succeeded: set[str] = set()
    lock = threading.Lock()

    def one(stage: Stage, *, top_up: bool = False) -> int:
        if not top_up and not args.dry_run and mem.is_done(stage.name):
            logger.info("[pipeline] %s already done today; skipping.", stage.name)
            return EXIT_OK
        logger.info("[pipeline] %s ...", stage.name)
        if not args.dry_run:
            mem.mark(stage.name, memory_module.RUNNING, run_options=run_options)
        checkpoint_day = getattr(args, 'date', None) or (mem.day if _native(stage) else None)
        if not args.dry_run and stage.name.startswith('apply:') and checkpoint_day not in (None, date.today()):
            code, detail = EXIT_CONFIG, "Live applications require today's local checkpoint date."
        else:
            code, detail = _run(stage.name, stage.work)
        if args.dry_run:
            logger.info("[pipeline] %s (dry run): exit %s", stage.name, code)
            if code != EXIT_OK and _native(stage):
                with lock:
                    failed.append(stage.name)
            return code
        if code == EXIT_OK and not all(Path(p).exists() for p in stage.outputs):
            code, detail = EXIT_FAILED, "exited 0 but wrote no %s" % ", ".join(str(p) for p in stage.outputs)
        if code == EXIT_QUOTA:
            mem.mark(stage.name, memory_module.PENDING, QUOTA_DETAIL, exit_code=code)
            logger.warning("[pipeline] %s paused: %s", stage.name, QUOTA_DETAIL)
            return code
        mem.mark(stage.name, memory_module.DONE if code == EXIT_OK else memory_module.FAILED, detail,
                 stage.outputs, exit_code=code)
        logger.log(logging.INFO if code == EXIT_OK else logging.ERROR,
                   "[pipeline] %s: %s", stage.name, "done" if code == EXIT_OK else "FAILED (%s)" % detail)
        with lock:
            if code != EXIT_OK:
                failed.append(stage.name)
            elif _native(stage):
                succeeded.add(stage.name)
            if stage.name.split(":")[0] == "apply":
                sync_applied(mem, args.env)
            if stage.parallel:
                write_index(mem)
        return code

    # The browser lanes start at once. `learn` runs next to them; only the agents wait for
    # it (they are told today's topics), then run in their pool next to the browser stages.
    first = [s for s in stages if s.name == "learn"]
    browser = [s for s in stages if not s.parallel and not s.final and s.name != "learn"]
    agents = [s for s in stages if s.parallel and not s.final]
    final = [s for s in stages if s.final]
    learned = threading.Event()

    def accounting_failure(names: Sequence[str], exc: Exception) -> None:
        detail = sanitize_detail(f'Cannot account for native applications; stopped native grants: {exc}')
        logger.error('[pipeline] %s', detail)
        for name in names:
            mem.mark(name, memory_module.FAILED, detail, exit_code=EXIT_FAILED)
            failed.append(name)

    initial_targets: dict[str, int] = {}

    def granted_stage(stage: Stage, count: int, grant: int, *, top_up: bool = False) -> Stage:
        module, board, flag, _, *options = stage.command
        start, end = native_budget.day_bounds(mem.day)
        flags = [board, flag, str(count + grant), *options, '--grant', str(grant),
                 '--budget-start', start.isoformat(), '--budget-end', end.isoformat(), '--budget-day', mem.key]
        if top_up:
            flags.append('--top-up')
        return stage._replace(command=(module, *flags), work=lambda: daily_boards.main(flags))

    pending = {b: s for b, s in native.items() if not mem.is_done(s.name)}
    if pending:
        try:
            before = native_budget.read_snapshot(args.env, mem.day)
            room = _remaining(before, native)
            capped = {}
            for board, stage in pending.items():
                count = before.count(board)
                grant = max(0, min(room, before.headroom(board), int(stage.command[3]) - count))
                capped[stage.name] = (granted_stage(stage, count, grant) if grant else
                                      stage._replace(command=(), work=lambda: EXIT_OK))
                if grant:
                    initial_targets[board] = count + grant
                    room -= grant
            browser = [capped.get(s.name, s) for s in browser if not _native(s) or s.name in capped]
        except _BUDGET_ERRORS as exc:
            initial_targets.clear()
            accounting_failure([s.name for s in pending.values()], exc)
            browser = [s for s in browser if not _native(s)]

    def learn() -> None:
        try:
            for stage in first:
                one(stage)
        finally:
            learned.set()

    def agent(stage: Stage) -> None:
        learned.wait()
        one(stage)

    # --bots N: up to N sites at once, each site's stages in order in its own process;
    # unset (None) or 0: every site at once; 1: one after another in this process.
    # --containers: every site at once, each in its own container.
    containers = bool(getattr(args, "containers", False)) and bool(browser)
    wanted = args.bots or 0

    def route(batch: List[Stage]) -> List[List[Stage]]:
        if (wanted != 1 or containers) and batch:
            return isolated_lanes(args, batch)
        return [own_profile_stages(args, batch)]

    lanes = route(browser)
    workers = len(lanes) if (containers or not wanted) else wanted
    if containers:
        show(args, [lanes_module.lane_of(stages[0].name) for stages in lanes if stages])

    def lane(stages: List[Stage]) -> None:
        paused: Dict[str, str] = {}
        for stage in stages:
            site = lanes_module.lane_of(stage.name)
            if site in paused and not mem.is_done(stage.name):
                logger.warning("[pipeline] %s deferred: %s", stage.name, paused[site])
                if not args.dry_run:
                    mem.mark(stage.name, memory_module.PENDING, paused[site])
                continue
            code = one(stage)
            if code == EXIT_BROWSER_LOCKED:
                paused[site] = "Browser profile is locked; resolve the earlier %s browser error, then continue." % site
            elif code == EXIT_QUOTA:
                paused[site] = QUOTA_DETAIL

    with ThreadPoolExecutor(max_workers=max(1, args.agents) + 1, thread_name_prefix="agent") as pool, \
            ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="bot") as bots:
        # `learn` has its own seat in the pool, so a full set of waiting agents cannot block it.
        futures = [bots.submit(lane, stages) for stages in lanes]
        futures.append(pool.submit(learn))
        futures += [pool.submit(agent, stage) for stage in agents]
        for future in futures:
            future.result()

    candidates = [board for board in initial_targets if native[board].name in succeeded]
    while candidates:
        if mem.day != date.today():
            break
        try:
            if not getattr(args, 'ignore_window', False) and outside_run_window(config.load_settings(args.env)):
                logger.info('[pipeline] Native top-up stopped: run window closed.')
                break
            current = native_budget.read_snapshot(args.env, mem.day)
            room = _remaining(current, native)
            candidates = [b for b in candidates if current.count(b) >= initial_targets[b] and current.headroom(b) > 0]
            if not candidates or not room:
                break
            share = (room + len(candidates) - 1) // len(candidates)
            board = min(candidates, key=lambda b: min(share, current.headroom(b)))
            grant = min(share, current.headroom(board))
        except _BUDGET_ERRORS as exc:
            accounting_failure([native[b].name for b in candidates], exc)
            break
        candidates.remove(board)
        stage = granted_stage(native[board], current.count(board), grant, top_up=True)
        logger.info('[pipeline] %s: granting up to %d additional native confirmations.', stage.name, grant)
        one(route([stage])[0][0], top_up=True)

    summary_code = log_native_total()
    for stage in final:
        if stage.name == 'autofix' and 'diagnose' in failed:
            mem.mark(stage.name, memory_module.PENDING, 'Waiting for a successful diagnosis')
            continue
        one(stage)
        if not args.dry_run and stage.name == 'research:companies' and mem.is_done(stage.name):
            left = _companies_left(args)
            if left:
                mem.mark(stage.name, memory_module.PENDING, '%d employers left; each continuation researches up to 10. Failed research can be retried in Companies.' % left)
    if args.dry_run:
        return EXIT_FAILED if failed else EXIT_OK
    if agents:
        write_index(mem)
    check_day(mem, [s.name for s in stages])
    logger.info("[pipeline] checkpoint: %s (day %s)", mem.folder / ("%s.md" % mem.key), mem.day_status())
    if failed:
        logger.warning("[pipeline] not done: %s. Run `python3 -m pipeline continue` to retry them.",
                       ", ".join(failed))
        return EXIT_FAILED
    if mem.day_status() != memory_module.DAY_DONE:
        logger.info("[pipeline] those stages are done; the day still has: %s.", ", ".join(mem.left()))
    else:
        logger.info("[pipeline] the day is done: %d companies applied to.", len(mem.today["applied"]))
    logger.info("[pipeline] briefing: %s", briefing.folder_for(mem.day) / "README.md")
    return summary_code


def show(args: argparse.Namespace, sites: List[str]) -> None:
    """Write the page with every site's container screen, and open it unless --no-watch."""
    page = lanes_module.watch_page(sites, WATCH_PAGE)
    for site in sites:
        if site in lanes_module.WATCH_PORTS:
            logger.info("[pipeline] %s runs in its own container; watch it at %s", site,
                        lanes_module.watch_url(site))
        else:
            logger.warning("[pipeline] %s has no container in docker-compose.yml", site)
    if not getattr(args, "no_watch", False):
        try:
            os_compat.open_path(str(page.resolve()))
        except OSError as exc:
            logger.info("[pipeline] Open %s to watch the containers (%s)", page.resolve(), exc)


def check_day(mem: "memory_module.Memory", ran: List[str]) -> None:
    """Report what is missing or broken in the day's study notes and briefing."""
    if not any(name == "learn" or name.startswith("brief:") for name in ran):
        return
    required = {name[6:] for name in ran if name.startswith('brief:')}
    problems = content.day_problems(mem.day, required_agents=required, require_lesson='learn' in ran)
    for problem in problems:
        logger.warning("[pipeline] content: %s", problem)
    if not problems:
        logger.info("[pipeline] content for %s checked: selected learning stages are saved.", mem.key)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python3 -m pipeline",
                                     description="Profiles, applications and the day's study material, resumable.")
    parser.add_argument("command", nargs="?", default="run",
                        choices=("run", "continue", "status", "learn", "study", "check", "onboard"))
    parser.add_argument("--fresh", action="store_true", help="start today over instead of continuing")
    parser.add_argument("--only", action="append", default=[], metavar="STAGE",
                        help="run only this stage or group (profile, apply, research, learn, apply:naukri...)")
    parser.add_argument("--redo", action="store_true",
                        help="run the selected stages again even when done today (use with --only)")
    parser.add_argument("--skip", action="append", default=[], metavar="STAGE", help="leave this stage or group out")
    parser.add_argument("--dry-run", action="store_true", help="pass --dry-run to the bots and record nothing")
    parser.add_argument("--cli", choices=(learning.DAILY_CLI, "both", "claude", "kiro"),
                        help="Daily Flow uses Codex; legacy provider flags also select Codex")
    parser.add_argument("--done", action="store_true", help="with learn: mark today's study day finished")
    parser.add_argument("--agents", type=int, default=AGENTS_AT_ONCE, metavar="N",
                        help="briefing agents to run at the same time (default %d: all of them)" % AGENTS_AT_ONCE)
    parser.add_argument("--bots", type=int, default=int(os.environ.get("PIPELINE_BOTS") or 0) or None,
                        metavar="N",
                        help="sites to run at the same time, each in its own process and Chrome profile "
                             "(default: every site at once; 1: one after another; PIPELINE_BOTS sets it)")
    parser.add_argument("--containers", action="store_true", default=os.environ.get("PIPELINE_CONTAINERS") == "1",
                        help="run every site at the same time, each in its own Docker container "
                             "(docker-compose.yml; PIPELINE_CONTAINERS=1 sets it)")
    parser.add_argument("--no-watch", action="store_true",
                        help="with --containers: do not open the page showing the bots' screens")
    parser.add_argument("--ignore-window", action="store_true",
                        help="run the bots now even outside RUN_WINDOW / RUN_DAYS (default 10:00-18:00 IST, "
                             "weekdays); study and research stages never wait for the window")
    parser.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="the day to run, check or show (default: today)")
    parser.add_argument("--env", metavar="PATH", help="path to a .env file")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    args.cli = learning.DAILY_CLI
    return args


def main(argv: Optional[List[str]] = None, today: Optional[date] = None) -> int:
    args = parse_args(argv)
    today = args.today = args.date or today
    configure_logging(args.verbose)
    mem = memory_module.Memory(MEMORY_DIR, today)
    args.today = args.date = mem.day
    if args.command == "status":
        print(mem.markdown(), end="")
        return EXIT_OK
    if args.command == "check":
        problems = content.all_problems(today)
        print("\n".join(problems) if problems else "The study material is complete for %s."
              % (today or date.today()).isoformat())
        return EXIT_FAILED if problems else EXIT_OK
    if args.command == "learn":
        if args.done:
            print("Day %d marked done." % learning.mark_done(today=today))
            return EXIT_OK
        args.only = ["learn"]
    if args.command == 'study':
        # This command is safe to schedule for learning alone: no applications,
        # profile updates, outreach, or resume-dependent generation.
        args.only = ['study']
    onboard_args = ["--env", args.env] if args.env else []
    if args.command == "onboard":
        from common import onboard
        return onboard.main(onboard_args)
    continuing = args.command == "continue" and not args.fresh
    recorded = mem.recorded_plan() if continuing else []
    retired_requests = memory_module.RETIRED_DAILY_STAGES.intersection(args.only)
    unsupported = retired_requests.difference(recorded)
    if unsupported:
        logger.error("Unsupported Daily Flow stage: %s", ", ".join(sorted(unsupported)))
        return EXIT_CONFIG
    if continuing and not args.only and not recorded and "plan" in mem.today:
        logger.info("[pipeline] The saved workflow has no planned stages; nothing to run.")
        return EXIT_OK
    # A recorded retired selector marks a legacy replay: keep groups within the
    # saved scope, but still honor supported stages explicitly named alongside it.
    replay = bool(retired_requests) or (bool(recorded) and not args.only)
    saved_scope = mem.planned() if replay else []
    if replay and not saved_scope and not set(args.only).difference(retired_requests):
        logger.info("[pipeline] The saved workflow contains only retired stages; nothing to run.")
        return EXIT_OK
    if not args.only and not saved_scope:
        from common import onboard
        if onboard.needs_onboarding():
            logger.error("No profile at %s yet: run `python3 -m pipeline onboard` first.",
                         paths.inputs_dir() / "profile.yaml")
            return EXIT_CONFIG
    try:
        boards = board_names(args.env)
    except Exception as exc:
        if not args.only or any(name.split(":")[0] in ("profile", "apply") for name in args.only):
            logger.error("Could not load settings: %s", exc)
            return EXIT_CONFIG
        boards = []
    if args.containers:
        # The containers and this process share the ledger across Docker's file sharing,
        # where SQLite's WAL shared memory does not work; a rollback journal does.
        os.environ.setdefault("LEDGER_JOURNAL_MODE", "DELETE")

    def selection(every: List[Stage]) -> List[Stage]:
        catalogue = [s for s in every if not replay or s.name in saved_scope or s.name in args.only]
        return selected(catalogue, args.only, args.skip)

    every = build_stages(args, boards, saved_scope)
    stages = selection(every)
    if saved_scope:
        unavailable = set(mem.left()) - {s.name for s in every}
        if unavailable:
            logger.warning("Saved stages unavailable in this flow: %s. Review settings or select them explicitly.",
                           ", ".join(sorted(unavailable)))
    if not stages:
        logger.error("No stage matches --only/--skip.")
        return EXIT_CONFIG
    if not args.dry_run and any(stage.command or stage.name in (
            "apply:careers", "read:replies", "leads:mail", "outreach", "diagnose", "autofix", "tracker") for stage in stages):
        # The bot CLIs differ in whether they read DRY_RUN from settings or
        # only from their flags. Resolve it here for the selected workflow so
        # every bot gets the same mode, and a preview cannot mark work done.
        # Pure study/research selections still save their normal checkpoints.
        from common import config
        try:
            args.dry_run = config.load_settings(args.env).dry_run
        except Exception as exc:
            logger.error("Could not load settings: %s", exc)
            return EXIT_CONFIG
        if args.dry_run:
            logger.info("[pipeline] DRY_RUN is enabled: previewing bots without completing checkpoints.")
            # Stage construction has no side effects; rebuild the callbacks
            # and isolated-process commands with the resolved --dry-run flag.
            every = build_stages(args, boards, saved_scope)
            stages = selection(every)
    pending = [s for s in stages if args.fresh or args.redo or not mem.is_done(s.name)]
    if not args.dry_run and mem.day != date.today() and any(s.name.startswith("apply:") for s in pending):
        logger.error("Live applications require today's local date; select reporting or study stages instead.")
        return EXIT_CONFIG
    if not args.dry_run and not args.ignore_window and any(s.command or s.name == 'apply:careers' for s in pending):
        from common import config
        try:
            closed = outside_run_window(config.load_settings(args.env))
        except Exception as exc:
            logger.error("Could not load settings: %s", exc)
            return EXIT_CONFIG
        if closed:
            logger.info("[pipeline] Not running the bots now: %s. Pass --ignore-window to run anyway, or run "
                        "`study` / `--only research` which never wait.", closed)
            return EXIT_OK
    return run_day(args, stages, mem, [s.name for s in every])


if __name__ == "__main__":
    sys.exit(main())
