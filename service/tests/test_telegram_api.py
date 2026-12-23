import json

import httpx
import pytest

from jobpipe.telegram_api import TelegramBot, TelegramError


def _bot(handler):
    return TelegramBot("TOKEN", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_send_message_with_buttons_posts_inline_keyboard():
    seen = {}

    def handler(req):
        seen["url"], seen["body"] = str(req.url), json.loads(req.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    _bot(handler).send_message(42, "hi", buttons=[[("Yes", "y:1"), ("No", "n:1")]])
    assert seen["url"] == "https://api.telegram.org/botTOKEN/sendMessage"
    assert seen["body"]["chat_id"] == 42
    assert seen["body"]["reply_markup"] == {
        "inline_keyboard": [[{"text": "Yes", "callback_data": "y:1"}, {"text": "No", "callback_data": "n:1"}]]}


def test_api_error_raises_with_description():
    bot = _bot(lambda req: httpx.Response(400, json={"ok": False, "description": "Bad Request: nope"}))
    with pytest.raises(TelegramError, match="nope"):
        bot.send_message(1, "x")


def test_send_document_is_multipart_with_filename():
    seen = {}

    def handler(req):
        seen["ct"], seen["raw"] = req.headers["content-type"], req.content
        return httpx.Response(200, json={"ok": True, "result": {}})

    _bot(handler).send_document(1, "CV.pdf", b"%PDF-1")
    assert seen["ct"].startswith("multipart/form-data") and b'filename="CV.pdf"' in seen["raw"]


def _flaky(responses, sleeps):
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        r = responses[min(calls["n"] - 1, len(responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    bot = TelegramBot("T", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append)
    return bot, calls


OK = httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})


def test_retries_a_non_json_gateway_error_then_succeeds():
    sleeps = []
    bot, calls = _flaky([httpx.Response(502, text="<html>Bad Gateway</html>"), OK], sleeps)
    assert bot.send_message(1, "x") == {"message_id": 1}
    assert calls["n"] == 2 and len(sleeps) == 1


def test_retries_a_timeout_then_succeeds():
    bot, calls = _flaky([httpx.ReadTimeout("slow"), httpx.ConnectError("down"), OK], [])
    assert bot.send_message(1, "x") == {"message_id": 1}
    assert calls["n"] == 3


def test_honours_retry_after_on_rate_limit():
    sleeps = []
    limited = httpx.Response(429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 3}})
    bot, _ = _flaky([limited, OK], sleeps)
    bot.send_message(1, "x")
    assert sleeps == [3]


def test_does_not_retry_a_definite_rejection():
    bot, calls = _flaky([httpx.Response(400, json={"ok": False, "description": "Bad Request: nope"})], [])
    with pytest.raises(TelegramError, match="nope"):
        bot.send_message(1, "x")
    assert calls["n"] == 1


def test_gives_up_after_three_attempts():
    bot, calls = _flaky([httpx.Response(502, text="bad")], [])
    with pytest.raises(TelegramError):
        bot.send_message(1, "x")
    assert calls["n"] == 3


def test_get_updates_asks_for_messages_as_well_as_taps():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"ok": True, "result": []})

    _bot(handler).get_updates(None)
    assert set(seen["body"]["allowed_updates"]) == {"callback_query", "message"}


def test_send_message_can_ask_for_a_reply():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    _bot(handler).send_message(42, "notes?", force_reply="Your notes")
    assert seen["body"]["reply_markup"] == {"force_reply": True, "input_field_placeholder": "Your notes"}
