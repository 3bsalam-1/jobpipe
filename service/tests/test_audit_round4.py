"""Fixes from the last security audit: nothing a stranger writes may hide, block or misdirect another job."""
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest

from jobpipe import wuzzuf
from jobpipe.alerts import JobCard, parse_alert
from jobpipe.approvals import TELEGRAM_LIMIT, card_texts, handle_update, manual_apply_text, tg_len
from jobpipe.extract import addresses_in
from jobpipe.schemas import JobPost, clip, one_line
from jobpipe.store import Store
from jobpipe.telegram_api import TelegramBot, TelegramError, TelegramRejected
from jobpipe.writer import _LINKS
from tests.test_api import HDR
from tests.test_review_round2 import fixed as _fixed, row, texts
from tests.test_send_safety import CHAT, Clock, draft, fetch, send_button, tap, world  # noqa: F401

E = "\U0001F600"
CARD = dict(source="linkedin", job_id="1000000015", title="AI Engineer", company="Acme", location="Cairo",
            url="https://www.linkedin.com/jobs/view/1000000015/")


def fixed(tmp_path):
    process, llm, bot = _fixed(tmp_path)
    c = process.client
    c.llm, c.bot, c.store = llm, bot, Store(tmp_path / "jobs.db")
    return c


def post(c, text, source="telegram:x"):
    return c.post("/process", json={"text": text, "source": source}, headers=HDR)


# --- one channel post cannot hide a board job

def test_a_channel_post_that_spells_a_board_key_does_not_hide_that_job(tmp_path):
    c = fixed(tmp_path)
    c.llm.category = "other"
    post(c, "linkedin:1000000015 " + "." * 40)
    r = c.post("/cards", json={"cards": [CARD]}, headers=HDR).json()
    assert r["new"] == 1 and r["manual"] == 1


def test_a_channel_post_cannot_take_over_a_waiting_board_card(tmp_path):
    s = Store(tmp_path / "jobs.db")
    from jobpipe.score import Decision
    s.add_job("card", "board:linkedin", JobPost(is_job=True), Decision(action="skip"), "capped", key="linkedin:1")
    assert s.waiting_retry("linkedin:1 ....") is None
    assert s.waiting_retry("linkedin:1", board=True) == 1


# --- one unreadable post cannot block the others

def test_an_infinite_number_of_years_is_an_unreadable_reply():
    with pytest.raises(ValueError):
        JobPost.model_validate({"is_job": True, "roles": [{"title": "x", "category": "other", "min_years": float("inf")}]})


def test_an_unexpected_error_costs_only_its_own_post(tmp_path, monkeypatch):
    c = fixed(tmp_path)
    real = c.llm.complete_json

    def reply(system, user):
        if "POISON" in user:
            raise OverflowError("cannot convert float infinity to integer")
        return real(system, user)
    monkeypatch.setattr(c.llm, "complete_json", reply)
    r = post(c, "POISON We are hiring a Junior AI Engineer in Cairo, apply today")
    assert r.status_code == 200 and r.json()["status"] == "failed"
    assert row(c, r.json()["job_id"])[:2] == ("failed", 1)
    good = c.store.add_job("GOOD We are hiring a Junior AI Engineer in Cairo", "telegram:x", JobPost(is_job=False), _skip(), "failed")
    r = c.post("/retry-failed", headers=HDR)
    assert r.status_code == 200 and row(c, good)[0] == "manual"


def _skip():
    from jobpipe.score import Decision
    return Decision(action="skip")


# --- a card Telegram refuses

def test_message_lengths_are_counted_the_way_telegram_counts():
    assert tg_len("a" + E) == 3
    text = "We are hiring. " + (E + " ") * 700 + "https://example.test/" + "a" * 1900
    assert tg_len(manual_apply_text("AI Engineer", None, None, text)) <= TELEGRAM_LIMIT
    parts = card_texts("a@b.co", "s", E * 5000)
    assert all(tg_len(p) <= TELEGRAM_LIMIT for p in parts) and "".join(parts).count(E) == 5000


def test_only_a_refused_message_counts_as_a_definite_rejection():
    def bot(status):
        return TelegramBot("t", client=httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(status, json={"ok": False, "description": "no"}))), sleep=lambda s: None)
    with pytest.raises(TelegramRejected):
        bot(400).send_message(1, "x")
    for status in (401, 403, 500):  # a wrong token or a blocked bot is not the post's fault
        with pytest.raises(TelegramError) as e:
            bot(status).send_message(1, "x")
        assert not isinstance(e.value, TelegramRejected)


def test_a_card_telegram_refuses_is_given_up_after_three_tries(tmp_path, monkeypatch):
    c = fixed(tmp_path)
    real = c.bot.send_message

    def refuse(chat_id, text, buttons=None):
        if "apply manually" in text:
            raise TelegramRejected("message is too long")
        return real(chat_id, text, buttons=buttons)
    monkeypatch.setattr(c.bot, "send_message", refuse)
    job_id = post(c, "We are hiring a Junior AI Engineer in Cairo, see https://a.example/1").json()["job_id"]
    for _ in range(4):
        c.post("/retry-failed", headers=HDR)
    assert row(c, job_id)[:2] == ("skipped", 3)
    assert "read it yourself" in texts(c)


