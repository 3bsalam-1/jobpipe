"""Third review round: warnings that must arrive, addresses that must be right, notes that must reach their own job."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from jobpipe.alerts import JobCard, classify_card
from jobpipe.approvals import RedoState, handle_update
from jobpipe.extract import addresses_in
from jobpipe.llm import LLMError
from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import Decision
from jobpipe.store import Store
from jobpipe.summary import maybe_send_summary
from tests.test_api import HDR
from tests.test_review_round2 import SKIP, fixed, row, texts
from tests.test_send_safety import CHAT, Clock, draft, fetch, send_button, tap, world  # noqa: F401


def deaf(bot, monkeypatch, on=True):
    """Telegram does not take messages."""
    if on:
        def refuse(*a, **k):
            raise RuntimeError("Telegram is down")
        monkeypatch.setattr(bot, "send_message", refuse, raising=False)
    else:
        monkeypatch.undo()


# --- a warning that did not arrive is sent again

def test_a_failed_send_is_reported_again_when_the_first_message_was_lost(world, monkeypatch):
    job_id = draft(world)
    tap(world, send_button(world))
    fetch(world, job_id)
    deaf(world.bot, monkeypatch)
    world.post(f"/jobs/{job_id}/status", json={"status": "failed"}, headers=HDR)
    deaf(world.bot, monkeypatch, on=False)
    world.bot.calls.clear()
    world.post("/retry-failed", headers=HDR)
    assert "Sent folder" in texts(world) and world.bot.buttons()
    world.bot.calls.clear()
    world.post("/retry-failed", headers=HDR)
    assert world.bot.calls == []                                             # once is enough


class Down:
    def complete_json(self, system, user):
        raise LLMError("down")


def outage(tmp_path, clock):
    from fastapi.testclient import TestClient
    from jobpipe.api import create_app
    from jobpipe.config import Settings
    from tests.test_send_safety import Bot
    store, bot = Store(tmp_path / "jobs.db", clock), Bot()
    c = TestClient(create_app(settings=Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5),
                              llm=Down(), store=store, bot=bot))
    c.store, c.bot = store, bot
    return c


def test_every_expired_post_is_named_with_its_link_and_only_after_the_message_arrived(tmp_path, monkeypatch):
    clock = Clock()
    c = outage(tmp_path, clock)
    for i in range(12):
        c.store.add_job(f"Expired post number {i:02d} " + "x " * 150 + f"https://jobs.example/{i:02d}", "whatsapp:J", JobPost(is_job=False), SKIP, "failed")
    clock.now += timedelta(hours=60)
    for _ in range(8):                                                       # each post gets one more try first
        clock.now += timedelta(minutes=10)
        if _ == 6:
            deaf(c.bot, monkeypatch)
        c.post("/retry-failed", headers=HDR)
        if _ == 6:
            deaf(c.bot, monkeypatch, on=False)
    for _ in range(3):
        clock.now += timedelta(minutes=10)
        c.post("/retry-failed", headers=HDR)
    told = texts(c)
    assert all(told.count(f"https://jobs.example/{i:02d}") == 1 for i in range(12))


def test_a_backlog_older_than_two_days_is_still_tried_when_the_service_is_back(world):
    from tests.test_api import post
    world.store.add_job(post("junior_ai"), "t", JobPost(is_job=False), SKIP, "failed")
    world.clock.now += timedelta(hours=60)
    assert world.post("/retry-failed", headers=HDR).json()["recovered"] == 1


def test_the_retry_queue_takes_the_post_that_waited_longest_since_its_last_try(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    ids = [s.add_job(f"p{i}", "t", JobPost(is_job=False), SKIP, "failed") for i in range(3)]
    clock.now += timedelta(minutes=10)
    for i in ids[:2]:
        s.restart(i, JobPost(is_job=False), SKIP, "failed")
    assert s.for_retry("failed", 10)[0][0] == ids[2]


# --- addresses

def test_an_address_glued_to_the_next_sentence_is_read_correctly():
    assert addresses_in("Send your CV to careers@acme.com.Kindly mention it") == {"careers@acme.com"}
    assert addresses_in("hr@acme.com.eg. Thanks") == {"hr@acme.com.eg"}
    card = JobCard("wuzzuf", "1", "AI Engineer", "Acme", "Cairo", "https://wuzzuf.net/jobs/p/1", "CV to careers@acme.com.Kindly mention it")
    assert classify_card(card).apply_email == "careers@acme.com"


def test_a_cut_description_never_leaves_half_an_address():
    text = "x" * 5970 + " write to careers@acme.com.eg now"
    card = JobCard("wuzzuf", "1", "AI Engineer", "Acme", "Cairo", "https://wuzzuf.net/jobs/p/1", text)
    assert len(card.snippet) <= 6000 and "careers@" not in card.snippet


def test_the_card_lists_every_address_and_shows_the_words_around_the_one_it_uses(tmp_path):
    process, llm, bot = fixed(tmp_path)
    llm.address = "ai@acme.com"
    process("Junior AI Engineer in Cairo. " + "More about us. " * 120 + "Sales people write to sales@acme.com. AI people write to ai@acme.com.")
    card = "\n".join(x[1] for x in bot.calls if x[0] == "message")
    assert "several addresses" in card and "sales@acme.com" in card and "AI people write to ai@acme.com" in card


def test_the_same_title_at_one_address_is_one_job_whatever_category_the_ai_gave_it(tmp_path):
    process, llm, bot = fixed(tmp_path)
    llm.address = "hr@acme.com"
    process("Junior AI Engineer in Cairo, hr@acme.com")
    llm.category = "cv_engineer"
    assert process("Junior AI Engineer in Cairo, hr@acme.com. Shared from another channel")["reasons"] == ["already_applied"]
    llm.title = "Computer Vision Engineer"
    bot.calls.clear()
    assert process("Computer Vision Engineer in Cairo, hr@acme.com")["status"] == "draft"
    assert "already have a draft or an email to this address" in "\n".join(x[1] for x in bot.calls if x[0] == "message")


def test_an_address_used_more_than_a_month_ago_may_be_a_new_opening(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    role = Decision(action="apply", role=JobRole(title="AI Engineer", category="ai_engineer"))
    s.add_job("p", "t", JobPost(is_job=True, apply_email="hr@acme.com"), role, "sent")
    assert s.already_applied("hr@acme.com", "ai_engineer")
    clock.now += timedelta(days=31)
    assert not s.already_applied("hr@acme.com", "ai_engineer")


def test_other_documents_the_post_asks_for_are_named_on_the_card(tmp_path):
    process, llm, bot = fixed(tmp_path)
    llm.address, llm.attachments = "hr@acme.com", ["CV", "Portfolio", "cover letter"]
    process("Junior AI Engineer in Cairo, hr@acme.com")
    assert "also asks for: Portfolio" in "\n".join(x[1] for x in bot.calls if x[0] == "message")


def test_a_backslash_in_the_title_does_not_break_the_subject():
    from jobpipe.email_draft import build_email
    from jobpipe.profile import load_profile
    job = JobPost(is_job=True, apply_email="a@b.com", subject_rule="Application for [position]")
    build_email(load_profile(), job, JobRole(title=r"AI\ML Engineer", category="ai_engineer"))


# --- the daily send limit

def test_send_again_on_an_old_failure_respects_todays_limit(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    role = Decision(action="apply", role=JobRole(title="AI Engineer", category="ai_engineer"))
    def one(status):
        j = s.add_job(f"{status}{clock.now}", "t", JobPost(is_job=True, apply_email="a@b.com"), role, "drafted")
        for step in ("approved", "sending", status):
            s.set_status(j, step)
        return j
    old = one("failed")
    clock.now += timedelta(days=2)
    one("sent")
    assert s.sends_committed(exclude=old) == 1
    recent = one("failed")
    assert s.sends_committed() == 2 and s.sends_committed(exclude=recent) == 1


# --- notes

def message(text, reply_to=None):
    m = {"text": text, "from": {"id": CHAT}, "chat": {"id": CHAT}}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": 2, "message": m}


def press(world, data, state, redo, message_id=7):
    handle_update({"update_id": 1, "callback_query": {"id": "x", "from": {"id": CHAT}, "data": data,
                   "message": {"message_id": message_id, "chat": {"id": CHAT}}}}, bot=world.bot, store=world.store, chat_id=CHAT,
                  forward=lambda j: None, redo=redo, state=state)


def test_notes_go_to_the_job_whose_question_was_answered(world, tmp_path, monkeypatch):
    s, done = world.store, []
    role = Decision(action="apply", role=JobRole(title="AI Engineer", category="ai_engineer"))
    a, b = (s.add_job(t, "t", JobPost(is_job=True, apply_email=f"{t}@b.com"), role, "drafted") for t in ("aa", "bb"))
    ids = iter((101, 102, 103, 104))
    monkeypatch.setattr(world.bot, "send_message", lambda *x, **k: {"message_id": next(ids)}, raising=False)
    state, redo = RedoState(tmp_path / "r.json"), lambda *x: done.append(x)
    press(world, f"redo:{a}:1", state, redo, 11)
    press(world, f"redo:{b}:1", state, redo, 12)
    handle_update(message("for A", reply_to=101), bot=world.bot, store=s, chat_id=CHAT, forward=None, redo=redo, state=state)
    assert done == [(a, "for A", 11)]


def test_retry_uses_the_notes_even_if_the_service_never_got_them(world, tmp_path):
    job_id, done = draft(world), []
    state, redo = RedoState(tmp_path / "r.json"), lambda *x: done.append(x)
    press(world, f"redo:{job_id}:1:{world.store.get_seal(job_id)}", state, redo)
    handle_update(message("start in January"), bot=world.bot, store=world.store, chat_id=CHAT, forward=None, redo=redo, state=state)
    press(world, f"retry:{job_id}", state, redo, 8)
    assert [d[1] for d in done] == ["start in January", "start in January"]


# --- summary and Wuzzuf

def test_the_summary_covers_the_time_since_the_last_one(tmp_path):
    clock, sent, tz = Clock(), [], ZoneInfo("Africa/Cairo")
    s = Store(tmp_path / "t.db", clock)

    class Bot:
        def send_message(self, chat, text):
            sent.append(text)
    clock.now = datetime(2026, 12, 21, 19, 5, tzinfo=timezone.utc)           # 21:05 in Cairo
    assert maybe_send_summary(s, Bot(), 5, clock.now, tz, 21, tmp_path / "state.txt")
    clock.now = datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc)          # 22:30: after today's summary
    s.add_job("late", "whatsapp:J", JobPost(is_job=True), SKIP, "skipped")
    assert not maybe_send_summary(s, Bot(), 5, clock.now, tz, 21, tmp_path / "state.txt")
    assert maybe_send_summary(s, Bot(), 5, datetime(2026, 12, 22, 19, 1, tzinfo=timezone.utc), tz, 21, tmp_path / "state.txt")
    assert "Posts seen: 1" in sent[1]


def test_wuzzuf_pages_that_all_time_out_are_a_problem():
    from jobpipe.wuzzuf import SITEMAP_URL, run_once
    from tests.test_wuzzuf import NOW, _sitemap
    urls = [f"https://wuzzuf.net/jobs/p/a{i}-ai-engineer-acme-cairo-egypt" for i in range(3)]

    def handler(req):
        return httpx.Response(200, text=_sitemap(*urls)) if str(req.url) == SITEMAP_URL else httpx.Response(503)
    out = run_once(httpx.Client(transport=httpx.MockTransport(handler)), {}, lambda c: None, now=NOW, sleep=lambda s: None)
    assert "no job page" in out["problem"]
