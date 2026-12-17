"""Read only the aggregate action plan from already-saved Diagnose reports."""

import json
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True, slots=True)
class SavedPlan:
    day: date
    today: tuple[str, ...]
    week: tuple[str, ...]
    code: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DiagnoseSummary:
    status: str
    plan: SavedPlan | None = None

    def rows(self) -> Iterator[tuple[str, str | date]]:
        yield "Diagnose summary", "Aggregate advice · maintained by the outreach tracker"
        yield "Report status", self.status
        yield "Applications sheet", (
            "Diagnose status is derived from each attempt’s ledger status. "
            "The saved plan is not matched to jobs and does not establish replies."
        )
        if self.plan is not None:
            yield "Report date", self.plan.day
            for label, actions in (("Today", self.plan.today), ("Week", self.plan.week), ("Code", self.plan.code)):
                for action in actions or ("No actions listed.",):
                    yield label, action


def _read_plan(path: Path, day: date) -> SavedPlan:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular diagnostics.json file")
    payload = json.loads(path.read_text(encoding="utf-8"))
    plan = payload.get("plan") if isinstance(payload, dict) else None
    if not isinstance(plan, dict):
        raise ValueError("Missing Diagnose plan")

    def actions(group: str) -> tuple[str, ...]:
        items = plan.get(group)
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ValueError(f"Expected a list of actions for {group}")
        return tuple(items)

    return SavedPlan(day, actions("today"), actions("week"), actions("code"))


def load_diagnose_summary(reports: Path, *, day: date | None = None) -> DiagnoseSummary:
    """Read one day's plan, or pick the latest valid plan by ISO folder date."""
    if day is not None:
        entries = [reports / day.isoformat()]
    else:
        try:
            entries = sorted(reports.iterdir(), reverse=True)
        except FileNotFoundError:
            entries = []
        except OSError:
            return DiagnoseSummary("Could not read the reports directory.")

    newest_error: date | None = None
    for folder in entries:
        try:
            folder_day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder_day.isoformat() != folder.name:
            continue
        try:
            if not stat.S_ISDIR(folder.lstat().st_mode):
                if day is not None:
                    return DiagnoseSummary(f"Unreadable or invalid report for {day}.")
                continue
            plan = _read_plan(folder / "diagnostics.json", folder_day)
        except FileNotFoundError:
            continue  # A normal daily report does not necessarily include Diagnose.
        except (OSError, ValueError, RecursionError):
            newest_error = newest_error or folder_day
            continue
        if day is not None:
            return DiagnoseSummary(f"Saved Diagnose report for {day}.", plan)
        if newest_error:
            return DiagnoseSummary(f"Unreadable or invalid report for {newest_error}; showing the latest valid plan.", plan)
        return DiagnoseSummary("Latest saved Diagnose report.", plan)

    if day is not None:
        if newest_error:
            return DiagnoseSummary(f"Unreadable or invalid report for {day}.")
        return DiagnoseSummary(f"No saved Diagnose report found for {day}.")
    if newest_error:
        return DiagnoseSummary(f"Unreadable or invalid report for {newest_error}; no valid saved plan found.")
    return DiagnoseSummary("No saved Diagnose report found.")
