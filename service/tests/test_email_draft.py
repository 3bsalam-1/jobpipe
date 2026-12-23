import re

import pytest

from jobpipe.email_draft import build_email, cover_letter_paragraphs, greeting_name, needs_cover_letter
from jobpipe.profile import load_profile
from jobpipe.schemas import JobPost, JobRole

NAME = "Sam Example"
CATEGORIES = ["ai_engineer", "cv_engineer", "ai_instructor"]
TITLES = {"ai_engineer": "AI Engineer", "cv_engineer": "Computer Vision Engineer", "ai_instructor": "AI Instructor"}

# Words that make an email read like AI marketing copy. None may appear.
AI_SLOP = ["passionate", "leverage", "cutting-edge", "cutting edge", "thrilled", "delve", "seamless", "robust",
           "innovative", "dynamic", "synergy", "testament", "spearhead", "game-changer", "unlock", "empower",
           "excited", "eager", "dedicated", "results-driven", "proven track record", "state-of-the-art", "tailored"]


class FakeLLM:
    def __init__(self, paragraph):
        self.paragraph = paragraph

    def complete_json(self, system, user):
        return {"paragraph": self.paragraph}


def _job(rule=None, attachments=(), category="ai_engineer", title="AI Engineer", company=None, contact=None,
         to="hr@x.com"):
    role = JobRole(title=title, category=category, min_years=2)
    return JobPost(is_job=True, roles=[role], apply_email=to, subject_rule=rule, company=company,
                   contact_name=contact, requested_attachments=list(attachments)), role


def _body(**kw):
    job, role = _job(**kw)
    return build_email(load_profile(), job, role).body


def test_subject_rule_filled():
    job, role = _job(rule="AI Engineer – Your Name")
    d = build_email(load_profile(), job, role)
    assert d.subject == f"AI Engineer – {NAME}" and d.to == "hr@x.com"


def test_default_subject():
    job, role = _job()
    assert build_email(load_profile(), job, role).subject == f"AI Engineer – {NAME}"


def test_body_follows_the_requested_structure():
    body = _body(company="Acme International", contact="Nora", title="AI Engineer")
    assert body.startswith("Dear Nora,\n\nI hope you are doing well.\n\n")
    assert "I am writing to apply for the AI Engineer position at Acme International." in body
    assert "studied Physics at Example University" in body
    assert "My work experience:" in body and "\n- " in body and "HabitSync" not in body      # real work, not the study project
    assert "I have attached my CV for your review." in body
    assert "Thank you for your time. I look forward to hearing from you." in body
    sig = body.split("Best regards,\n", 1)[1]
    assert sig.splitlines() == [NAME, "AI Engineer", "Email: sam@example.com", "Phone: +20 100 000 0000",
                                "LinkedIn: linkedin.com/in/sam-example", "GitHub: github.com/sam-example",
                                "Location: Cairo, Egypt"]


def test_company_is_optional():
    assert "I am writing to apply for the AI Engineer position." in _body()


def test_cover_letter_is_mentioned_only_when_attached():
    assert "my CV and a cover letter" in _body(attachments=["CV", "Cover Letter"])
    assert "cover letter" not in _body().lower()


@pytest.mark.parametrize("category", CATEGORIES)
def test_each_category_has_its_own_headline_and_no_removed_project(category):
    body = _body(category=category, title=TITLES[category])
    assert body.split("Best regards,\n")[1].splitlines()[1] == TITLES[category]
    assert "legacy studio" not in body.lower() and "Cairo, Egypt" in body


def test_cv_engineer_email_features_the_vision_project():
    body = _body(category="cv_engineer", title="Computer Vision Engineer")
    assert "Defect Detector" in body and "HabitSync" not in body


@pytest.mark.parametrize("category", CATEGORIES)
def test_email_reads_like_a_person_wrote_it_at_b1_level(category):
    body = _body(category=category, title=TITLES[category], company="Acme")
    lower = body.lower()
    assert not [w for w in AI_SLOP if w in lower]
    assert "—" not in body                                    # no em dashes
    prose = body.split("Best regards,")[0]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", prose) if len(s.split()) > 1]
    lengths = [len(s.split()) for s in sentences]
    assert max(lengths) <= 28, max(sentences, key=lambda s: len(s.split()))
    assert sum(lengths) / len(lengths) <= 16


