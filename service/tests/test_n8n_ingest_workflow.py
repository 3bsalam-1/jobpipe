import json
from pathlib import Path

FLOWS = Path(__file__).resolve().parents[2] / "n8n" / "workflows"


def _load(name):
    w = json.loads((FLOWS / name).read_text(encoding="utf8"))
    return {n["name"]: n for n in w["nodes"]}, w["connections"]


def _targets(conn, node, output=0):
    outs = conn.get(node, {}).get("main", [])
    return [t["node"] for t in outs[output]] if output < len(outs) else []


def test_ingest_does_nothing_until_the_secret_header_matches():
    nodes, conn = _load("ingest.json")
    assert _targets(conn, "Ingest") == ["Check secret"]
    check = nodes["Check secret"]
    assert check["type"] == "n8n-nodes-base.if"
    expr = json.dumps(check["parameters"])
    assert "WEBHOOK_SECRET" in expr and "x-webhook-secret" in expr
    assert "!!$env.WEBHOOK_SECRET" in expr  # an empty secret must never match an empty header
    assert _targets(conn, "Check secret", 0) == ["Process post"] and _targets(conn, "Check secret", 1) == ["Refused"]


def test_both_webhooks_refuse_cross_site_browser_calls():
    for name, hook in (("ingest.json", "Ingest"), ("send-approved.json", "Send webhook")):
        nodes, _ = _load(name)
        origins = nodes[hook]["parameters"]["options"].get("allowedOrigins", "*")
        assert origins != "*", name


def test_the_sender_is_only_told_ok_when_the_service_has_the_post():
    nodes, conn = _load("ingest.json")
    assert nodes["Ingest"]["parameters"]["responseMode"] == "responseNode"
    assert nodes["Process post"].get("onError") == "continueErrorOutput"
    assert _targets(conn, "Process post", 0) == ["Saved"] and _targets(conn, "Process post", 1) == ["Not saved"]
    codes = {n: nodes[n]["parameters"]["options"]["responseCode"] for n in ("Saved", "Not saved", "Refused")}
    assert codes == {"Saved": 200, "Not saved": 502, "Refused": 403}


def test_an_alert_email_is_retried_within_a_run():
    nodes, _ = _load("alerts.json")
    assert nodes["Process alert"].get("retryOnFail") is True and nodes["Process alert"].get("maxTries", 0) >= 3
