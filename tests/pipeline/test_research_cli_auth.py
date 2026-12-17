from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import IO

import pytest

from common import ai_cli
from common.memory import FAILED, Memory
from pipeline import briefing, learning, run


NOT_LOGGED_IN = "Not logged in · Please run /login"
SpawnOption = bool | int | str | IO[str] | dict[str, str] | None


@pytest.fixture(autouse=True)
def installed_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_cli.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(ai_cli, "shutdown_event", None)


@pytest.mark.parametrize('saved_cli', ['claude', 'both', 'kiro'])
def test_replayed_research_fails_safely_without_launching_legacy_providers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, saved_cli: str,
) -> None:
    launches: list[str] = []

    def spawn(argv: list[str], **_: SpawnOption) -> SimpleNamespace:
        launches.append(argv[0])
        return SimpleNamespace(returncode=1, communicate=lambda timeout: ('', 'private prompt echo'))

    monkeypatch.setattr(ai_cli.subprocess, "Popen", spawn)
    monkeypatch.setattr(run, "_replies_on", lambda env: "")
    monkeypatch.setattr(run, "_outreach_on", lambda env: False)
    monkeypatch.setattr(run, "write_index", lambda memory: None)
    monkeypatch.setattr(run, "check_day", lambda memory, stages: None)
    resume = tmp_path / "resume.txt"
    resume.write_text("Built a Python service.", encoding="utf-8")
    monkeypatch.setenv("RESUME_PATH", str(resume))
    monkeypatch.setattr(learning, "write_today", partial(learning.write_today, root=tmp_path / "study"))
    monkeypatch.setattr(learning, "fill_resume_learning", partial(
        learning.fill_resume_learning, root=tmp_path / "resume-notes", resume_path=resume,
    ))
    monkeypatch.setattr(briefing, "context", lambda day: "Synthetic study topics")
    monkeypatch.setattr(briefing, "run_agent", partial(briefing.run_agent, root=tmp_path / "briefing"))
    args = run.parse_args([
        "continue", "--cli", saved_cli, "--only", "learn", "--only", "brief", "--only", "research:resume",
    ])
    args.today = args.date
    memory = Memory(tmp_path / "memory")
    stages = run.selected(run.build_stages(args, []), args.only, args.skip)

    assert run.run_day(args, stages, memory) == run.EXIT_FAILED
    assert launches == ['codex'] * len(stages)
    for stage in stages:
        status = memory.stage(stage.name)
        assert status["status"] == FAILED
        assert 'Codex' in status['last_error']['message']
        assert 'private prompt echo' not in status['last_error']['message']


@pytest.mark.parametrize(("code", "stdout", "stderr"), [
    (0, NOT_LOGGED_IN, ""),
    (1, "", "Startup notice\n\x1b[31mError: Login expired · Please run /login\x1b[0m\n"),
    (1, NOT_LOGGED_IN, "Unrelated warning"),
])
def test_claude_cli_returns_a_typed_sign_in_error(
    monkeypatch: pytest.MonkeyPatch, code: int, stdout: str, stderr: str,
) -> None:
    monkeypatch.setattr(ai_cli.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(
        returncode=code, communicate=lambda timeout: (stdout, stderr),
    ))
    with pytest.raises(ai_cli.ClaudeSignInError, match="claude auth login"):
        ai_cli.ask("Research prompt", cli="claude")


def test_claude_sign_in_failure_is_local_to_one_team_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    signed_in = False

    def spawn(argv: list[str], **_: SpawnOption) -> SimpleNamespace:
        if argv[0] == "kiro-cli":
            return SimpleNamespace(returncode=0, communicate=lambda timeout: ("Kiro draft", ""))
        if signed_in:
            return SimpleNamespace(returncode=0, communicate=lambda timeout: ("Claude draft", ""))
        return SimpleNamespace(returncode=1, communicate=lambda timeout: ("", NOT_LOGGED_IN))

    monkeypatch.setattr(ai_cli.subprocess, "Popen", spawn)
    team = learning.researchers("both")
    with pytest.raises(ai_cli.ClaudeSignInError):
        team["claude"]("Study prompt")
    assert team["kiro"]("Briefing prompt") == "Kiro draft"

    signed_in = True
    with pytest.raises(ai_cli.ClaudeSignInError):
        team["claude"]("Later prompt from the same run")
    assert ai_cli.ask("Standalone prompt", cli="claude", web=False) == "Claude draft"
    assert learning.researchers("claude")["claude"]("Next run") == "Claude draft"


def test_claude_research_stays_concurrent_after_an_ordinary_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    ask = learning.researchers("claude")["claude"]
    monkeypatch.setattr(ai_cli.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(
        returncode=1, communicate=lambda timeout: ("", "Could not reach the service"),
    ))
    with pytest.raises(ai_cli.AIError, match="Could not reach the service"):
        ask("Earlier request")

    gate = Barrier(2, timeout=5)
    draft = f"# Troubleshooting\n\n{NOT_LOGGED_IN}\n\nThis is an example."

    def communicate(timeout: float) -> tuple[str, str]:
        gate.wait()
        return draft, ""

    monkeypatch.setattr(ai_cli.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(
        returncode=0, communicate=communicate,
    ))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(ask, prompt) for prompt in ("Briefing A", "Briefing B")]
        assert [future.result(timeout=10) for future in futures] == [draft, draft]
