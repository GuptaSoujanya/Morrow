"""The optional stages follow the user's real .env, so a test would plan whatever that file turns on.

STARTUP_JOBS, GMAIL_APP_PASSWORD and OUTREACH add the startup bot, the reply reader and outreach;
each test starts with them off, and a test that wants one turns it on itself.
"""

import pytest


@pytest.fixture(autouse=True)
def _optional_stages_off(monkeypatch, tmp_path):
    from pipeline import run

    monkeypatch.setenv("MORROW_USER_DIR", str(tmp_path / "user"))
    monkeypatch.setattr(run, "_startup_jobs_on", lambda env: False)
    monkeypatch.setattr(run, "_replies_on", lambda env: False)
    monkeypatch.setattr(run, "_outreach_on", lambda env: False)
    yield
