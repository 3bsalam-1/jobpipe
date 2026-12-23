from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import Decision
from jobpipe.store import Store
from jobpipe.summary import build_summary, day_bounds_utc, maybe_send_summary

CAIRO = ZoneInfo("Africa/Cairo")
CHAT = 4242


class FakeBot:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))


def _add(store, text, status, email="a@b.co", cat="ai_engineer"):
    role = JobRole(title="AI Engineer", category=cat)
    return store.add_job(text, "src", JobPost(is_job=True, roles=[role], apply_email=email), Decision(action="apply", role=role), status)


def test_day_bounds_use_cairo_midnight_not_utc():
    start, end = day_bounds_utc(date(2026, 12, 17), CAIRO)
    assert start == "2026-12-16T22:00:00+00:00"  # Cairo is UTC+2 in winter
    assert end == "2026-12-17T22:00:00+00:00"


def test_summary_counts_posts_drafts_sent_skipped_failed(tmp_path):
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    s = Store(tmp_path / "t.db", clock=lambda: now)
    sent = _add(s, "p1", "drafted", "x@y.co")
    s.set_status(sent, "approved")
    s.set_status(sent, "sending")
    s.set_status(sent, "sent")
    _add(s, "p2", "drafted", "w@y.co", "cv_engineer")
    _add(s, "p3", "skipped")
    _add(s, "p4", "skipped")
    _add(s, "p5", "failed")
    text = build_summary(s, date(2026, 12, 17), CAIRO)
    assert "Posts seen: 5" in text
    assert "Drafts made: 2" in text
    assert "Sent: 1" in text
    assert "Skipped: 2" in text
    assert "Failed: 1" in text
    assert "Waiting for your tap: 1" in text
    assert "AI Engineer" in text and "x@y.co" in text


def test_summary_ignores_other_days_but_counts_old_pending(tmp_path):
    clock = {"now": datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)}
    s = Store(tmp_path / "t.db", clock=lambda: clock["now"])
    _add(s, "old pending", "drafted")
    clock["now"] = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    _add(s, "today", "skipped")
    text = build_summary(s, date(2026, 12, 17), CAIRO)
    assert "Posts seen: 1" in text
    assert "Waiting for your tap: 1" in text


def test_quiet_day_still_produces_a_message(tmp_path):
    s = Store(tmp_path / "t.db")
    text = build_summary(s, date(2026, 12, 17), CAIRO)
    assert "Posts seen: 0" in text
    assert "Sent: 0" in text
    assert "Waiting for your tap" not in text


def test_sends_once_after_the_hour_and_not_again(tmp_path):
    s = Store(tmp_path / "t.db")
    bot, state = FakeBot(), tmp_path / "summary.txt"
    before = datetime(2026, 12, 17, 18, 59, tzinfo=timezone.utc)  # 20:59 Cairo
    after = datetime(2026, 12, 17, 19, 1, tzinfo=timezone.utc)  # 21:01 Cairo
    assert maybe_send_summary(s, bot, CHAT, before, CAIRO, 21, state) is False
    assert maybe_send_summary(s, bot, CHAT, after, CAIRO, 21, state) is True
    assert maybe_send_summary(s, bot, CHAT, after + timedelta(minutes=5), CAIRO, 21, state) is False
    assert len(bot.sent) == 1 and bot.sent[0][0] == CHAT


def test_sends_again_next_day(tmp_path):
    s = Store(tmp_path / "t.db")
    bot, state = FakeBot(), tmp_path / "summary.txt"
    d1 = datetime(2026, 12, 17, 19, 1, tzinfo=timezone.utc)
    maybe_send_summary(s, bot, CHAT, d1, CAIRO, 21, state)
    assert maybe_send_summary(s, bot, CHAT, d1 + timedelta(days=1), CAIRO, 21, state) is True
    assert len(bot.sent) == 2


def test_failed_send_is_retried_not_marked_done(tmp_path):
    class Boom(FakeBot):
        def send_message(self, *a, **k):
            raise RuntimeError("telegram down")

    s = Store(tmp_path / "t.db")
    state = tmp_path / "summary.txt"
    now = datetime(2026, 12, 17, 19, 1, tzinfo=timezone.utc)
    try:
        maybe_send_summary(s, Boom(), CHAT, now, CAIRO, 21, state)
    except RuntimeError:
        pass
    good = FakeBot()
    assert maybe_send_summary(s, good, CHAT, now, CAIRO, 21, state) is True
    assert len(good.sent) == 1


def test_restart_after_sending_does_not_resend(tmp_path):
    s = Store(tmp_path / "t.db")
    state = tmp_path / "summary.txt"
    now = datetime(2026, 12, 17, 19, 1, tzinfo=timezone.utc)
    maybe_send_summary(s, FakeBot(), CHAT, now, CAIRO, 21, state)
    fresh = FakeBot()
    assert maybe_send_summary(s, fresh, CHAT, now, CAIRO, 21, state) is False
    assert fresh.sent == []


def test_summary_counts_manual_apply_separately_from_drafts(tmp_path):
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    s = Store(tmp_path / "t.db", clock=lambda: now)
    _add(s, "m1", "manual")
    _add(s, "d1", "drafted")
    text = build_summary(s, date(2026, 12, 17), CAIRO)
    assert "Drafts made: 1" in text
    assert "Apply manually: 1" in text


def test_summary_lists_job_board_cards_by_source(tmp_path):
    now = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    s = Store(tmp_path / "t.db", clock=lambda: now)
    job = JobPost(is_job=True, apply_email=None)
    for i, src in enumerate(["board:linkedin", "board:linkedin", "board:indeed"]):
        s.add_job(f"c{i}", src, job, Decision(action="skip"), "skipped", key=f"{src}:{i}")
    text = build_summary(s, date(2026, 12, 17), CAIRO)
    assert "Job boards: linkedin 2, indeed 1" in text
