import pytest

from jobpipe.approvals import card_texts, handle_update, request_approval
from jobpipe.schemas import JobPost
from jobpipe.score import Decision
from jobpipe.store import Store

CHAT = 4242


class FakeBot:
    def __init__(self):
        self.calls = []

    def send_message(self, chat_id, text, buttons=None):
        self.calls.append(("message", chat_id, text, buttons))

    def send_document(self, chat_id, filename, data, caption=None):
        self.calls.append(("document", chat_id, filename))

    def answer_callback(self, cb_id, text=""):
        self.calls.append(("answer", text))

    def clear_buttons(self, chat_id, message_id):
        self.calls.append(("clear", message_id))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    s.add_job("post", "src", JobPost(is_job=True, apply_email="a@b.co"), Decision(action="skip"), "drafted")
    return s


def _cb(action, job_id=1, user=CHAT):
    return {"update_id": 9, "callback_query": {"id": "cb1", "from": {"id": user}, "data": f"{action}:{job_id}",
                                               "message": {"message_id": 77, "chat": {"id": CHAT}}}}


def test_request_approval_sends_files_then_card_with_buttons():
    bot = FakeBot()
    request_approval(bot, CHAT, 7, "hr@x.com", "AI Engineer - Sam", "Dear team", {"CV.pdf": b"x"})
    assert bot.calls[0] == ("document", CHAT, "CV.pdf")
    kind, chat, text, buttons = bot.calls[1]
    assert kind == "message" and "hr@x.com" in text and "AI Engineer - Sam" in text
    assert buttons == [[("✅ Send", "send:7:1"), ("✏️ Redo with notes", "redo:7:1"), ("❌ Skip", "skip:7:1")]]


def test_a_long_body_is_split_and_nothing_is_cut():
    parts = card_texts("a@b.co", "s", "x" * 9000)
    assert all(len(p) <= 4096 for p in parts) and "".join(parts).count("x") == 9000


def test_skip_marks_skipped_and_does_not_forward(store):
    bot, sent = FakeBot(), []
    handle_update(_cb("skip"), bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    assert store.get_status(1) == "skipped" and sent == []


def test_send_marks_approved_and_forwards_once_even_if_tapped_twice(store):
    bot, sent = FakeBot(), []
    for _ in range(2):
        handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    assert store.get_status(1) == "approved" and sent == [1]


def test_forward_failure_reverts_to_drafted_so_user_can_retry(store):
    bot = FakeBot()

    def boom(job_id):
        raise RuntimeError("n8n down")

    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=boom)
    assert store.get_status(1) == "drafted"
    assert any(c[0] == "answer" and "again" in c[1].lower() for c in bot.calls)


