from datetime import date
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

from common.memory import DAY_DONE, FAILED, Memory
from common.models import Settings
from common.run import EXIT_FAILED, EXIT_OK
from outreach_tracker import __main__ as exporter
from pipeline import run


@pytest.fixture
def memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Memory:
    monkeypatch.setenv("MORROW_USER_DIR", str(tmp_path / "user"))
    monkeypatch.setenv("PIPELINE_CONTAINERS", "0")
    monkeypatch.setattr(run, "sync_applied", lambda *_: None)
    monkeypatch.setattr(run, "_companies_left", lambda _: 0)
    return Memory(tmp_path / "memory", date(2026, 11, 3))


def test_careers_starts_host_finals_and_tracker_follows_diagnose_after_failure(
    memory: Memory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run, "_outreach_on", lambda _: True)
    monkeypatch.setattr(run, "_replies_on", lambda _: "browser")
    memory = Memory(memory.folder, date.today())
    settings = Settings(db_path=str(memory.folder.parent / 'test.db'), daily_quota=50, target_applications=1)
    monkeypatch.setattr(run.config, 'load_settings', lambda _: settings)
    args = run.parse_args(["--bots", "1"])
    args.today = memory.day
    calls: list[str] = []

    def record(name: str) -> int:
        calls.append(name)
        return EXIT_FAILED if name == "apply:naukri" else EXIT_OK

    monkeypatch.setattr(run.daily_boards, 'main', lambda flags: record(f'apply:{flags[0]}'))
    stages = [s._replace(work=partial(record, s.name)) if s.final else s for s in run.build_stages(args, [])
              if s.final or s.name == "apply:naukri"]
    assert run.run_day(args, stages, memory) == EXIT_FAILED
    assert calls[:2] == ["apply:naukri", "apply:careers"]
    assert {"leads:mail", "research:companies", "outreach"} <= set(calls[2:-2])
    assert calls[-2:] == ["diagnose", "tracker"]
    assert memory.stage("apply:naukri")["status"] == FAILED


def test_full_continuation_refreshes_final_reports_after_retry(memory: Memory) -> None:
    calls: list[str] = []
    attempts = iter([EXIT_FAILED, EXIT_OK])

    def record(name: str) -> int:
        calls.append(name)
        return next(attempts) if name == "apply:hirist" else EXIT_OK

    stages = [run.Stage(name, partial(record, name), final=final) for name, final in (
        ("apply:naukri", False), ("apply:hirist", False), ("research:companies", True),
        ("diagnose", True), ("tracker", True),
    )]
    assert run.run_day(run.parse_args(["--bots", "1"]), stages, memory) == EXIT_FAILED
    assert memory.left() == ["apply:hirist"]
    calls.clear()

    resumed = Memory(memory.folder, memory.day)
    assert run.run_day(run.parse_args(["continue", "--bots", "1"]), stages, resumed) == EXIT_OK
    assert calls == ["apply:hirist", "research:companies", "diagnose", "tracker"]
    assert resumed.day_status() == DAY_DONE


@pytest.mark.parametrize("preview", [False, True])
def test_tracker_exports_only_outside_preview(
    memory: Memory, monkeypatch: pytest.MonkeyPatch, preview: bool,
) -> None:
    write = Mock(return_value=EXIT_OK)
    monkeypatch.setattr(exporter, "main", write)
    monkeypatch.setattr(run, "MEMORY_DIR", memory.folder)
    monkeypatch.setattr(run, "board_names", lambda _: [])
    monkeypatch.setenv("DRY_RUN", "false")
    flags = ["--dry-run"] if preview else []
    assert run.main(["--only", "tracker", *flags], today=memory.day) == EXIT_OK
    assert write.call_count == (0 if preview else 1)
