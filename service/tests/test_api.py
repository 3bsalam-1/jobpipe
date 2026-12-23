from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobpipe.api import create_app
from jobpipe.config import Settings
from jobpipe.llm import LLMError
from jobpipe.store import Store

POSTS = Path(__file__).parent / "fixtures" / "posts"
HDR = {"X-API-Key": "k"}


def post(name):
    return (POSTS / f"{name}.txt").read_text(encoding="utf8")


def _role(title, cat, lo):
    return {"title": title, "category": cat, "min_years": lo, "max_years": None}


EXTRACTIONS = {
    "multi_role": dict(is_job=True, remote=False, location="Egypt", apply_email="n.hassan@solutions.example",
                           roles=[_role("QA Automation Engineer", "other", 2), _role("Python / AI Engineer", "ai_engineer", 2)]),
    "junior_ai": dict(is_job=True, location="Cairo, Egypt", apply_email="Hana.omar@software-house.example",
                               roles=[_role("Junior AI Engineer", "ai_engineer", 0)]),
    "non_job_chat": dict(is_job=False),
}


KEYS = {"multi_role": "SampleAI", "junior_ai": "Junior AI Engineer", "non_job_chat": "see you tomorrow"}


class FakeLLM:
    def __init__(self, fail=False):
        self.fail = fail

    def complete_json(self, system, user):
        if self.fail:
            raise LLMError("down")
        if "extract structured data" in system:
            for name, data in EXTRACTIONS.items():
                if KEYS[name] in user:
                    return data
            return dict(is_job=False)
        return {"paragraph": "My FastAPI and RAG work maps directly to this role."}


def make(tmp_path, llm=None, cap=15):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, daily_send_cap=cap)
    app = create_app(settings=settings, llm=llm or FakeLLM())
    return TestClient(app), app


def test_multi_role_post_yields_draft_for_ai_role(tmp_path):
    c, _ = make(tmp_path)
    r = c.post("/process", json={"text": post("multi_role"), "source": "tg:test"}, headers=HDR).json()
    assert r["status"] == "draft"
    assert r["draft"]["to"] == "n.hassan@solutions.example"
    assert "Python / AI Engineer" in r["draft"]["subject"]
    cv = next(a for a in r["draft"]["attachments"] if "CV" in a["filename"])
    f = c.get(cv["url"], headers=HDR)
    assert f.status_code == 200 and f.content.startswith(b"%PDF")


def test_non_job_is_skipped(tmp_path):
    c, _ = make(tmp_path)
    r = c.post("/process", json={"text": post("non_job_chat"), "source": "tg:test"}, headers=HDR).json()
    assert r["status"] == "skip" and "not_a_job" in r["reasons"] and r["draft"] is None


def test_same_text_twice_is_duplicate(tmp_path):
    c, _ = make(tmp_path)
    body = {"text": post("junior_ai"), "source": "tg:a"}
    assert c.post("/process", json=body, headers=HDR).json()["status"] == "draft"
    assert c.post("/process", json=body, headers=HDR).json()["status"] == "duplicate"


def test_same_job_reposted_with_other_formatting_is_duplicate(tmp_path):
    c, _ = make(tmp_path)
    first = post("junior_ai")
    assert c.post("/process", json={"text": first, "source": "tg:a"}, headers=HDR).json()["status"] == "draft"
    reposted = first.replace("We're Hiring", "WE ARE HIRING 🔥", 1) + "\n(shared from another channel)"
    r = c.post("/process", json={"text": reposted, "source": "wa:b"}, headers=HDR).json()
    assert r["status"] == "duplicate"


def test_llm_down_is_llm_error_and_retryable(tmp_path):
    c, app = make(tmp_path, llm=FakeLLM(fail=True))
    body = {"text": post("junior_ai"), "source": "tg:a"}
    r = c.post("/process", json=body, headers=HDR).json()
    assert r["status"] == "llm_error" and r["draft"] is None
    c2 = TestClient(create_app(settings=Settings(_env_file=None, service_api_key="k", data_dir=tmp_path), llm=FakeLLM()))
    assert c2.post("/process", json=body, headers=HDR).json()["status"] == "draft"


