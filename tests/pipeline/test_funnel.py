import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from common import ledger
from common.models import ApplyResult, ApplyStatus
from pipeline import funnel
from pipeline.native_budget import day_bounds


DAY = date(2026, 11, 4)
START, END = day_bounds(DAY)
COUNTERS = {
    "collected": 23, "fresh": 13, "ranked": 12, "eligible": 9, "attempted": 7, "applied": 3,
    "already_applied": 4, "held_back": 1, "not_ranked": 2, "outside_preferred_locations": 1,
    "too_old": 2, "own_company": 1, "below_score": 2, "capped": 1, "skipped_external": 1,
    "external_manual": 1, "skipped_abstained": 1, "errors": 1, "ranking_coverage_blocked": False,
    "login_required": True,
}
NATIVE = {**COUNTERS, "board": "naukri", "native_board_only": True, "dry_run": False}


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ledger, "_now", START.isoformat)
    return tmp_path / "test ?# ledger.sqlite3"


def test_progress_visible_before_finish_and_stale_writer_cannot_replace_final(path: Path) -> None:
    bounds = START.isoformat(), END.isoformat()
    with ledger.Ledger(str(path)) as worker, ledger.Ledger(str(path)) as other:
        run_id = worker.start_run()
        worker.progress_run(run_id, {"collected": 6})
        active, = other.runs_between(*bounds)
        assert active["summary"] == {"collected": 6}
        assert active["finished_at"] is None and active["collected"] is None

        final = {"collected": 9, "ranked": 5, "attempted": 2, "applied": 1, "quota_before": 3}
        other.finish_run(run_id, final)
        worker.progress_run(run_id, {"collected": 7})
        ended, = worker.runs_between(*bounds)
        assert ended["finished_at"] == START.isoformat()
        assert ended["summary"] == final
        assert [ended[key] for key in ("collected", "ranked", "attempted", "applied")] == [9, 5, 2, 1]


def test_latest_native_snapshot_per_board_and_mode_not_a_sum(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with ledger.Ledger(str(path)) as worker:
        monkeypatch.setattr(ledger, "_now", (START + timedelta(hours=2)).isoformat)
        worker.finish_run(worker.start_run(), {**NATIVE, "collected": 70})
        monkeypatch.setattr(ledger, "_now", START.isoformat)
        worker.finish_run(worker.start_run(), {**NATIVE, "dry_run": True, "collected": 30})
        worker.progress_run(worker.start_run(), {**NATIVE, "finished": True, "notes": ["synthetic-private"]})
        worker.progress_run(worker.start_run(), {**NATIVE, "board": "instahyre", "eligible": 4})
        for ignored in (
            {**NATIVE, "native_board_only": False}, {**NATIVE, "dry_run": 0},
            {**NATIVE, "board": ["synthetic-private"]}, {**NATIVE, "errors": "synthetic-private"},
            {**NATIVE, "fresh": -1}, {key: val for key, val in NATIVE.items() if key != "fresh"},
        ):
            worker.finish_run(worker.start_run(), {**ignored, "collected": 90})
        for _ in range(2):
            worker.record_attempt(ApplyResult("hidden-post", "", ApplyStatus.APPLIED, quota_consumed=True))
        worker.record_attempt(ApplyResult("cutshort:hidden", "", ApplyStatus.APPLIED_PLATFORM))
        worker.record_attempt(ApplyResult("external:hidden", "", ApplyStatus.APPLIED_EXTERNAL))
        monkeypatch.setattr(ledger, "_now", END.isoformat)
        worker.finish_run(worker.start_run(), {**NATIVE, "collected": 80})
        worker.record_attempt(ApplyResult("next-day", "", ApplyStatus.APPLIED, quota_consumed=True))

    result = funnel.read_funnel(path, DAY)
    assert result is not None
    assert result["target"] == 100 and result["confirmed"] == 2
    boards = {entry["board"]: entry for entry in result["boards"]}
    assert {name: b["confirmed"] for name, b in boards.items()} == {
        "naukri": 1, "hirist": 0, "cutshort": 1, "instahyre": 0, "wellfound": 0,
    }
    assert boards["naukri"]["live"] == {**COUNTERS, "finished": False}
    assert boards["naukri"]["practice"] == {**COUNTERS, "finished": True, "collected": 30, "attempted": 0, "applied": 0}
    assert boards["instahyre"]["live"] == {**COUNTERS, "finished": False, "eligible": 4}
    assert boards["cutshort"] == {"board": "cutshort", "confirmed": 1, "live": None, "practice": None}
    assert "synthetic-private" not in json.dumps(result) and "hidden" not in json.dumps(result)


def test_writer_committing_between_reads_is_visible_only_on_next_poll(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = funnel.confirmed_counts_from_rows
    with ledger.Ledger(str(path)) as writer:
        run_id = writer.start_run()
        writer.progress_run(run_id, {**NATIVE, "applied": 0})

        def count_while_worker_finishes(rows: Iterable[sqlite3.Row]) -> Mapping[str, int]:
            counts = count(rows)
            writer.record_attempt(ApplyResult("new", "", ApplyStatus.APPLIED, quota_consumed=True))
            writer.finish_run(run_id, {**NATIVE, "applied": 1})
            return counts

        with monkeypatch.context() as patch:
            patch.setattr(funnel, "confirmed_counts_from_rows", count_while_worker_finishes)
            before = funnel.read_funnel(path, DAY)
        after = funnel.read_funnel(path, DAY)

    for result, confirmed, finished in ((before, 0, False), (after, 1, True)):
        assert result is not None and result["confirmed"] == confirmed
        live = next(b["live"] for b in result["boards"] if b["board"] == "naukri")
        assert live is not None and (live["applied"], live["finished"]) == (confirmed, finished)


def test_missing_corrupt_and_unreadable_receipts_are_unknown(path: Path) -> None:
    assert funnel.read_funnel(path, DAY) is None
    assert not path.exists()
    path.write_bytes(b"not a database")
    assert funnel.read_funnel(path, DAY) is None
    path.unlink()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE applications (at TEXT, job_id TEXT)")
    assert funnel.read_funnel(path, DAY) is None


def test_receipts_only_legacy_db_is_not_migrated(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE applications (at TEXT, job_id TEXT, status TEXT, detail TEXT)")
        db.execute("INSERT INTO applications VALUES (?, 'old', ?, NULL)", (START.isoformat(), ApplyStatus.APPLIED))
    original = path.read_bytes()

    result = funnel.read_funnel(path, DAY)

    assert result is not None and result["confirmed"] == 1
    assert all(b["practice"] is None and b["live"] is None for b in result["boards"])
    assert path.read_bytes() == original
