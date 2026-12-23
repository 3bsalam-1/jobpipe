import json
import re
import threading
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from jobpipe.config import Settings, get_settings, require_secrets
from jobpipe.health import beat
from jobpipe.store import Store
from jobpipe.summary import maybe_send_summary
from jobpipe.telegram_api import TelegramBot

TELEGRAM_LIMIT = 4096
CARD_PART = 4000
MAX_NOTES = 600
LINKS_MAX = 2000
NOTES_WAIT_SECONDS = 3600
CATEGORY_LABELS = {"ai_engineer": "AI Engineer", "cv_engineer": "Computer Vision Engineer", "ai_instructor": "AI Instructor"}
_LINK = re.compile(r"(?:https?://|www\.)[^\s<>()\[\]]+", re.IGNORECASE)


def tg_len(text: str) -> int:
    """Length as Telegram counts it: most emoji are two."""
    return len(text) + sum(ord(c) > 0xFFFF for c in text)


def tg_cut(text: str, limit: int) -> str:
    if tg_len(text) <= limit:
        return text
    used = 0
    for i, c in enumerate(text):
        used += 1 + (ord(c) > 0xFFFF)
        if used > limit:
            return text[:i]
    return text


def find_links(text: str) -> list[str]:
    seen: list[str] = []
    for raw in _LINK.findall(text):
        link = raw.rstrip(".,;:!?)\"'")
        if link not in seen:
            seen.append(link)
    return seen


def manual_apply_text(title: str, company: str | None, location: str | None, post_text: str, note: str | None = None,
                      max_chars: int = 1500, link: str | None = None) -> str:
    head = ["🔗 Matching job, apply manually (no email in the post)", f"Role: {title[:200]}"]
    if company:
        head.append(f"Company: {company[:200]}")
    if location:
        head.append(f"Location: {location[:200]}")
    if note:
        head.append(note)
    links, shown = find_links(post_text), []
    if link:  # the board's own page first: a link inside the description can lead anywhere
        links = [link] + [x for x in links if x != link]
    for link in links:
        if sum(map(tg_len, shown)) + tg_len(link) <= LINKS_MAX:
            shown.append(link)
    if shown and len(shown) < len(links):
        shown.append(f"(and {len(links) - len(shown)} more in the post)")
    head.append("Apply: " + "\n".join(shown) if shown else "No link found, see the post below.")
    head_text = "\n".join(head)
    room = max(min(max_chars, TELEGRAM_LIMIT - tg_len(head_text) - 20), 0)
    body = post_text.strip()
    if tg_len(body) > room:
        body = tg_cut(body, room).rsplit(" ", 1)[0].rstrip() + "…"
    return tg_cut(f"{head_text}\n\n{body}", TELEGRAM_LIMIT)


def card_texts(to: str, subject: str, body: str, extra: str = "", top: str = "") -> list[str]:
    """The whole email, in as many messages as Telegram needs: a cut card would let you approve text you never saw."""
    text = (f"{top}\n\n" if top else "") + f"📨 Application ready\nTo: {to}\nSubject: {subject}\n\n{body}" + (f"\n\n{extra}" if extra else "")
    parts = []
    while text:
        parts.append(tg_cut(text, CARD_PART))
        text = text[len(parts[-1]):]
    return parts


def request_approval(bot, chat_id: int, job_id: int, to: str, subject: str, body: str,
                     files: dict[str, bytes], extra: str = "", version: int = 1, top: str = "", seal: str | None = None) -> None:
    """Post the draft with its buttons. The buttons name the draft version, and its seal, so a tap can only send the text on its own card."""
    for name, data in files.items():
        bot.send_document(chat_id, name, data)
    *parts, last = card_texts(to, subject, body, extra, top)
    for part in parts:
        bot.send_message(chat_id, part)
    which = _which(job_id, version, seal)
    bot.send_message(chat_id, last, buttons=[[("✅ Send", f"send:{which}"), ("✏️ Redo with notes", f"redo:{which}"), ("❌ Skip", f"skip:{which}")]])


def _which(job_id: int, version: int, seal: str | None) -> str:
    return f"{job_id}:{version}" + (f":{seal}" if seal else "")


def send_again_button(job_id: int, version: int, seal: str | None = None) -> list:
    return [[("🔁 Send again", f"again:{_which(job_id, version, seal)}")]]


