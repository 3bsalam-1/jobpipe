import re
from io import BytesIO

import pytest
from pypdf import PdfReader

from jobpipe.email_draft import build_email, cover_letter_paragraphs
from jobpipe.profile import load_profile
from jobpipe.render import render_cv
from jobpipe.schemas import JobPost, JobRole
from jobpipe.tailor import matched_skills, tailored_line

NAME = "Sam Example"
RAG_POST = "We need an AI Engineer: Python, FastAPI, RAG pipelines with embeddings, LangChain, Docker, Azure, n8n and LangGraph."
CV_POST = "Computer vision engineer: YOLOv8, OpenCV, OCR, ONNX deployment, PyTorch."


def _text(pdf):
    return "\n".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)


def test_only_skills_in_the_profile_are_matched_and_none_are_invented():
    found = matched_skills(load_profile(), RAG_POST)
    assert {"Python", "FastAPI", "RAG", "LangChain", "Docker"} <= set(found)
    assert not {"n8n", "LangGraph", "Azure"} & set(found)


@pytest.mark.parametrize("text,skill", [
    ("experience with sklearn", "scikit-learn"), ("Retrieval-Augmented Generation", "RAG"),
    ("HuggingFace models", "Hugging Face Transformers"), ("Torch and PyTorch", "PyTorch"),
    ("text recognition (OCR)", "OCR pipelines"), ("object detection models", "object detection"),
])
def test_common_spellings_match(text, skill):
    assert skill in matched_skills(load_profile(), text)


@pytest.mark.parametrize("text", ["good storage and leverage", "a large garage", "paragraph of text"])
def test_a_skill_is_never_matched_inside_another_word(text):
    assert "RAG" not in matched_skills(load_profile(), text)


def test_the_tailored_line_names_matched_skills_in_plain_words():
    line = tailored_line(load_profile(), RAG_POST)
    assert line.startswith("Your post mentions ") and line.endswith("I have worked with these in my own projects.")
    assert "RAG" in line and "Python" not in line          # generic skills are not worth a line


def test_the_tailored_line_names_at_most_four_skills_and_is_empty_without_a_match():
    p = load_profile()
    many = "FastAPI Docker RAG LangChain PyTorch OpenCV YOLOv8 OCR ONNX"
    assert len(re.split(r",| and ", tailored_line(p, many).split("mentions ")[1].split(". ")[0])) <= 4
    assert tailored_line(p, "We sell shoes.") == "" and tailored_line(p, "") == ""


def test_the_email_gets_the_line_after_the_intro_and_stays_unchanged_without_a_post():
    p = load_profile()
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=1)
    job = JobPost(is_job=True, roles=[role], apply_email="a@b.co")
    plain = build_email(p, job, role).body
    tailored = build_email(p, job, role, post_text=RAG_POST).body
    assert build_email(p, job, role, post_text="").body == plain
    assert "Your post mentions" in tailored and "Your post mentions" not in plain
    assert tailored.index(p.email_text.intro["ai_engineer"]) < tailored.index("Your post mentions") < tailored.index("My work experience:")


def test_the_cover_letter_gets_the_line_too():
    p = load_profile()
    role = JobRole(title="AI Instructor", category="ai_instructor", min_years=1)
    job = JobPost(is_job=True, roles=[role], apply_email="a@b.co")
    assert any(x.startswith("Your post mentions") for x in cover_letter_paragraphs(p, job, role, post_text="Teach RAG and LangChain"))


def test_two_different_posts_give_two_different_cvs_on_one_page():
    p = load_profile()
    a, b = render_cv(p, "ai_engineer", post_text=RAG_POST), render_cv(p, "ai_engineer", post_text=CV_POST)
    assert len(PdfReader(BytesIO(a)).pages) == 1 and len(PdfReader(BytesIO(b)).pages) == 1
    assert _text(a) != _text(b)


def test_the_cv_lists_the_project_and_skills_the_post_asks_for_first():
    p = load_profile()
    text = _text(render_cv(p, "ai_engineer", post_text=CV_POST))
    assert text.index("Defect Detector") < text.index("Museum Guide API") if "Museum Guide API" in text else "Defect Detector" in text
    assert re.search(r"Backend & Delivery:\s*ONNX", text) and re.search(r"Machine Learning & Vision:\s*(PyTorch|OpenCV|YOLOv8)", text)


def test_a_cv_without_a_post_is_exactly_the_old_one():
    p = load_profile()
    assert _text(render_cv(p, "ai_engineer")) == _text(render_cv(p, "ai_engineer", post_text=""))


@pytest.mark.parametrize("rule,expected", [
    ("mentioning AI Engineer in the subject line", f"AI Engineer – {NAME}"),
    ("Please put 'Junior Data Scientist' in the subject line", f"Junior Data Scientist – {NAME}"),
    ("write the job title in the email subject", f"AI Engineer – {NAME}"),
    ("send your CV with the subject line", f"AI Engineer – {NAME}"),
    ("AI Engineer – Your Name", f"AI Engineer – {NAME}"),
])
def test_a_subject_instruction_never_becomes_the_subject(rule, expected):
    p = load_profile()
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=1)
    job = JobPost(is_job=True, apply_email="a@b.co", subject_rule=rule, roles=[role])
    assert build_email(p, job, role).subject == expected