def test_the_list_of_given_up_posts_fits_in_telegram_messages(tmp_path):
    c = fixed(tmp_path)
    for i in range(8):
        n = c.store.add_job(f"{i} " + E * 200 + " https://example.test/" + "a" * 200, "telegram:x", JobPost(is_job=False), _skip(), "failed", attempts=3)
    c.post("/retry-failed", headers=HDR)
    sent = [x[1] for x in c.bot.calls if x[0] == "message"]
    assert sent and all(tg_len(t) <= TELEGRAM_LIMIT for t in sent) and row(c, n)[0] == "skipped"


# --- job boards

@pytest.mark.parametrize("sep", ["\n", "\t", " ", "\\", "@"])
def test_a_glassdoor_link_must_really_lead_to_glassdoor(sep):
    href = "https://links.example" + sep + ".glassdoor.com/partner/jobListing.htm?jobListingId=7"
    assert parse_alert("noreply@glassdoor.com", f'<a href="{href}"><p>Acme</p><p>AI Engineer</p><p>Cairo</p></a>', "") == []


def _indeed(desc, company="Acme"):
    lines = ["See matching results on Indeed: https://eg.indeed.com/x"]
    for i in (1, 2, 3):
        lines += [f"AI Engineer {i}", f"{company} - Cairo", desc if i == 2 else "Build models.", f"https://eg.indeed.com/rc/clk/dl?jk=abc{i}&from=ja"]
    return "\n".join(lines + ["Do not share this email", "This email contains secure links.", "Terms: https://eg.indeed.com/legal"])


def test_an_employer_cannot_cut_an_indeed_email_short():
    cards = parse_alert("a@indeed.com", "", _indeed("This email contains the details of our AI role."))
    assert [x.title for x in cards] == ["AI Engineer 1", "AI Engineer 2", "AI Engineer 3"]
    assert "details of our AI role" in cards[1].snippet


def test_two_sponsored_jobs_of_unnamed_employers_are_two_jobs():
    text = "\n".join(["See matching results", "AI Engineer", "Confidential - Cairo", "Build chatbots.", "https://eg.indeed.com/pagead/clk?x=1",
                      "AI Engineer", "Confidential - Giza", "Read X-ray images.", "https://eg.indeed.com/pagead/clk?x=2"])
    assert len({x.job_id for x in parse_alert("a@indeed.com", "", text)}) == 2


def test_linkedin_keeps_companies_and_titles_that_look_like_its_own_text():
    text = ("Hi there,\nNorthwind is hiring for a AI Engineer role. This is based on your alert for “AI”.\nAI Engineer\nNorthwind\nCairo\n"
            "View job: https://www.linkedin.com/comm/jobs/view/11/\n\n-----------------------\n\n"
            "ML Engineer\nHi Tech\nGiza\nThis company is actively hiring\nView job: https://www.linkedin.com/comm/jobs/view/12/\n\n"
            "-----------------------\n\nView job: https://www.linkedin.com/jobs/view/99/ now\nAcme\nCairo\n"
            "View job: https://www.linkedin.com/comm/jobs/view/13/\n")
    cards = parse_alert("a@linkedin.com", "", text)
    assert [(x.job_id, x.title, x.company, x.location) for x in cards[:2]] == [("11", "AI Engineer", "Northwind", "Cairo"), ("12", "ML Engineer", "Hi Tech", "Giza")]
    assert cards[2].job_id == "13" and "99" not in cards[2].url


def test_odd_text_on_a_page_is_cleaned():
    assert clip(" " * 800 + "x", 800) == ""
    assert JobCard("wuzzuf", "1", " " * 800 + "AI Engineer", "Acme", "Cairo", "https://wuzzuf.net/x").title == "AI Engineer"
    page = '<script type="application/ld+json">{"@type":"JobPosting","title":"AI \\ud83d Engineer","description":"d \\ud83d"}</script>'
    job = wuzzuf.parse_job_page(page.replace('"@type":"JobPosting"', '"@type": "JobPosting"'))
    job["title"].encode("utf8"), job["description"].encode("utf8")


def test_one_wuzzuf_card_the_service_refuses_does_not_hold_up_the_rest():
    urls = [f"https://wuzzuf.net/jobs/p/id{i}-ai-engineer-acme-cairo-egypt" for i in range(6)]

    def site(req):
        if "sitemap" in str(req.url):
            return httpx.Response(200, text="".join(f"<loc>{u}</loc>" for u in urls))
        body = {"@type": "JobPosting", "title": f"AI Engineer {urls.index(str(req.url))}", "description": "Build models"}
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(body)}</script>')
    got, seen = [], {}

    def forward(cards):
        if any(x["title"].endswith(" 0") for x in cards):
            r = httpx.Response(500, request=httpx.Request("POST", "http://service/cards"))
            r.raise_for_status()
        got.extend(x["title"] for x in cards)
    dropped = []
    for _ in range(4):
        dropped += wuzzuf.run_once(httpx.Client(transport=httpx.MockTransport(site)), seen, forward, sleep=lambda s: None)["dropped"]
    assert sorted(got) == [f"AI Engineer {i}" for i in range(1, 6)]
    assert dropped == [urls[0]]


