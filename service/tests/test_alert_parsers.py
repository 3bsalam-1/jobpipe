from pathlib import Path

from jobpipe.alerts import JobCard, parse_alert, source_for_sender

FIX = Path(__file__).parent / "fixtures" / "alerts"


def read(name):
    return (FIX / name).read_text(encoding="utf8")


def test_sender_maps_to_source():
    assert source_for_sender("Glassdoor Jobs <noreply@glassdoor.com>") == "glassdoor"
    assert source_for_sender("donotreply@jobalert.indeed.com") == "indeed"
    assert source_for_sender("LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>") == "linkedin"
    assert source_for_sender("someone@example.com") is None


def test_glassdoor_digest_yields_twelve_cards_with_stable_ids():
    cards = parse_alert("noreply@glassdoor.com", html=read("glassdoor.html"), text="")
    assert len(cards) == 12 and len({c.job_id for c in cards}) == 12
    first = cards[0]
    assert (first.source, first.company, first.title, first.location) == ("glassdoor", "Delta Data", "AI & Data Engineer", "Cairo")
    assert first.job_id.isdigit() and "jobListingId=" in first.url


def test_glassdoor_card_without_a_rating_still_parses():
    yara = next(c for c in parse_alert("noreply@glassdoor.com", html=read("glassdoor.html"), text="") if c.company == "Yara Labs" and "Biomedical" in c.title)
    assert yara.title == "Biomedical Signal Processing Engineer" and yara.location == "Cairo"


def test_indeed_card_has_title_company_location_snippet_and_job_key():
    cards = parse_alert("donotreply@jobalert.indeed.com", html="", text=read("indeed.txt"))
    assert len(cards) == 1
    c = cards[0]
    assert (c.source, c.title, c.company, c.location) == ("indeed", "Biomedical Signal Processing Engineer", "Yara Labs", "Cairo")
    assert c.job_id == "abcdef0123456789" and "rc/clk" in c.url
    assert "check models on sensor data" in c.snippet.lower()


def test_linkedin_digest_yields_every_job_with_clean_canonical_links():
    cards = parse_alert("jobalerts-noreply@linkedin.com", html="", text=read("linkedin.txt"))
    assert [c.title for c in cards][:3] == ["AI/ML Engineer (SaaS)", "AI Engineer | German Speaker", "Senior AI Engineer – Azure AI Foundry & Copilot"]
    first = cards[0]
    assert (first.company, first.location, first.job_id) == ("Northwind Analytics", "Cairo", "1000000015")
    assert first.url == "https://www.linkedin.com/jobs/view/1000000015/"
    assert all(c.source == "linkedin" for c in cards)


def test_unknown_sender_or_empty_email_gives_no_cards():
    assert parse_alert("x@example.com", html="<p>hi</p>", text="hi") == []
    assert parse_alert("noreply@glassdoor.com", html="<p>no jobs</p>", text="") == []
    assert isinstance(JobCard, type)
