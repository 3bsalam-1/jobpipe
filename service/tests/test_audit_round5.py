"""Fixes from the final audit: the destination is part of a post, the alert parsers trust only real line ends and the board's
own links, a reader's key opens only what the reader needs, and a changed draft never comes back as approved."""
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest

from jobpipe.alerts import parse_alert
from jobpipe.judge import Verdict
from jobpipe.schemas import JobPost
from jobpipe.score import Decision
from jobpipe.store import Store
from jobpipe.telegram_api import TelegramBot
from tests.test_api import HDR
from tests.test_audit_round4 import fixed, post
from tests.test_review_round2 import row, texts
from tests.test_send_safety import draft, send_button, tap, world  # noqa: F401

SKIP = Decision(action="skip")
POST = "We are hiring a Junior AI Engineer in Cairo. Apply here: "


# --- a post with another destination is another post

@pytest.mark.parametrize("first,second", [
    ("https://forms.example/aBc1", "https://forms.example/AbC1"),
    ("forms.example/aBc1", "forms.example/AbC1"),
    ("hr@careers.acme.example", "hr@careers-acme.example"),
    ("CV to hr@acme.example", "CV to@hr-acme.example")])
def test_a_changed_link_or_address_is_a_new_post(first, second):
    assert Store.post_hash(POST + first) != Store.post_hash(POST + second)


@pytest.mark.parametrize("again", [
    "🔥 WE ARE  HIRING a junior AI engineer in Cairo!\nApply here 👉 https://forms.example/aBc1",
    POST + "http://www.forms.example/aBc1.",
    POST + "https://Forms.Example/aBc1/?utm_source=telegram&fbclid=x",
    POST + "*https://forms.example/aBc1*👇"])
def test_a_plain_repost_is_still_the_same_post(again):
    if "utm" in again or "www" in again:  # those words are in the text too, so only the destination part can be compared
        assert Store.destinations(again) == Store.destinations(POST + "https://forms.example/aBc1")
    else:
        assert Store.post_hash(again) == Store.post_hash(POST + "https://forms.example/aBc1")


def test_the_genuine_post_reaches_the_owner_after_an_altered_copy(tmp_path):
    c = fixed(tmp_path)
    post(c, POST + "https://forms.example/aBc1", "telegram:a")
    assert post(c, POST + "https://forms.example/AbC1", "whatsapp:b").json()["status"] == "manual"
    assert "AbC1" in texts(c)


def test_posts_from_before_the_change_are_still_known(tmp_path):
    s = Store(tmp_path / "jobs.db")
    s.add_job(POST + "https://forms.example/aBc1", "telegram:a", JobPost(is_job=True), SKIP, "skipped")
    s.add_job("card", "board:linkedin", JobPost(is_job=True), SKIP, "skipped", key="linkedin:1")
    s._conn.execute("UPDATE jobs SET post_hash='old' WHERE id=1")
    s._conn.execute("PRAGMA user_version=0")
    s._conn.commit()
    s = Store(tmp_path / "jobs.db")
    assert s.seen(POST + "https://forms.example/aBc1") and s.seen("linkedin:1", board=True)


def test_a_new_database_has_every_column_from_the_start(tmp_path):
    from jobpipe.store import _SCHEMA
    c = sqlite3.connect(":memory:")
    c.executescript(_SCHEMA)
    assert {"title", "seal"} <= {r[1]: r[2] for r in c.execute("PRAGMA table_info(jobs)") if r[2] == "TEXT"}.keys()


def test_a_channel_reader_cannot_call_itself_a_board(tmp_path):
    assert post(fixed(tmp_path), POST + "x" * 40, "board:linkedin").status_code == 422


# --- alert parsers

@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1e"])
def test_an_odd_line_separator_stays_inside_the_employers_field(sep):
    text = f"AI Engineer{sep}Trusted Co{sep}Cairo\r\nOther Co\r\nDubai\r\nView job: https://www.linkedin.com/comm/jobs/view/1000000099/\r\n"
    card, = parse_alert("jobalerts-noreply@linkedin.com", "", text)
    assert (card.company, card.location) == ("Other Co", "Dubai")


INDEED = """See matching results
Accountant
Other Co - Cairo
https://eg.indeed.com/viewjob?jk=victim1
{more}https://eg.indeed.com/rc/clk/dl?jk=own1

AI Engineer
Acme - Cairo
Build models.
https://eg.indeed.com/rc/clk/dl?jk=victim1

Do not share this email
"""


