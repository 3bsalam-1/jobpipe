import json
from pathlib import Path

WORKFLOW = json.loads((Path(__file__).resolve().parents[2] / "n8n" / "workflows" / "send-approved.json").read_text(encoding="utf8"))
NODES = {n["name"]: n for n in WORKFLOW["nodes"]}
CONN = WORKFLOW["connections"]


def targets(node: str, output: int = 0) -> list[str]:
    outs = CONN.get(node, {}).get("main", [])
    return [t["node"] for t in outs[output]] if output < len(outs) else []


def test_nothing_runs_until_the_secret_header_matches():
    assert targets("Send webhook") == ["Check secret"]
    check = NODES["Check secret"]
    assert check["type"] == "n8n-nodes-base.if"
    expr = json.dumps(check["parameters"])
    assert "!!$env.SEND_WEBHOOK_SECRET" in expr and "=== $env.SEND_WEBHOOK_SECRET" in expr and "x-webhook-secret" in expr
    assert "$env.WEBHOOK_SECRET" not in expr and "Number.isInteger($json.body.job_id)" in expr  # the readers' secret starts no send
    assert targets("Check secret", 0) == ["Get draft"] and targets("Check secret", 1) == []  # a wrong secret just ends here


def test_every_step_before_the_email_sends_failures_to_mark_failed():
    for name in ("Fetch attachments", "Send Gmail"):
        assert NODES[name].get("onError") == "continueErrorOutput", name
        assert targets(name, 1) == ["Mark failed"], name


def test_recording_the_result_retries_and_alerts_when_it_still_fails():
    sent = NODES["Mark sent"]
    assert sent.get("retryOnFail") is True and sent.get("maxTries", 0) >= 3
    assert sent.get("onError") == "continueErrorOutput" and targets("Mark sent", 1) == ["Alert"]
    assert NODES["Mark failed"].get("onError") == "continueErrorOutput" and targets("Mark failed", 1) == ["Alert"]


def test_the_job_id_comes_from_the_webhook_so_it_survives_an_early_failure():
    for name in ("Mark sent", "Mark failed", "Alert"):
        text = json.dumps(NODES[name]["parameters"])
        assert "Send webhook" in text and "Fetch attachments" not in text, name


def test_the_alert_goes_to_telegram_without_needing_the_service():
    alert = NODES["Alert"]["parameters"]
    assert "api.telegram.org" in alert["url"] and "TELEGRAM_BOT_TOKEN" in alert["url"]
    assert "TELEGRAM_CHAT_ID" in json.dumps(alert)


def test_a_second_run_that_gets_no_draft_leaves_the_first_run_alone():
    # the service answers 409 to a doubled webhook; marking the job failed would hit the send that is still in progress
    assert NODES["Get draft"].get("onError") == "continueErrorOutput" and targets("Get draft", 1) == []
