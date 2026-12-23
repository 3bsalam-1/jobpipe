"""Emails lead with real work, not with the graduation project."""
import pytest

from jobpipe.email_draft import build_email, cover_letter_paragraphs
from jobpipe.profile import load_profile
from jobpipe.schemas import JobPost, JobRole
from jobpipe.writer import write_application
from tests.test_writer import POST, FakeLLM, _custom, _raw

P = load_profile()
BULLETS = [b for e in P.experience for b in e.bullets]


def body(post="AI Engineer in Cairo. RAG, LangChain and FastAPI.", custom=None, category="ai_engineer", title="AI Engineer", years=1):
    job = JobPost(is_job=True, apply_email="hr@acme.com", company="Acme")
    return build_email(P, job, JobRole(title=title, category=category, min_years=years), post_text=post, custom=custom).body


def test_the_email_describes_real_jobs_and_not_the_graduation_project():
    text = body()
    assert "My work experience:" in text and "AI Engineer, Acme AI (2025)" in text
    assert "HabitSync" not in text and "graduation" not in text.lower()
    assert 3 <= text.count("\n- ") <= 4


def test_the_points_follow_what_the_post_asks_for():
    assert "RAG pipelines with LangChain" in body("We need RAG, LangChain, Pinecone and Docker.")


def test_the_writers_picks_come_first_and_keep_their_job():
    picked = [BULLETS[2].text, BULLETS[7].text]
    text = body(custom=_custom().model_copy(update={"bullet_texts": picked, "email_project": ""}))
    assert text.index("AI Engineer, Acme AI (2025)") < text.index(BULLETS[2].email) and BULLETS[7].email in text


def test_an_engineering_email_never_shows_only_teaching():
    text = body(custom=_custom().model_copy(update={"bullet_texts": [BULLETS[0].text, BULLETS[1].text], "email_project": ""}))
    assert "AI Engineer, Acme AI (2025)" in text or "Freelance" in text


def test_an_instructor_email_starts_with_teaching():
    text = body("AI Instructor for Python and machine learning.", category="ai_instructor", title="AI Instructor")
    assert text.index("AI Instructor, Example Academy (now)") < text.index("\n- ")


def test_a_vision_email_keeps_its_own_project():
    assert "Defect Detector" in body("Computer vision, YOLO.", category="cv_engineer", title="Computer Vision Engineer")


@pytest.mark.parametrize("post,notes,offered", [
    (POST, "", False), (POST + " Internship for fresh graduates.", "", True), (POST, "Talk about HabitSync please", True)])
def test_the_study_project_is_offered_to_the_writer_only_when_it_fits(post, notes, offered):
    llm = FakeLLM(_raw(email_project="HabitSync"))
    custom = write_application(P, JobPost(is_job=True, company="Acmesoft"), JobRole(title="AI Engineer", category="ai_engineer"), post, llm, notes)
    projects = next(line for line in llm.users[0].splitlines() if line.startswith("EMAIL PROJECTS"))
    assert ("HabitSync" in projects) is offered and custom.email_project == ("HabitSync" if offered else "")


def test_the_cover_letter_talks_about_work_too():
    job = JobPost(is_job=True, apply_email="hr@acme.com")
    text = " ".join(cover_letter_paragraphs(P, job, JobRole(title="AI Engineer", category="ai_engineer", min_years=0), "RAG with LangChain"))
    assert "RAG pipelines with LangChain" in text and "HabitSync" not in text


def test_a_profile_without_plain_work_lines_keeps_the_old_email():
    bare = P.model_copy(deep=True)
    for e in bare.experience:
        for b in e.bullets:
            b.email = ""
    job = JobPost(is_job=True, apply_email="hr@acme.com")
    text = build_email(bare, job, JobRole(title="AI Engineer", category="ai_engineer")).body
    assert "My work experience" not in text and "I maintain small open-source tools" in text