@pytest.mark.parametrize("email,expected", [
    ("hana.omar@software-house.example", "Dear Hana,"),
    ("layla_sample@x.com", "Dear Layla,"),
    ("n.hassan@solutions.example", "Dear Hiring Team,"),      # single initial is not a name
    ("norasample@acme-intl.example", "Dear Hiring Team,"),          # cannot split a joined name safely
    ("hr.team@x.com", "Dear Hiring Team,"),
    ("careers@x.com", "Dear Hiring Team,"),
])
def test_greeting_from_email_address(email, expected):
    assert greeting_name(email, None) == expected


def test_contact_name_from_the_post_wins_over_the_address():
    assert greeting_name("hr@x.com", "nora example") == "Dear Nora,"
    assert greeting_name("hr@x.com", "   ") == "Dear Hiring Team,"


def test_needs_cover_letter():
    job, role = _job(attachments=["CV", "Cover Letter"])
    assert needs_cover_letter(job, role)
    job2, role2 = _job()
    assert not needs_cover_letter(job2, role2)
    inst = JobRole(title="AI Instructor", category="ai_instructor")
    assert needs_cover_letter(job2, inst)


# --- cover letter: same human, B1 voice; the project is used only when it helps ---

def _letter(min_years=2, category="ai_engineer", title="AI Engineer", company=None, contact=None):
    role = JobRole(title=title, category=category, min_years=min_years)
    job = JobPost(is_job=True, roles=[role], apply_email="hr@x.com", company=company, contact_name=contact)
    return cover_letter_paragraphs(load_profile(), job, role)


def test_cover_letter_has_greeting_opening_and_closing():
    paras = _letter(company="Acme International", contact="Nora")
    assert paras[0] == "Dear Nora,"
    assert paras[1] == "I am writing to apply for the AI Engineer position at Acme International."
    assert paras[-1].endswith("Thank you for your time.")
    assert not any("relocate" in p.lower() for p in paras)


def test_cover_letter_does_not_force_the_project_for_experienced_roles():
    assert not any("HabitSync" in p for p in _letter(min_years=3))


def test_cover_letter_mentions_the_study_project_only_for_an_internship_or_fresh_graduate_post():
    role = JobRole(title="AI Intern", category="ai_engineer", min_years=0)
    job = JobPost(is_job=True, roles=[role], apply_email="hr@x.com")
    paras = cover_letter_paragraphs(load_profile(), job, role, "Internship for fresh graduates")
    assert sum("HabitSync" in p for p in paras) == 1 and not any("HabitSync" in p for p in _letter(min_years=0))


def test_cover_letter_without_a_stated_experience_level_skips_the_project():
    assert not any("HabitSync" in p for p in _letter(min_years=None))


@pytest.mark.parametrize("category", CATEGORIES)
def test_cover_letter_reads_like_a_person_wrote_it_at_b1_level(category):
    text = "\n".join(_letter(min_years=0, category=category, title=TITLES[category], company="Acme"))
    assert not [w for w in AI_SLOP if w in text.lower()] and "—" not in text
    lengths = [len(s.split()) for s in re.split(r"(?<=[.!?])\s+|\n+", text) if len(s.split()) > 1]
    assert max(lengths) <= 28 and sum(lengths) / len(lengths) <= 16


@pytest.mark.parametrize("contact,expected", [
    ("HR Team", "Dear Hiring Team,"), ("Hiring Manager", "Dear Hiring Team,"), ("Recruitment Team", "Dear Hiring Team,"),
    ("N/A", "Dear Hiring Team,"), ("Dr. Heba", "Dear Heba,"), ("Mr Sami", "Dear Sami,"), ("Heba,", "Dear Heba,"),
    ("Eng. Sara Ali", "Dear Sara,"),
])
def test_a_contact_name_that_is_not_a_person_falls_back_to_the_team(contact, expected):
    assert greeting_name(None, contact) == expected


@pytest.mark.parametrize("mail", ["human.resources@x.com", "join.us@x.com", "people.ops@x.com", "engineering.jobs@x.com", "sales.hr@x.com",
                                  "data.science@x.com", "mail.sami@x.com", "recruit.team@x.com", "noreply.x@x.com", "hr@x.com"])
def test_a_role_mailbox_is_never_greeted_by_its_first_word(mail):
    assert greeting_name(mail, None) == "Dear Hiring Team,"


def test_a_first_dot_last_mailbox_still_gives_a_first_name():
    assert greeting_name("mona.sample@x.com", None) == "Dear Mona,"


