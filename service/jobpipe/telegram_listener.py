"""Telethon user-account listener: forwards channel posts to the n8n ingest webhook."""
import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Awaitable, Callable

import httpx
from telethon import TelegramClient, events

from jobpipe.config import Settings, get_settings, require_secrets
from jobpipe.health import beat

MIN_LENGTH = 40


def should_forward(text: str | None) -> bool:
    return bool(text) and len(text.strip()) >= MIN_LENGTH


def full_text(message) -> str:
    """The post, plus the links Telegram hides behind words ("Apply here") and buttons."""
    text = (message.message or "").encode("utf8", "replace").decode("utf8")  # half an emoji could never be sent on
    urls = [getattr(e, "url", None) for e in getattr(message, "entities", None) or []]
    for row in getattr(getattr(message, "reply_markup", None), "rows", None) or []:
        urls += [getattr(b, "url", None) for b in row.buttons]
    hidden = [u for u in dict.fromkeys(urls) if u and u not in text]
    return "\n".join([text, *hidden]) if text else ""


def parse_channels(raw: str) -> list[str]:
    return [c.strip() for c in raw.split(",") if c.strip()]


RETRY_DELAYS = (2, 5, 15)  # seconds between attempts to reach n8n
REPLAY_EVERY = 300
CATCH_UP_LIMIT = 200  # posts per channel and round; the rest follows in the next round
INGEST_TIMEOUT = 180  # n8n answers only when the service has handled the post, AI calls included


async def _post(http: httpx.AsyncClient, url: str, payload: dict, sleep, headers: dict | None = None) -> bool:
    for delay in (*RETRY_DELAYS, None):
        try:
            if (await http.post(url, json=payload, headers=headers)).is_success:
                return True
        except httpx.HTTPError:
            pass
        if delay is not None:
            await sleep(delay)
    return False


async def forward_post(http: httpx.AsyncClient, url: str, payload: dict, spool: Path, sleep=asyncio.sleep, headers: dict | None = None) -> bool:
    """Send one post to n8n. A non-2xx answer counts as a failure; after the retries the post is saved to disk, never dropped."""
    if await _post(http, url, payload, sleep, headers):
        return True
    spool.parent.mkdir(parents=True, exist_ok=True)
    with spool.open("a", encoding="utf8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    print(f"forward failed, saved for later: {payload['source']}", flush=True)
    return False


async def replay_pending(http: httpx.AsyncClient, url: str, spool: Path, sleep=asyncio.sleep, headers: dict | None = None) -> int:
    """Send the saved posts again; whatever still fails goes back to the file. Returns how many went through.
    The file is moved aside first, so a post saved while this runs lands in a fresh file and is not overwritten."""
    working = spool.with_name(spool.name + ".replaying")
    if not working.exists():  # it exists when a crash cut the last replay off: finish that one first
        if not spool.exists():
            return 0
        spool.replace(working)
    pending, bad = [], []
    for line in working.read_text(encoding="utf8").split("\n"):  # only our own newlines: a post may hold other line separators
        if line.strip():
            try:
                payload = json.loads(line)
            except ValueError:
                payload = None
            is_post = isinstance(payload, dict) and all(isinstance(payload.get(k), str) for k in ("text", "source"))
            (pending if is_post else bad).append(payload if is_post else line)
    if bad:
        with spool.with_name(spool.name + ".bad").open("a", encoding="utf8") as f:
            f.write("\n".join(bad) + "\n")
        print(f"{len(bad)} unreadable saved line(s) set aside", flush=True)
    left, sent = [], 0
    for payload in pending:
        if left or not await _post(http, url, payload, sleep, headers):  # n8n still down: keep the rest in order, do not hammer it
            left.append(payload)
        else:
            sent += 1
    if left:
        with spool.open("a", encoding="utf8") as f:
            f.write("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in left))
    working.unlink()
    return sent


class ChannelReader:
    """Reads each channel from the last post it handled, so posts published while this was off are fetched too.
    A live event only triggers a read: there is one path for every post, and none is forwarded twice."""

    def __init__(self, client, state: Path, forward: Callable[[dict], Awaitable]):
        self._client, self._state, self._forward = client, state, forward
        self._lock = asyncio.Lock()
        self._entities: dict = {}  # looking a name up counts against Telegram's limits, so once per run
        try:
            self._last: dict[str, int] = json.loads(state.read_text(encoding="utf8"))
        except (OSError, ValueError):
            self._last = {}

    def _remember(self, channel: str, message_id: int) -> None:
        self._last[channel] = message_id
        tmp = self._state.with_name(self._state.name + ".tmp")
        tmp.write_text(json.dumps(self._last), encoding="utf8")
        tmp.replace(self._state)

    async def catch_up(self, channel: str) -> None:
        async with self._lock:
            entity = self._entities.get(channel) or await self._client.get_entity(channel)
            self._entities[channel] = entity
            if channel not in self._last:  # first time: start from now, do not flood the owner with old posts
                newest = [m.id async for m in self._client.iter_messages(entity, limit=1)]
                self._remember(channel, newest[0] if newest else 0)
                return
            source = f"telegram:{getattr(entity, 'username', None) or getattr(entity, 'title', 'unknown')}"
            async for m in self._client.iter_messages(entity, limit=CATCH_UP_LIMIT, min_id=self._last[channel], reverse=True):
                if should_forward(m.message):
                    await self._forward({"text": full_text(m), "source": source})
                self._remember(channel, m.id)


async def run_listener(settings: Settings, channels: list[str]) -> None:
    session = str(settings.data_dir / "telegram")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(session, settings.telegram_api_id, settings.telegram_api_hash)
    http = httpx.AsyncClient(timeout=INGEST_TIMEOUT)
    headers = {"X-Webhook-Secret": settings.webhook_secret}
    spool = settings.data_dir / "telegram-pending.jsonl"

    async def forward(payload: dict) -> None:
        await forward_post(http, settings.n8n_ingest_url, payload, spool, headers=headers)

    reader = ChannelReader(client, settings.data_dir / "telegram-last-ids.json", forward)

    unreadable: set[str] = set()

    async def read(channel: str) -> None:
        try:
            await reader.catch_up(channel)
            unreadable.discard(channel)
        except Exception as exc:  # noqa: BLE001 - the next round reads from the same place
            unreadable.add(channel)
            print(f"reading {channel} failed: {exc!r}", flush=True)

    async def on_post(event, channel: str) -> None:
        await read(channel)

    for channel in channels:
        client.add_event_handler(partial(on_post, channel=channel), events.NewMessage(chats=[channel]))

    async def catch_up_loop():
        while True:
            for channel in channels:
                await read(channel)
            try:
                if sent := await replay_pending(http, settings.n8n_ingest_url, spool, headers=headers):
                    print(f"replayed {sent} saved post(s)", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"replay failed: {exc!r}", flush=True)
            await asyncio.sleep(REPLAY_EVERY)

    async def heartbeat_loop():
        while True:
            if client.is_connected() and not unreadable:
                beat(settings.data_dir, "listener")  # Docker's health check: stops on a lost connection or an unreadable channel
            await asyncio.sleep(60)

    await client.start()
    tasks = [asyncio.create_task(catch_up_loop()), asyncio.create_task(heartbeat_loop())]  # kept, or Python may drop them
    print(f"listening on {channels}", flush=True)
    try:
        await client.run_until_disconnected()
    finally:
        for task in tasks:
            task.cancel()


if __name__ == "__main__":
    s = get_settings()
    require_secrets(s, "WEBHOOK_SECRET")
    asyncio.run(run_listener(s, parse_channels(s.telegram_channels)))