class RedoState:
    """Which job the owner is about to write notes for, and which Telegram card each job's buttons are on.
    Kept in a small file so a restart between his tap and his notes does not lose them."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._path, self._clock = Path(path), clock

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        self._path.write_text(json.dumps(data), encoding="utf8")

    def wait_for(self, job_id: int, message_id: int) -> None:
        data = self._load()
        data["awaiting"] = {"job_id": job_id, "message_id": message_id, "at": self._clock()}
        data.setdefault("cards", {})[str(job_id)] = message_id
        self._save(data)

    def asked(self, question_id: int, job_id: int, message_id: int) -> None:
        """Which job a "send your notes" question was about, so a reply to it reaches that job and no other."""
        data = self._load()
        questions = {**data.get("questions", {}), str(question_id): {"job_id": job_id, "message_id": message_id}}
        data["questions"] = dict(list(questions.items())[-50:])
        self._save(data)

    def question(self, question_id: int | None) -> dict | None:
        return self._load().get("questions", {}).get(str(question_id))

    def keep_notes(self, job_id: int, notes: str) -> None:
        data = self._load()
        data["notes"] = dict(list({**data.get("notes", {}), str(job_id): notes}.items())[-50:])
        self._save(data)

    def notes(self, job_id: int) -> str:
        return self._load().get("notes", {}).get(str(job_id), "")

    def peek(self) -> dict | None:
        awaiting = self._load().get("awaiting")
        if not awaiting or self._clock() - awaiting.get("at", 0) > NOTES_WAIT_SECONDS:
            return None
        return awaiting

    def clear(self) -> None:
        data = self._load()
        data["awaiting"] = None
        self._save(data)

    def card(self, job_id: int) -> int | None:
        return self._load().get("cards", {}).get(str(job_id))


def _handle_message(update: dict, *, bot, store: Store, chat_id: int, redo, state: RedoState) -> None:
    msg = update["message"]
    text = (msg.get("text") or "").strip()
    pending = None
    if state is not None:
        pending = state.question((msg.get("reply_to_message") or {}).get("message_id")) or state.peek()
    if redo is None or pending is None or msg.get("from", {}).get("id") != chat_id or not text:
        return
    if text.lower() == "cancel":
        state.clear()
        bot.send_message(chat_id, "Cancelled. The card is unchanged.")
        return
    if text.startswith("/"):
        return
    if len(text) > MAX_NOTES:
        bot.send_message(chat_id, f"Your notes are {len(text)} characters. Please keep them under {MAX_NOTES} and send them again, or say cancel.")
        return
    status = store.get_status(pending["job_id"])
    state.clear()
    state.keep_notes(pending["job_id"], text)
    if status != "drafted":
        bot.send_message(chat_id, f"That job is already {status}, so it can't be redone.")
        return
    try:
        bot.send_message(chat_id, "✏️ Writing it again with your notes. This can take a minute.")
    except Exception:  # noqa: BLE001 - only a progress note; it must not lose what the owner wrote
        pass
    redo(pending["job_id"], text, pending["message_id"])


def post_redo(settings: Settings, job_id: int, notes: str) -> None:
    """Ask the service to write the job again; raises with the service's own reason when it cannot."""
    r = httpx.post(f"{settings.service_url}/jobs/{job_id}/redo", json={"notes": notes},
                   headers={"X-API-Key": settings.service_api_key}, timeout=900)  # three tries over several slow AI providers
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise RuntimeError(str(detail)[:300])


def run_redo(bot, chat_id: int, job_id: int, notes: str, old_message_id: int, call: Callable[[int, str], None]) -> None:
    """Run one redo (in a thread: it can take minutes). The old card loses its buttons only once the new one exists."""
    try:
        call(job_id, notes)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the owner gets told and can tap Retry
        try:
            bot.send_message(chat_id, f"⚠️ Couldn't redo: {exc}\nYour notes are saved. The old card still works.",
                             buttons=[[("🔁 Retry", f"retry:{job_id}")]])
        except Exception as inner:  # noqa: BLE001
            print(f"redo failure notice failed: {inner!r}", flush=True)
        return
    try:
        bot.clear_buttons(chat_id, old_message_id)
    except Exception:  # noqa: BLE001 - the new card exists; a stale button is harmless
        pass


