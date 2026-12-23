import pytest

from jobpipe.alerts import JobCard, classify_card
from jobpipe.score import score_job


def card(title, location="Cairo", snippet="", company="Acme"):
    return JobCard("linkedin", "1", title, company, location, "https://x/1", snippet)


@pytest.mark.parametrize("title,category", [
    ("AI Engineer", "ai_engineer"), ("AI/ML Engineer (SaaS)", "ai_engineer"), ("Machine Learning Engineer", "ai_engineer"),
    ("Generative AI Engineer", "ai_engineer"), ("Junior Data Scientist", "ai_engineer"), ("AI Engineer Intern - On Site", "ai_engineer"),
    ("Computer Vision Engineer", "cv_engineer"), ("Vision Engineer (YOLO, OpenCV)", "cv_engineer"),
    ("AI Instructor", "ai_instructor"), ("Machine Learning Trainer", "ai_instructor"), ("Embedded Systems & AI Instructor", "ai_instructor"),
    ("Python Instructor", "other"), ("Programming Trainer", "other"), ("Data analysis Instructor", "other"),
    ("Full Stack Developer (AI & E-commerce Platforms)", "other"), ("Full-Stack AI Developer", "other"), ("Frontend Developer (AI tools)", "other"),
    ("Full Stack Machine Learning Engineer", "ai_engineer"), ("AI Developer", "ai_engineer"),
    ("AI Engineer | German Speaker", "other"), ("AI Engineer (French speaking)", "other"),
    ("Senior AI Sales Executive", "other"), ("AI Content Creator", "other"), ("Graphic Designer (AI visuals)", "other"),
    ("AIML QA/Test Engineer", "other"), ("English Language Instructor", "other"), ("Accountant", "other"),
])
def test_title_decides_the_role_category(title, category):
    assert classify_card(card(title)).roles[0].category == category


def test_years_are_read_from_the_description_as_the_lowest_number():
    assert classify_card(card("AI Engineer", snippet="Requires 3-5 years of experience")).roles[0].min_years == 3
    assert classify_card(card("AI Engineer", snippet="5+ years of experience in ML")).roles[0].min_years == 5
    assert classify_card(card("AI Engineer", snippet="Minimum 2 years experience")).roles[0].min_years == 2
    assert classify_card(card("AI Engineer", snippet="Fresh graduates welcome")).roles[0].min_years is None
    assert classify_card(card("AI Engineer", snippet="Python 3.12 and 10 projects")).roles[0].min_years is None


def test_remote_location_and_email_come_from_the_card():
    job = classify_card(card("AI Engineer", location="Remote", snippet="Send your CV to hr@acme.com"))
    assert job.remote is True and job.apply_email == "hr@acme.com" and job.company == "Acme"
    assert classify_card(card("AI Engineer", location="Cairo, Egypt")).remote is False


def test_scoring_works_end_to_end_on_a_classified_card():
    assert score_job(classify_card(card("AI Engineer"))).action == "skip"  # no email: a manual-apply match
    assert score_job(classify_card(card("AI Engineer"))).role is not None
    assert score_job(classify_card(card("Senior AI Engineer"))).role is None
    assert score_job(classify_card(card("AI Engineer", location="Riyadh, Saudi Arabia"))).role is None
    assert score_job(classify_card(card("AI Engineer", snippet="6 years of experience"))).role is None


def test_a_required_foreign_language_rules_the_job_out():
    assert classify_card(card("AI Engineer", snippet="Fluent German is required for this role")).roles[0].category == "other"
    assert classify_card(card("AI Engineer", snippet="Native-level French speaker needed")).roles[0].category == "other"
    assert classify_card(card("AI Engineer", snippet="German is a plus")).roles[0].category == "ai_engineer"
    assert classify_card(card("AI Engineer", snippet="Fluent Arabic and English required")).roles[0].category == "ai_engineer"


def test_a_required_non_python_stack_rules_the_job_out():
    net = "Strong hands-on experience in C# and ASP.NET Core. SQL Server. 3+ years of professional software development."
    assert classify_card(card("AI Engineer", snippet=net)).roles[0].category == "other"
    assert classify_card(card("AI Engineer", snippet="Java SE, JDBC and Spring Boot experience required")).roles[0].category == "other"
    assert classify_card(card("AI Engineer", snippet="Python, PyTorch. C# is a plus")).roles[0].category == "ai_engineer"
    assert classify_card(card("AI Engineer", snippet="Basic Python, Laravel, APIs or AI knowledge")).roles[0].category == "ai_engineer"