def test_taps_from_other_users_are_ignored(store):
    bot, sent = FakeBot(), []
    handle_update(_cb("send", user=555), bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    assert store.get_status(1) == "drafted" and sent == []


def test_non_callback_updates_and_garbage_data_are_ignored(store):
    bot, sent = FakeBot(), []
    handle_update({"update_id": 1, "message": {"text": "hi"}}, bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    bad = _cb("send"); bad["callback_query"]["data"] = "nonsense"
    handle_update(bad, bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    assert sent == [] and store.get_status(1) == "drafted"


def test_manual_apply_card_lists_links_and_role():
    from jobpipe.approvals import find_links, manual_apply_text
    text = "AI Automation, remote. Apply: https://forms.gle/abc123, or www.acme.com/jobs/7)."
    assert find_links(text) == ["https://forms.gle/abc123", "www.acme.com/jobs/7"]
    card = manual_apply_text("AI Automation", "Acme", "Remote", text)
    assert "apply manually" in card.lower() and "AI Automation" in card and "Acme" in card
    assert "https://forms.gle/abc123" in card


def test_manual_apply_card_without_link_says_so_and_stays_under_telegram_limit():
    from jobpipe.approvals import manual_apply_text, TELEGRAM_LIMIT
    card = manual_apply_text("AI Engineer", None, None, "x" * 9000)
    assert "no link found" in card.lower()
    assert len(card) <= TELEGRAM_LIMIT


def test_manual_card_text_is_cut_at_the_requested_length_on_a_word_boundary():
    from jobpipe.approvals import manual_apply_text
    card = manual_apply_text("AI Engineer", None, None, "word " * 400, max_chars=300)
    body = card.split("\n\n", 1)[1]
    assert len(body) <= 301 and body.endswith("…") and not body.endswith("wor…")


def test_the_daily_send_limit_is_enforced_when_you_tap_send(store):
    bot, sent = FakeBot(), []
    for n in range(2):  # two sends already done or in flight today
        jid = store.add_job(f"old {n}", "src", JobPost(is_job=True, apply_email=f"x{n}@b.co"), Decision(action="skip"), "drafted")
        store.set_status(jid, "approved")
        if n == 0:
            store.set_status(jid, "sent")
    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=sent.append, send_cap=2)
    assert sent == [] and store.get_status(1) == "drafted"
    assert any("limit" in c[1].lower() for c in bot.calls if c[0] == "answer")
    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=sent.append, send_cap=3)
    assert sent == [1]


def test_a_failing_answer_does_not_stop_the_send(store):
    class Flaky(FakeBot):
        def answer_callback(self, cb_id, text=""):
            raise RuntimeError("query is too old")
    bot, sent = Flaky(), []
    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=sent.append)
    assert sent == [1] and ("clear", 77) in bot.calls


def test_the_send_webhook_carries_the_shared_secret(monkeypatch):
    import httpx
    from jobpipe.approvals import post_send_webhook
    from jobpipe.config import Settings
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, json=json, headers=headers)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr("jobpipe.approvals.httpx.post", fake_post)
    post_send_webhook(Settings(_env_file=None, n8n_send_url="http://n8n/webhook/send", webhook_secret="readers", send_webhook_secret="s3cret"), 7)
    assert seen["url"] == "http://n8n/webhook/send" and seen["json"] == {"job_id": 7}
    assert seen["headers"]["X-Webhook-Secret"] == "s3cret"


def _msg(text, user=CHAT, reply_to=None):
    m = {"message_id": 90, "from": {"id": user}, "chat": {"id": CHAT}, "text": text}
    return {"update_id": 11, "message": m}


class RedoBot(FakeBot):
    def send_message(self, chat_id, text, buttons=None, force_reply=None):
        self.calls.append(("message", chat_id, text, buttons, force_reply))
        return {"message_id": 500}


def test_the_card_has_send_redo_and_skip_in_one_row():
    bot = FakeBot()
    request_approval(bot, CHAT, 7, "hr@x.com", "S", "Dear team", {})
    assert bot.calls[-1][3] == [[("✅ Send", "send:7:1"), ("✏️ Redo with notes", "redo:7:1"), ("❌ Skip", "skip:7:1")]]


def test_tapping_redo_asks_for_notes_and_waits(store, tmp_path):
    from jobpipe.approvals import RedoState
    bot, state, calls = RedoBot(), RedoState(tmp_path / "w.json"), []
    handle_update(_cb("redo"), bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: calls.append(a), state=state)
    assert calls == [] and state.peek()["job_id"] == 1 and state.peek()["message_id"] == 77
    ask = [c for c in bot.calls if c[0] == "message"][-1]
    assert "notes" in ask[2].lower() and ask[4]


def test_your_next_message_becomes_the_notes_and_starts_the_redo(store, tmp_path):
    from jobpipe.approvals import RedoState
    bot, state, calls = RedoBot(), RedoState(tmp_path / "w.json"), []
    kw = dict(bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: calls.append(a), state=state)
    handle_update(_cb("redo"), **kw)
    handle_update(_msg("stress RAG, I can start in January"), **kw)
    assert calls == [(1, "stress RAG, I can start in January", 77)] and state.peek() is None


