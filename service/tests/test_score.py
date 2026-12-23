import pytest

from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import score_job


def role(cat="ai_engineer", lo=None, title="AI Engineer"):
    return JobRole(title=title, category=cat, min_years=lo, max_years=None)


def job(roles, email="a@b.com", location="Cairo", remote=False, is_job=True):
    return JobPost(is_job=is_job, roles=roles, apply_email=email, location=location, remote=remote)


def test_apply_multi_role_picks_ai_role():
    j = job([role("other", 2, "QA"), role("ai_engineer", 2, "Python / AI Engineer"), role("other", 2, "DevOps")])
    d = score_job(j)
    assert d.action == "apply" and d.role.title == "Python / AI Engineer"


def test_skip_non_job():
    d = score_job(job([], is_job=False))
    assert d.action == "skip" and "not_a_job" in d.reasons


def test_skip_qa_only():
    d = score_job(job([role("other", 5, "QA")]))
    assert d.action == "skip" and "no_target_role" in d.reasons


def test_skip_5plus_years():
    d = score_job(job([role("ai_engineer", 5)]))
    assert d.action == "skip" and "experience_too_high" in d.reasons


def test_min_years_3_applies():
    assert score_job(job([role("ai_engineer", 3)])).action == "apply"


def test_min_years_none_applies():
    assert score_job(job([role("cv_engineer", None, "CV Engineer")])).action == "apply"


def test_skip_without_email():
    d = score_job(job([role()], email=None))
    assert d.action == "skip" and "no_apply_email" in d.reasons


def test_skip_abroad_onsite():
    d = score_job(job([role()], location="Riyadh", remote=False))
    assert d.action == "skip" and "location_not_egypt_or_remote" in d.reasons


def test_remote_abroad_applies():
    assert score_job(job([role()], location="Dubai", remote=True)).action == "apply"


def test_prefers_ai_engineer_over_instructor():
    d = score_job(job([role("ai_instructor", 0, "Instructor"), role("ai_engineer", 2, "AI Engineer")]))
    assert d.role.category == "ai_engineer"


def test_link_only_match_carries_its_role_when_email_is_the_only_problem():
    d = score_job(job([role("ai_engineer", 0, "AI Automation")], email=None, location=None, remote=True))
    assert d.action == "skip" and d.reasons == ["no_apply_email"]
    assert d.role is not None and d.role.title == "AI Automation"


def test_no_email_plus_another_problem_has_no_role():
    d = score_job(job([role("other", 1, "QA Engineer")], email=None, location=None, remote=True))
    assert d.action == "skip" and d.role is None


def test_senior_title_without_stated_years_is_too_senior():
    for title in ("Senior AI Engineer", "Lead Machine Learning Engineer", "Head of AI", "AI Engineering Manager", "Principal ML Engineer"):
        d = score_job(job([role("ai_engineer", None, title)]))
        assert d.action == "skip" and "experience_too_high" in d.reasons, title


def test_senior_word_does_not_block_a_role_with_stated_low_years_or_plain_titles():
    assert score_job(job([role("ai_engineer", 2, "Senior-level mentoring AI Engineer")])).action == "apply"
    assert score_job(job([role("ai_engineer", None, "AI Engineer")])).action == "apply"
    assert score_job(job([role("ai_engineer", None, "Seniority-agnostic AI Engineer")])).action == "apply"


@pytest.mark.parametrize("loc", ["Sheikh Zayed Road, Dubai", "Alexandria, VA, United States", "Dubai, UAE", "Riyadh, Saudi Arabia", "London, UK"])
def test_places_abroad_are_not_egypt_even_when_a_name_overlaps(loc):
    d = score_job(job([role()], location=loc))
    assert d.action == "skip" and "location_not_egypt_or_remote" in d.reasons


@pytest.mark.parametrize("loc", ["Dokki, Giza", "Dokki", "Hurghada", "10th of Ramadan City", "New Capital", "Sheikh Zayed, Giza", "Alexandria, Egypt",
                                 "Damietta", "Zamalek, Cairo", "Port Said"])
def test_egyptian_places_are_accepted(loc):
    assert score_job(job([role()], location=loc)).action == "apply"
