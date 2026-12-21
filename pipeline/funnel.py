import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Final, TypedDict

from pipeline.native_budget import DAILY_TARGET, confirmed_counts_from_rows, day_bounds


_COUNTS: Final = (
    "collected", "fresh", "ranked", "eligible", "attempted", "applied", "already_applied",
    "held_back", "not_ranked", "outside_preferred_locations", "too_old", "own_company",
    "below_score", "capped", "skipped_external", "external_manual", "skipped_abstained", "errors",
)
_FLAGS: Final = ("ranking_coverage_blocked", "login_required")
Snapshot = dict[str, int | bool]


class BoardFunnel(TypedDict):
    board: str
    confirmed: int
    live: Snapshot | None
    practice: Snapshot | None


class ApplicationFunnel(TypedDict):
    target: int
    confirmed: int
    boards: list[BoardFunnel]


def _read_workers(db: sqlite3.Connection, bounds: tuple[str, str], boards: dict[str, BoardFunnel]) -> None:
    columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
    if not {"id", "started_at", "finished_at", "summary_json"} <= columns:
        return
    rows = db.execute(
        "SELECT summary_json, finished_at IS NOT NULL FROM runs "
        "WHERE started_at >= ? AND started_at < ? AND summary_json IS NOT NULL ORDER BY id DESC", bounds,
    )
    for raw, finished in rows:
        try:
            summary = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(summary, dict) or summary.get("native_board_only") is not True:
            continue
        board, practice = summary.get("board"), summary.get("dry_run")
        if not isinstance(board, str) or board not in boards or type(practice) is not bool:
            continue
        entry = boards[board]
        mode = "practice" if practice else "live"
        if entry[mode] is not None:
            continue
        snapshot: Snapshot = {"finished": bool(finished)}
        if any(type(summary.get(key)) is not int or summary[key] < 0 for key in _COUNTS):
            continue
        if any(type(summary.get(key)) is not bool for key in _FLAGS):
            continue
        snapshot.update((key, summary[key]) for key in (*_COUNTS, *_FLAGS))
        if practice:
            snapshot.update(attempted=0, applied=0)
        entry[mode] = snapshot


def read_funnel(path: Path, day: date) -> ApplicationFunnel | None:
    """Read receipts and worker progress at one SQLite revision; None means receipts are unavailable."""
    try:
        start, end = day_bounds(day)
        bounds = (start.isoformat(), end.isoformat())
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            counts = confirmed_counts_from_rows(db.execute(
                "SELECT job_id, status, detail FROM applications WHERE at >= ? AND at < ?", bounds,
            ))
            boards: dict[str, BoardFunnel] = {
                key: {"board": key, "confirmed": count, "live": None, "practice": None}
                for key, count in counts.items()
            }
            _read_workers(db, bounds, boards)
    except (OSError, sqlite3.Error, OverflowError, ValueError):
        return None
    return {"target": DAILY_TARGET, "confirmed": sum(counts.values()), "boards": list(boards.values())}