@pytest.mark.parametrize("rule,expected", [
    ("AI Engineer – [Your Name]", "AI Engineer – Sam Example"), ("<Your Name> - CV", "Sam Example - CV"),
    ("[Full Name]", "Sam Example"), ("Applicant name | CV", "Sam Example | CV"),
    ("Application for [Position] - Candidate name", "Application for AI Engineer - Sam Example"),
    ("   ", "AI Engineer – Sam Example"),
])
def test_subject_rules_fill_name_and_position_placeholders(rule, expected):
    profile = load_profile()
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=1)
    job = JobPost(is_job=True, apply_email="a@b.co", subject_rule=rule, roles=[role])
    assert build_email(profile, job, role).subject == expected


def test_a_company_ending_in_a_period_or_a_placeholder_reads_cleanly():
    profile = load_profile()
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=1)
    body = lambda company: build_email(profile, JobPost(is_job=True, apply_email="a@b.co", company=company, roles=[role]), role).body  # noqa: E731
    assert "position at Acme Inc." in body("Acme Inc.") and "Inc.." not in body("Acme Inc.")
    for placeholder in ("Confidential", "Not specified", "N/A"):
        assert " at " + placeholder not in body(placeholder), placeholder


@pytest.mark.parametrize("ask", ["Cover Letter", "cover-letter", "covering letter", "Motivation letter", "a cover letter (PDF)"])
def test_cover_letter_requests_are_recognised_in_common_wordings(ask):
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=1)
    assert needs_cover_letter(JobPost(is_job=True, requested_attachments=["cv", ask], roles=[role]), role)


def test_emails_and_letters_never_name_a_hidden_place_or_use_em_dashes():
    profile = load_profile()
    for cat in CATEGORIES:
        role = JobRole(title=TITLES[cat], category=cat, min_years=0)
        job = JobPost(is_job=True, apply_email="a@b.co", company="Acme", roles=[role])
        text = build_email(profile, job, role).body + "\n".join(cover_letter_paragraphs(profile, job, role))
        assert "Springfield" not in text and "—" not in text, cat


def test_signature_uses_the_job_title_only_when_it_is_a_safe_ai_title():
    p = load_profile()
    job = JobPost(is_job=True, company="Acme Data", apply_email="a@b.com", contact_name="Arun")
    ds = build_email(p, job, JobRole(title="Data Scientist", category="ai_engineer"))
    assert "Best regards,\nSam Example\nData Scientist\n" in ds.body
    sr = build_email(p, job, JobRole(title="Senior AI Engineer", category="ai_engineer"))
    assert "Best regards,\nSam Example\nAI Engineer\n" in sr.body


def test_the_graduation_project_sentence_appears_only_when_that_project_is_in_the_email():
    from jobpipe.writer import Custom
    p = load_profile()
    for e in p.experience:      # without plain work lines the email uses the general sentence
        for b in e.bullets:
            b.email = ""
    job = JobPost(is_job=True, company="Acme Data", apply_email="a@b.com", contact_name="Arun")
    role = JobRole(title="AI Engineer", category="ai_engineer")
    default = build_email(p, job, role, post_text="Internship")
    assert "Graduation Project" in default.body and p.email_text.other_experience["ai_engineer"] in default.body
    for chosen in ("", "Defect Detector"):
        custom = Custom(summary="s", pitch="I built RAG pipelines with LangChain and ship FastAPI services with Docker.",
                        bullet_texts=[], project_names=[], skills=[], email_project=chosen)
        body = build_email(p, job, role, custom=custom).body
        assert "graduation" not in body.lower() and "HabitSync" not in body
        assert "I maintain small open-source tools" in body


def test_a_subject_rule_cannot_inject_mail_headers():
    from jobpipe.schemas import JobPost
    job = JobPost(is_job=True, apply_email="hr@x.example", subject_rule="AI Engineer\r\nBcc: spy@evil.example")
    role = JobRole(title="AI Engineer", category="ai_engineer")
    draft = build_email(load_profile(), job, role)
    assert "\r" not in draft.subject and "\n" not in draft.subject


def test_a_draft_refuses_line_breaks_in_the_address_and_flattens_the_subject():
    import pytest
    from pydantic import ValidationError
    from jobpipe.email_draft import EmailDraft
    assert EmailDraft(to="a@b.example", subject="Hi\r\nBcc: x@y.example", body="b").subject == "Hi Bcc: x@y.example"
    for bad in ("a@b.example\nbcc: x@y.example", "a@b.example, c@d.example", "a@b.example;c@d.example", "a b@c.example"):
        with pytest.raises(ValidationError):
            EmailDraft(to=bad, subject="s", body="b")
