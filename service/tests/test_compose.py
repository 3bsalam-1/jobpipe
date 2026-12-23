"""What each container can reach. The readers handle text from strangers, so a break-in there must stay there."""
from pathlib import Path

import yaml

SERVICES = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text(encoding="utf8"))["services"]


def test_only_the_approver_and_n8n_can_start_a_send():
    assert {n for n, s in SERVICES.items() if "SEND_WEBHOOK_SECRET" in s["environment"]} == {"approver", "n8n"}


def test_each_reader_sees_only_its_own_folder():
    for name in ("listener", "wuzzuf", "whatsapp"):
        assert SERVICES[name]["volumes"] == [f"./data/{name}:/data"], name


def test_every_container_drops_its_privileges_and_no_port_is_public():
    for name, service in SERVICES.items():
        assert service["cap_drop"] == ["ALL"] and "no-new-privileges:true" in service["security_opt"], name
        assert all(p.startswith("127.0.0.1:") for p in service.get("ports", [])), name


def test_the_wuzzuf_reader_does_not_hold_the_full_service_key():
    env = SERVICES["wuzzuf"]["environment"]
    assert "SERVICE_API_KEY" not in env and "READER_API_KEY" in env
    assert {n for n, s in SERVICES.items() if "READER_API_KEY" in s["environment"]} == {"service", "wuzzuf"}