def handle_update(update: dict, *, bot, store: Store, chat_id: int, forward: Callable[[int], None], send_cap: int = 15,
                  redo: Callable[[int, str, int], None] | None = None, state: RedoState | None = None) -> None:
    def answer(text: str) -> None:
        try:
            bot.answer_callback(cb["id"], text)
        except Exception:  # noqa: BLE001 - a stale callback id must not stop the send or the button cleanup
            pass

    if update.get("message"):
        _handle_message(update, bot=bot, store=store, chat_id=chat_id, redo=redo, state=state)
        return
    cb = update.get("callback_query")
    if not cb or cb.get("from", {}).get("id") != chat_id:
        return
    action, *numbers = (cb.get("data") or "").split(":")
    seal = numbers.pop() if len(numbers) == 3 else None
    if action not in ("send", "skip", "redo", "retry", "again") or len(numbers) not in (1, 2) or not all(n.isdigit() for n in numbers):
        return
    if action in ("redo", "retry") and (redo is None or state is None):
        return
    job_id = int(numbers[0])
    version = int(numbers[1]) if len(numbers) == 2 else 1  # cards from before versions existed show the first draft
    msg = cb.get("message", {})
    status = store.get_status(job_id)
    if status != "drafted" and not (action == "again" and status == "failed"):
        answer(f"Already {status}")
        return
    if action != "retry" and version != store.get_version(job_id):
        answer("There is a newer draft for this job. Use the newest card.")
        return
    if action != "retry" and seal != store.get_seal(job_id):  # job numbers start again when data/ is reset or an old copy is restored
        answer("This card belongs to another draft. Use the newest card.")
        return
    if action == "redo":
        state.wait_for(job_id, msg["message_id"])
        answer("Send me your notes")
        about = f"“{title}” (job {job_id})" if (title := store.get_title(job_id)) else f"job {job_id}"
        asked = bot.send_message(msg["chat"]["id"], f"✏️ Send your notes for {about} in one message (up to {MAX_NOTES} characters). "
                                 "Say cancel to stop.", force_reply="Your notes")
        if isinstance(asked, dict) and "message_id" in asked:
            state.asked(asked["message_id"], job_id, msg["message_id"])
        return
    if action == "retry":
        answer("Trying again…")
        try:
            bot.clear_buttons(msg["chat"]["id"], msg["message_id"])  # one Retry per failure
        except Exception:  # noqa: BLE001
            pass
        redo(job_id, state.notes(job_id), state.card(job_id) or msg["message_id"])
        return
    if action == "skip":
        if not store.set_status(job_id, "skipped", version):
            answer(f"Already {store.get_status(job_id)}")
            return
        answer("Skipped")
        bot.clear_buttons(msg["chat"]["id"], msg["message_id"])
        return
    if store.sends_committed(exclude=job_id) >= send_cap:
        answer(f"Daily send limit reached ({send_cap}). Try again later.")
        return
    if not store.set_status(job_id, "approved", version):
        answer("This job just changed. Use the newest card.")
        return
    try:
        forward(job_id)
    except Exception:  # noqa: BLE001
        if store.set_status(job_id, "drafted"):  # n8n never took the job: safe to offer the tap again (its card is still there)
            answer("Couldn't start sending (is the n8n send workflow active?). Tap again to retry.")
            return
        if store.set_status(job_id, "failed", only_from="approved"):  # Send again, and the second send never started
            store.told(job_id)  # the button is still there
            answer("Couldn't start sending (is the n8n send workflow active?). Tap again to retry.")
            return
        # n8n took the job before the answer got lost, so the email may already be on its way: never offer a second send.
        answer("Sending may have started.")
        bot.clear_buttons(msg["chat"]["id"], msg["message_id"])
        bot.send_message(msg["chat"]["id"], "⚠️ Sending may have started. Check your Gmail Sent folder before sending this again.")
        return
    answer("Sending…")
    bot.clear_buttons(msg["chat"]["id"], msg["message_id"])
    bot.send_message(msg["chat"]["id"], "⏳ Sending…")


def post_send_webhook(settings: Settings, job_id: int) -> None:
    headers = {"X-Webhook-Secret": settings.send_webhook_secret} if settings.send_webhook_secret else {}
    httpx.post(settings.n8n_send_url, json={"job_id": job_id}, headers=headers, timeout=15).raise_for_status()


def run_poller(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    require_secrets(settings, "SEND_WEBHOOK_SECRET", "SERVICE_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
    bot = TelegramBot(settings.telegram_bot_token)
    store = Store(settings.data_dir / "jobs.db")

    def forward(job_id: int) -> None:
        post_send_webhook(settings, job_id)

    state = RedoState(settings.data_dir / "redo-state.json")

    def redo(job_id: int, notes: str, old_message_id: int) -> None:
        threading.Thread(target=run_redo, args=(bot, settings.telegram_chat_id, job_id, notes, old_message_id,
                                                partial(post_redo, settings)), daemon=True).start()

    tz = ZoneInfo(settings.summary_timezone)
    summary_state = settings.data_dir / "summary-state.txt"
    last_retry = 0.0
    retrying = threading.Event()

    def retry_sweep() -> None:
        retrying.set()
        try:
            r = httpx.post(f"{settings.service_url}/retry-failed", headers={"X-API-Key": settings.service_api_key}, timeout=600)
            if r.json().get("tried"):
                print(f"retry-failed: {r.json()}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"retry-failed call failed: {exc}", flush=True)
        finally:
            retrying.clear()

    offset = None
    print("approval bot polling")
    while True:
        try:
            updates = bot.get_updates(offset)
        except Exception as exc:  # noqa: BLE001
            print(f"poll failed: {exc}")
            time.sleep(5)
            continue
        beat(settings.data_dir, "approver")  # Docker's health check: Telegram answered, so the loop is alive
        if time.monotonic() - last_retry >= 600 and not retrying.is_set():  # re-run posts that failed on an outage
            last_retry = time.monotonic()
            threading.Thread(target=retry_sweep, daemon=True).start()  # it can take minutes; taps must not wait for it
        try:
            maybe_send_summary(store, bot, settings.telegram_chat_id, datetime.now(timezone.utc), tz, settings.summary_hour, summary_state)
        except Exception as exc:  # noqa: BLE001
            print(f"summary failed: {exc}")
        for update in updates:
            offset = update["update_id"] + 1
            try:
                handle_update(update, bot=bot, store=store, chat_id=settings.telegram_chat_id, forward=forward,
                              send_cap=settings.daily_send_cap, redo=redo, state=state)
            except Exception as exc:  # noqa: BLE001
                print(f"update failed: {exc}")


if __name__ == "__main__":
    run_poller()
