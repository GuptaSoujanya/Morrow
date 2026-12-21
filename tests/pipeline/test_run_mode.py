"""The daily workflow must not mix saved previews with live bot stages."""
from datetime import date
from pathlib import Path

import pytest

from common import onboard, os_compat
from common.memory import FAILED, Memory
from pipeline import run


DAY = date(2026, 11, 3)


@pytest.fixture
def configured_pipeline(tmp_path, monkeypatch):
    env = tmp_path / "pipeline.env"
    env.write_text("DRY_RUN=true\n")
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)  # load the explicit synthetic env
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setenv("RESUME_PATH", "")
    monkeypatch.setenv("DAILY_QUOTA", "0")
    monkeypatch.setattr(run, "MEMORY_DIR", tmp_path / "memory")
    monkeypatch.setattr(run, "board_names", lambda _: ["hirist", "cutshort", "wellfound"])
    monkeypatch.setattr(run, "_startup_jobs_on", lambda _: True)
    monkeypatch.setattr(onboard, "needs_onboarding", lambda: False)
    return env


@pytest.mark.parametrize("environment,explicit_preview,expected", [
    (None, False, True),
    ("false", False, False),
    ("false", True, True),
    ("true", False, True),
    ("not-a-boolean", False, True),
])
def test_every_bot_uses_one_effective_mode(configured_pipeline, monkeypatch,
                                         environment, explicit_preview, expected):
    if environment is not None:
        monkeypatch.setenv("DRY_RUN", environment)
    observed = []

    def capture(args, stages, memory, catalogue):
        observed.append(args.dry_run)
        bots = [stage for stage in stages if stage.command]
        assert {stage.name for stage in bots} >= {
            "profile:naukri", "profile:hirist", "profile:cutshort", "profile:wellfound",
            "apply:naukri", "apply:cutshort", "apply:wellfound",
        }
        assert "profile:linkedin" not in catalogue
        assert all(stage.command[0] != "linkedin_bot.update_profile" for stage in bots)
        assert all(("--dry-run" in stage.command) == expected for stage in bots)
        return 0

    monkeypatch.setattr(run, "run_day", capture)
    argv = ["run", "--env", str(configured_pipeline)]
    if explicit_preview:
        argv.append("--dry-run")
    assert run.main(argv, today=date.today()) == 0
    assert observed == [expected]


@pytest.mark.parametrize(('failing', 'expected'), [(None, run.EXIT_OK), ('hirist', run.EXIT_FAILED), ('careers', run.EXIT_OK)])
def test_saved_preview_runs_callbacks_without_changing_checkpoint(configured_pipeline, monkeypatch, failing, expected):
    memory = Memory(run.MEMORY_DIR, DAY)
    memory.plan(["apply:naukri", "apply:cutshort"])
    memory.mark("apply:naukri", FAILED, "Previous sign-in expired", exit_code=2)
    before = {path.name: path.read_bytes() for path in run.MEMORY_DIR.iterdir() if path.is_file()}
    calls = []
    def preview(name, flags):
        calls.append((name, flags))
        return run.EXIT_FAILED if name == failing else run.EXIT_OK

    monkeypatch.setattr(run.daily_boards, "main", lambda flags: preview(flags[0], flags))
    monkeypatch.setattr(run.daily_careers, "main", lambda flags: preview('careers', flags))
    assert run.main(["continue", "--env", str(configured_pipeline), "--only", "apply",
                     "--bots", "1", "--fresh", "--redo"], today=DAY) == expected
    assert {name for name, _ in calls} == {"naukri", "hirist", "cutshort", "wellfound", "careers"}
    assert all("--dry-run" in flags for _, flags in calls)
    assert all('--grant' not in flags for _, flags in calls)
    assert {path.name: path.read_bytes() for path in run.MEMORY_DIR.iterdir() if path.is_file()} == before


