"""An alert email is asked for again until the service has handled it, however long the outage was."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobpipe.api import create_app
from jobpipe.config import Settings
from tests.test_api import HDR, FakeLLM, SpyBot

FLOW = json.loads((Path(__file__).resolve().parents[2] / "n8n/workflows/alerts.json").read_text(encoding="utf8"))
NODES = {n["name"]: n for n in FLOW["nodes"]}
MAIL = ("Indeed Job Alert\nSee matching results on Indeed: https://eg.indeed.com/jobs?q=x\n\nAccountant\nAcme - Cairo\nJust posted\n"
        "https://eg.indeed.com/rc/clk/dl?jk=abc123\n\nDo not share this email\n")


@pytest.fixture
def app(tmp_path):
    bot = SpyBot()
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    c = TestClient(create_app(settings=settings, llm=FakeLLM(), bot=bot), raise_server_exceptions=False)
    c.bot = bot
    c.pending = lambda *ids: [x["id"] for x in c.post("/alerts/pending", json={"ids": ids}, headers=HDR).json()]
    c.mail = lambda i: c.post("/alerts", json={"sender": "a@jobalert.indeed.com", "text": MAIL, "message_id": i}, headers=HDR)
    return c


def test_the_first_look_starts_from_now_and_later_mail_is_pending_until_handled(app):
    assert app.pending("old2", "old1") == []
    assert app.pending("new2", "new1", "old2", "old1") == ["new1", "new2"]     # oldest first
    assert app.mail("new1").status_code == 200
    assert app.pending("new2", "new1", "old2") == ["new2"]


def test_a_mail_that_breaks_the_service_is_asked_for_again_then_handed_to_the_owner(app, monkeypatch):
    app.pending("old")

    def boom(*a):
        raise RuntimeError("bug")
    monkeypatch.setattr("jobpipe.api.parse_alert", boom)
    for _ in range(2):
        assert app.mail("m").status_code == 500 and app.pending("m") == ["m"]
    app.mail("m")
    assert app.pending("m") == []
    assert sum("alert email" in x[1] for x in app.bot.calls if x[0] == "message") == 1


def test_an_empty_mailbox_does_not_use_up_the_first_look(app):
    assert app.pending() == [] and app.pending("old") == [] and app.pending("new", "old") == ["new"]


def targets(node, output=0):
    outs = FLOW["connections"].get(node, {}).get("main", [])
    return [t["node"] for t in outs[output]] if output < len(outs) else []


def test_the_workflow_looks_at_the_last_week_every_time_and_only_fetches_what_is_pending():
    chain = ["Every 15 minutes", "Recent alert emails", "Which are new", "Read email", "Process alert"]
    assert [targets(a) for a in chain[:-1]] == [[b] for b in chain[1:]]
    assert "newer_than:7d" in NODES["Recent alert emails"]["parameters"]["filters"]["q"]
    assert "/alerts/pending" in NODES["Which are new"]["parameters"]["url"] and NODES["Which are new"]["executeOnce"] is True
    assert "message_id" in NODES["Process alert"]["parameters"]["jsonBody"]


def test_every_failing_step_leads_to_one_calm_warning():
    for name in ("Recent alert emails", "Which are new", "Read email", "Process alert"):
        assert NODES[name]["onError"] == "continueErrorOutput" and targets(name, 1) == ["Warn once"]
    assert targets("Warn once") == ["Tell the owner"] and "getWorkflowStaticData" in NODES["Warn once"]["parameters"]["jsCode"]
    assert "api.telegram.org" in NODES["Tell the owner"]["parameters"]["url"]
