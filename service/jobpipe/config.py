from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=("../.env", ".env"), extra="ignore", env_ignore_empty=True)

    groq_api_key: str = ""
    service_api_key: str = ""
    reader_api_key: str = ""  # opens only /cards and /notify: all that the Wuzzuf reader may do
    llm_primary_model: str = "openai/gpt-oss-120b"
    llm_fallback_model: str = "openai/gpt-oss-20b"
    llm_extra_models: str = "qwen/qwen3.8-27b"  # each Groq model has its own 100 requests/day
    groq_base_url: str = "https://api.groq.com/openai/v1"
    llm_local_base_url: str = ""  # optional OpenAI-compatible server (Ollama, llama.cpp), tried after every Groq model
    llm_local_model: str = ""
    openrouter_api_key: str = ""  # optional free fallbacks, tried after every Groq model
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_models: str = "openrouter/free"  # comma separated; "openrouter/free" picks any free model that fits
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    cloudflare_models: str = "@cf/openai/gpt-oss-120b"
    data_dir: Path = Path("data")
    daily_send_cap: int = 15
    redo_attempts: int = 3  # how often "redo with notes" asks the writer before it gives up and tells you
    redo_wait_seconds: float = 20.0
    daily_card_cap: int = 25  # "apply manually" cards per rolling 24 hours
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    telegram_channels: str = ""
    n8n_ingest_url: str = ""
    n8n_send_url: str = "http://n8n:5678/webhook/send"
    webhook_secret: str = ""  # shared by the channel readers and the n8n ingest workflow
    send_webhook_secret: str = ""  # only the approver and n8n know it, so a channel reader can never start a send
    telegram_bot_token: str = ""
    telegram_chat_id: int = 0
    summary_hour: int = 21
    service_url: str = "http://service:8000"
    wuzzuf_interval_minutes: int = 180
    wuzzuf_max_pages: int = 40
    summary_timezone: str = "Africa/Cairo"


def require_secrets(settings: Settings, *names: str) -> None:
    """Stop at startup when a shared secret this process uses is missing: an empty one would leave the webhooks or the API open."""
    missing = [name for name in names or ("WEBHOOK_SECRET", "SERVICE_API_KEY") if not getattr(settings, name.lower())]
    if missing:
        raise SystemExit("Missing " + " and ".join(missing) + " in .env. Set each to a long random string, for example: "
                         "python -c \"import secrets; print(secrets.token_urlsafe(32))\"")
    weak = [name for name in names or ("WEBHOOK_SECRET", "SERVICE_API_KEY")
            if name in ("WEBHOOK_SECRET", "SEND_WEBHOOK_SECRET", "SERVICE_API_KEY", "READER_API_KEY") and len(getattr(settings, name.lower())) < 16]
    if weak:
        raise SystemExit(" and ".join(weak) + " in .env must be at least 16 random characters.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
