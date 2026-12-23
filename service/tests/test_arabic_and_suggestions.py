"""Jobs that were lost: places written in Arabic, and LinkedIn's suggestion emails (jobs-noreply@)."""
import json
from pathlib import Path

import pytest

from jobpipe.alerts import parse_alert
from jobpipe.schemas import JobPost
from jobpipe.score import location_ok, score_job
from tests.test_api import HDR
from tests.test_audit_round4 import fixed
from tests.test_review_round2 import texts
from tests.test_score import job, role

SUGGEST = "jobs-noreply@linkedin.com"
LINK = "https://www.linkedin.com/comm/jobs/view/{}/?trackingId=x"
RULE = "\n\n---------------------------------------------------------\n\n"


@pytest.mark.parametrize("place", ["القاهرة", "القاهره", "مصر", "مصر الجديدة، القاهرة", "الجيزة", "الإسكندرية", "الاسكندرية", "بالقاهرة", "المعادي",
                                   "مدينة نصر", "التجمع الخامس", "السادس من أكتوبر", "الشيخ زايد", "القاهرة أو الرياض", "الْقَاهِرَة"])
def test_a_place_in_egypt_written_in_arabic_is_home(place):
    assert location_ok(JobPost(is_job=True, location=place))


@pytest.mark.parametrize("place", ["سوريا", "الرياض", "دبي", "السعودية", "مصراتة، ليبيا", "المنطقة الشرقية، السعودية", "شارع الشيخ زايد، دبي", "الإسكندرية، فرجينيا، الولايات المتحدة"])
def test_a_place_abroad_written_in_arabic_is_not_home(place):
    assert not location_ok(JobPost(is_job=True, location=place))


@pytest.mark.parametrize("title,ok", [("مهندس ذكاء اصطناعي", True), ("مهندس ذكاء اصطناعي مستوى أول", True), ("مهندس ذكاء اصطناعي أول", False),
                                      ("كبير مهندسي ذكاء اصطناعي", False), ("مدير الذكاء الاصطناعي", False)])
def test_a_senior_title_in_arabic_is_too_senior(title, ok):
    assert (score_job(job([role(title=title)], location="القاهرة")).action == "apply") is ok


def test_similar_jobs_email():
    text = (f"Jobs similar to AI Engineer at Example Co {LINK.format(9)}\n\nAI Engineer\nNorthwind\nCairo\nView job: {LINK.format(11)}{RULE}"
            f"ML Engineer\nFlarebyte\n6th of October\n\n4 company alumni\nApply with resume & profile\nView job: {LINK.format(12)}{RULE}"
            "See all jobs https://www.linkedin.com/comm/jobs/search-results/?x=1\n")
    assert [(c.job_id, c.title, c.company, c.location) for c in parse_alert(SUGGEST, "", text)] == [
        ("11", "AI Engineer", "Northwind", "Cairo"), ("12", "ML Engineer", "Flarebyte", "6th of October")]


def test_picked_for_you_and_expand_your_search_emails():
    head = "https://www.linkedin.com/comm/{}/?lipi=x"
    text = (f"Jobs that match your profile\n\nBased on your title and location. Update:\n{head.format('in/me/edit')}\n\n"
            f"AI & Data Engineer\nNorthwind\nCairo\nView job: {LINK.format(21)}{RULE}"
            f"View all jobs: {head.format('jobs/search-results')}\n\nComputer Vision jobs\n{head.format('jobs/search-results')}\n\n"
            f"Computer Vision Engineer\nFlarebyte\nEgypt\nView job: {LINK.format(22)}{RULE}")
    assert [(c.job_id, c.title, c.company) for c in parse_alert(SUGGEST, "", text)] == [
        ("21", "AI & Data Engineer", "Northwind"), ("22", "Computer Vision Engineer", "Flarebyte")]


APPLIED = (f"Your application was sent to Northwind\n\nAI Engineer\nNorthwind\nCairo\nView job: {LINK.format(31)}{RULE}"
           f"Applied on January 5, 2026\n\nView similar jobs\n\nML Engineer\nFlarebyte\nCairo\nView job: {LINK.format(32)}{RULE}")


def test_a_job_you_already_applied_to_does_not_come_back():
    assert parse_alert(SUGGEST, "", APPLIED) == []


@pytest.mark.parametrize("text", [APPLIED, "Your update from Northwind\n\n-----\nUnsubscribe", "-----\nThis email was intended for you"])
def test_linkedin_mail_without_a_job_list_raises_no_warning(tmp_path, text):
    c = fixed(tmp_path)
    for _ in range(4):
        assert c.post("/alerts", json={"sender": SUGGEST, "subject": "x", "text": text}, headers=HDR).status_code == 200
    assert "alert email" not in texts(c)


def test_a_suggestion_list_that_cannot_be_read_does_warn(tmp_path):
    c = fixed(tmp_path)
    for _ in range(2):
        c.post("/alerts", json={"sender": SUGGEST, "subject": "x", "text": "New layout\nView job: https://example.com/1"}, headers=HDR)
    assert "alert email" in texts(c)


def test_the_workflow_asks_gmail_for_both_linkedin_senders():
    flow = json.loads((Path(__file__).resolve().parents[2] / "n8n/workflows/alerts.json").read_text(encoding="utf8"))
    q = next(n for n in flow["nodes"] if n["name"] == "Recent alert emails")["parameters"]["filters"]["q"]
    assert "jobalerts-noreply@linkedin.com" in q and " jobs-noreply@linkedin.com" in q
