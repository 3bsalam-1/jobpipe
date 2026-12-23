from datetime import datetime, timedelta, timezone

from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import Decision
from jobpipe.store import Store


def _job(email="a@b.com", cat="ai_engineer"):
    role = JobRole(title="AI Engineer", category=cat)
    return JobPost(is_job=True, roles=[role], apply_email=email), Decision(action="apply", role=role)


def test_same_post_different_whitespace_is_seen(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    s.add_job("We're  hiring 🚀\nAI Engineer", "tg:x", job, dec, "drafted")
    assert s.seen("we're hiring    AI engineer")


def test_already_applied_same_email_and_category(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    s.add_job("post one", "tg:x", job, dec, "drafted")
    assert s.already_applied("a@b.com", "ai_engineer")


def test_different_category_not_blocked(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    s.add_job("post one", "tg:x", job, dec, "drafted")
    assert not s.already_applied("a@b.com", "cv_engineer")


def test_skipped_rows_do_not_block_reapply(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    jid = s.add_job("post one", "tg:x", job, dec, "drafted")
    s.set_status(jid, "skipped")
    assert not s.already_applied("a@b.com", "ai_engineer")


def test_sends_older_than_a_day_do_not_count(tmp_path):
    now = datetime.now(timezone.utc)
    clock = {"t": now - timedelta(days=1, minutes=1)}
    s = Store(tmp_path / "t.db", clock=lambda: clock["t"])
    job, dec = _job()
    old = s.add_job("old post", "tg:x", job, dec, "drafted")
    s.set_status(old, "approved")
    s.set_status(old, "sending")
    s.set_status(old, "sent")
    clock["t"] = now
    new = s.add_job("new post", "tg:x", job, dec, "drafted")
    s.set_status(new, "approved")
    s.set_status(new, "sending")
    s.set_status(new, "sent")
    assert s.sent_last_24h() == 1


def test_failed_rows_do_not_count_as_seen(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    jid = s.add_job("flaky post", "tg:x", job, dec, "drafted")
    s.set_status(jid, "failed")
    assert not s.seen("flaky post")


def test_get_status(tmp_path):
    from jobpipe.schemas import JobPost
    from jobpipe.score import Decision
    s = Store(tmp_path / "g.db")
    jid = s.add_job("t", "s", JobPost(is_job=False), Decision(action="skip"), "drafted")
    assert s.get_status(jid) == "drafted" and s.get_status(999) is None


def test_key_dedupe_is_independent_of_text(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    s.add_job("card text v1", "board:linkedin", job, dec, "manual", key="linkedin:123")
    assert s.seen("linkedin:123", board=True) and not s.seen("linkedin:124", board=True)
    assert not s.seen("card text v1")  # keyed rows are matched by key only


def test_manual_cards_counted_over_the_last_24_hours(tmp_path):
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    clock = {"now": now - timedelta(hours=50)}
    s = Store(tmp_path / "t.db", clock=lambda: clock["now"])
    job, dec = _job()
    s.mark_card(s.add_job("old", "board:x", job, dec, "manual", key="x:1"))
    clock["now"] = now
    s.mark_card(s.add_job("new", "board:x", job, dec, "manual", key="x:2"))
    s.add_job("drafted", "board:x", job, dec, "drafted", key="x:3")
    assert s.manual_last_24h() == 1


def test_posts_to_retry_are_limited_and_a_board_card_needs_its_payload(tmp_path):
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    clock = {"now": now - timedelta(hours=50)}
    s = Store(tmp_path / "t.db", clock=lambda: clock["now"])
    job, dec = _job()
    old = s.add_job("old, but not yet tried again", "whatsapp:a", job, dec, "failed")
    clock["now"] = now - timedelta(hours=2)
    first = s.add_job("recent one", "whatsapp:a", job, dec, "failed")
    s.add_job("board card", "board:linkedin", job, dec, "failed", key="linkedin:1")
    card = s.add_job("board card 2", "board:linkedin", job, dec, "failed", key="linkedin:2", payload="{}")
    s.add_job("fine", "whatsapp:a", job, dec, "drafted")
    second = s.add_job("recent two", "telegram:b", job, dec, "failed")
    clock["now"] = now
    assert [r[0] for r in s.for_retry("failed", 10)] == [old, card, second, first]  # one per source in turn
    assert [r[0] for r in s.for_retry("failed", 1)] == [old]
    s.restart(first, job, dec, "skipped")
    assert [r[0] for r in s.for_retry("failed", 10)] == [old, card, second]


def _drafted(s, text="post"):
    job, dec = _job()
    return s.add_job(text, "tg:x", job, dec, "drafted")


def test_a_status_can_only_follow_the_approval_flow(tmp_path):
    s = Store(tmp_path / "t.db")
    jid = _drafted(s)
    assert s.set_status(jid, "sent") is False and s.get_status(jid) == "drafted"  # no send without approval
    assert s.set_status(jid, "approved") is True
    assert s.set_status(jid, "sent") is False  # n8n has to take it first
    assert s.set_status(jid, "sending") is True
    assert s.set_status(jid, "sent") is True and s.get_status(jid) == "sent"
    assert s.set_status(jid, "drafted") is False and s.set_status(jid, "skipped") is False  # sent is final


def test_a_skipped_job_cannot_be_revived_or_sent(tmp_path):
    s = Store(tmp_path / "t.db")
    jid = _drafted(s)
    assert s.set_status(jid, "skipped") is True
    assert s.set_status(jid, "approved") is False and s.set_status(jid, "sent") is False
    assert s.get_status(jid) == "skipped"


def test_an_unknown_job_id_is_refused(tmp_path):
    assert Store(tmp_path / "t.db").set_status(999, "sent") is False


def test_sent_at_is_set_once(tmp_path):
    tick = iter(range(1, 50))
    s = Store(tmp_path / "t.db", clock=lambda: datetime(2026, 12, next(tick), tzinfo=timezone.utc))
    jid = _drafted(s)
    s.set_status(jid, "approved")
    s.set_status(jid, "sending")
    s.set_status(jid, "sent")
    first = s._conn.execute("SELECT sent_at FROM jobs WHERE id=?", (jid,)).fetchone()[0]
    assert s.set_status(jid, "sent") is False  # a repeat must not move the send to another day
    assert s._conn.execute("SELECT sent_at FROM jobs WHERE id=?", (jid,)).fetchone()[0] == first


def test_the_database_waits_up_to_30_seconds_for_a_lock(tmp_path):
    s = Store(tmp_path / "t.db")
    assert s._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_get_job_returns_the_stored_text_source_and_status(tmp_path):
    s = Store(tmp_path / "t.db")
    jid = s.add_job("the post text", "tg:a", JobPost(is_job=True, apply_email="a@b.co"), Decision(action="skip"), "drafted")
    assert s.get_job(jid) == {"id": jid, "text": "the post text", "source": "tg:a", "status": "drafted", "apply_email": "a@b.co"}
    assert s.get_job(9999) is None


def test_a_send_is_claimed_once_and_cannot_go_back_to_drafted(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    jid = s.add_job("post one", "tg:x", job, dec, "drafted")
    assert s.set_status(jid, "approved")
    assert s.set_status(jid, "sending") is True
    assert s.set_status(jid, "sending") is False                # a second claim loses
    assert s.set_status(jid, "drafted") is False                # once n8n has the job it cannot be offered again
    assert s.set_status(jid, "sent") is True


def test_a_send_in_progress_counts_toward_the_daily_limit_and_blocks_a_duplicate(tmp_path):
    s = Store(tmp_path / "t.db")
    job, dec = _job()
    jid = s.add_job("post one", "tg:x", job, dec, "drafted")
    s.set_status(jid, "approved")
    s.set_status(jid, "sending")
    assert s.sends_committed() == 1
    assert s.already_applied("a@b.com", "ai_engineer")


def test_many_threads_can_share_one_store_without_errors(tmp_path):
    # The API runs sync endpoints in a thread pool, all on one Store. A shared sqlite connection used from several threads
    # at once raised "bad parameter or other API misuse" in production.
    import threading

    s = Store(tmp_path / "t.db")
    errors = []

    def work(n):
        try:
            for i in range(40):
                job, dec = _job(f"w{n}-{i}@b.com")
                job_id = s.add_job(f"post {n}-{i}", "tg:x", job, dec, "drafted", key=f"k{n}-{i}")
                assert s.seen(f"k{n}-{i}")
                s.get_status(job_id)
                s.sent_last_24h()
        except Exception as e:  # noqa: BLE001 - collect whatever a thread hit
            errors.append(repr(e))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert s._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 8 * 40