def test_daily_cap_blocks_new_drafts(tmp_path):
    c, app = make(tmp_path, cap=1)
    d = c.post("/process", json={"text": post("junior_ai"), "source": "tg:a"}, headers=HDR).json()
    approve(tmp_path, d['job_id'])
    c.get(f"/jobs/{d['job_id']}/draft", headers=HDR)
    c.post(f"/jobs/{d['job_id']}/status", json={"status": "sent"}, headers=HDR)
    r = c.post("/process", json={"text": post("multi_role"), "source": "tg:a"}, headers=HDR).json()
    assert r["status"] == "capped"


def test_missing_api_key_is_401(tmp_path):
    c, _ = make(tmp_path)
    assert c.post("/process", json={"text": "x", "source": "s"}).status_code == 401


def approve(tmp_path, job_id):
    """What a tap on Send does."""
    return Store(tmp_path / "jobs.db").set_status(job_id, "approved")


class SpyBot:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def send_message(self, chat_id, text, buttons=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.calls.append(("message", text, buttons))

    def send_document(self, chat_id, filename, data, caption=None):
        self.calls.append(("document", filename))


def make_with_bot(tmp_path, bot):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    return TestClient(create_app(settings=settings, llm=FakeLLM(), bot=bot))


def test_draft_is_sent_to_telegram_with_cv_and_buttons(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    assert r["status"] == "draft"
    assert [k[0] for k in bot.calls] == ["document", "message"]
    which = f"{r['job_id']}:1:{Store(tmp_path / 'jobs.db').get_seal(r['job_id'])}"
    assert bot.calls[1][2] == [[("✅ Send", f"send:{which}"), ("✏️ Redo with notes", f"redo:{which}"), ("❌ Skip", f"skip:{which}")]]


def test_telegram_failure_marks_job_failed_so_repost_retries(tmp_path):
    c = make_with_bot(tmp_path, SpyBot(fail=True))
    body = {"text": post("junior_ai"), "source": "t"}
    assert c.post("/process", json=body, headers=HDR).json()["status"] == "failed"
    c2 = make_with_bot(tmp_path, SpyBot())  # same data dir, working bot
    assert c2.post("/process", json=body, headers=HDR).json()["status"] == "draft"


def test_get_draft_returns_saved_email(tmp_path):
    c = make_with_bot(tmp_path, SpyBot())
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    assert approve(tmp_path, r['job_id'])
    d = c.get(f"/jobs/{r['job_id']}/draft", headers=HDR).json()
    assert d["to"] == "hana.omar@software-house.example" and d["subject"] == r["draft"]["subject"] and d["attachments"]
    assert c.get("/jobs/999/draft", headers=HDR).status_code == 404


def test_status_sent_and_failed_notify_on_telegram(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    bot.calls.clear()
    approve(tmp_path, r['job_id'])
    c.get(f"/jobs/{r['job_id']}/draft", headers=HDR)
    c.post(f"/jobs/{r['job_id']}/status", json={"status": "sent"}, headers=HDR)
    assert "hana.omar@software-house.example" in bot.calls[-1][1] and "Sent" in bot.calls[-1][1]
    r2 = c.post("/process", json={"text": post("multi_role"), "source": "t"}, headers=HDR).json()
    approve(tmp_path, r2['job_id'])
    c.get(f"/jobs/{r2['job_id']}/draft", headers=HDR)
    c.post(f"/jobs/{r2['job_id']}/status", json={"status": "failed"}, headers=HDR)
    assert "error" in bot.calls[-1][1].lower() and "Sent folder" in bot.calls[-1][1]


EXTRACTIONS["link_only_ai"] = dict(is_job=True, remote=True, location="Remote", company="Acme", apply_email=None,
                                   roles=[_role("AI Automation Engineer", "ai_engineer", 0)])
EXTRACTIONS["link_only_qa"] = dict(is_job=True, remote=True, apply_email=None, roles=[_role("QA Engineer", "other", 1)])
KEYS["link_only_ai"] = "FORM-LINK-AI"
KEYS["link_only_qa"] = "FORM-LINK-QA"
LINK_AI = "Hiring AI Automation Engineer FORM-LINK-AI. Apply here https://forms.gle/xyz789"
LINK_QA = "Hiring QA Engineer FORM-LINK-QA. Apply here https://forms.gle/qa111"


def test_link_only_match_is_sent_to_telegram_as_manual_apply(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    r = c.post("/process", json={"text": LINK_AI, "source": "t"}, headers=HDR).json()
    assert r["status"] == "manual" and r["reasons"] == ["no_apply_email"]
    assert [k[0] for k in bot.calls] == ["document", "message"] and bot.calls[1][2] is None  # tailored CV, then the card
    assert "https://forms.gle/xyz789" in bot.calls[1][1] and "AI Automation Engineer" in bot.calls[1][1]
    again = c.post("/process", json={"text": LINK_AI, "source": "t"}, headers=HDR).json()
    assert again["status"] == "duplicate" and len(bot.calls) == 2


def test_non_matching_post_without_email_stays_a_silent_skip(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    r = c.post("/process", json={"text": LINK_QA, "source": "t"}, headers=HDR).json()
    assert r["status"] == "skip" and bot.calls == []


def test_manual_apply_telegram_failure_is_retryable(tmp_path):
    c = make_with_bot(tmp_path, SpyBot(fail=True))
    assert c.post("/process", json={"text": LINK_AI, "source": "t"}, headers=HDR).json()["status"] == "failed"
    c2 = make_with_bot(tmp_path, SpyBot())
    assert c2.post("/process", json={"text": LINK_AI, "source": "t"}, headers=HDR).json()["status"] == "manual"


CARD_KEYS = {"AI/ML Engineer (SaaS)": ("ai_engineer", 0), "German Speaker": ("ai_engineer", 0),
             "Senior AI Engineer": ("ai_engineer", None), "ZZ Matchy": ("ai_engineer", 0)}


class CardLLM(FakeLLM):
    def complete_json(self, system, user):
        if "extract structured data" in system:
            for key, (cat, yrs) in CARD_KEYS.items():
                if key in user:
                    title = user.splitlines()[0]
                    return dict(is_job=True, remote=False, location="Cairo", apply_email=None,
                                roles=[_role(title, cat, yrs)])
            return dict(is_job=True, location="Cairo", roles=[_role("Other", "other", None)])
        return super().complete_json(system, user)


def make_cards(tmp_path, bot, cap=25):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5, daily_card_cap=cap)
    return TestClient(create_app(settings=settings, llm=CardLLM(), bot=bot))


def test_linkedin_alert_email_notifies_for_matches_and_drops_senior_and_foreign_language_roles(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot)
    body = {"sender": "jobalerts-noreply@linkedin.com", "subject": "x", "html": "",
            "text": (Path(__file__).parent / "fixtures" / "alerts" / "linkedin.txt").read_text(encoding="utf8")}
    r = c.post("/alerts", json=body, headers=HDR).json()
    assert r["parsed"] == 3 and r["manual"] == 1 and r["new"] == 3  # German-speaker and Senior roles are dropped
    cards = [k[1] for k in bot.calls if k[0] == "message"]
    assert len(cards) == 1 and "linkedin.com/jobs/view/1000000015/" in cards[0] and "LinkedIn" in cards[0]
    assert [k[0] for k in bot.calls].count("document") == 1
    again = c.post("/alerts", json=body, headers=HDR).json()
    assert again["new"] == 0 and again["manual"] == 0 and len([k for k in bot.calls if k[0] == "message"]) == 1


def test_cards_without_ai_keywords_never_reach_the_llm_or_telegram(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot)
    card = dict(source="indeed", job_id="j1", title="Accountant", company="Acme", location="Cairo",
                url="https://eg.indeed.com/rc/clk/dl?jk=j1", snippet="Bookkeeping and invoices")
    r = c.post("/cards", json={"cards": [card]}, headers=HDR).json()
    assert r["new"] == 1 and r["manual"] == 0 and r["filtered"] == 1 and bot.calls == []


def test_manual_cards_are_capped_per_day(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot, cap=1)
    cards = [dict(source="wuzzuf", job_id=f"w{i}", title="ZZ Matchy AI Engineer", company=f"Company {i}", location="Cairo",
                  url=f"https://wuzzuf.net/jobs/p/w{i}", snippet="AI") for i in range(3)]
    r = c.post("/cards", json={"cards": cards}, headers=HDR).json()
    assert r["manual"] == 1 and r["capped"] == 2 and len([k for k in bot.calls if k[0] == "message"]) == 1
    assert [s for _, s in _rows(tmp_path)] == ["manual", "capped", "capped"]  # kept, and tried again when there is room


def test_alert_endpoint_needs_the_api_key(tmp_path):
    c = make_cards(tmp_path, SpyBot())
    assert c.post("/alerts", json={"sender": "a", "subject": "", "html": "", "text": ""}).status_code == 401


def test_same_job_on_two_boards_notifies_once(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot)
    base = dict(title="ZZ Matchy AI Engineer", company="Acme Co", location="Cairo", snippet="AI")
    cards = [dict(base, source="glassdoor", job_id="g1", url="https://g/1"),
             dict(base, source="linkedin", job_id="l1", url="https://l/1", company="ACME co.")]
    r = c.post("/cards", json={"cards": cards}, headers=HDR).json()
    assert r["manual"] == 1 and r["duplicate"] == 1 and len([k for k in bot.calls if k[0] == "message"]) == 1


def test_board_cards_never_use_the_llm_so_an_outage_or_empty_quota_cannot_lose_them(tmp_path):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    bot = SpyBot()
    down = TestClient(create_app(settings=settings, llm=FakeLLM(fail=True), bot=bot))
    card = dict(source="linkedin", job_id="l9", title="AI Engineer", company="A", location="Cairo",
                url="https://l/9", snippet="Build ML systems.")
    r = down.post("/cards", json={"cards": [card]}, headers=HDR).json()
    assert r["manual"] == 1 and r["failed"] == 0 and len([k for k in bot.calls if k[0] == "message"]) == 1


def test_card_with_an_email_in_its_description_becomes_a_normal_draft(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot)
    card = dict(source="wuzzuf", job_id="w1", title="AI Engineer", company="Acme", location="Cairo, Egypt",
                url="https://wuzzuf.net/jobs/p/w1", snippet="2 years of experience. Send your CV to jobs@acme.com")
    r = c.post("/cards", json={"cards": [card]}, headers=HDR).json()
    assert r["drafted"] == 1 and r["manual"] == 0
    assert any(k[0] == "message" and k[2] and "send:" in k[2][0][0][1] for k in bot.calls)


def test_retry_failed_reprocesses_posts_that_failed_while_the_llm_was_down(tmp_path):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    bot = SpyBot()
    body = {"text": post("junior_ai"), "source": "whatsapp:x"}
    down = TestClient(create_app(settings=settings, llm=FakeLLM(fail=True), bot=bot))
    assert down.post("/process", json=body, headers=HDR).json()["status"] == "llm_error"
    assert down.post("/retry-failed", headers=HDR).json() == {"tried": 1, "recovered": 0, "stopped": "llm_error"}
    up = TestClient(create_app(settings=settings, llm=FakeLLM(), bot=bot))
    assert up.post("/retry-failed", headers=HDR).json() == {"tried": 1, "recovered": 1, "stopped": None}
    assert [k[0] for k in bot.calls] == ["document", "message"]  # the draft finally reached Telegram
    assert up.post("/retry-failed", headers=HDR).json()["tried"] == 0  # nothing left to retry
    assert up.post("/retry-failed").status_code == 401


def test_the_cv_is_attached_once_per_category_per_day_and_later_cards_point_back_to_it(tmp_path):
    bot = SpyBot()
    c = make_cards(tmp_path, bot)
    cards = [dict(source="wuzzuf", job_id=f"c{i}", title="AI Engineer", company=f"Co {i}", location="Cairo",
                  url=f"https://wuzzuf.net/jobs/p/c{i}", snippet="Build models.") for i in range(3)]
    c.post("/cards", json={"cards": cards}, headers=HDR)
    assert [k[0] for k in bot.calls] == ["document", "message", "message", "message"]
    assert "CV" in bot.calls[2][1] and "sent above" in bot.calls[2][1]


DESC_BAD = "Provide technical support, manage servers, networks and workstations, and keep the IT infrastructure running. " * 4
DESC_OK = "Build machine learning models in Python with PyTorch, serve them with FastAPI, evaluate and monitor them. " * 4
DESC_RESCUE = "Machine learning on time series data with PyTorch. Deep learning, feature engineering, validation. " * 4


class JudgeLLM(FakeLLM):
    """Answers the fit check from keywords in the description; counts calls."""
    def __init__(self, down=False):
        super().__init__()
        self.judged, self.down = 0, down

    def complete_json(self, system, user):
        if "JOB FIT CHECK" not in system:
            return super().complete_json(system, user)
        self.judged += 1
        if self.down:
            raise LLMError("quota")
        if "technical support" in user:
            return {"fit": False, "category": "other", "reason": "IT support work, not AI"}
        if "time series" in user:
            return {"fit": True, "category": "ai_engineer", "reason": "machine learning on time series"}
        return {"fit": True, "category": "ai_engineer", "reason": "Python ML role"}


def make_judged(tmp_path, bot, llm):
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    return TestClient(create_app(settings=settings, llm=llm, bot=bot))


def run(c, *cards):
    body = [dict(source="wuzzuf", job_id=str(i), title=t, company=f"Co{i}", location="Cairo", url=f"https://x/{i}", snippet=s)
            for i, (t, s) in enumerate(cards)]
    return c.post("/cards", json={"cards": body}, headers=HDR).json()


def texts(bot):
    return [k[1] for k in bot.calls if k[0] == "message"]


def test_the_judge_drops_a_card_the_rules_let_through(tmp_path):
    bot, llm = SpyBot(), JudgeLLM()
    r = run(make_judged(tmp_path, bot, llm), ("AI Engineer", DESC_BAD))
    assert r["manual"] == 0 and r["judged_out"] == 1 and texts(bot) == [] and llm.judged == 1


def test_the_judge_reason_is_shown_on_the_card_it_approves(tmp_path):
    bot = SpyBot()
    r = run(make_judged(tmp_path, bot, JudgeLLM()), ("AI Engineer", DESC_OK))
    assert r["manual"] == 1 and "AI check: Python ML role" in texts(bot)[0]


def test_title_only_cards_are_not_judged(tmp_path):
    bot, llm = SpyBot(), JudgeLLM()
    r = run(make_judged(tmp_path, bot, llm), ("AI Engineer", ""))
    assert r["manual"] == 1 and llm.judged == 0 and "AI check" not in texts(bot)[0]


def test_a_plain_title_with_an_ml_description_is_rescued(tmp_path):
    bot = SpyBot()
    r = run(make_judged(tmp_path, bot, JudgeLLM()), ("Biomedical Signal Processing Engineer", DESC_RESCUE))
    assert r["manual"] == 1 and r["rescued"] == 1 and "AI check: machine learning on time series" in texts(bot)[0]


def test_a_rescue_the_judge_rejects_sends_nothing(tmp_path):
    bot = SpyBot()
    r = run(make_judged(tmp_path, bot, JudgeLLM()), ("Backend Engineer", DESC_BAD + DESC_RESCUE))
    assert r["manual"] == 0 and texts(bot) == []


def test_an_unavailable_judge_keeps_the_rules_decision_and_is_not_called_again(tmp_path):
    bot, llm = SpyBot(), JudgeLLM(down=True)
    r = run(make_judged(tmp_path, bot, llm), ("AI Engineer", DESC_OK), ("Machine Learning Engineer", DESC_OK))
    assert r["manual"] == 2 and llm.judged == 1  # fail open, and stop asking after the first failure


def test_the_status_endpoint_refuses_a_send_that_was_never_approved(tmp_path):
    c, _ = make(tmp_path)
    jid = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()["job_id"]
    assert c.post(f"/jobs/{jid}/status", json={"status": "sent"}, headers=HDR).status_code == 409
    assert c.post("/jobs/9999/status", json={"status": "sent"}, headers=HDR).status_code == 404
    assert approve(tmp_path, jid)
    assert c.get(f"/jobs/{jid}/draft", headers=HDR).status_code == 200
    assert c.post(f"/jobs/{jid}/status", json={"status": "sent"}, headers=HDR).status_code == 200


def _rows(tmp_path):
    import sqlite3
    return sqlite3.connect(str(tmp_path / "jobs.db")).execute("SELECT id, status FROM jobs ORDER BY id").fetchall()


def test_retry_keeps_the_failed_post_when_the_new_attempt_is_capped(tmp_path):
    make(tmp_path, llm=FakeLLM(fail=True))[0].post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR)
    capped, _ = make(tmp_path, cap=0)
    r = capped.post("/retry-failed", headers=HDR).json()
    assert r["tried"] == 1 and _rows(tmp_path) == [(1, "capped")]  # not lost, and tried again when there is room


def test_a_job_whose_send_failed_after_approval_is_never_redrafted(tmp_path):
    c, _ = make(tmp_path)
    jid = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()["job_id"]
    approve(tmp_path, jid)
    c.get(f"/jobs/{jid}/draft", headers=HDR)
    c.post(f"/jobs/{jid}/status", json={"status": "failed"}, headers=HDR)  # Gmail may have sent it before failing
    assert c.post("/retry-failed", headers=HDR).json()["tried"] == 0
    assert _rows(tmp_path) == [(jid, "failed")]


def test_a_failed_draft_file_write_marks_the_job_failed(tmp_path, monkeypatch):
    c, _ = make(tmp_path)
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()["status"] == "failed"
    assert _rows(tmp_path) == [(1, "failed")]


def test_two_simultaneous_requests_for_the_same_post_make_one_draft(tmp_path):
    import threading
    import time

    class Slow(FakeLLM):
        def complete_json(self, system, user):
            time.sleep(0.4)  # the window in which a second request used to slip past the "seen" check
            return super().complete_json(system, user)

    c, _ = make(tmp_path, llm=Slow())
    out = []
    ts = [threading.Thread(target=lambda: out.append(
        c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()["status"])) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == ["draft", "duplicate"]


def test_one_malformed_judge_reply_does_not_switch_the_judge_off(tmp_path):
    class Garbled(JudgeLLM):
        def complete_json(self, system, user):
            if "JOB FIT CHECK" in system and self.judged == 0:
                self.judged += 1
                return {"paragraph": "not a verdict"}
            return super().complete_json(system, user)
    bot, llm = SpyBot(), Garbled()
    r = run(make_judged(tmp_path, bot, llm), ("AI Engineer", DESC_OK), ("Machine Learning Engineer", DESC_BAD))
    assert r["manual"] == 1 and r["judged_out"] == 1  # the second card was still judged, and dropped


def test_a_wrong_key_is_rejected_and_the_right_one_accepted(tmp_path):
    c, _ = make(tmp_path)
    for bad in ("", "wrong", "k ", "kk"):
        assert c.post("/retry-failed", headers={"X-API-Key": bad}).status_code == 401
    assert c.post("/retry-failed", headers=HDR).status_code == 200


def test_a_draft_is_only_served_once_the_job_is_approved(tmp_path):
    c = make_with_bot(tmp_path, SpyBot())
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    assert c.get(f"/jobs/{r['job_id']}/draft", headers=HDR).status_code == 409  # still waiting for your tap
    approve(tmp_path, r['job_id'])
    assert c.get(f"/jobs/{r['job_id']}/draft", headers=HDR).status_code == 200
    c.post(f"/jobs/{r['job_id']}/status", json={"status": "sent"}, headers=HDR)
    assert c.get(f"/jobs/{r['job_id']}/draft", headers=HDR).status_code == 409  # a replayed webhook cannot send it twice


class WriterLLM(FakeLLM):
    PITCH = "Your post asks for Python and RAG. I built RAG pipelines with LangChain and ChromaDB, and I ship FastAPI services."
    SUMMARY = "AI Engineer who builds RAG pipelines with LangChain and ships FastAPI services with Docker for production use."

    def complete_json(self, system, user):
        if "You write two short texts" in system:
            return {"summary": self.SUMMARY, "pitch": self.PITCH, "bullet_ids": ["b2"], "project_ids": [], "skills": ["RAG"],
                    "email_project": "none"}
        return super().complete_json(system, user)


def test_a_checked_job_specific_draft_reaches_the_email_the_cv_and_the_card(tmp_path):
    from io import BytesIO

    from pypdf import PdfReader
    bot = SpyBot()
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    c = TestClient(create_app(settings=settings, llm=WriterLLM(), bot=bot))
    r = c.post("/process", json={"text": post("junior_ai"), "source": "tg:t"}, headers=HDR).json()
    assert r["status"] == "draft" and WriterLLM.PITCH in r["draft"]["body"] and "Graduation Project" not in r["draft"]["body"]
    cv = next(a for a in r["draft"]["attachments"] if "CV" in a["filename"])
    pdf = c.get(cv["url"], headers=HDR).content
    text = " ".join(" ".join(p.extract_text().split()) for p in PdfReader(BytesIO(pdf)).pages)
    assert WriterLLM.SUMMARY in text
    card = next(m for m in bot.calls if m[0] == "message")[1]
    assert "CV summary for this job" in card and WriterLLM.SUMMARY in card


def test_when_the_writer_fails_the_fixed_draft_is_used(tmp_path):
    c, _ = make(tmp_path)           # FakeLLM answers writer calls with something that is not a draft
    r = c.post("/process", json={"text": post("junior_ai"), "source": "tg:t"}, headers=HDR).json()
    assert r["status"] == "draft" and "My work experience:" in r["draft"]["body"]


class NotesLLM(FakeLLM):
    """Writer replies come from a script so a test can make the writer fail or succeed per attempt."""

    def __init__(self, *writer_replies):
        super().__init__()
        self.writer_replies, self.writer_users = list(writer_replies), []

    def complete_json(self, system, user):
        if "You write two short texts" in system:
            self.writer_users.append(user)
            reply = self.writer_replies.pop(0) if len(self.writer_replies) > 1 else self.writer_replies[0]
            if isinstance(reply, Exception):
                raise reply
            return reply
        return super().complete_json(system, user)


GOOD = {"summary": WriterLLM.SUMMARY, "pitch": WriterLLM.PITCH, "bullet_ids": ["b2"], "project_ids": [], "skills": ["RAG"],
        "email_project": "none"}
NOTED = dict(GOOD, pitch="Your post asks for Python and RAG. I built RAG pipelines with LangChain, and I can start in January.")


class RedoBot(SpyBot):
    def send_message(self, chat_id, text, buttons=None, force_reply=None):
        super().send_message(chat_id, text, buttons)


def redo_setup(tmp_path, llm, wait=0.0):
    bot = RedoBot()
    settings = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5, redo_wait_seconds=wait)
    c = TestClient(create_app(settings=settings, llm=llm, bot=bot))
    job_id = c.post("/process", json={"text": post("junior_ai"), "source": "tg:t"}, headers=HDR).json()["job_id"]
    bot.calls.clear()
    return c, bot, job_id, tmp_path


def test_redo_rewrites_the_draft_with_the_notes_and_posts_a_new_card(tmp_path):
    llm = NotesLLM(GOOD, NOTED)
    c, bot, job_id, data = redo_setup(tmp_path, llm)
    r = c.post(f"/jobs/{job_id}/redo", json={"notes": "I can start in January"}, headers=HDR)
    assert r.status_code == 200 and "I can start in January" in r.json()["body"]
    assert "I can start in January" in llm.writer_users[-1]
    assert "start in January" in (data / "out" / str(job_id) / "v2" / "draft.json").read_text(encoding="utf8")
    kinds = [x[0] for x in bot.calls]
    assert kinds.count("document") >= 1 and kinds[-1] == "message"
    card = bot.calls[-1]
    assert "I can start in January" in card[1] and card[2][0][0][1] == f"send:{job_id}:2:{Store(tmp_path / 'jobs.db').get_seal(job_id)}"


def test_redo_is_tried_again_when_the_writer_fails_and_succeeds_on_a_later_try(tmp_path):
    llm = NotesLLM(GOOD, LLMError("down"), LLMError("down"), NOTED)
    c, bot, job_id, _ = redo_setup(tmp_path, llm)
    r = c.post(f"/jobs/{job_id}/redo", json={"notes": "start in January"}, headers=HDR)
    assert r.status_code == 200 and len(llm.writer_users) == 1 + 3


def test_redo_that_keeps_failing_changes_nothing_and_says_so(tmp_path):
    llm = NotesLLM(GOOD, LLMError("down"))
    c, bot, job_id, data = redo_setup(tmp_path, llm)
    before = (data / "out" / str(job_id) / "draft.json").read_text(encoding="utf8")
    r = c.post(f"/jobs/{job_id}/redo", json={"notes": "start in January"}, headers=HDR)
    assert r.status_code == 503 and "writer" in r.json()["detail"]
    assert (data / "out" / str(job_id) / "draft.json").read_text(encoding="utf8") == before
    assert bot.calls == []
    assert len(llm.writer_users) == 1 + 3


def test_retry_without_notes_reuses_the_saved_notes(tmp_path):
    llm = NotesLLM(GOOD, LLMError("down"), LLMError("down"), LLMError("down"), NOTED)
    c, bot, job_id, _ = redo_setup(tmp_path, llm)
    assert c.post(f"/jobs/{job_id}/redo", json={"notes": "start in January"}, headers=HDR).status_code == 503
    r = c.post(f"/jobs/{job_id}/redo", json={}, headers=HDR)
    assert r.status_code == 200 and "start in January" in llm.writer_users[-1]


def test_redo_needs_notes_and_a_job_still_waiting_for_the_tap(tmp_path):
    c, bot, job_id, _ = redo_setup(tmp_path, NotesLLM(GOOD, NOTED))
    assert c.post(f"/jobs/{job_id}/redo", json={}, headers=HDR).status_code == 400
    assert c.post(f"/jobs/{job_id}/redo", json={"notes": "x" * 700}, headers=HDR).status_code == 422
    approve(tmp_path, job_id)
    assert c.post(f"/jobs/{job_id}/redo", json={"notes": "start in January"}, headers=HDR).status_code == 409
    assert c.post("/jobs/9999/redo", json={"notes": "start"}, headers=HDR).status_code == 404


def test_redo_works_for_a_draft_made_before_redo_existed(tmp_path):
    llm = NotesLLM(GOOD, NOTED)
    c, bot, job_id, data = redo_setup(tmp_path, llm)
    (data / "out" / str(job_id) / "meta.json").unlink()
    assert c.post(f"/jobs/{job_id}/redo", json={"notes": "start in January"}, headers=HDR).status_code == 200


def test_the_draft_can_be_fetched_once_so_two_sends_cannot_both_get_it(tmp_path):
    c = make_with_bot(tmp_path, SpyBot())
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    jid = r["job_id"]
    approve(tmp_path, jid)
    assert c.get(f"/jobs/{jid}/draft", headers=HDR).status_code == 200      # n8n takes the job
    assert c.get(f"/jobs/{jid}/draft", headers=HDR).status_code == 409      # a second workflow run gets nothing
    assert c.post(f"/jobs/{jid}/status", json={"status": "drafted"}, headers=HDR).status_code == 422
    assert c.post(f"/jobs/{jid}/status", json={"status": "sent"}, headers=HDR).status_code == 200


def test_a_failure_after_the_claim_is_remembered_so_the_job_is_never_redrafted(tmp_path):
    c = make_with_bot(tmp_path, SpyBot())
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    jid = r["job_id"]
    approve(tmp_path, jid)
    c.get(f"/jobs/{jid}/draft", headers=HDR)
    assert c.post(f"/jobs/{jid}/status", json={"status": "failed"}, headers=HDR).status_code == 200
    assert c.post("/retry-failed", headers=HDR).json()["tried"] == 0 and _rows(tmp_path) == [(jid, "failed")]


def test_a_send_stuck_in_progress_is_reported_after_half_an_hour(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    r = c.post("/process", json={"text": post("junior_ai"), "source": "t"}, headers=HDR).json()
    jid = r["job_id"]
    approve(tmp_path, jid)
    c.get(f"/jobs/{jid}/draft", headers=HDR)
    bot.calls.clear()
    c.post("/retry-failed", headers=HDR)
    assert not any("Sent folder" in str(x) for x in bot.calls)                # still fresh: leave it alone
    old = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
    con = sqlite3.connect(tmp_path / "jobs.db")
    con.execute("UPDATE jobs SET state_at=? WHERE id=?", (old, jid))
    con.commit()
    con.close()
    c.post("/retry-failed", headers=HDR)
    assert any("Sent folder" in str(x) and str(jid) in str(x) for x in bot.calls)
    assert _rows(tmp_path) == [(jid, "failed")]


def test_notify_sends_a_message_to_the_owner(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    assert c.post("/notify", json={"text": "hello"}).status_code == 401
    assert c.post("/notify", json={"text": "Wuzzuf is blocked"}, headers=HDR).status_code == 200
    assert bot.calls[-1][1] == "Wuzzuf is blocked"
    assert c.post("/notify", json={"text": "x" * 5000}, headers=HDR).status_code == 422


def test_an_alert_email_that_gives_no_jobs_warns_once_and_recovery_is_announced(tmp_path):
    from pathlib import Path
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    broken = {"sender": "jobalerts-noreply@linkedin.com", "subject": "x", "html": "<html>new layout</html>", "text": "a redesigned email"}
    assert c.post("/alerts", json=broken, headers=HDR).status_code == 200
    warned = [x for x in bot.calls if "LinkedIn" in str(x) and "format" in str(x)]
    assert len(warned) == 1
    c.post("/alerts", json=broken, headers=HDR)
    assert len([x for x in bot.calls if "format" in str(x)]) == 1            # not repeated
    good = dict(broken, text=(Path(__file__).parent / "fixtures" / "alerts" / "linkedin.txt").read_text(encoding="utf8"))
    c.post("/alerts", json=good, headers=HDR)
    assert any("working again" in str(x) and "LinkedIn" in str(x) for x in bot.calls)


def test_an_email_from_an_unknown_sender_is_ignored_quietly(tmp_path):
    bot = SpyBot()
    c = make_with_bot(tmp_path, bot)
    c.post("/alerts", json={"sender": "newsletter@example.com", "subject": "x", "html": "", "text": "hi"}, headers=HDR)
    assert not any("format" in str(x) for x in bot.calls)
