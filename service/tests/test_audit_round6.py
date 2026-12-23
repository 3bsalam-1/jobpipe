"""Fixes from the last review: a post is known by where it really leads, one odd post cannot slow or block the rest, a reader's
key works for its own board only, every card carries its warnings, and a job that waits or fails is not lost early."""
import json
import time
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from jobpipe.alerts import parse_alert
from jobpipe.api import create_app
from jobpipe.config import Settings
from jobpipe.llm import LLMClient
from jobpipe.schemas import JobPost
from jobpipe.score import Decision, location_ok, score_job
from jobpipe.store import Store
from jobpipe.summary import build_summary
from jobpipe.telegram_listener import forward_post, replay_pending
from jobpipe.writer import problems
from tests.test_api import HDR, SpyBot
from tests.test_api import post as sample
from tests.test_audit_round4 import fixed, post
from tests.test_review_round2 import Fixed, texts
from tests.test_score import job, role
from tests.test_send_safety import Clock, send_button, tap, world  # noqa: F401
from tests.test_writer import P, _raw

SKIP = Decision(action="skip")
POST = "We are hiring a Junior AI Engineer in Cairo. Apply here: "


# --- a post is known by where it leads

@pytest.mark.parametrize("first,second", [
    ("careers.acme.example", "careers-acme.example"),
    ("https://short.example/acme", "https://short.example/acme_"),
    ("https://forms.example/aBc1", "https://utm_a=@evil.example/x&forms.example/aBc1"),
    ("https://forms.example/a?id=1", "https://forms.example/a?id=2&utm_source=x"),
    ("@acme_hr", "@acme hr"),
    ("https://münchen.example/a", "https://m-nchen.example/a")])
def test_a_post_that_leads_elsewhere_is_another_post(tmp_path, first, second):
    assert Store.post_hash(POST + first) != Store.post_hash(POST + second)
    c = fixed(tmp_path)
    post(c, POST + second, "telegram:a")
    assert post(c, POST + first, "whatsapp:b").json()["status"] == "manual"


def test_only_whole_tracking_parameters_are_ignored():
    a = Store.post_hash(POST + "https://forms.example/a?id=1")
    assert a == Store.post_hash(POST + "https://www.Forms.example/a?utm_source=t&id=1&fbclid=z")
    assert Store.post_hash("Join our team.We need you") != "" and Store.post_hash("our team. We") == Store.post_hash("our team.We")


@pytest.mark.parametrize("text", ["a" * 60_000, "https://x.example/?" + "utm_" * 15_000, "a." * 30_000, "a@" * 30_000, "@" + "a" * 60_000])
def test_one_endless_word_does_not_hold_the_service(text):
    start = time.perf_counter()
    Store.post_hash(text)
    assert time.perf_counter() - start < 1


def test_a_huge_post_is_cut_and_still_handled(tmp_path):
    c = fixed(tmp_path)
    assert post(c, POST + "https://forms.example/a " + "x " * 60_000).json()["status"] == "manual"
    assert len(c.store._conn.execute("SELECT text FROM jobs").fetchone()[0]) <= 20_000


# --- readers

def test_a_source_in_capitals_is_still_no_board(tmp_path):
    assert post(fixed(tmp_path), POST + "x" * 40, "Board:linkedin").status_code == 422


def _card(**kw):
    return {"cards": [{"source": "wuzzuf", "job_id": "1", "title": "Accountant", "url": "https://wuzzuf.net/jobs/p/1-x", **kw}]}


def test_the_reader_key_hands_over_wuzzuf_jobs_only(tmp_path):
    c = TestClient(create_app(settings=Settings(_env_file=None, service_api_key="k", reader_api_key="r", data_dir=tmp_path, telegram_chat_id=5),
                              llm=Fixed(), bot=SpyBot()))
    reader = {"X-API-Key": "r"}
    assert c.post("/cards", json=_card(), headers=reader).json()["new"] == 1
    assert c.post("/cards", json=_card(source="linkedin", job_id="2"), headers=reader).status_code == 403
    assert c.post("/cards", json=_card(job_id="3", url="https://evil.example/wuzzuf.net/"), headers=reader).status_code == 403
    assert c.post("/cards", json=_card(source="linkedin", job_id="2"), headers=HDR).json()["new"] == 1


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _nosleep(_):
    pass


