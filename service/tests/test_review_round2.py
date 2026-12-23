"""Second review round: the card shows enough to catch a mistake, and nothing is lost or blocked without a word."""
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from jobpipe.alerts import JobCard, classify_card
from jobpipe.approvals import manual_apply_text
from jobpipe.llm import LLMError
from jobpipe.schemas import JobPost
from jobpipe.score import Decision
from jobpipe.store import Store
from jobpipe.summary import build_summary
from tests.test_api import HDR, SpyBot, WriterLLM, post
from tests.test_send_safety import CHAT, Clock, Bot, draft, fetch, send_button, tap, world  # noqa: F401

SKIP = Decision(action="skip")


def texts(c):
    return "\n".join(x[1] for x in c.bot.calls if x[0] == "message")


def row(c, job_id):
    return c.store._conn.execute("SELECT status, attempts, send_attempted FROM jobs WHERE id=?", (job_id,)).fetchone()


# --- the right address, and a card that lets the owner check it

class Fixed(WriterLLM):
    """Extraction returns exactly what the test sets."""
    address, title, category, attachments = "", "Junior AI Engineer", "ai_engineer", []

    def complete_json(self, system, user):
        if "extract structured data" in system:
            return dict(is_job=True, location="Cairo", apply_email=self.address, requested_attachments=self.attachments,
                        roles=[dict(title=self.title, category=self.category)])
        return super().complete_json(system, user)


def fixed(tmp_path):
    from fastapi.testclient import TestClient
    from jobpipe.api import create_app
    from jobpipe.config import Settings
    llm, bot = Fixed(), SpyBot()
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    c = TestClient(create_app(settings=settings, llm=llm, bot=bot))

    def process(text):
        return c.post("/process", json={"text": text, "source": "whatsapp:Jobs"}, headers=HDR).json()
    process.client = c
    return process, llm, bot


@pytest.mark.parametrize("read_as,status", [("hr@acme.com.eg", "manual"), ("john.hr@acme.com", "manual"), ("john.hr@acme.com.eg", "draft")])
def test_part_of_an_address_in_the_post_is_not_that_address(tmp_path, read_as, status):
    process, llm, _ = fixed(tmp_path)
    llm.address = read_as
    assert process("Junior AI Engineer in Cairo. Send your CV to john.hr@acme.com.eg today.")["status"] == status


@pytest.mark.parametrize("snippet,expected", [
    ("Send your CV to jobs@acme.com", "jobs@acme.com"),
    ("Need help? accommodations@acme.com. Send your CV to jobs@acme.com", "jobs@acme.com"),
    ("For our privacy policy write to privacy@acme.com", None),
    ("Contact a@acme.com or b@acme.com", None)])
def test_a_board_card_is_drafted_only_to_an_address_that_is_clearly_the_one(snippet, expected):
    assert classify_card(JobCard("wuzzuf", "1", "AI Engineer", "Acme", "Cairo", "https://wuzzuf.net/jobs/p/1", snippet)).apply_email == expected


def test_the_draft_card_shows_where_the_job_came_from_and_the_post(world):
    draft(world)
    assert "From: t" in texts(world) and post("junior_ai").strip()[:60] in texts(world)


def test_the_board_link_comes_before_links_in_the_description():
    text = "AI Engineer\nApply at https://other.example/apply\nLink: https://wuzzuf.net/jobs/p/1"
    card = manual_apply_text("AI Engineer", None, None, text, link="https://wuzzuf.net/jobs/p/1")
    assert card.index("wuzzuf.net") < card.index("other.example")


def test_a_different_job_at_an_address_already_used_is_mentioned_not_dropped_silently(tmp_path):
    process, llm, bot = fixed(tmp_path)
    llm.address = "hr@acme.com"
    process("Junior AI Engineer in Cairo, hr@acme.com")
    bot.calls.clear()
    assert process("Junior AI Engineer in Cairo, hr@acme.com, posted again")["reasons"] == ["already_applied"]
    assert bot.calls == []                                                   # the same job again: nothing to say
    llm.title = "LLM Engineer"
    assert process("LLM Engineer in Cairo, hr@acme.com")["reasons"] == ["already_applied"]
    told = bot.calls[-1][1]
    assert "LLM Engineer" in told and "hr@acme.com" in told and "whatsapp:Jobs" in told


# --- a send that may have gone out never looks new again

def broken(job_id):
    raise RuntimeError("n8n is down")


