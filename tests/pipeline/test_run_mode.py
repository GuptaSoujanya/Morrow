"""The daily workflow must not mix saved previews with live bot stages."""
from datetime import date

import pytest

from common import onboard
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
            "profile:naukri", "profile:linkedin", "profile:cutshort", "profile:wellfound",
            "apply:naukri", "apply:cutshort", "apply:wellfound",
        }
        assert all(("--dry-run" in stage.command) == expected for stage in bots)
        return 0

    monkeypatch.setattr(run, "run_day", capture)
    argv = ["run", "--env", str(configured_pipeline)]
    if explicit_preview:
        argv.append("--dry-run")
    assert run.main(argv, today=date.today()) == 0
    assert observed == [expected]


def test_saved_preview_runs_callbacks_without_changing_checkpoint(configured_pipeline, monkeypatch):
    memory = Memory(run.MEMORY_DIR, DAY)
    memory.plan(["apply:naukri", "apply:cutshort"])
    memory.mark("apply:naukri", FAILED, "Previous sign-in expired", exit_code=2)
    before = {path.name: path.read_bytes() for path in run.MEMORY_DIR.iterdir() if path.is_file()}
    calls = []
    monkeypatch.setattr(run.daily_boards, "main", lambda flags: calls.append((flags[0], flags)) or 0)
    monkeypatch.setattr(run.daily_careers, "main", lambda flags: calls.append(("careers", flags)) or 0)
    assert run.main(["continue", "--env", str(configured_pipeline), "--only", "apply",
                     "--bots", "1", "--fresh", "--redo"], today=DAY) == 0
    assert {name for name, _ in calls} == {"naukri", "hirist", "cutshort", "wellfound", "careers"}
    assert all("--dry-run" in flags for _, flags in calls)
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


def test_bare_continue_rebuilds_saved_optional_stages_in_preview(configured_pipeline, monkeypatch):
    Memory(run.MEMORY_DIR, DAY).plan(["apply:startups", "autofix"])

    def capture(args, stages, memory, catalogue):
        assert [stage.name for stage in stages] == ["apply:startups", "autofix"]
        assert args.dry_run and "--dry-run" in stages[0].command
        return 0

    monkeypatch.setattr(run, "run_day", capture)
    assert run.main(["continue", "--env", str(configured_pipeline)], today=DAY) == 0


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
