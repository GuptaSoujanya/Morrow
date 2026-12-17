from pathlib import Path
from unittest.mock import Mock

import pytest

from pipeline import lanes


def test_local_worker_inherits_daily_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "worker.py").write_text(
        'import os, sys\nsys.exit(0 if os.getenv("MORROW_DAILY_CODEX") == "1" else 1)\n'
    )
    assert lanes.run_isolated("board", ["worker"], {}) == 0


@pytest.mark.parametrize("daily", [False, True])
def test_compose_forwards_only_daily_policy_when_active(daily: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    if daily:
        monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    popen = Mock(return_value=Mock(stdout=(), wait=lambda: 0))
    monkeypatch.setattr(lanes.subprocess, "Popen", popen)

    assert lanes.run_isolated("hirist", ["worker"], {"LLM_API_KEY": "synthetic"}, container=True) == 0
    argv = popen.call_args.args[0]
    options = argv[argv.index("run") + 1:argv.index("hirist")]
    assert [options[i + 1] for i, flag in enumerate(options) if flag == "-e"] == (
        ["MORROW_DAILY_CODEX=1"] if daily else []
    )