def test_a_wuzzuf_poll_still_stops_when_the_service_is_down():
    url = "https://wuzzuf.net/jobs/p/id1-ai-engineer-acme-cairo-egypt"

    def site(req):
        body = {"@type": "JobPosting", "title": "AI Engineer", "description": "d"}
        return httpx.Response(200, text=f"<loc>{url}</loc>" if "sitemap" in str(req.url) else f"<script>{json.dumps(body)}</script>")
    seen = {}

    def down(cards):
        raise httpx.ConnectError("down")
    with pytest.raises(httpx.ConnectError):
        wuzzuf.run_once(httpx.Client(transport=httpx.MockTransport(site)), seen, down, sleep=lambda s: None)
    assert seen == {}


# --- the shared daily limit

def test_one_noisy_channel_does_not_push_the_others_to_the_back(tmp_path):
    s = Store(tmp_path / "jobs.db")
    for i in range(30):
        s.add_job(f"noise {i}", "telegram:noisy", JobPost(is_job=True), _skip(), "capped")
    genuine = s.add_job("genuine", "whatsapp:quiet", JobPost(is_job=True), _skip(), "capped")
    assert genuine in [r[0] for r in s.for_retry("capped", limit=2)]


def test_a_post_that_never_got_a_turn_is_named_in_the_end(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "jobs.db", clock)
    s.add_job("waiting", "telegram:x", JobPost(is_job=True), _skip(), "capped")
    clock.now += timedelta(hours=72)
    assert s.used_up() == []  # the PC may just have been off: it gets its turn first
    clock.now += timedelta(hours=30)
    assert len(s.used_up()) == 1


def test_the_owner_hears_when_the_alert_mailbox_list_is_full(tmp_path):
    c = fixed(tmp_path)
    c.post("/alerts/pending", json={"ids": ["m0"]}, headers=HDR)
    for _ in range(2):
        c.post("/alerts/pending", json={"ids": [f"m{i}" for i in range(500)]}, headers=HDR)
    assert texts(c).count("alert emails") == 1


# --- a tap sends only what its own card shows, also after data/ was reset or a file was changed

def test_a_button_from_an_older_database_cannot_send_a_new_job(world):
    c = world
    job_id = draft(c)
    data = send_button(c)
    assert len(data.encode()) <= 64
    old = f"send:{job_id}:1"
    tap(c, old)
    assert row(c, job_id)[0] == "drafted"
    tap(c, old + ":" + "0" * 16)
    assert row(c, job_id)[0] == "drafted"
    tap(c, data)
    assert row(c, job_id)[0] == "approved"


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_draft_changed_on_disk_is_not_sent(world, when):
    c = world
    job_id = draft(c)
    data = send_button(c)
    path = next((c.root / "out" / str(job_id)).rglob("draft.json"))

    def change():
        d = json.loads(path.read_text(encoding="utf8"))
        d["to"] = "other@example.test"
        path.write_text(json.dumps(d), encoding="utf8")
    if when == "before":
        change()
    tap(c, data)
    if when == "after":
        change()
    assert fetch(c, job_id).status_code == 409


# --- upgrades and small things

def test_an_upgrade_cut_off_halfway_is_undone_and_done_again(tmp_path, monkeypatch):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, post_hash TEXT NOT NULL, source TEXT, text TEXT, apply_email TEXT,"
                      "category TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, sent_at TEXT, dup_key TEXT);"
                      "INSERT INTO jobs(post_hash,apply_email,category,status,created_at) VALUES('h1','a@b.co','ai_engineer','drafted','2026-12-20');")
    con.close()
    from jobpipe import store as mod
    real = mod._SharedConnection.execute

    def cut(self, sql, args=()):
        if sql.startswith("UPDATE jobs SET card_at=created_at"):
            raise KeyboardInterrupt
        return real(self, sql, args)
    monkeypatch.setattr(mod._SharedConnection, "execute", cut)
    with pytest.raises(KeyboardInterrupt):
        Store(db)
    monkeypatch.undo()
    s = Store(db)
    assert s._conn.execute("SELECT card_at FROM jobs").fetchone()[0] == "2026-12-20"


def test_hidden_characters_and_short_links_are_caught():
    assert one_line("AI\u202e Engi\u200bneer") == "AI Engineer"
    assert _LINKS.search("see t.me/name")


def test_a_long_run_of_letters_does_not_slow_the_address_search_down():
    import time
    start = time.monotonic()
    assert addresses_in("a" * 200_000 + " hr@acme.example") == {"hr@acme.example"}
    assert time.monotonic() - start < 2
