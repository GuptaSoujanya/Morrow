from pathlib import Path
from typing import Optional

import pytest

from common import answer_learning, answers
from common.ledger import Ledger
from common.llm import LLMClient
from common.models import Answer, AnswerMode, Profile, Settings


QUESTION = "How many years of experience do you have in Python?"


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> answers.AnswerEngine:
    monkeypatch.setattr(answers, "_UNANSWERED_FILE", str(tmp_path / "review.md"))
    monkeypatch.setattr(answers, "_seen_unanswered", set())
    monkeypatch.setattr(answers, "_unanswered_loaded", False)
    monkeypatch.setattr(answers, "_book", None)
    monkeypatch.setattr(answers.llm, "resolve_answer", lambda *a, **kw: pytest.fail("tenure sent to model"))
    settings = Settings(data_dir=str(tmp_path), native_board_only=True,
                        default_skill_experience_years=8, skill_years_from_total=True)
    profile = Profile(total_experience_years=8, skills=["Python", "Kafka"],
                      resume_text="Worked with Kafka from 2020 to 2024.",
                      skill_years={"Python": 2.9, "Node.js": 1.25, "C++": 0, "AWS Bedrock": 3})
    return answers.AnswerEngine(Ledger(":memory:"), LLMClient(), profile, settings)


@pytest.mark.parametrize("question,field_type,options,expected", [
    (QUESTION, "text", None, "2.9"),
    ("Python experience (in years)", "number", None, "2.9"),
    ("How many years have you worked with NodeJS?", "number", None, "1.25"),
    ("Total experience in C++", "text", None, "0"),
    ("Years of experience with Python", "select", ["Under 2 years", "2–3 years", "3+ years"], "2–3 years"),
    ("Years of experience with Python", "radio", ["2.9 years", "3 years"], "2.9 years"),
    ("Do you have at least 2.9 years of experience with Python?", "radio", ["YES", "NO"], "YES"),
    ("Do you have more than 2.9 years of experience with Python?", "radio", ["YES", "NO"], "NO"),
    ("Do you have 3+ years of experience with Python?", "text", None, "No"),
])
def test_resolves_from_exact_skill_facts(
    engine: answers.AnswerEngine, question: str, field_type: str,
    options: Optional[list[str]], expected: str,
) -> None:
    result = engine.resolve(question, options, field_type)
    assert result.answer is not None
    assert result.answer.text == expected
    assert result.answer.source == "profile"


@pytest.mark.parametrize("question,options", [
    ("Total experience in Kafka", None),
    ("How many years of experience in AWS?", None),
    ("How many years of experience in Python and Node.js?", None),
    ("How many years of production experience in Python?", None),
    ("Relevant experience (in years)", None),
    ("Do you have 2–4 years of experience with Python?", ["Yes", "No"]),
    ("Do you have at least three years of experience with Python?", ["Yes", "No"]),
    ("Do you have at least 1 year of experience with Kafka?", ["Yes", "No"]),
    (QUESTION, ["2", "3"]),
    (QUESTION, ["2–4 years", "2.5+ years"]),
    (QUESTION, ["2.9", "2.9 years"]),
    (QUESTION, ["2.9 months", "4 years"]),
    (QUESTION, ["2.9 LPA", "4 years"]),
    (QUESTION, []),
])
def test_holds_unsupported_or_ambiguous_experience(
    engine: answers.AnswerEngine, question: str, options: Optional[list[str]],
) -> None:
    assert engine.resolve(question, options).abstained


def test_exact_manual_override_reloads_without_rounding(engine: answers.AnswerEngine) -> None:
    sheet = Path(engine.book.path)
    sheet.write_text(f"Q: {QUESTION}\nA: 1.5 years\n", encoding="utf-8")
    manual = engine.resolve(QUESTION, field_type="number")
    assert manual.answer is not None and manual.answer.text == "1.5"
    assert engine.resolve(QUESTION, ["1", "2"]).abstained

    sheet.write_text(f"Q: {QUESTION}\nA: 0 years\n", encoding="utf-8")
    edited = engine.resolve(QUESTION, field_type="number")
    assert edited.answer is not None and edited.answer.text == "0"


