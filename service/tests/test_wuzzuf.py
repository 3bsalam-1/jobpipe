import json
from datetime import datetime, timedelta, timezone

import httpx

from jobpipe.wuzzuf import SITEMAP_URL, parse_job_page, run_once, slug_candidate

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def page(title="Generative AI Engineer", posted=NOW - timedelta(days=1), valid=NOW + timedelta(days=20),
         company="Example Telecom", region="Giza", desc="<p>Build <b>LLM</b> apps with Python.</p><p>2+ years of experience.</p>"):
    ld = {"@context": "https://schema.org/", "@type": "JobPosting", "title": title, "datePosted": posted.isoformat(),
          "validThrough": valid.isoformat(), "description": desc,
          "hiringOrganization": {"@type": "Organization", "name": company},
          "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "addressRegion": region, "addressCountry": "EG"}}}
    return f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body>x</body></html>'


def test_slug_candidates_pick_ai_roles_and_tech_instructors_only():
    yes = ["https://wuzzuf.net/jobs/p/ws1g-generative-ai-engineer-example-telecom-giza-egypt",
           "https://wuzzuf.net/internship/qob3-machine-learning-intern-sample-data-cairo-egypt",
           "https://wuzzuf.net/jobs/p/abcd-programming-trainer-sample-technical-academy-sharqia-egypt",
           "https://wuzzuf.net/jobs/p/eeee-computer-vision-engineer-acme-cairo-egypt"]
    no = ["https://wuzzuf.net/jobs/p/n8om-online-english-instructor-sample-school-cairo-egypt",
          "https://wuzzuf.net/jobs/p/zzzz-accountant-main-street-cairo-egypt",
          "https://wuzzuf.net/jobs/p/kkkk-chain-operator-cairo-egypt",   # "ai" only inside another word
          "https://wuzzuf.net/saudi/p/abcd-ai-engineer-riyadh-saudi-arabia"]
    assert all(slug_candidate(u) for u in yes) and not any(slug_candidate(u) for u in no)


def test_parse_job_page_reads_the_embedded_job_posting():
    job = parse_job_page(page())
    assert job["title"] == "Generative AI Engineer" and job["company"] == "Example Telecom" and job["location"] == "Giza, Egypt"
    assert "LLM" in job["description"] and "<" not in job["description"]
    assert parse_job_page("<html>no data</html>") is None


def _sitemap(*urls):
    return "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


U1 = "https://wuzzuf.net/jobs/p/ws1gsample01-generative-ai-engineer-example-telecom-giza-egypt"
U2 = "https://wuzzuf.net/jobs/p/aaaaaaaaaaaa-ai-engineer-acme-cairo-egypt"
U3 = "https://wuzzuf.net/jobs/p/bbbbbbbbbbbb-senior-accountant-acme-cairo-egypt"


class Site:
    def __init__(self, pages):
        self.pages, self.fetched = pages, []

    def handler(self, req):
        url = str(req.url)
        self.fetched.append(url)
        if url == SITEMAP_URL:
            return httpx.Response(200, text=_sitemap(*self.pages, U3))
        return httpx.Response(200, text=self.pages[url])


def _run(site, seen, posted, **kw):
    sleeps = []
    client = httpx.Client(transport=httpx.MockTransport(site.handler))
    out = run_once(client, seen, posted.append, now=NOW, sleep=sleeps.append, **kw)
    return out, sleeps


def test_new_candidates_become_cards_and_are_remembered():
    site, posted, seen = Site({U1: page(), U2: page("AI Engineer", company="Acme", region="Cairo")}), [], {}
    out, sleeps = _run(site, seen, posted)
    cards = posted[0]
    assert [c["job_id"] for c in cards] == ["ws1gsample01", "aaaaaaaaaaaa"]
    assert cards[0]["source"] == "wuzzuf" and cards[0]["url"] == U1 and cards[0]["company"] == "Example Telecom"
    assert set(seen) == {U1, U2} and U3 not in site.fetched and len(sleeps) == 2
    out2, _ = _run(site, seen, posted := [])
    assert posted == [] and out2["fetched"] == 0  # nothing new, nothing fetched


def test_open_old_listings_are_kept_but_expired_ones_are_remembered_and_dropped():
    old_but_open = page(posted=NOW - timedelta(days=50), valid=NOW + timedelta(days=9))  # Wuzzuf keeps listings open ~60 days
    expired = page(valid=NOW - timedelta(days=1))
    site, posted, seen = Site({U1: old_but_open, U2: expired}), [], {}
    _run(site, seen, posted)
    assert [c["job_id"] for c in posted[0]] == ["ws1gsample01"] and set(seen) == {U1, U2}


def test_page_cap_and_no_query_urls_are_respected():
    many = {f"https://wuzzuf.net/jobs/p/{i:012d}-ai-engineer-co-cairo-egypt": page() for i in range(10)}
    site, posted, seen = Site(many), [], {}
    out, _ = _run(site, seen, posted, max_pages=4)
    assert out["fetched"] == 4 and len(seen) == 4
    assert all("?" not in u for u in site.fetched)  # robots.txt disallows query URLs


def test_failed_forward_keeps_pages_unseen_for_the_next_run():
    site, seen = Site({U1: page()}), {}

    def boom(cards):
        raise RuntimeError("service down")

    client = httpx.Client(transport=httpx.MockTransport(site.handler))
    try:
        run_once(client, seen, boom, now=NOW, sleep=lambda s: None)
    except RuntimeError:
        pass
    assert seen == {}


def test_a_listing_date_without_a_timezone_does_not_crash_the_poll():
    naive = (NOW + timedelta(days=5)).replace(tzinfo=None).isoformat()
    site, posted, seen = Site({U1: page().replace(json.dumps((NOW + timedelta(days=20)).isoformat())[1:-1], naive)}), [], {}
    out, _ = _run(site, seen, posted)
    assert out["forwarded"] == 1 and U1 in seen


class Flaky(Site):
    def __init__(self, pages, status):
        super().__init__(pages)
        self.status = status

    def handler(self, req):
        url = str(req.url)
        if url == U1:
            self.fetched.append(url)
            return httpx.Response(self.status, text="blocked")
        return super().handler(req)


def test_a_rate_limited_or_blocked_page_is_retried_next_poll_and_stops_the_run():
    for status in (429, 403, 408):
        site, posted, seen = Flaky({U1: page(), U2: page("AI Engineer", company="Acme")}, status), [], {}
        _run(site, seen, posted)
        assert U1 not in seen, status          # not remembered, so it is fetched again later
        assert U2 not in site.fetched, status  # and the run backed off instead of hammering the site


def test_a_gone_page_is_remembered_so_it_is_not_fetched_forever():
    for status in (404, 410):
        site, posted, seen = Flaky({U1: page()}, status), [], {}
        _run(site, seen, posted)
        assert U1 in seen, status


def test_an_empty_or_truncated_sitemap_does_not_wipe_the_memory():
    seen = {f"https://wuzzuf.net/jobs/p/{i:012d}-ai-engineer-x-cairo-egypt": "t" for i in range(10)}
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=_sitemap(U1))))
    run_once(client, seen, [].append, now=NOW, sleep=lambda s: None)
    assert len(seen) >= 10  # one URL in the sitemap must not prune ten remembered ones