def test_messages_are_ignored_unless_notes_are_awaited_and_from_you(store, tmp_path):
    from jobpipe.approvals import RedoState
    bot, state, calls = RedoBot(), RedoState(tmp_path / "w.json"), []
    kw = dict(bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: calls.append(a), state=state)
    handle_update(_msg("hello"), **kw)
    handle_update(_cb("redo"), **kw)
    handle_update(_msg("from a stranger", user=42), **kw)
    handle_update(_msg("/start"), **kw)
    assert calls == [] and state.peek() is not None


def test_cancel_stops_waiting_for_notes_and_long_notes_are_refused(store, tmp_path):
    from jobpipe.approvals import RedoState
    bot, state, calls = RedoBot(), RedoState(tmp_path / "w.json"), []
    kw = dict(bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: calls.append(a), state=state)
    handle_update(_cb("redo"), **kw)
    handle_update(_msg("x" * 700), **kw)
    assert calls == [] and state.peek() is not None and "600" in bot.calls[-1][2]
    handle_update(_msg("cancel"), **kw)
    assert state.peek() is None and calls == []


def test_redo_only_works_on_a_job_waiting_for_the_tap(store, tmp_path):
    from jobpipe.approvals import RedoState
    store.set_status(1, "skipped")
    bot, state = RedoBot(), RedoState(tmp_path / "w.json")
    handle_update(_cb("redo"), bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: None, state=state)
    assert state.peek() is None and ("answer", "Already skipped") in bot.calls


def test_retry_button_reuses_the_saved_notes(store, tmp_path):
    from jobpipe.approvals import RedoState
    bot, state, calls = RedoBot(), RedoState(tmp_path / "w.json"), []
    handle_update(_cb("retry"), bot=bot, store=store, chat_id=CHAT, forward=lambda j: None, redo=lambda *a: calls.append(a), state=state)
    assert calls == [(1, "", 77)]


def test_the_wait_survives_a_restart_and_expires(tmp_path):
    from jobpipe.approvals import RedoState
    now = [1000.0]
    a = RedoState(tmp_path / "w.json", clock=lambda: now[0])
    a.wait_for(3, 55)
    b = RedoState(tmp_path / "w.json", clock=lambda: now[0] + 10)
    assert b.peek()["job_id"] == 3
    c = RedoState(tmp_path / "w.json", clock=lambda: now[0] + 7200)
    assert c.peek() is None


def test_a_finished_redo_clears_the_old_card_and_a_failed_one_offers_retry():
    from jobpipe.approvals import run_redo
    bot = RedoBot()
    run_redo(bot, CHAT, 4, "start in January", 77, call=lambda job, notes: None)
    assert ("clear", 77) in bot.calls
    bot2 = RedoBot()

    def boom(job, notes):
        raise RuntimeError("the writer could not make a clean draft")

    run_redo(bot2, CHAT, 4, "start in January", 77, call=boom)
    kind, chat, text, buttons, _ = bot2.calls[-1]
    assert "Couldn't redo" in text and "clean draft" in text and buttons == [[("🔁 Retry", "retry:4")]]
    assert ("clear", 77) not in bot2.calls


def test_when_n8n_already_took_the_job_a_failed_forward_does_not_offer_a_second_send(store):
    bot = FakeBot()

    def took_it_then_timed_out(job_id):
        store.set_status(job_id, "sending")   # n8n fetched the draft before the answer got lost
        raise TimeoutError("no answer")

    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=took_it_then_timed_out)
    assert store.get_status(1) == "sending"
    texts = " ".join(c[1] if c[0] == "answer" else c[2] for c in bot.calls if c[0] in ("answer", "message"))
    assert "Sent folder" in texts and "tap again" not in texts.lower()
    handle_update(_cb("send"), bot=bot, store=store, chat_id=CHAT, forward=lambda j: pytest.fail("sent twice"))