def test_changes_and_removal_of_profile_fact_take_effect(engine: answers.AnswerEngine) -> None:
    original = engine.resolve(QUESTION)
    assert original.answer is not None and original.answer.text == "2.9"

    engine.profile.skill_years["Python"] = 1.5
    updated = engine.resolve(QUESTION)
    assert updated.answer is not None and updated.answer.text == "1.5"

    del engine.profile.skill_years["Python"]
    assert engine.resolve(QUESTION).abstained


def test_cached_and_learned_answers_are_not_evidence(engine: answers.AnswerEngine) -> None:
    question = "Years of experience with Kafka?"
    engine._refresh_fingerprint()
    fingerprint = engine.profile_fingerprint
    engine.ledger.save_answer(question, Answer("7"), "text", answer_learning.model_fingerprint(fingerprint),
                              facts_fingerprint=fingerprint)
    assert engine.book.save_learned(question, "6", "Fixture", source="judgement")

    assert engine.resolve(question).abstained


def test_fuzzy_and_punctuation_collisions_are_not_manual_evidence(engine: answers.AnswerEngine) -> None:
    sheet = Path(engine.book.path)
    sheet.write_text("Q: How long have you used Python?\nA: 6\n\n"
                     "Q: Years of experience with Node JS?\nA: 7\n", encoding="utf-8")

    result = engine.resolve(QUESTION)
    assert result.answer is not None and result.answer.text == "2.9"
    result = engine.resolve("Years of experience with Node-JS?")
    assert result.abstained


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), -1, True])
def test_invalid_numeric_values_are_not_facts(engine: answers.AnswerEngine, amount: float) -> None:
    engine.profile.skill_years["Python"] = amount

    assert engine.resolve(QUESTION).abstained


def test_disagreeing_alias_facts_are_held(engine: answers.AnswerEngine) -> None:
    engine.profile.skill_years["NodeJS"] = 4

    assert engine.resolve("Years of experience using Node.js?").abstained


def test_propose_mode_still_holds_verified_answers(engine: answers.AnswerEngine) -> None:
    engine.settings.answer_mode = AnswerMode.PROPOSE

    assert engine.resolve(QUESTION).reason == "propose_mode"


def test_standalone_uses_verified_facts_without_disabling_configured_fallback(
    engine: answers.AnswerEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine.settings.native_board_only = False
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)

    stated = engine.resolve("How many years have you worked with NodeJS?", field_type="number")
    fallback = engine.resolve("How many years of experience with Kafka?")

    assert stated.answer is not None and stated.answer.text == "1.25"
    assert fallback.answer is not None and fallback.answer.text == "8"


def test_daily_environment_holds_unknown_tenure_in_all_channels(
    engine: answers.AnswerEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine.settings.native_board_only = False
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    monkeypatch.setattr(answers.llm, "resolve_selection", lambda *a, **kw: pytest.fail("tenure sent to model"))
    question = "How many years of experience with Kafka?"

    assert engine.resolve(question).abstained
    assert engine.resolve_many(question, ["0", "8"])[0] is None
    assert engine.correct(question, "8", "Enter a whole number") is None


@pytest.mark.parametrize("question,text", [
    ("How long have you lived in Pune?", "Since June 2023"),
    ("Describe your experience with Python", "I maintain data validation tools."),
    ("Tell us about your experience with Python", "I maintain data validation tools."),
])
def test_daily_unrelated_questions_can_still_reuse_a_learned_answer(
    engine: answers.AnswerEngine, question: str, text: str,
) -> None:
    engine._refresh_fingerprint()
    assert engine.book.save_learned(question, text, "Fixture", source="llm")

    result = engine.resolve(question)

    assert result.answer is not None and result.answer.text == text


@pytest.mark.parametrize("question", [
    "How many years of total experience do you have?",
    "Overall experience (in years)",
])
def test_daily_total_experience_still_uses_its_own_fact(engine: answers.AnswerEngine, question: str) -> None:
    result = engine.resolve(question, field_type="number")

    assert result.answer is not None
    assert (result.answer.text, result.answer.grounded_in) == ("8", "total_experience_years")
