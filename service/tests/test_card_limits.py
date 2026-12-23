"""Alert emails and board pages are written by strangers: links must lead to the board and no field may be huge."""
import time

from jobpipe.alerts import JobCard, classify_card, parse_alert, source_for_sender
from jobpipe.approvals import TELEGRAM_LIMIT, manual_apply_text

INDEED = "See matching results on Indeed\nhttps://eg.indeed.com/x\n\nAI Engineer\nAcme - Cairo\n{url}\n"


def test_the_sender_is_the_part_after_the_last_at_sign():
    assert source_for_sender("jobs@linkedin.com@evil.example") is None
    assert source_for_sender("jobalerts-noreply@linkedin.com") == "linkedin"


def test_a_card_link_must_lead_to_the_board_itself():
    ok = parse_alert("a@indeed.com", "", INDEED.format(url="https://eg.indeed.com/viewjob?jk=abc"))
    assert [c.job_id for c in ok] == ["abc"]
    assert parse_alert("a@indeed.com", "", INDEED.format(url="https://evil.example/x.indeed.com/viewjob?jk=abc")) == []
    link = '<a href="https://{}/partner/jobListing.htm?jobListingId=7"><p>Acme</p><p>AI Engineer</p><p>Cairo</p></a>'
    assert len(parse_alert("a@glassdoor.com", link.format("www.glassdoor.com"), "")) == 1
    assert parse_alert("a@glassdoor.com", link.format("evil.example"), "") == []


def test_card_fields_are_one_line_and_bounded():
    c = JobCard("indeed", "1", "AI\nEngineer " + "x" * 5000, "A" * 5000, "C" * 5000, "https://eg.indeed.com/", "word  \n " * 9000)
    assert "\n" not in c.title and max(len(c.title), len(c.company), len(c.location)) <= 200 and len(c.snippet) <= 6000


def test_hostile_text_cannot_stall_the_rules():
    start = time.perf_counter()
    for text in ("1" + " " * 60_000 + "x", "a" * 60_000, "1 " * 30_000):
        classify_card(JobCard("indeed", "1", "AI Engineer", "Acme", "Cairo", "https://eg.indeed.com/", text))
    assert time.perf_counter() - start < 2


def test_a_manual_card_with_many_links_still_fits_in_one_message():
    text = " ".join(f"https://jobs.example/{i}/{'x' * 80}" for i in range(100))
    assert len(manual_apply_text("AI Engineer " * 100, "Acme", "Cairo", text)) <= TELEGRAM_LIMIT


def test_fields_read_from_a_post_are_one_line_and_bounded():
    from jobpipe.schemas import JobPost, JobRole
    job = JobPost(is_job=True, company="Acme" + " " * 4000 + "\nhidden " + "x" * 5000, location="Cairo\n" * 900,
                  subject_rule="s" * 5000, roles=[JobRole(title="AI\n Engineer" + "x" * 5000, category="ai_engineer")])
    assert job.company.startswith("Acme hidden") and "\n" not in job.location + job.roles[0].title
    assert max(len(job.company), len(job.location), len(job.subject_rule), len(job.roles[0].title)) <= 200