@pytest.mark.parametrize("stage", ["apply:naukri", "apply:careers"])
def test_historical_live_apply_refused_before_checkpoint_reset(configured_pipeline, monkeypatch, stage):
    monkeypatch.setenv("DRY_RUN", "false")
    day = date(2001, 1, 1)
    memory = Memory(run.MEMORY_DIR, day)
    memory.plan([stage])
    memory.mark(stage, FAILED, "Synthetic failure")
    monkeypatch.setattr(run, "run_day", lambda *_: pytest.fail("Historical apply was dispatched"))
    assert run.main(["continue", "--date", str(day), "--only", stage, "--env", str(configured_pipeline),
                     "--fresh", "--redo", "--ignore-window"]) == run.EXIT_CONFIG
    assert Memory(run.MEMORY_DIR, day).stage(stage) == memory.stage(stage)


def test_bare_continue_keeps_saved_report_only_scope(configured_pipeline, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    memory = Memory(run.MEMORY_DIR, DAY)
    memory.plan(["diagnose"])
    monkeypatch.setattr(run, "_diagnose", lambda _: 0)
    assert run.main(["continue", "--date", str(DAY), "--env", str(configured_pipeline)]) == 0
    saved = Memory(run.MEMORY_DIR, DAY)
    assert saved.planned() == ["diagnose"] and saved.is_done("diagnose")


@pytest.mark.parametrize("selection,expected", [
    pytest.param([], ["apply:startups", "autofix"], id="saved-replay"),
    pytest.param(["--only", "apply"], ["apply:naukri", "apply:hirist", "apply:cutshort",
                                     "apply:wellfound", "apply:careers"], id="explicit-apply"),
])
def test_continue_preview_keeps_saved_optional_stages_out_of_new_apply_group(
    configured_pipeline: Path, monkeypatch: pytest.MonkeyPatch, selection: list[str], expected: list[str],
) -> None:
    Memory(run.MEMORY_DIR, DAY).plan(["apply:startups", "autofix"])

    def capture(args, stages, memory, catalogue):
        assert [stage.name for stage in stages] == expected
        assert args.dry_run and "--dry-run" in stages[0].command
        return 0

    monkeypatch.setattr(run, "run_day", capture)
    assert run.main(["continue", "--env", str(configured_pipeline), *selection], today=DAY) == 0


@pytest.mark.parametrize("retry,unavailable", [
    ([], []),
    (["--only", "profile", "--only", "profile:linkedin", "--redo"], ["profile:unavailable"]),
])
def test_continue_replays_only_retained_saved_profiles(configured_pipeline, monkeypatch, retry, unavailable):
    memory = Memory(run.MEMORY_DIR, DAY)
    options = {"bots": 3, "containers": True}
    memory.plan(["profile:linkedin", "profile:naukri", *unavailable], options)
    memory.mark("profile:linkedin", "done", outputs=[memory.folder / "old-report"])
    memory.mark("profile:linkedin", FAILED, "Old failure", exit_code=2)
    history = memory.stage("profile:linkedin")
    calls = []
    from linkedin_bot import update_profile as linkedin_profile
    monkeypatch.setattr(linkedin_profile, "main", lambda _: pytest.fail("Retried retired stage"))
    monkeypatch.setattr(run, "_naukri_profile", lambda flags: calls.append(flags) or 0)
    monkeypatch.setattr(run, "_board_bot", lambda *_: pytest.fail("Expanded saved scope"))
    argv = ["continue", "--env", str(configured_pipeline), "--bots", "1", "--ignore-window", *retry]
    before = {p.name: p.read_bytes() for p in memory.folder.iterdir()}
    assert run.main([*argv, "--dry-run"], today=DAY) == run.EXIT_OK
    assert {p.name: p.read_bytes() for p in memory.folder.iterdir()} == before
    monkeypatch.setenv("DRY_RUN", "false")
    assert run.main(argv, today=DAY) == run.EXIT_OK
    assert calls == [["--dry-run", "--env", str(configured_pipeline), "--review"],
                     ["--env", str(configured_pipeline), "--review"]]
    saved = Memory(run.MEMORY_DIR, DAY)
    assert saved.today["plan"] == ["profile:naukri", *unavailable]
    assert saved.left() == unavailable
    assert saved.day_status() == ("in progress" if unavailable else "done")
    assert saved.stage("profile:linkedin") == history
    assert saved.today["run_options"] == options


@pytest.mark.parametrize("has_plan", [True, False])
def test_retired_only_checkpoint_never_starts_a_workflow(configured_pipeline, monkeypatch, capsys, has_plan):
    memory = Memory(run.MEMORY_DIR, DAY)
    if has_plan:
        memory.plan(["profile:linkedin"])
    else:  # Older files stored stages without a plan key.
        memory.mark("profile:linkedin", FAILED, "Old failure")
    before = {p.name: p.read_bytes() for p in memory.folder.iterdir()}
    monkeypatch.setattr(onboard, "needs_onboarding", lambda: pytest.fail("Entered onboarding"))
    monkeypatch.setattr(run, "run_day", lambda *_: pytest.fail("Dispatched retired-only checkpoint"))
    assert run.main(["continue"], today=DAY) == run.EXIT_OK
    assert run.main(["status"], today=DAY) == run.EXIT_OK
    status = capsys.readouterr().out
    assert "retired" in status.lower() and "pipeline continue" not in status
    assert {p.name: p.read_bytes() for p in memory.folder.iterdir()} == before
    with (memory.folder / ".lock").open("r+") as handle:
        os_compat.lock(handle, blocking=False)
        os_compat.unlock(handle)


@pytest.mark.parametrize("empty_plan", [True, False], ids=["empty-plan", "no-checkpoint"])
def test_bare_continue_starts_default_only_without_checkpoint(
    configured_pipeline: Path, monkeypatch: pytest.MonkeyPatch, empty_plan: bool,
) -> None:
    day = date.today()
    memory = Memory(run.MEMORY_DIR, day)
    if empty_plan:
        memory.mark("profile:linkedin", FAILED, "Previous profile failure", exit_code=2)
        memory.plan([])
    before = {p.name: p.read_bytes() for p in memory.folder.glob("*")}
    onboarding: list[bool] = []
    workflows: list[set[str]] = []

    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(onboard, "needs_onboarding", lambda: onboarding.append(True) or False)
    monkeypatch.setattr(onboard, "main", lambda _: pytest.fail("Started onboarding"))
    monkeypatch.setattr(run, "_board_bot", lambda *_: pytest.fail("Started a board operation"))
    monkeypatch.setattr(run, "run_day", lambda _args, stages, *_: (
        workflows.append({stage.name for stage in stages}) or run.EXIT_OK
    ))

    assert run.main(["continue", "--env", str(configured_pipeline), "--ignore-window"], today=day) == run.EXIT_OK

    if empty_plan:
        assert workflows == []
        assert onboarding == []
    else:
        assert len(workflows) == 1 and {"learn", "profile:naukri", "profile:hirist"} <= workflows[0]
    assert {p.name: p.read_bytes() for p in memory.folder.glob("*")} == before


@pytest.mark.parametrize("fresh,has_plan,active", [
    pytest.param(False, True, [], id="retired-plan"),
    pytest.param(False, False, [], id="retired-legacy"),
    pytest.param(True, True, [], id="fresh-retired-plan"),
    pytest.param(True, False, [], id="fresh-retired-legacy"),
    pytest.param(False, True, ["profile:naukri"], id="mixed-plan"),
    pytest.param(False, False, ["profile:naukri"], id="mixed-legacy"),
])
def test_continue_only_runs_requested_board_from_saved_checkpoint(
    configured_pipeline: Path, monkeypatch: pytest.MonkeyPatch, fresh: bool, has_plan: bool, active: list[str],
) -> None:
    from linkedin_bot import update_profile as linkedin_profile

    memory = Memory(run.MEMORY_DIR, DAY)
    retired = "profile:linkedin"
    if has_plan:
        memory.plan([retired, *active])
    memory.mark(retired, FAILED, "Old failure")
    for name in active:
        memory.mark(name, FAILED, "Previous active-board failure", exit_code=2)
    history = {name: memory.stage(name) for name in [retired, *active]}
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(run, "_in_lane_profile", lambda env, lane, work: work())
    monkeypatch.setattr(run, "_naukri_profile", lambda _: pytest.fail("Ran unrequested Naukri profile"))
    monkeypatch.setattr(linkedin_profile, "main", lambda _: pytest.fail("Ran archived LinkedIn profile"))
    calls: list[str] = []

    def review(board: str, tool: str, flags: list[str]) -> int:
        calls.append(board)
        return run.EXIT_OK

    monkeypatch.setattr(run, "_board_bot", review)
    argv = ["continue", "--only", "profile:hirist", "--env", str(configured_pipeline), "--bots", "1",
            "--ignore-window", *(["--fresh"] if fresh else [])]

    assert run.main(argv, today=DAY) == run.EXIT_OK

    saved = Memory(run.MEMORY_DIR, DAY)
    assert calls == ["hirist"]
    assert saved.planned() == [*active, "profile:hirist"] and saved.is_done("profile:hirist")
    assert {name: saved.today["stages"].get(name) for name in history} == (
        dict.fromkeys(history) if fresh else history
    )


def test_new_request_for_retired_profile_runs_nothing(configured_pipeline, monkeypatch):
    monkeypatch.setattr(run, "run_day", lambda *_: pytest.fail("Dispatched unsupported stage"))
    assert run.main(["--only", "profile:linkedin", "--redo", "--dry-run"], today=DAY) == run.EXIT_CONFIG
    assert not run.MEMORY_DIR.exists()


def test_interactive_first_run_requires_explicit_onboard(configured_pipeline, monkeypatch, caplog):
    monkeypatch.setattr(run.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(onboard, "needs_onboarding", lambda: True)
    calls = []
    monkeypatch.setattr(onboard, "main", lambda flags: calls.append(flags) or run.EXIT_CONFIG)
    flags = ["--env", str(configured_pipeline)]
    assert run.main(flags) == run.EXIT_CONFIG
    assert calls == []
    assert "python3 -m pipeline onboard" in caplog.text
    assert run.main(["onboard", *flags]) == run.EXIT_CONFIG
    assert calls == [flags]


def test_saved_preview_skips_report_and_autofix_writers(configured_pipeline, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A preview invoked a report writer")

    from outreach_tracker import __main__ as exporter
    monkeypatch.setattr(exporter, "main", unexpected)
    monkeypatch.setattr(run, "_diagnose", unexpected)
    monkeypatch.setattr(run, "_autofix", unexpected)
    assert run.main(["--env", str(configured_pipeline), "--only", "diagnose", "--only", "autofix",
                     "--only", "tracker"]) == 0
    assert not run.MEMORY_DIR.exists()


@pytest.mark.parametrize("selection", [
    ["study"],
    ["run", "--only", "learn", "--only", "brief"],
    ["run", "--skip", "inbox", "--skip", "profile", "--skip", "apply", "--skip", "diagnose", "--skip", "tracker"],
])
def test_study_and_research_can_save_progress_with_applications_in_preview(
        configured_pipeline, monkeypatch, selection):
    observed = []

    def capture(args, stages, memory, catalogue):
        observed.append(args.dry_run)
        assert not any(stage.command for stage in stages)
        assert any(stage.name == "learn" for stage in stages)
        return 0

    monkeypatch.setattr(run, "run_day", capture)
    assert run.main([*selection, "--env", str(configured_pipeline)], today=DAY) == 0
    assert observed == [False]