def test_a_corrupt_state_file_is_set_aside_and_the_watcher_starts_empty(tmp_path):
    from jobpipe.wuzzuf import load_seen, save_seen
    state = tmp_path / "seen.json"
    state.write_text('{"https://x": "t"', encoding="utf8")  # truncated by a crash
    assert load_seen(state) == {} and (tmp_path / "seen.json.corrupt").exists()
    save_seen(state, {"a": "1"})
    assert json.loads(state.read_text(encoding="utf8")) == {"a": "1"} and not list(tmp_path.glob("*.tmp"))


def test_a_poll_reports_what_looks_broken():
    # healthy poll
    site, posted, seen = Site({U1: page()}), [], {}
    out, _ = _run(site, seen, posted)
    assert out["problem"] is None
    # the sitemap lists nothing readable
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>maintenance</html>")))
    assert "sitemap" in run_once(client, {}, [].append, now=NOW, sleep=lambda s: None)["problem"]
    # the site is blocking us
    for status in (403, 429):
        out, _ = _run(Flaky({U1: page()}, status), {}, [])
        assert "blocked" in out["problem"] and str(status) in out["problem"]


def test_job_pages_that_stop_carrying_job_data_are_reported():
    urls = [f"https://wuzzuf.net/jobs/p/{i:012d}-ai-engineer-acme-cairo-egypt" for i in range(10)]
    site = Site({u: "<html><body>a redesigned page without the embedded data</body></html>" for u in urls})
    out, _ = _run(site, {}, [])
    assert out["problem"] and "job pages" in out["problem"]


