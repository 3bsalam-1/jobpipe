from jobpipe.config import Settings


def test_settings_read_env(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    s = Settings(_env_file=None)
    assert s.groq_api_key == "x"
    assert s.daily_send_cap == 15


def test_empty_env_values_use_defaults(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_ID", "")
    monkeypatch.setenv("DAILY_SEND_CAP", "")
    s = Settings(_env_file=None)
    assert s.telegram_api_id == 0 and s.daily_send_cap == 15


def test_startup_refuses_to_run_without_the_shared_secrets():
    import pytest
    from jobpipe.config import Settings, require_secrets
    with pytest.raises(SystemExit) as err:
        require_secrets(Settings(_env_file=None, webhook_secret="", service_api_key=""))
    assert "WEBHOOK_SECRET" in str(err.value) and "SERVICE_API_KEY" in str(err.value)
    with pytest.raises(SystemExit) as err:
        require_secrets(Settings(_env_file=None, webhook_secret="s" * 16, service_api_key=""))
    assert "SERVICE_API_KEY" in str(err.value) and "WEBHOOK_SECRET" not in str(err.value)
    with pytest.raises(SystemExit) as err:
        require_secrets(Settings(_env_file=None, webhook_secret="s" * 16, service_api_key="short"))
    assert "at least 16" in str(err.value)
    require_secrets(Settings(_env_file=None, webhook_secret="s" * 16, service_api_key="k" * 16))  # both set: no error


def test_env_example_lists_every_setting_the_code_reads():
    import re
    from pathlib import Path
    from jobpipe.config import Settings
    text = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf8")
    listed = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, flags=re.M))
    missing = {name.upper() for name in Settings.model_fields} - listed
    assert not missing, f".env.example is missing: {sorted(missing)}"
    for extra in ("N8N_ENCRYPTION_KEY", "WHATSAPP_CHANNELS"):  # read by n8n and the forwarder
        assert extra in listed, extra
