import json
from pathlib import Path

import pytest

from jobpipe.extract import ExtractionError, extract_job, normalize_email
from jobpipe.llm import LLMError

POSTS = Path(__file__).parent / "fixtures" / "posts"


class FakeLLM:
    def __init__(self, data=None, error=None):
        self.data, self.error = data, error

    def complete_json(self, system, user):
        if self.error:
            raise self.error
        return self.data


def _role(title, cat, lo=None, hi=None):
    return {"title": title, "category": cat, "min_years": lo, "max_years": hi}


def _job(**kw):
    base = dict(is_job=True, roles=[], location=None, remote=False, apply_email=None,
                subject_rule=None, requested_attachments=[], language="en")
    base.update(kw)
    return base


def test_normalize_email_brackets_and_case():
    assert normalize_email("[Asha.Rao@Remote-Group.example]") == "asha.rao@remote-group.example"


def test_normalize_email_trailing_dot_in_sentence():
    assert normalize_email("send to a@b.com.") == "a@b.com"


def test_normalize_email_first_of_two():
    assert normalize_email("x@one.com or y@two.com") == "x@one.com"


def test_normalize_email_none():
    assert normalize_email(None) is None


def test_multi_role_post_keeps_single_ai_role():
    roles = [_role("Full-Stack TypeScript Developer", "other", 2, 3), _role("DevOps / Cloud Engineer", "other", 2, 3),
             _role("QA Automation Engineer", "other", 2, 3), _role("Python / AI Engineer – SampleAI", "ai_engineer", 2, 3),
             _role("Application Security Engineer", "other", 2, 3)]
    text = (POSTS / "multi_role.txt").read_text(encoding="utf8")
    job = extract_job(text, FakeLLM(_job(roles=roles, remote=False, apply_email="N.Hassan@solutions.example")))
    assert [r.category for r in job.roles].count("ai_engineer") == 1
    assert job.apply_email == "n.hassan@solutions.example"


def test_subject_rule_preserved():
    text = (POSTS / "remote_with_subject.txt").read_text(encoding="utf8")
    job = extract_job(text, FakeLLM(_job(roles=[_role("AI Engineer", "ai_engineer", 2, 5)], remote=True,
                                         apply_email="[asha.rao@remote-group.example]",
                                         subject_rule="AI Engineer – Your Name")))
    assert "AI Engineer – Your Name" in job.subject_rule
    assert job.remote is True


def test_arabic_apply_line_post():
    text = (POSTS / "several_fields_arabic_apply.txt").read_text(encoding="utf8")
    job = extract_job(text, FakeLLM(_job(roles=[_role("AI Automation", "ai_engineer", 2, None)],
                                         location="Maadi, Cairo", language="mixed",
                                         apply_email="mona.saad@training-center.example")))
    assert job.apply_email == "mona.saad@training-center.example"


def test_non_job_post():
    job = extract_job("Thanks everyone", FakeLLM(_job(is_job=False)))
    assert job.is_job is False and job.roles == []


def test_invalid_schema_raises_extraction_error():
    with pytest.raises(ExtractionError):
        extract_job("x", FakeLLM({"is_job": "banana"}))


def test_llm_error_raises_extraction_error():
    with pytest.raises(ExtractionError):
        extract_job("x", FakeLLM(error=LLMError("both down")))


def test_null_language_defaults_to_en():
    job = extract_job("hello there, anyone free for lunch today? " * 3,
                      FakeLLM(_job(is_job=False, language=None)))
    assert job.language == "en"


@pytest.mark.parametrize("title,text,expected", [
    ("مدرس/مدرسة لغة إنجليزية للأطفال", "مطلوب مدرسين لغة إنجليزية للأطفال online phonics grammar Zoom", "other"),
    ("English Language Teacher (Children)", "Teach English phonics and grammar to kids on Zoom", "other"),
    ("Math Instructor", "We need a math instructor for high school", "other"),
    ("AI Instructor", "x", "ai_instructor"),
    ("Python Trainer", "x", "ai_instructor"),
    ("مدرس ذكاء اصطناعي", "x", "ai_instructor"),
    ("Instructor", "We teach Machine Learning and Python to students", "ai_instructor"),
    ("مدرس", "دورة في الذكاء الاصطناعي وبايثون", "ai_instructor"),
    ("Instructor", "We teach English to kids", "other"),
])
def test_an_instructor_label_needs_an_ai_topic_in_the_title_or_the_post(title, text, expected):
    job = extract_job(text, FakeLLM(_job(roles=[_role(title, "ai_instructor")])))
    assert job.roles[0].category == expected


def test_other_categories_are_left_alone_by_the_instructor_check():
    job = extract_job("x", FakeLLM(_job(roles=[_role("AI Engineer", "ai_engineer"), _role("Cook", "other")])))
    assert [r.category for r in job.roles] == ["ai_engineer", "other"]
