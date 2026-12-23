"""Nothing is emailed that the owner did not read, and a job that may have gone out is never offered again as new."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from jobpipe.api import create_app
from jobpipe.approvals import handle_update
from jobpipe.config import Settings
from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import Decision
from jobpipe.store import Store
from tests.test_api import HDR, SpyBot, post
from tests.test_api import WriterLLM

CHAT = 5


class RewritingLLM(WriterLLM):
    """Every rewrite reads differently, so a test can tell which draft was sent."""
    writes = 0

    def complete_json(self, system, user):
        reply = super().complete_json(system, user)
        if "pitch" in reply:
            self.writes += 1
            if self.writes > 1:
                reply["pitch"] = "I built RAG pipelines with LangChain and ChromaDB. I also ship FastAPI services with Docker."
        return reply


ROLE = JobRole(title="AI Engineer", category="ai_engineer")


class Bot(SpyBot):
    def send_message(self, chat_id, text, buttons=None, force_reply=None):
        return super().send_message(chat_id, text, buttons=buttons)

    def answer_callback(self, cb_id, text=""):
        self.calls.append(("answer", text))

    def clear_buttons(self, chat_id, message_id):
        self.calls.append(("clear", message_id))

    def buttons(self):
        return [c[2] for c in self.calls if c[0] == "message" and c[2]]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def world(tmp_path):
    clock, bot = Clock(), Bot()
    store = Store(tmp_path / "jobs.db", clock)
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=CHAT, redo_wait_seconds=0)
    client = TestClient(create_app(settings=settings, llm=RewritingLLM(), store=store, bot=bot))
    client.store, client.bot, client.clock, client.root = store, bot, clock, tmp_path
    return client


def draft(c):
    return c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()["job_id"]


def tap(c, data, forward=lambda job_id: None):
    handle_update({"update_id": 1, "callback_query": {"id": "x", "from": {"id": CHAT}, "data": data,
                   "message": {"message_id": 7, "chat": {"id": CHAT}}}}, bot=c.bot, store=c.store, chat_id=CHAT, forward=forward)


def send_button(c, index=-1):
    return c.bot.buttons()[index][0][0][1]


def fetch(c, job_id):
    return c.get(f"/jobs/{job_id}/draft", headers=HDR)


def status(c, job_id, value):
    return c.post(f"/jobs/{job_id}/status", json={"status": value}, headers=HDR)


def test_after_a_redo_the_old_card_cannot_send_and_the_new_one_sends_the_new_text(world):
    job = draft(world)
    old = send_button(world)
    new_draft = world.post(f"/jobs/{job}/redo", json={"notes": "Say I can start in January"}, headers=HDR)
    assert new_draft.status_code == 200
    new = send_button(world)
    assert old != new
    assert new_draft.json()["body"] != json.loads((world.root / "out" / str(job) / "draft.json").read_text(encoding="utf8"))["body"]
    tap(world, old)
    assert world.store.get_status(job) == "drafted" and "newer" in world.bot.calls[-1][1]
    tap(world, new)
    assert fetch(world, job).json()["body"] == new_draft.json()["body"]


def test_when_the_new_card_cannot_be_posted_the_old_card_still_sends_the_old_text(world):
    job = draft(world)
    old, old_body = send_button(world), (world.root / "out" / str(job) / "draft.json").read_text(encoding="utf8")
    world.bot.fail = True
    assert world.post(f"/jobs/{job}/redo", json={"notes": "shorter"}, headers=HDR).status_code >= 500
    world.bot.fail = False
    tap(world, old)
    assert world.store.get_status(job) == "approved"
    assert fetch(world, job).json()["body"] == json.loads(old_body)["body"]


def test_a_tap_on_the_old_card_during_a_redo_sends_what_that_card_showed(world):
    job = draft(world)
    old, old_body = send_button(world), json.loads((world.root / "out" / str(job) / "draft.json").read_text(encoding="utf8"))["body"]
    real = world.bot.send_message

    def tap_while_posting(chat_id, text, buttons=None):
        world.bot.send_message = real
        tap(world, old)
        return real(chat_id, text, buttons)

    world.bot.send_message = tap_while_posting
    assert world.post(f"/jobs/{job}/redo", json={"notes": "shorter"}, headers=HDR).status_code == 409
    assert fetch(world, job).json()["body"] == old_body


def test_the_attachments_come_from_the_approved_version(world):
    job = draft(world)
    world.post(f"/jobs/{job}/redo", json={"notes": "shorter"}, headers=HDR)
    tap(world, send_button(world))
    url = next(a["url"] for a in fetch(world, job).json()["attachments"] if "CV" in a["filename"])
    folders = [p.parent for p in (world.root / "out" / str(job)).rglob("draft.json")]
    newest = max(folders, key=lambda p: len(p.parts))
    assert world.get(url, headers=HDR).content == (newest / url.rsplit("/", 1)[1]).read_bytes()
    assert world.get(f"/files/{job}/draft.json", headers=HDR).status_code == 404


def test_a_card_from_before_versions_still_works_until_a_redo(world):
    job = draft(world)
    world.store._conn.execute("UPDATE jobs SET seal=NULL WHERE id=?", (job,))  # drafted before seals existed
    tap(world, f"send:{job}")
    assert world.store.get_status(job) == "approved"


def test_a_tap_is_the_only_way_to_approve(world):
    job = draft(world)
    assert status(world, job, "approved").status_code == 422
    assert status(world, job, "sent").status_code == 409


def test_a_job_that_reached_gmail_blocks_a_repost_even_when_it_is_marked_failed(world):
    job = draft(world)
    tap(world, send_button(world))
    fetch(world, job)
    status(world, job, "failed")
    assert world.store.already_applied("hana.omar@software-house.example", "ai_engineer")
    again = world.post("/process", json={"text": post("junior_ai"), "source": "other"}, headers=HDR).json()
    assert again["status"] == "duplicate"


def test_a_late_sent_report_corrects_a_job_marked_failed(world):
    job = draft(world)
    tap(world, send_button(world))
    fetch(world, job)
    status(world, job, "failed")
    assert status(world, job, "sent").status_code == 200
    assert world.store.get_status(job) == "sent"


def test_a_job_that_never_reached_gmail_cannot_be_marked_sent(world):
    s = world.store
    job = s.add_job("x", "t", JobPost(is_job=True, apply_email="a@b.co"), Decision(action="apply", role=ROLE), "failed")
    assert not s.set_status(job, "sent") and not s.set_status(job, "approved")
    assert not s.already_applied("a@b.co", "ai_engineer")


def test_a_failed_send_offers_send_again(world):
    job, forwarded = draft(world), []
    tap(world, send_button(world))
    body = fetch(world, job).json()["body"]
    status(world, job, "failed")
    text, buttons = world.bot.calls[-1][1], world.bot.calls[-1][2]
    assert "Sent folder" in text and buttons[0][0][1].startswith("again:")
    tap(world, buttons[0][0][1], forwarded.append)
    assert forwarded == [job] and fetch(world, job).json()["body"] == body


def test_an_approval_n8n_never_picked_up_comes_back_with_a_card(world):
    job = draft(world)
    tap(world, send_button(world))
    world.clock.now += timedelta(minutes=5)
    world.post("/retry-failed", headers=HDR)
    assert world.store.get_status(job) == "approved"
    before = len(world.bot.buttons())
    world.clock.now += timedelta(minutes=10)
    world.post("/retry-failed", headers=HDR)
    assert world.store.get_status(job) == "drafted" and len(world.bot.buttons()) == before + 1
    tap(world, send_button(world))
    assert fetch(world, job).status_code == 200


def test_a_telegram_error_after_the_card_arrived_does_not_undo_your_tap(world):
    real = world.bot.send_message

    def delivered_then_error(chat_id, text, buttons=None):
        real(chat_id, text, buttons)
        tap(world, buttons[0][0][1])
        raise RuntimeError("timed out")

    world.bot.send_message = delivered_then_error
    job = draft(world)
    assert world.store.get_status(job) == "approved"


def test_the_send_limit_covers_a_rolling_day(tmp_path):
    clock = Clock()
    clock.now = datetime(2026, 12, 22, 23, 50, tzinfo=timezone.utc)
    s = Store(tmp_path / "t.db", clock)
    job = s.add_job("x", "t", JobPost(is_job=True, apply_email="a@b.co"), Decision(action="apply", role=ROLE), "drafted")
    for st in ("approved", "sending", "sent"):
        assert s.set_status(job, st)
    clock.now += timedelta(minutes=20)
    assert s.sent_last_24h() == 1
    clock.now += timedelta(hours=24)
    assert s.sent_last_24h() == 0


def test_an_older_database_keeps_its_protection(tmp_path):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, post_hash TEXT NOT NULL, source TEXT, text TEXT, apply_email TEXT,"
                      "category TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, sent_at TEXT, dup_key TEXT);"
                      "INSERT INTO jobs(post_hash,apply_email,category,status,created_at) VALUES('h1','a@b.co','ai_engineer','failed','2026-12-20'),"
                      "('h2','c@d.co','ai_engineer','failed','2026-12-20');")
    con.close()
    (tmp_path / "out" / "1").mkdir(parents=True)
    (tmp_path / "out" / "1" / "send_attempted").write_text("1")
    s = Store(db)
    assert s.already_applied("a@b.co", "ai_engineer") and not s.already_applied("c@d.co", "ai_engineer")
    assert Store(db).already_applied("a@b.co", "ai_engineer")


def test_a_long_email_is_shown_in_full(world):
    from jobpipe.approvals import request_approval
    body = "start " + "word " * 1500 + "the end"
    request_approval(world.bot, CHAT, 1, "a@b.co", "s", body, {})
    parts = [c for c in world.bot.calls if c[0] == "message"]
    assert all(len(p[1]) <= 4096 for p in parts) and "the end" in parts[-1][1]
    assert parts[-1][2] and not any(p[2] for p in parts[:-1])