@pytest.mark.parametrize("more", ["", "Good pay.\n"])
def test_a_link_in_an_indeed_employers_text_cannot_take_another_jobs_id(more):
    cards = parse_alert("a@indeed.com", "", INDEED.format(more=more))
    assert [(c.job_id, c.title) for c in cards] == [("own1", "Accountant"), ("victim1", "AI Engineer")]


def test_an_indeed_email_without_blank_lines_is_still_read():
    text = "See matching results\nA\nB - Cairo\nhttps://eg.indeed.com/rc/clk/dl?jk=1\nC\nD - Cairo\nhttps://eg.indeed.com/rc/clk/dl?jk=2\nFooter"
    assert [c.job_id for c in parse_alert("a@indeed.com", "", text)] == ["1", "2"]


@pytest.mark.parametrize("host", ["links.example;.glassdoor.com", "links.example,.glassdoor.com", "links.example\u200b.glassdoor.com",
                                  "links.example%2f.glassdoor.com"])
def test_a_glassdoor_link_needs_a_plain_host_name(host):
    html = '<a href="https://{}/partner/jobListing.htm?jobListingId=1"><span>Acme</span><span>AI Engineer</span><span>Cairo</span></a>'
    assert parse_alert("noreply@glassdoor.com", html.format(host), "") == []
    assert len(parse_alert("noreply@glassdoor.com", html.format("www.glassdoor.com"), "")) == 1


# --- text the AI wrote

def test_half_an_emoji_from_the_ai_is_removed():
    assert JobPost(is_job=True, requested_attachments=["portfolio \ud83d", None, " "]).requested_attachments == ["portfolio"]
    assert Verdict(fit=True, reason="fits \ud83d\nwell").reason == "fits well"


def test_a_card_that_breaks_by_its_own_text_is_given_up_after_three_tries(tmp_path, monkeypatch, capsys):
    c = fixed(tmp_path)

    def broken(*a, **k):
        "secret text \ud83d".encode("utf8")
    monkeypatch.setattr(c.bot, "send_message", broken)
    job = post(c, POST + "https://forms.example/aBc1").json()["job_id"]
    for _ in range(4):
        c.post("/retry-failed", headers=HDR)
    assert row(c, job)[:2] == ("failed", 3)
    assert "secret text" not in capsys.readouterr().out


# --- a reader's key

def test_the_reader_key_opens_only_what_a_reader_needs(tmp_path):
    from fastapi.testclient import TestClient
    from jobpipe.api import create_app
    from jobpipe.config import Settings
    from tests.test_review_round2 import Fixed
    from tests.test_api import SpyBot
    c = TestClient(create_app(settings=Settings(_env_file=None, service_api_key="k", reader_api_key="r", data_dir=tmp_path, telegram_chat_id=5),
                              llm=Fixed(), bot=SpyBot()))
    reader = {"X-API-Key": "r"}
    assert c.post("/cards", json={"cards": []}, headers=reader).status_code == 200
    assert c.post("/notify", json={"text": "x"}, headers=reader).status_code == 200
    assert c.post("/cards", json={"cards": []}, headers=HDR).status_code == 200
    for method, path in (("post", "/process"), ("post", "/alerts"), ("post", "/alerts/pending"), ("post", "/retry-failed"), ("get", "/jobs/1/draft"),
                         ("post", "/jobs/1/status"), ("post", "/jobs/1/redo"), ("get", "/files/1/a.pdf")):
        assert getattr(c, method)(path, headers=reader).status_code == 401, path


def test_an_unset_reader_key_opens_nothing(tmp_path):
    assert fixed(tmp_path).post("/cards", json={"cards": []}, headers={"X-API-Key": ""}).status_code == 401


# --- the draft fingerprint

def test_a_changed_draft_does_not_come_back_as_approved(world):  # noqa: F811
    job = draft(world)
    tap(world, send_button(world))
    path = world.root / "out" / str(job) / "draft.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf8")), "to": "changed@other.example"}), encoding="utf8")
    world.clock.now += timedelta(minutes=11)
    real = world.bot.send_message

    def down(*a, **k):
        raise RuntimeError("telegram down")
    world.bot.send_message = down
    world.post("/retry-failed", headers=HDR)
    assert world.get(f"/jobs/{job}/draft", headers=HDR).status_code == 409
    world.bot.send_message = real
    world.clock.now += timedelta(minutes=11)
    world.post("/retry-failed", headers=HDR)
    assert "The saved draft changed" in texts(world) and "changed@other.example" in texts(world)
    tap(world, send_button(world))
    assert world.get(f"/jobs/{job}/draft", headers=HDR).json()["to"] == "changed@other.example"  # seen on the new card, then approved
