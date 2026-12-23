"""Polite Wuzzuf watcher. Reads only what robots.txt allows: the job sitemap and individual job pages (no search URLs)."""
import html as htmllib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from jobpipe.config import Settings, get_settings, require_secrets
from jobpipe.health import Health, beat
from jobpipe.schemas import clip

SITEMAP_URL = "https://wuzzuf.net/sitemap-job-1.xml"
USER_AGENT = "jobpipe-personal/0.1 (personal job alerts; low rate)"
MIN_PAGES_TO_JUDGE = 8  # this many readable pages with no job data in any of them means the layout changed
MIN_UNREAD = 3  # few new jobs appear per poll, so unreadable pages are also counted across polls
MAX_READS = 3
UNREAD = "unread:"
BATCH = 5
_AI = re.compile(r"(?:^|-)(ai|artificial|machine-learning|ml|computer-vision|deep-learning|nlp|llm|llms|genai|generative|"
                 r"data-scientist|data-science|robotics|mlops|yolo)(?:-|$)")
_TEACHER = re.compile(r"(?:^|-)(instructor|trainer)(?:-|$)")
_TECH = re.compile(r"(?:^|-)(python|programming|software|data|computer|coding|ai|machine|robotics|iot|it)(?:-|$)")
_PATHS = ("/jobs/p/", "/internship/")


def _slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[-1]


def slug_candidate(url: str) -> bool:
    """Decide from the URL alone, so unrelated jobs are never fetched."""
    if not url.startswith(("https://wuzzuf.net/", "https://www.wuzzuf.net/")) or not any(p in url for p in _PATHS) or "?" in url:
        return False
    slug = _slug(url)
    return bool(_AI.search(slug) or (_TEACHER.search(slug) and _TECH.search(slug)))


