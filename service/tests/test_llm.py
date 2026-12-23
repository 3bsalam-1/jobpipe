import pytest

from jobpipe.config import Settings
from jobpipe.llm import LLMClient, LLMError


def _client(primary, fallback):
    return LLMClient(Settings(_env_file=None), transports={"primary": primary, "fallback": fallback})


def _boom(system, user):
    raise TimeoutError("slow")


def test_primary_success():
    calls = []

    def fallback(system, user):
        calls.append(1)
        return '{"from": "fallback"}'

    out = _client(lambda s, u: '{"from": "primary"}', fallback).complete_json("s", "u")
    assert out == {"from": "primary"}
    assert calls == []


def test_fallback_on_primary_error():
    out = _client(_boom, lambda s, u: '{"from": "fallback"}').complete_json("s", "u")
    assert out == {"from": "fallback"}


def test_invalid_json_triggers_fallback():
    out = _client(lambda s, u: "not json", lambda s, u: '{"ok": 1}').complete_json("s", "u")
    assert out == {"ok": 1}


def test_both_fail_raises_llm_error():
    with pytest.raises(LLMError):
        _client(_boom, lambda s, u: "[1, 2]").complete_json("s", "u")


def test_fallback_uses_groq_with_second_model(monkeypatch):
    calls = []
    monkeypatch.setattr(LLMClient, "_openai_transport",
                        staticmethod(lambda base_url, key, model: calls.append((base_url, key, model)) or (lambda s, u: "{}")))
    LLMClient(Settings(_env_file=None, groq_api_key="k", llm_primary_model="m1", llm_fallback_model="m2", llm_extra_models=""))
    assert calls == [("https://api.groq.com/openai/v1", "k", "m1"), ("https://api.groq.com/openai/v1", "k", "m2")]


def test_extra_models_are_tried_after_primary_and_fallback_fail():
    seen = []

    def third(system, user):
        seen.append("third")
        return '{"from": "third"}'

    client = LLMClient(Settings(_env_file=None), transports={"primary": _boom, "fallback": _boom, "extra:qwen": third})
    assert client.complete_json("s", "u") == {"from": "third"} and seen == ["third"]


def test_settings_build_one_transport_per_configured_extra_model():
    s = Settings(_env_file=None, groq_api_key="k", llm_extra_models="qwen/qwen3.8-27b, allam-2-7b")
    assert list(LLMClient(s)._transports) == ["primary", "fallback", "extra:qwen/qwen3.8-27b", "extra:allam-2-7b"]


def test_a_local_model_is_the_last_resort_when_configured():
    s = Settings(_env_file=None, groq_api_key="k", llm_extra_models="", llm_local_base_url="http://ollama:11434/v1", llm_local_model="qwen3:4b")
    assert list(LLMClient(s)._transports) == ["primary", "fallback", "local:qwen3:4b"]
    assert "local:qwen3:4b" not in LLMClient(Settings(_env_file=None, groq_api_key="k", llm_extra_models=""))._transports


def test_openrouter_and_cloudflare_join_the_chain_only_when_keys_are_set():
    plain = LLMClient(Settings(_env_file=None, groq_api_key="g"))
    assert [n for n in plain._transports if n.startswith(("openrouter", "cloudflare"))] == []
    both = LLMClient(Settings(_env_file=None, groq_api_key="g", openrouter_api_key="o", cloudflare_api_token="t",
                              cloudflare_account_id="acc", openrouter_models="openrouter/free,a/b:free",
                              cloudflare_models="@cf/openai/gpt-oss-120b"))
    names = list(both._transports)
    assert names[:2] == ["primary", "fallback"] and "extra:qwen/qwen3.8-27b" in names
    assert names[-3:] == ["openrouter:openrouter/free", "openrouter:a/b:free", "cloudflare:@cf/openai/gpt-oss-120b"]


def test_cloudflare_needs_both_an_account_id_and_a_token():
    only_token = LLMClient(Settings(_env_file=None, groq_api_key="g", cloudflare_api_token="t"))
    assert not any(n.startswith("cloudflare") for n in only_token._transports)


@pytest.mark.parametrize("raw,expected", [
    ('{"a": 1}', {"a": 1}), ('```json\n{"a": 1}\n```', {"a": 1}), ('Sure! Here it is: {"a": 1} Hope it helps.', {"a": 1}),
])
def test_json_is_found_even_when_a_model_wraps_it(raw, expected):
    out = _client(lambda s, u: raw, _boom).complete_json("s", "u")
    assert out == expected


def test_every_provider_gets_room_for_reasoning_models_to_answer(monkeypatch):
    seen = []

    class FakeCompletions:
        def create(self, **kw):
            seen.append(kw)
            msg = type("M", (), {"content": '{"ok": 1}'})()
            return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

    class FakeOpenAI:
        def __init__(self, **kw):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr("jobpipe.llm.OpenAI", FakeOpenAI)
    client = LLMClient(Settings(_env_file=None, groq_api_key="g", openrouter_api_key="o"))
    assert all(client._transports[n]("s", "u") for n in client._transports)
    assert len(seen) == len(client._transports) and all(kw.get("max_tokens", 0) >= 2000 for kw in seen)


def test_openrouter_is_asked_to_keep_reasoning_short_and_the_others_are_not(monkeypatch):
    seen = {}

    class FakeCompletions:
        def __init__(self, base):
            self.base = base

        def create(self, **kw):
            seen[self.base] = kw
            msg = type("M", (), {"content": '{"ok": 1}'})()
            return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()

    class FakeOpenAI:
        def __init__(self, base_url, **kw):
            self.chat = type("Chat", (), {"completions": FakeCompletions(base_url)})()

    monkeypatch.setattr("jobpipe.llm.OpenAI", FakeOpenAI)
    client = LLMClient(Settings(_env_file=None, groq_api_key="g", openrouter_api_key="o"))
    for transport in client._transports.values():
        transport("s", "u")
    assert seen["https://openrouter.ai/api/v1"]["extra_body"] == {"reasoning": {"effort": "low"}}
    assert "extra_body" not in seen["https://api.groq.com/openai/v1"]
