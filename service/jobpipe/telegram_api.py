import time
from typing import Callable

import httpx


class TelegramError(Exception):
    pass


class TelegramRejected(TelegramError):
    """Telegram refused this message itself (too long, for example): sending it again cannot help."""


class TelegramBot:
    """Thin Bot API client. Long polling only, so no public URL is needed."""

    def __init__(self, token: str, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep, attempts: int = 3):
        self._base = f"https://api.telegram.org/bot{token}"
        self._http = client or httpx.Client(timeout=45)
        self._sleep, self._attempts = sleep, attempts

    def _call(self, method: str, **kwargs):
        """Retry network errors, 5xx and rate limits; a definite rejection (4xx) is raised at once."""
        last: Exception | None = None
        for attempt in range(self._attempts):
            wait = 2.0 * (attempt + 1)
            try:
                resp = self._http.post(f"{self._base}/{method}", **kwargs)
            except httpx.TransportError as exc:  # timeouts, connection resets, DNS
                last = TelegramError(f"{method}: {type(exc).__name__}")
            else:
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if data and data.get("ok"):
                    return data["result"]
                description = (data or {}).get("description", f"{method} failed (HTTP {resp.status_code})")
                last = TelegramError(description)
                if resp.status_code == 429:
                    wait = min(float((data or {}).get("parameters", {}).get("retry_after", wait)), 30.0)
                elif resp.status_code < 500 and data is not None:
                    # 400 is about this message; 401 and 403 are about the token or the chat
                    raise TelegramRejected(description) if resp.status_code == 400 else last
            if attempt < self._attempts - 1:
                self._sleep(wait)
        raise last

    def send_message(self, chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None,
                     force_reply: str | None = None):
        payload: dict = {"chat_id": chat_id, "text": text}
        if force_reply:  # Telegram opens the reply box for the person, with this hint inside it
            payload["reply_markup"] = {"force_reply": True, "input_field_placeholder": force_reply}
        elif buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        return self._call("sendMessage", json=payload)

    def send_document(self, chat_id: int, filename: str, data: bytes, caption: str | None = None):
        form = {"chat_id": str(chat_id), **({"caption": caption} if caption else {})}
        return self._call("sendDocument", data=form, files={"document": (filename, data, "application/pdf")})

    def get_updates(self, offset: int | None, timeout: int = 30) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["callback_query", "message"]}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", json=payload)

    def answer_callback(self, callback_id: str, text: str = ""):
        return self._call("answerCallbackQuery", json={"callback_query_id": callback_id, "text": text})

    def clear_buttons(self, chat_id: int, message_id: int):
        return self._call("editMessageReplyMarkup", json={"chat_id": chat_id, "message_id": message_id,
                                                          "reply_markup": {"inline_keyboard": []}})