def _date(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed and parsed.tzinfo is None else parsed  # no zone given: read it as UTC


def _first(value):
    """schema.org allows one value or a list of them; the first one is enough here."""
    return (value[0] if value else None) if isinstance(value, list) else value


def _dict(value) -> dict:
    value = _first(value)
    return value if isinstance(value, dict) else {}


def _text(value) -> str:
    value = _first(value)
    return value.encode("utf8", "replace").decode("utf8") if isinstance(value, str) else ""  # half an emoji cannot be sent on


def parse_job_page(page: str) -> dict | None:
    for block in re.findall(r"<script[^>]*>(.*?)</script>", page or "", flags=re.S):
        if '"JobPosting"' not in block:
            continue
        try:
            data = json.loads(block)
        except ValueError:
            continue
        data = _first(data)
        if not isinstance(data, dict) or data.get("@type") != "JobPosting":
            continue
        address = _dict(_dict(data.get("jobLocation")).get("address"))
        region, country = _text(address.get("addressRegion")), _text(address.get("addressCountry"))
        country = {"EG": "Egypt"}.get(country, country)
        employer = _first(data.get("hiringOrganization"))
        text = htmllib.unescape(re.sub(r"<[^<>]+>", " ", _text(data.get("description"))))
        return {
            "title": _text(data.get("title")),
            "company": (_text(employer) or _text(_dict(employer).get("name"))) or None,
            "location": ", ".join(x for x in (region, country) if x) or None,
            "description": " ".join(text.split()),
            "posted": _date(_text(data.get("datePosted"))), "valid": _date(_text(data.get("validThrough"))),
        }
    return None


def _failed_reads(seen: dict, url: str) -> int:
    """How often this page came back without job data (kept in `seen` as "unread:N"); 0 for a handled or unknown page."""
    mark = seen.get(url, "")
    return int(mark[len(UNREAD):]) if mark.startswith(UNREAD) else 0


def run_once(client: httpx.Client, seen: dict, forward: Callable[[list[dict]], object], now: datetime | None = None,
             sleep: Callable[[float], None] = time.sleep, max_pages: int = 40, delay: float = 4.0) -> dict:
    """One poll. A page is remembered only after its card was handed over, so a failure is retried next time.
    A page without job data is tried on MAX_READS polls: it may be a glitch, or the layout may have changed."""
    now = now or datetime.now(timezone.utc)
    resp = client.get(SITEMAP_URL, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    urls = re.findall(r"<loc>([^<]+)</loc>", resp.text)
    candidates = [u for u in urls if slug_candidate(u)]
    todo = [u for u in candidates if u not in seen or 0 < _failed_reads(seen, u) < MAX_READS][:max_pages]
    cards = []
    pages_ok = parsed = answered = 0
    blocked: int | None = None
    for url in todo:
        sleep(delay)
        try:
            page = client.get(url, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError:
            continue  # network trouble: try again on the next poll
        if page.url.host != "wuzzuf.net" and not page.url.host.endswith(".wuzzuf.net"):
            continue  # redirected to another site
        if page.status_code in (403, 408, 429):
            blocked = page.status_code
            break  # blocked or rate limited: stop this run, those pages stay unseen and come back on the next poll
        if page.status_code >= 500 or (page.status_code >= 400 and page.status_code not in (404, 410)):
            continue
        answered += 1
        job = parse_job_page(page.text) if page.status_code == 200 else None
        if page.status_code == 200:
            pages_ok += 1
        if not job:
            seen[url] = f"{UNREAD}{_failed_reads(seen, url) + 1}" if page.status_code == 200 else now.isoformat()
            continue
        parsed += 1
        if not job["valid"] or job["valid"] > now:  # still open; "new" means new to us, not newly posted
            cards.append({"source": "wuzzuf", "job_id": url.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0],
                          "title": job["title"], "company": job["company"], "location": job["location"], "url": url,
                          "snippet": clip(job["description"], 4000),
                          "age": job["posted"].date().isoformat() if job["posted"] else None})
        else:
            seen[url] = now.isoformat()
    handed: list[dict] = []
    refused: list[str] = []
    for i in range(0, len(cards), BATCH):  # the service keeps every card it was given, so a batch counts as handled
        batch = cards[i:i + BATCH]
        try:
            forward(batch)
            handed.extend(batch)
            seen.update({c["url"]: now.isoformat() for c in batch})
        except httpx.TransportError:
            raise  # the service is away: everything waits for the next poll
        except Exception as exc:  # noqa: BLE001 - one odd card can spoil a batch: find it
            for card in batch:
                try:
                    if len(batch) == 1:
                        raise exc
                    forward([card])
                    handed.append(card)
                    seen[card["url"]] = now.isoformat()
                except httpx.TransportError:
                    raise
                except Exception as inner:  # noqa: BLE001
                    refused.append(card["url"])
                    error = inner
    if refused and not handed and (len(refused) > 1 or not _failed_reads(seen, refused[0])):
        raise error  # nothing gets through, so the service is the problem and not a page
    dropped = [u for u in refused if _failed_reads(seen, u)]  # refused on an earlier poll too
    seen.update({u: now.isoformat() if u in dropped else f"{UNREAD}1" for u in refused})
    if len(urls) >= len(seen) / 2:  # an empty or cut-off sitemap must not make every listing look new later
        listed = set(urls)
        for stale in [u for u in seen if u not in listed]:
            del seen[stale]
    unread = [u for u in seen if _failed_reads(seen, u) >= 2]
    if parsed:  # other pages read fine, so these are odd pages and not a new layout
        seen.update({u: now.isoformat() for u in unread})
        unread = []
    problem = None
    if not urls:
        problem = "the job sitemap lists no jobs (maintenance, or its format changed)"
    elif blocked:
        problem = f"Wuzzuf blocked us or is rate limiting us (HTTP {blocked})"
    elif todo and not answered:
        problem = "no job page could be loaded (timeouts or server errors)"
    elif (pages_ok >= MIN_PAGES_TO_JUDGE and parsed == 0) or len(unread) >= MIN_UNREAD:
        problem = "job pages no longer carry job data (the page layout probably changed)"
    return {"candidates": len(candidates), "fetched": len(todo), "forwarded": len(handed), "problem": problem, "dropped": dropped}


def load_seen(state: Path) -> dict:
    """The remembered listings; a corrupt file (a crash mid-write) is set aside and the watcher starts empty."""
    if not state.exists():
        return {}
    try:
        data = json.loads(state.read_text(encoding="utf8"))
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    state.replace(state.with_name(state.name + ".corrupt"))
    return {}


def save_seen(state: Path, seen: dict) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    tmp = state.with_name(state.name + ".tmp")
    tmp.write_text(json.dumps(seen), encoding="utf8")
    tmp.replace(state)  # atomic: a crash leaves the old file, never a half-written one


def main(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    require_secrets(settings, "READER_API_KEY")
    state = Path(settings.data_dir) / "wuzzuf-seen.json"
    seen = load_seen(state)
    client = httpx.Client(timeout=30, follow_redirects=True)

    def pause(seconds: float) -> None:
        beat(settings.data_dir, "wuzzuf")  # a poll takes minutes: keep Docker's health check green while it works
        time.sleep(seconds)

    def forward(cards: list[dict]) -> None:
        beat(settings.data_dir, "wuzzuf")
        r = httpx.post(f"{settings.service_url}/cards", json={"cards": cards}, headers={"X-API-Key": settings.reader_api_key}, timeout=900)
        r.raise_for_status()
        print(f"forwarded {len(cards)} card(s): {r.json()}", flush=True)

    def notify(text: str) -> None:
        try:
            httpx.post(f"{settings.service_url}/notify", json={"text": text}, headers={"X-API-Key": settings.reader_api_key},
                       timeout=30).raise_for_status()
        except Exception as exc:  # noqa: BLE001 - a missed warning must not stop the watcher
            health.not_delivered("Wuzzuf watcher")
            print(f"could not send the warning: {exc!r}", flush=True)

    health = Health(threshold=2)  # one bad poll can be a blip; two in a row is worth a message
    print(f"wuzzuf watcher started; every {settings.wuzzuf_interval_minutes} min", flush=True)
    while True:
        problem = None
        try:
            result = run_once(client, seen, forward, sleep=pause, max_pages=settings.wuzzuf_max_pages)
            problem = result.get("problem")
            if dropped := result["dropped"]:
                notify(f"⚠️ {len(dropped)} Wuzzuf page(s) could not be processed. Please look yourself:\n" + "\n".join(u[:250] for u in dropped[:3]))
            print(result, flush=True)
        except Exception as exc:  # noqa: BLE001
            problem = f"the poll crashed ({type(exc).__name__})"
            print(f"wuzzuf poll failed: {exc!r}", flush=True)
        save_seen(state, seen)  # also after a crash: the batches already handed over must not be sent again
        if message := health.record("Wuzzuf watcher", problem):
            notify(message)
        for _ in range(settings.wuzzuf_interval_minutes):  # sleep in minutes so the heartbeat keeps ticking
            beat(settings.data_dir, "wuzzuf")
            time.sleep(60)


if __name__ == "__main__":
    main()