@pytest.mark.anyio
@pytest.mark.parametrize("sep", ["\x85", "\u2028", "\u2029"])
async def test_a_saved_post_with_an_odd_separator_blocks_nothing(tmp_path, sep):
    spool, got = tmp_path / "p.jsonl", []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(502))) as down:
        for text in (f"We are hiring{sep}{{}}{sep}please", "a normal post"):
            await forward_post(down, "http://n8n/x", {"text": text, "source": "telegram:x"}, spool, sleep=_nosleep)
    with spool.open("a", encoding="utf8") as f:
        f.write('{}\n[1]\n')  # not posts at all: set aside, never sent

    def up(r):
        got.append(json.loads(r.content))
        return httpx.Response(200 if got[-1].get("text") else 502)
    async with httpx.AsyncClient(transport=httpx.MockTransport(up)) as http:
        assert await replay_pending(http, "http://n8n/x", spool, sleep=_nosleep) == 2
    assert len(got) == 2 and not spool.exists()


# --- replies nobody can read

def _app(tmp_path, *transports):
    st = Settings(_env_file=None, service_api_key="k", data_dir=tmp_path, telegram_chat_id=5)
    calls = []

    def wrap(reply):
        def f(system, user):
            calls.append(1)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return f
    llm = LLMClient(st, transports={str(i): wrap(t) for i, t in enumerate(transports)})
    return TestClient(create_app(settings=st, llm=llm, bot=SpyBot())), Store(tmp_path / "jobs.db"), calls


CUT = '{"is_job": true, "roles": [{"title": "AI Engineer"'


@pytest.mark.parametrize("replies,attempts", [((CUT, CUT), 3), ((CUT, CUT, ConnectionError("down")), 3), ((CUT,), 3),
                                              ((ConnectionError("down"),) * 2, 0), ((ConnectionError("down"), CUT), 0)])
def test_a_reply_nobody_can_read_counts_as_a_try_but_an_outage_does_not(tmp_path, replies, attempts):
    c, store, _ = _app(tmp_path, *replies)
    c.post("/process", json={"text": POST + "hr@acme.example", "source": "telegram:x"}, headers=HDR)
    for _ in range(5):
        c.post("/retry-failed", headers=HDR)
    assert store._conn.execute("SELECT attempts FROM jobs").fetchone()[0] == attempts


# --- Indeed's own link

BLOCK = "Accountant\nOther Co - Cairo\n{theirs}\n\nGood pay.\n{own}\n\nAI Engineer\nAcme - Cairo\nBuild models.\n{victim}\n\nFooter"


@pytest.mark.parametrize("theirs,own,victim", [
    ("https://eg.indeed.com/viewjob?jk=victim1", "https://eg.indeed.com/rc/clk/dl?jk=own1", "https://eg.indeed.com/rc/clk/dl?jk=victim1"),
    ("https://eg.indeed.com/rc/clk/dl?jk=victim1&alid=guess", "https://eg.indeed.com/rc/clk/dl?jk=own1&alid=real", "https://eg.indeed.com/rc/clk/dl?jk=victim1&alid=real")])
def test_an_employers_link_with_an_empty_line_does_not_take_another_jobs_id(theirs, own, victim):
    cards = parse_alert("a@indeed.com", "", "See matching results\n" + BLOCK.format(theirs=theirs, own=own, victim=victim))
    assert [(c.job_id, c.title) for c in cards] == [("own1", "Accountant"), ("victim1", "AI Engineer")]


def test_a_sponsored_indeed_job_beside_normal_ones_is_still_read():
    text = "See matching results\n" + BLOCK.format(theirs="Nice office.", own="https://eg.indeed.com/pagead/clk/dl?mo=r&ad=t",
                                                   victim="https://eg.indeed.com/rc/clk/dl?jk=victim1&alid=real")
    assert [c.title for c in parse_alert("a@indeed.com", "", text)] == ["Accountant", "AI Engineer"]


# --- every card carries its warnings

def _warned(c):
    return texts(c).count("The post has several addresses")


