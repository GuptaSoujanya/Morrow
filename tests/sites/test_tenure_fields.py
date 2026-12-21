from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

from common import answers
from common.ledger import Ledger
from common.llm import LLMClient
from common.models import Profile, Settings
from sites_bot import external as ext


QUESTION = "Years of experience with Kafka?"


class Control:
    value = ""

    def get_attribute(self, name: str) -> str:
        assert name == "value"
        return self.value

    def fill(self, value: str) -> bool:
        self.value = value
        return True


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> answers.AnswerEngine:
    monkeypatch.setattr(answers, "_UNANSWERED_FILE", str(tmp_path / "review.md"))
    monkeypatch.setattr(answers, "_seen_unanswered", set())
    monkeypatch.setattr(answers, "_unanswered_loaded", False)
    monkeypatch.setattr(answers, "_book", None)
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    monkeypatch.setattr(answers.llm, "resolve_answer", lambda *a, **kw: pytest.fail("asked the model for tenure"))
    monkeypatch.setattr(ext, "set_text", lambda driver, element, value: element.fill(value))
    monkeypatch.setattr(ext, "combobox_options", lambda driver, element: ["0", "7"])
    monkeypatch.setattr(ext, "pick_from_combobox", lambda driver, element, value, typed: element.fill(value))
    profile = Profile(skills=["Kafka"], total_experience_years=7, resume_text="Used Kafka at Example Co.")
    settings = Settings(data_dir=str(tmp_path), native_board_only=True,
                        default_skill_experience_years=7, skill_years_from_total=True)
    return answers.AnswerEngine(Ledger(":memory:"), LLMClient(), profile, settings)


def _tempting_writer(question: str) -> Optional[str]:
    pytest.fail(f"called the prose writer for {question!r}")


@pytest.mark.parametrize("kind,label,learned", [
    ("textarea", QUESTION, True),
    ("textarea", QUESTION, False),
    ("number", "Experience", True),
])
def test_required_strict_field_stays_missing_without_verified_evidence(
    engine: answers.AnswerEngine, kind: str, label: str, learned: bool,
) -> None:
    if learned:
        engine._refresh_fingerprint()
        assert engine.book.save_learned(label, "7", "Fixture", source="llm")
    control = Control()
    field = ext.Field(control, kind, label, required=True)

    outcome = ext.fill_form(None, [field], engine.profile, engine, None, _tempting_writer)

    assert outcome.missing == [label]
    assert not outcome.complete
    assert control.value == ""


@pytest.mark.parametrize("role", ["", "combobox"])
def test_optional_strict_field_stays_blank_when_site_insists(engine: answers.AnswerEngine, role: str) -> None:
    engine._refresh_fingerprint()
    assert engine.book.save_learned(QUESTION, "7", "Fixture", source="llm")
    control = Control()
    field = ext.Field(control, "text", QUESTION, required=False, role=role)
    driver = SimpleNamespace(current_url="https://example.invalid/apply")

    first = ext.fill_form(driver, [field], engine.profile, engine, None, _tempting_writer)
    retry = ext.fill_form(driver, [field], engine.profile, engine, None, _tempting_writer, insist=True)

    assert first.skipped == [QUESTION]
    assert retry.missing == [QUESTION]
    assert not retry.complete
    assert control.value == ""


@pytest.mark.parametrize("source,expected", [("profile", "1.5"), ("manual", "2"), ("standalone", "7")])
def test_tenure_field_accepts_the_answer_allowed_by_its_policy(
    engine: answers.AnswerEngine, source: str, expected: str,
) -> None:
    if source != "standalone":
        engine.profile.skill_years["Kafka"] = 1.5
    if source == "manual":
        Path(engine.book.path).write_text(f"Q: {QUESTION}\nA: 2\n", encoding="utf-8")
    if source == "standalone":
        engine.settings.native_board_only = False
    control = Control()

    outcome = ext.fill_form(None, [ext.Field(control, "textarea", QUESTION, required=True)],
                            engine.profile, engine, None, _tempting_writer)

    assert outcome.filled == [QUESTION]
    assert control.value == expected
