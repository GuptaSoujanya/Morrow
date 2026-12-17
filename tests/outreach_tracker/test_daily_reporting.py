import importlib
import os
from pathlib import Path

import pytest

from pipeline.daily_reporting import refresh_tracker


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "refresh"])
def test_refresh_uses_selected_env_without_leaking_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool,
) -> None:
    if not dry_run:
        pytest.importorskip("openpyxl")
    with monkeypatch.context() as imports:
        imports.setenv("PYTHON_DOTENV_DISABLED", "1")
        importlib.import_module("common.paths")
    from common.ledger import Ledger

    db = tmp_path / "selected.db"
    with Ledger(str(db)):
        pass
    reports = tmp_path / "selected-reports"
    env_file = tmp_path / "tracker.env"
    env_file.write_text(f'DB_PATH="{db}"\nREPORT_DIR="{reports}"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MORROW_USER_DIR", str(tmp_path / "fallback-user"))
    for key in ("DB_PATH", "REPORT_DIR", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.delenv(key, raising=False)

    assert refresh_tracker(str(env_file), dry_run=dry_run) == 0

    expected = [] if dry_run else [reports / "application-tracker.xlsx"]
    assert list(tmp_path.rglob("*.xlsx")) == expected
    assert "DB_PATH" not in os.environ
    assert "REPORT_DIR" not in os.environ