def test_send_again_that_cannot_start_stays_a_failed_send(world):
    job_id = draft(world)
    tap(world, send_button(world))
    fetch(world, job_id)
    world.post(f"/jobs/{job_id}/status", json={"status": "failed"}, headers=HDR)
    tap(world, send_button(world), forward=broken)
    assert row(world, job_id)[::2] == ("failed", 1)
    tap(world, send_button(world))                                  # n8n takes the webhook but never fetches the draft
    world.clock.now += timedelta(minutes=11)
    world.bot.calls.clear()
    world.post("/retry-failed", headers=HDR)
    assert row(world, job_id)[::2] == ("failed", 1)
    assert "Sent folder" in texts(world) and "nothing was sent" not in texts(world)


# --- restarts, limits, expiry

def test_a_restart_before_the_card_was_posted_brings_the_job_back(world):
    job_id = draft(world)
    world.store._conn.execute("UPDATE jobs SET card_at=NULL WHERE id=?", (job_id,))
    assert world.store.fail_interrupted() == 1 and row(world, job_id)[0] == "failed"
    world.post("/retry-failed", headers=HDR)
    assert row(world, job_id)[0] == "drafted" and send_button(world).split(":")[2] == "2"


def test_a_restart_leaves_a_job_alone_whose_card_is_out(world):
    job_id = draft(world)
    assert world.store.fail_interrupted() == 0 and row(world, job_id)[0] == "drafted"


def test_the_daily_limits_count_when_a_card_was_posted_not_when_the_post_arrived(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    old = s.add_job("p", "t", JobPost(is_job=True), SKIP, "capped")
    clock.now += timedelta(hours=30)
    s.restart(old, JobPost(is_job=True), SKIP, "processing")
    s.set_status(old, "manual")
    s.mark_card(old)
    assert s.manual_last_24h() == 1


def test_a_skipped_draft_still_counts_toward_the_days_drafts(world):
    draft(world)
    tap(world, send_button(world).replace("send", "skip"))
    assert world.store.drafts_last_24h() == 1


# --- one bad post cannot hold up the others

class OnePoison(WriterLLM):
    def complete_json(self, system, user):
        if "POISON" in user:
            raise LLMError("every provider refused this one")
        return super().complete_json(system, user)


def test_a_post_every_provider_refuses_does_not_block_the_ones_behind_it(tmp_path):
    from fastapi.testclient import TestClient
    from jobpipe.api import create_app
    from jobpipe.config import Settings
    s, bot = Store(tmp_path / "jobs.db"), SpyBot()
    c = TestClient(create_app(settings=Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5),
                              llm=OnePoison(), store=s, bot=bot))
    s.add_job("POISON post", "t", JobPost(is_job=False), SKIP, "failed")
    s.add_job(post("junior_ai"), "t", JobPost(is_job=False), SKIP, "failed")
    out = c.post("/retry-failed", headers=HDR).json()
    assert out == {"tried": 2, "recovered": 1, "stopped": None}
    assert s._conn.execute("SELECT status, attempts FROM jobs ORDER BY id").fetchall() == [("failed", 1), ("drafted", 0)]


def test_a_huge_post_is_cut_before_it_reaches_the_ai():
    from jobpipe.extract import extract_job
    seen = []

    class LLM:
        def complete_json(self, system, user):
            seen.append(len(user))
            return {"is_job": False}
    extract_job("x" * 200_000, LLM())
    assert seen[0] < 13_000


def test_years_a_company_has_been_in_business_are_not_a_requirement():
    card = JobCard("wuzzuf", "1", "AI Engineer", "Acme", "Cairo", "https://wuzzuf.net/jobs/p/1",
                   "With 20 years in the market, Acme needs an engineer with 2 years of experience.")
    assert classify_card(card).roles[0].min_years == 2


# --- a silent source, hidden links, startup

def test_the_summary_names_a_source_that_went_quiet(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    s.add_job("p", "whatsapp:Ai Jobs", JobPost(is_job=True), SKIP, "skipped")
    clock.now += timedelta(hours=30)
    s.add_job("q", "telegram:x", JobPost(is_job=True), SKIP, "skipped")
    text = build_summary(s, clock.now.date(), ZoneInfo("Africa/Cairo"))
    line = next(l for l in text.splitlines() if "Quiet" in l)
    assert "whatsapp:Ai Jobs" in line and "telegram:x" not in line


def test_links_hidden_behind_words_and_buttons_are_added_to_the_post():
    from jobpipe.telegram_listener import full_text
    m = SimpleNamespace(message="Apply here", entities=[SimpleNamespace(url="https://a.example/1"), SimpleNamespace()],
                        reply_markup=SimpleNamespace(rows=[SimpleNamespace(buttons=[SimpleNamespace(url="https://b.example/2")])]))
    assert full_text(m) == "Apply here\nhttps://a.example/1\nhttps://b.example/2"
    assert full_text(SimpleNamespace(message=None)) == ""
