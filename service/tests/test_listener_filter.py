from jobpipe.telegram_listener import parse_channels, should_forward

JOB = "We're hiring a Junior AI Engineer in Cairo. Requirements: Python, PyTorch. Send your CV to hr@example.com " * 2


def test_short_chat_not_forwarded():
    assert should_forward("ok thanks") is False


def test_job_post_forwarded():
    assert should_forward(JOB) is True


def test_none_not_forwarded():
    assert should_forward(None) is False


def test_parse_channels():
    assert parse_channels("jobs_eg, @ai_jobs ,") == ["jobs_eg", "@ai_jobs"]
    assert parse_channels("") == []


import json

import httpx
import pytest

from jobpipe.telegram_listener import forward_post, replay_pending

URL = "http://n8n/webhook/ingest"
PAYLOAD = {"text": "We are hiring an AI Engineer in Cairo, send your CV please", "source": "telegram:x"}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _nosleep(_):
    return None


@pytest.mark.anyio
async def test_a_server_error_is_retried_and_then_succeeds(tmp_path):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(502 if len(calls) < 3 else 200)

    async with _client(handler) as http:
        assert await forward_post(http, URL, PAYLOAD, tmp_path / "p.jsonl", sleep=_nosleep) is True
    assert len(calls) == 3 and not (tmp_path / "p.jsonl").exists()


@pytest.mark.anyio
async def test_a_post_that_keeps_failing_is_saved_for_later_not_dropped(tmp_path):
    async with _client(lambda req: httpx.Response(404)) as http:  # n8n workflow inactive
        assert await forward_post(http, URL, PAYLOAD, tmp_path / "p.jsonl", sleep=_nosleep) is False
    assert [json.loads(l) for l in (tmp_path / "p.jsonl").read_text(encoding="utf8").splitlines()] == [PAYLOAD]


@pytest.mark.anyio
async def test_saved_posts_are_replayed_when_n8n_is_back_and_kept_if_not(tmp_path):
    spool = tmp_path / "p.jsonl"
    spool.write_text(json.dumps(PAYLOAD) + "\n" + json.dumps({**PAYLOAD, "text": "second post " * 5}) + "\n", encoding="utf8")
    async with _client(lambda req: httpx.Response(500)) as down:
        assert await replay_pending(down, URL, spool, sleep=_nosleep) == 0
    assert len(spool.read_text(encoding="utf8").splitlines()) == 2          # nothing lost while n8n is down
    seen = []
    async with _client(lambda req: seen.append(json.loads(req.content)) or httpx.Response(200)) as up:
        assert await replay_pending(up, URL, spool, sleep=_nosleep) == 2
    assert len(seen) == 2 and not spool.exists()


@pytest.mark.anyio
async def test_posts_carry_the_shared_secret_header_when_one_is_configured(tmp_path):
    seen = []
    async with _client(lambda req: seen.append(req.headers.get("x-webhook-secret")) or httpx.Response(200)) as http:
        await forward_post(http, URL, PAYLOAD, tmp_path / "p.jsonl", sleep=_nosleep, headers={"X-Webhook-Secret": "s3cret"})
        (tmp_path / "q.jsonl").write_text(json.dumps(PAYLOAD) + "\n", encoding="utf8")
        await replay_pending(http, URL, tmp_path / "q.jsonl", sleep=_nosleep, headers={"X-Webhook-Secret": "s3cret"})
    assert seen == ["s3cret", "s3cret"]


@pytest.mark.anyio
async def test_a_post_saved_while_the_backlog_is_being_resent_is_not_lost(tmp_path):
    spool = tmp_path / "p.jsonl"
    spool.write_text(json.dumps(PAYLOAD) + "\n", encoding="utf8")
    newer = {**PAYLOAD, "text": "a post that arrived during the replay " * 3}

    async def handler(req):
        with spool.open("a", encoding="utf8") as f:
            f.write(json.dumps(newer) + "\n")
        return httpx.Response(200)

    async with _client(handler) as http:
        assert await replay_pending(http, URL, spool, sleep=_nosleep) == 1
    assert [json.loads(l) for l in spool.read_text(encoding="utf8").splitlines()] == [newer]


@pytest.mark.anyio
async def test_a_replay_cut_off_by_a_crash_is_picked_up_again(tmp_path):
    spool = tmp_path / "p.jsonl"
    (tmp_path / "p.jsonl.replaying").write_text(json.dumps(PAYLOAD) + "\n", encoding="utf8")
    async with _client(lambda req: httpx.Response(200)) as http:
        assert await replay_pending(http, URL, spool, sleep=_nosleep) == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.anyio
async def test_a_half_written_line_does_not_block_the_saved_posts(tmp_path):
    spool = tmp_path / "p.jsonl"
    spool.write_text('{"text": "cut o\n' + json.dumps(PAYLOAD) + "\n", encoding="utf8")
    async with _client(lambda req: httpx.Response(200)) as http:
        assert await replay_pending(http, URL, spool, sleep=_nosleep) == 1
    assert "cut o" in (tmp_path / "p.jsonl.bad").read_text(encoding="utf8")


class FakeTelegram:
    def __init__(self, posts):
        self.posts = posts  # {id: text}

    async def get_entity(self, channel):
        from types import SimpleNamespace
        return SimpleNamespace(username=channel, title="x")

    async def iter_messages(self, entity, limit=None, min_id=0, reverse=False):
        from types import SimpleNamespace
        ids = sorted((i for i in self.posts if i > min_id), reverse=not reverse)
        for i in ids[:limit]:
            yield SimpleNamespace(id=i, message=self.posts[i])


@pytest.mark.anyio
async def test_posts_published_while_the_listener_was_off_are_fetched_once(tmp_path):
    from jobpipe.telegram_listener import ChannelReader
    sent = []

    async def forward(payload):
        sent.append(payload)

    tg = FakeTelegram({1: JOB + "old", 2: JOB + "older"})
    await ChannelReader(tg, tmp_path / "last.json", forward).catch_up("jobs")
    assert sent == []                                              # the first run only notes where the channel is
    tg.posts.update({3: JOB + "three", 4: "short", 5: JOB + "five", 6: None})
    reader = ChannelReader(tg, tmp_path / "last.json", forward)    # restarted after being off
    await reader.catch_up("jobs")
    await reader.catch_up("jobs")
    assert [p["text"] for p in sent] == [JOB + "three", JOB + "five"] and sent[0]["source"] == "telegram:jobs"


@pytest.mark.anyio
async def test_an_empty_channel_still_forwards_its_first_post(tmp_path):
    from jobpipe.telegram_listener import ChannelReader
    sent = []

    async def forward(payload):
        sent.append(payload)

    tg = FakeTelegram({})
    reader = ChannelReader(tg, tmp_path / "last.json", forward)
    await reader.catch_up("jobs")
    tg.posts[1] = JOB
    await reader.catch_up("jobs")
    assert len(sent) == 1