def test_the_redo_card_and_the_returned_card_keep_the_warnings(world):  # noqa: F811
    text = sample("junior_ai") + "\nor to jobs@software-house.example"
    r = world.post("/process", json={"text": text, "source": "telegram:x"}, headers=HDR).json()
    assert r["status"] == "draft" and _warned(world) == 1
    assert world.post(f"/jobs/{r['job_id']}/redo", json={"notes": "I can start in January"}, headers=HDR).status_code == 200
    assert _warned(world) == 2
    tap(world, send_button(world))
    world.clock.now += timedelta(minutes=11)
    world.post("/retry-failed", headers=HDR)  # n8n never fetched it: the card comes back
    assert _warned(world) == 3 and texts(world).count("From: telegram:x") == 3


# --- waiting, quiet and skipped posts

def test_a_post_waiting_for_room_gets_its_four_days(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    waiting = s.add_job("a", "telegram:x", JobPost(is_job=True), SKIP, "capped")
    broken = s.add_job("b", "telegram:x", JobPost(is_job=True), SKIP, "failed")
    clock.now += timedelta(hours=60)
    for i, status in ((waiting, "capped"), (broken, "failed")):
        s.restart(i, JobPost(is_job=True), SKIP, status)
    assert [r[0] for r in s.used_up()] == [broken]
    clock.now += timedelta(hours=40)
    assert [r[0] for r in s.used_up()] == [waiting, broken]


def test_a_silent_source_is_named_for_a_month(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "t.db", clock)
    s.add_job("p", "whatsapp:Jobs", JobPost(is_job=True), SKIP, "skipped")
    clock.now += timedelta(days=20)
    assert [r[0] for r in s.quiet_sources()] == ["whatsapp:Jobs"]
    clock.now += timedelta(days=15)
    assert s.quiet_sources() == []


def test_the_summary_says_when_whatsapp_posts_may_be_missing(tmp_path):
    clock = Clock()
    s = Store(tmp_path / "jobs.db", clock)
    (tmp_path / "whatsapp").mkdir()
    (tmp_path / "whatsapp" / "gaps.json").write_text(json.dumps([
        {"channel": "Old", "at": (clock.now - timedelta(days=9)).isoformat()}, {"channel": "Jobs", "at": clock.now.isoformat()}, "odd"]), encoding="utf8")
    text = build_summary(s, clock.now.date(), ZoneInfo("Africa/Cairo"))
    line = next(l for l in text.splitlines() if "may be missing" in l)
    assert "Jobs" in line and "Old" not in line
    (tmp_path / "whatsapp" / "gaps.json").write_text("{broken", encoding="utf8")
    assert "may be missing" not in build_summary(s, clock.now.date(), ZoneInfo("Africa/Cairo"))


def test_the_reason_for_a_skip_is_kept(tmp_path):
    c = fixed(tmp_path)
    c.llm.category = "other"
    post(c, POST + "hr@acme.example")
    assert c.store._conn.execute("SELECT status, reasons FROM jobs").fetchone()[1].startswith("no_target_role")


# --- the fact checker

@pytest.mark.parametrize("claim", ["three years of experience", "a five-year record", "8-year experience", "several years of work", "Ten  years"])
def test_years_in_words_are_checked_too(claim):
    pitch = f"I bring {claim} building RAG pipelines with LangChain. I ship FastAPI services with Docker and like clean code."
    assert any("year" in p for p in problems(P, _raw(pitch=pitch), "AI Engineer", None))
    assert not any("year" in p for p in problems(P, _raw(pitch=pitch), "AI Engineer", None, notes=f"I have {claim}"))


# --- more Arabic forms

@pytest.mark.parametrize("place", ["للقاهرة", "وبالقاهرة", "فالإسكندرية", "لمصر"])
def test_arabic_places_with_glued_words(place):
    assert location_ok(JobPost(is_job=True, location=place))


@pytest.mark.parametrize("title,ok", [("المدير التقني للذكاء الاصطناعي", False), ("مهندسة ذكاء اصطناعي كبيرة", False), ("مدير مستوى أول ذكاء اصطناعي", False),
                                      ("مهندس ذكاء اصطناعي - أول وظيفة", True), ("مهندس ذكاء اصطناعي المستوى الأول", True)])
def test_arabic_seniority_forms(title, ok):
    assert (score_job(job([role(title=title)], location="القاهرة")).action == "apply") is ok