def _ld(**over):
    base = json.loads(page().split('json">')[1].split("</script>")[0])
    return f'<script type="application/ld+json">{json.dumps({**base, **over})}</script>'


def test_a_job_with_several_locations_or_a_plain_company_name_is_still_read():
    place = {"address": {"addressRegion": "Cairo", "addressCountry": "EG"}}
    job = parse_job_page(_ld(jobLocation=[place, place], hiringOrganization="Acme"))
    assert job["location"] == "Cairo, Egypt" and job["company"] == "Acme"


def test_one_odd_page_does_not_stop_the_poll():
    site, posted, seen = Site({U1: _ld(jobLocation="Cairo", hiringOrganization=[3], description=7), U2: page("AI Engineer")}), [], {}
    _run(site, seen, posted)
    assert "aaaaaaaaaaaa" in [c["job_id"] for c in posted[0]]


def test_an_unreadable_page_is_tried_three_times_and_then_left():
    site, seen = Site({U1: "<html>nothing here</html>"}), {}
    fetched = [_run(site, seen, [])[0]["fetched"] for _ in range(4)]
    assert fetched == [1, 1, 1, 0]


def test_unreadable_pages_add_up_across_polls_until_the_owner_is_told():
    urls = [f"https://wuzzuf.net/jobs/p/a{i}-ai-engineer-acme-cairo-egypt" for i in range(3)]
    site, seen = Site({u: "<html></html>" for u in urls}), {}
    problems = [_run(site, seen, [])[0]["problem"] for _ in range(4)]
    assert problems[0] is None and all("layout" in (p or "") for p in problems[1:])   # stays reported while nothing works
    site.pages["https://wuzzuf.net/jobs/p/bb-ai-engineer-acme-cairo-egypt"] = page()
    assert _run(site, seen, [])[0]["problem"] is None and _run(site, seen, [])[0]["problem"] is None


def test_only_wuzzuf_links_are_followed():
    assert not slug_candidate("https://evil.example/jobs/p/abcd-ai-engineer-cairo-egypt")
    assert not slug_candidate("http://wuzzuf.net.evil.example/jobs/p/abcd-ai-engineer-cairo-egypt")


def test_cards_are_handed_over_in_small_batches_and_each_batch_is_remembered():
    urls = [f"https://wuzzuf.net/jobs/p/a{i}-ai-engineer-acme-cairo-egypt" for i in range(7)]
    site, seen, sizes = Site({u: page() for u in urls}), {}, []

    def forward(cards):
        sizes.append(len(cards))
        if len(sizes) == 2:
            raise httpx.ConnectError("service went away")

    client = httpx.Client(transport=httpx.MockTransport(site.handler))
    try:
        run_once(client, seen, forward, now=NOW, sleep=lambda _: None)
    except httpx.ConnectError:
        pass
    assert sizes == [5, 2] and len(seen) == 5