def test_an_unpaid_role_is_ruled_out():
    unpaid = "12-week part-time remote internship. This is an unpaid internship. Comfortable in Python."
    assert classify_card(card("Machine Learning Intern", snippet=unpaid)).roles[0].category == "other"
    assert classify_card(card("AI Engineer Intern", snippet="Paid / Educational Internship. Basic Python.")).roles[0].category == "ai_engineer"
    assert classify_card(card("AI Engineer", snippet="Salary is unpaid-leave friendly; competitive pay")).roles[0].category == "ai_engineer"


ML_TEXT = ("Hands-on machine learning on time-series data, from features to validation. Deep learning with PyTorch or TensorFlow. " * 3)


def test_a_plain_title_with_a_machine_learning_description_is_worth_a_second_look():
    from jobpipe.alerts import rescue_candidate
    assert rescue_candidate(card("Biomedical Signal Processing Engineer", snippet=ML_TEXT))
    assert not rescue_candidate(card("Biomedical Signal Processing Engineer", snippet="machine learning"))  # no real description
    assert not rescue_candidate(card("Biomedical Signal Processing Engineer", snippet="Cooking and baking. " * 30))
    assert not rescue_candidate(card("AI Sales Executive", snippet=ML_TEXT))  # a sales title is never the role
    assert not rescue_candidate(card("Data Engineer", snippet=ML_TEXT + " Fluent German is required."))
    assert not rescue_candidate(card("Data Engineer", snippet=ML_TEXT + " This is an unpaid internship."))


@pytest.mark.parametrize("snippet,years", [
    ("Established 15 years ago. AI Engineer, 1-2 years of experience", 1),
    ("Candidates aged 18-25 years old. Minimum 2 years experience", 2),
    ("1 year of Docker, 5 years of experience overall", 5),
    ("Within 1 year you will lead a team. Entry level, 0-1 years", 0),
    ("We pay 10 yearly bonuses. Fresh graduates welcome", None),
])
def test_years_ignore_company_age_and_take_the_highest_requirement(snippet, years):
    assert classify_card(card("AI Engineer", snippet=snippet)).roles[0].min_years == years


@pytest.mark.parametrize("snippet,remote", [
    ("Remote position, Python and PyTorch", True), ("Work from home", True),
    ("Computer vision for remote sensing imagery", False), ("This is not remote, on-site in the office", False),
])
def test_remote_is_read_with_its_context(snippet, remote):
    assert classify_card(card("AI Engineer", location="Cairo", snippet=snippet)).remote is remote


def test_relevance_gate_knows_the_vision_titles_the_classifier_accepts():
    from jobpipe.alerts import looks_relevant
    for title in ("Image Processing Engineer", "OpenCV Developer", "OCR Engineer", "Perception Engineer"):
        assert looks_relevant(card(title)), title


def test_rescue_skips_jobs_the_scorer_would_reject_anyway():
    from jobpipe.alerts import rescue_candidate
    assert rescue_candidate(card("Signal Processing Engineer", snippet=ML_TEXT))
    assert not rescue_candidate(card("Signal Processing Engineer", snippet=ML_TEXT + " Minimum 8 years of experience."))
    assert not rescue_candidate(card("Signal Processing Engineer", location="Dubai, UAE", snippet=ML_TEXT))
    assert rescue_candidate(card("Signal Processing Engineer", location="Dubai, UAE", snippet=ML_TEXT + " Fully remote."))


@pytest.mark.parametrize("title,category", [
    ("Computer Vision Engineer – Quality Inspection", "cv_engineer"),
    ("Computer Vision Engineer (Video Analytics)", "cv_engineer"),
    ("Machine Learning Engineer, Customer Support Automation", "ai_engineer"),
    ("Data Scientist - Financial Services", "ai_engineer"),
    ("AI Trainer", "ai_instructor"),
    ("AI Marketing Specialist", "other"),
    ("AI Content Writer", "other"),
    ("Machine Learning Sales Engineer", "other"),
    ("Customer Support Engineer (AI tools)", "other"),
    ("AI Quality Assurance Engineer", "other"),
])
def test_an_application_area_word_does_not_hide_a_core_ml_title(title, category):
    assert classify_card(card(title)).roles[0].category == category
