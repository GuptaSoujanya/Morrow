"""scripts/run_job.py starts a scheduled job the way the macOS launchd wrappers do."""
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("run_job", ROOT / "scripts" / "run_job.py")
run_job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_job)


def test_a_scheduled_run_opens_a_real_window_and_appends_to_its_log(tmp_path, monkeypatch):
    started = []

    def run(argv, **kwargs):
        started.append((argv, kwargs["env"], kwargs["cwd"]))
        kwargs["stdout"].write(b"ran\n")
        return type("Done", (), {"returncode": 3})()

    monkeypatch.setattr(run_job, "ROOT", tmp_path)
    monkeypatch.setattr(run_job.subprocess, "run", run)
    monkeypatch.setenv("HEADLESS", "true")
    monkeypatch.setenv("MAX_START_DELAY_SECONDS", "5")
    assert run_job.main(["profile"]) == 3
    assert run_job.main(["linkedin"]) == 3
    (argv, env, cwd), (linkedin, _, _) = started
    assert argv == [sys.executable, "-m", "naukri_bot.update_profile", "--if-due"] and cwd == tmp_path
    assert linkedin[2] == "linkedin_bot"
    assert env["HEADLESS"] == env["BACKGROUND"] == "false" and env["MAX_START_DELAY_SECONDS"] == "5"
    assert (tmp_path / "user" / "logs" / "profile_update.log").read_bytes() == b"ran\n"
    assert run_job.main(["other"]) == 2
