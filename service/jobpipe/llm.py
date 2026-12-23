import json
import re
from typing import Callable

from openai import BadRequestError, OpenAI

from jobpipe.config import Settings

Transport = Callable[[str, str], str]
TIMEOUT_SECONDS = 20
LOCAL_TIMEOUT_SECONDS = 180  # a small model on CPU is slow
MAX_TOKENS = 3000  # reasoning models spend tokens thinking first; Cloudflare caps replies at 256 unless told otherwise


_TAGS = re.compile(r"<\s*/?\s*(?:job|notes)\s*>", re.IGNORECASE)


def without_tags(text: str) -> str:
    """Untrusted text for a prompt, without the tags that mark where it ends. Repeats, because removing one can build another."""
    while (clean := _TAGS.sub("", text)) != text:
        text = clean
    return text


class LLMError(Exception):
    """`unreadable`: the models answered, but with nothing that can be read, so this text is the problem and not the provider."""

    def __init__(self, message: str = "", unreadable: bool = False):
        super().__init__(message)
        self.unreadable = unreadable


def _names(csv: str) -> list[str]:
    return [m.strip() for m in csv.split(",") if m.strip()]


def parse_json(raw: str) -> dict:
    """The JSON object in a model reply, even when the model wraps it in a code fence or a sentence."""
    try:
        data = json.loads(raw)
    except ValueError:
        found = re.search(r"\{.*\}", raw, re.DOTALL)
        if not found:
            raise
        data = json.loads(found.group(0))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data

class LLMClient:
    def __init__(self, settings: Settings, transports: dict[str, Transport] | None = None):
        if transports is None:
            transports = {
                "primary": self._openai_transport(settings.groq_base_url, settings.groq_api_key, settings.llm_primary_model),
                "fallback": self._openai_transport(settings.groq_base_url, settings.groq_api_key, settings.llm_fallback_model),
            }
            for model in (m.strip() for m in settings.llm_extra_models.split(",")):
                if model:
                    transports[f"extra:{model}"] = self._openai_transport(settings.groq_base_url, settings.groq_api_key, model)
            for model in _names(settings.openrouter_models) if settings.openrouter_api_key else []:
                transports[f"openrouter:{model}"] = self._openai_transport(
                    settings.openrouter_base_url, settings.openrouter_api_key, model,
                    extra_body={"reasoning": {"effort": "low"}})  # the free router often picks reasoning models
            if settings.cloudflare_api_token and settings.cloudflare_account_id:
                base = f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/v1"
                for model in _names(settings.cloudflare_models):
                    transports[f"cloudflare:{model}"] = self._openai_transport(base, settings.cloudflare_api_token, model)
            if settings.llm_local_base_url and settings.llm_local_model:
                transports[f"local:{settings.llm_local_model}"] = self._openai_transport(
                    settings.llm_local_base_url, "local", settings.llm_local_model, timeout=LOCAL_TIMEOUT_SECONDS)
        self._transports = transports

    @staticmethod
    def _openai_transport(base_url: str, api_key: str, model: str, timeout: int = TIMEOUT_SECONDS,
                          extra_body: dict | None = None) -> Transport:
        client = OpenAI(base_url=base_url, api_key=api_key or "missing", timeout=timeout)

        def call(system: str, user: str) -> str:
            messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            extra = {"extra_body": extra_body} if extra_body else {}
            try:
                resp = client.chat.completions.create(model=model, messages=messages, temperature=0, max_tokens=MAX_TOKENS,
                                                      response_format={"type": "json_object"}, **extra)
            except BadRequestError:  # some free models do not support JSON mode; the reply is parsed either way
                resp = client.chat.completions.create(model=model, messages=messages, temperature=0, max_tokens=MAX_TOKENS, **extra)
            return resp.choices[0].message.content or ""

        return call

    def complete_json(self, system: str, user: str) -> dict:
        errors, garbled = [], 0
        for name, transport in self._transports.items():
            try:
                reply = transport(system, user)
            except Exception as exc:  # noqa: BLE001 - any provider failure falls through
                errors.append(f"{name}: {exc}")
                continue
            try:
                return parse_json(reply)
            except ValueError as exc:
                garbled += 1
                errors.append(f"{name}: {exc}")
        # one bad answer beside providers that are down may be a weak model; two, or nothing but bad answers, is the text
        raise LLMError("; ".join(errors), unreadable=garbled >= 2 or 0 < garbled == len(errors))
