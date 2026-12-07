"""scripts/google_login.py opens a detached Chrome on the bot's profile, never a profile in use."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("google_login", ROOT / "scripts" / "google_login.py")
google_login = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(google_login)


@pytest.fixture
def launched(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("BROWSER_PROFILE_DIR", str(tmp_path / "naukri"))
    monkeypatch.setattr(google_login.connections, "chrome_binary", lambda: "/opt/chrome")
    monkeypatch.setattr(google_login.os_compat, "popen_detached", calls.append)
    monkeypatch.chdir(tmp_path)
    return calls


def test_chrome_opens_detached_on_the_bot_profile_with_the_extra_tabs(tmp_path, launched):
    assert google_login.main(["https://jobs.example.com/"]) == 0
    profile = tmp_path / "naukri" / "chrome"
    assert launched == [["/opt/chrome", f"--user-data-dir={profile}", "--use-mock-keychain",
                         "--password-store=basic", "--no-first-run", "--no-default-browser-check",
                         "https://accounts.google.com/", "https://jobs.example.com/"]]
    assert profile.is_dir()


def test_a_profile_in_use_or_a_missing_chrome_opens_nothing(tmp_path, launched, monkeypatch, capsys):
    monkeypatch.setattr(google_login.connections, "profile_locked", lambda base: base == tmp_path / "naukri")
    assert google_login.main([]) == 1
    assert "in use" in capsys.readouterr().err
    monkeypatch.setattr(google_login.connections, "profile_locked", lambda base: False)
    monkeypatch.setattr(google_login.connections, "chrome_binary", lambda: "")
    assert google_login.main([]) == 1
    assert launched == []
