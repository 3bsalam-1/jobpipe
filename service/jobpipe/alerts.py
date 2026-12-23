"""Parse job-alert emails (LinkedIn, Indeed, Glassdoor) into plain job cards. No network and no LLM here."""
import hashlib
import html as htmllib
import re
import urllib.parse as urlparse
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser

from jobpipe.extract import addresses_in
from jobpipe.judge import has_description
from jobpipe.schemas import JobPost, JobRole, clip, visible
from jobpipe.policy import get_policy
from jobpipe.score import location_ok

_SENDERS = {"glassdoor.com": "glassdoor", "indeed.com": "indeed", "linkedin.com": "linkedin"}
_RATING = re.compile(r"^\d(\.\d)?\s*★$")
_AGE = re.compile(r"^(just posted|today|\d+\s*[hd]|\d+\+?\s*(hours?|days?|minutes?|weeks?)\s*(ago)?|active .*)$", re.I)
_TAGS = {"easy apply", "easily apply", "best place to work", "urgently hiring", "fast growing", "new"}


@dataclass
class JobCard:
    source: str
    job_id: str
    title: str
    company: str | None
    location: str | None
    url: str
    snippet: str = ""
    age: str | None = None

    def __post_init__(self):
        """Strangers write these fields: one line each and never huge, whatever the email or page holds."""
        def tidy(value: str | None, limit: int) -> str:
            return clip(" ".join(clip(visible(value or "").strip(), limit * 4).split()), limit)
        self.title, self.snippet = tidy(self.title, 200), tidy(self.snippet, 6000)
        self.url = self.url.strip()[:2000] if self.url.strip().startswith(("https://", "http://")) else ""
        self.job_id, self.age = tidy(self.job_id, 200), tidy(self.age, 40) or None
        self.company, self.location = tidy(self.company, 200) or None, tidy(self.location, 200) or None


def _on_site(url: str, domain: str) -> bool:
    """Only a plain host name counts: with any other character in it, urlparse, a browser and Telegram may each read another site."""
    m = re.match(r"https://([a-z0-9.-]+)/[!-\[\]-~]*\Z", url, re.I)
    return bool(m) and (m[1].lower() == domain or m[1].lower().endswith("." + domain))


def _lines(text: str) -> list[str]:
    """Only a mail's own line ends. splitlines() also cuts at characters an employer can put inside a title."""
    return [line.strip() for line in re.split(r"\r\n|\r|\n", text)]


_INDEED_LINK = re.compile(r"https://(?:[\w-]+\.)*indeed\.com/(?:rc/clk|pagead|viewjob)\S*")


def source_for_sender(sender: str) -> str | None:
    host = (sender or "").rsplit("@", 1)[-1].strip().rstrip(">").lower() if "@" in (sender or "") else ""
    for domain, name in _SENDERS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return None


class _Anchors(HTMLParser):
    """Collects, for each <a> whose href contains `pattern`, the href and its visible text pieces."""

    def __init__(self, pattern: str):
        super().__init__()
        self.pattern, self.items, self._href, self._parts = pattern, [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if self.pattern in href:
                self._href, self._parts = htmllib.unescape(href).strip(), []

    def handle_data(self, data):
        if self._href is not None and data.strip():
            self._parts.append(" ".join(data.split()).replace("\xa0", " ").strip())

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.items.append((self._href, [p for p in self._parts if p]))
            self._href = None


def _glassdoor(html: str) -> list[JobCard]:
    parser = _Anchors("partner/jobListing")
    parser.feed(html or "")
    cards: dict[str, JobCard] = {}
    for href, parts in parser.items:
        job_id = (urlparse.parse_qs(urlparse.urlparse(href).query).get("jobListingId") or [""])[0]
        parts = [p for p in parts if not _RATING.match(p)]
        if not job_id or len(parts) < 3 or job_id in cards or not _on_site(href, "glassdoor.com"):
            continue
        company, title, location, *rest = parts
        age = rest[-1] if rest and _AGE.match(rest[-1]) else None
        cards[job_id] = JobCard("glassdoor", job_id, title, company, location, href, age=age)
    return list(cards.values())


def _only_indeeds(closing: set[int], lines: list[str]) -> set[int]:
    """Without the links an employer may have written. Indeed's own click links carry this email's id (alid), which an employer
    cannot know; an advert's link has no job id, so a false one can take nobody's place."""
    def param(i: int, name: str) -> str:
        return (urlparse.parse_qs(urlparse.urlparse(lines[i]).query).get(name) or [""])[0]
    clicks = {i for i in closing if "/clk" in urlparse.urlparse(lines[i]).path}
    mail_ids = Counter(param(i, "alid") for i in clicks if param(i, "alid"))
    if mail_ids:
        ours = mail_ids.most_common(1)[0][0]
        return {i for i in clicks if param(i, "alid") == ours or not param(i, "jk")}
    return clicks or closing


def _indeed(text: str) -> list[JobCard]:
    cards, buf, started = [], [], False
    lines = _lines(text or "")
    links = [i for i, line in enumerate(lines) if _INDEED_LINK.match(line)]
    # Indeed's own link closes its job with an empty line; one followed by more text was written by the employer
    closing = {i for i in links if i + 1 < len(lines) and not lines[i + 1]}
    closing = closing | {i for i in links if i + 1 == len(lines)} if closing else set(links)  # a mail without empty lines: every link
    closing = _only_indeeds(closing, lines)
    for i, line in enumerate(lines):
        if not line:
            continue
        if not started:
            started = line.lower().startswith("see matching results")
            continue
        m = _INDEED_LINK.match(line) if i in closing else None
        if m:
            url = m.group(0)
            jk = (urlparse.parse_qs(urlparse.urlparse(url).query).get("jk") or [""])[0]
            if len(buf) >= 2:
                head, rest = buf[0], buf[2:]
                company, _, location = buf[1].rpartition(" - ")
                if not company:
                    company, location = buf[1], None
                age = rest.pop() if rest and _AGE.match(rest[-1]) else None
                snippet = " ".join(r for r in rest if r.lower() not in _TAGS)
                if not jk:  # a sponsored job: its link has no id and changes in every email
                    unnamed = f"|{location}|{snippet}" if _letters(company) in _NO_COMPANY else ""  # two unnamed employers are not one
                    jk = "ad-" + hashlib.sha256(visible(f"{head}|{company}{unnamed}").lower().encode()).hexdigest()[:16]
                cards.append(JobCard("indeed", jk, head, company, location, url, snippet, age))
            buf = []
        elif line.startswith("http"):
            continue
        else:
            buf.append(line)  # the footer lands here too: no job link follows it, so it never becomes a card
    return cards


_ABOUT_AN_APPLICATION = re.compile(r"\s*Your (application|update)\b")  # "Your application was sent to ...", "Your update from ..."


def should_list_jobs(sender: str, text: str) -> bool:
    """False for LinkedIn's other mail from its suggestions address, where finding no job is normal."""
    if "jobs-noreply@linkedin.com" not in sender.lower():
        return True
    return "view job:" in text.lower() and not _ABOUT_AN_APPLICATION.match(text)


def _linkedin(text: str) -> list[JobCard]:
    if _ABOUT_AN_APPLICATION.match(text or ""):
        return []  # it shows the job you just applied to
    cards = []
    for number, block in enumerate(re.split(r"\n-{10,}\n", text or "")):
        lines = [l for l in _lines(block) if l]
        links = [i for i, l in enumerate(lines) if l.lower().startswith("view job:")]
        m = re.search(r"/jobs/view/(\d+)", lines[links[-1]]) if links else None  # LinkedIn's own link closes the block
        if not m:
            continue
        # only the first block has LinkedIn's greeting; anywhere else such words are part of a title or a company name
        intro = [i for i, l in enumerate(lines[:4]) if l.startswith("Hi ") or "is hiring for" in l or "This is based on your alert" in l]
        start = intro[-1] + 1 if number == 0 and intro else 0
        # suggestion emails put headings before a job, and every heading ends with a LinkedIn link of its own
        start = max([start] + [i + 1 for i, l in enumerate(lines[:links[-1]]) if "https://www.linkedin.com/comm/" in l and i not in links])
        body = lines[start:links[-1]]
        if len(body) < 3:
            continue
        title, company, location = body[:3]
        cards.append(JobCard("linkedin", m.group(1), title, company, location, f"https://www.linkedin.com/jobs/view/{m.group(1)}/"))
    return cards


def source_label(sender: str) -> str | None:
    """"LinkedIn", "Indeed" or "Glassdoor" for a known alert sender, else None."""
    source = source_for_sender(sender)
    return _LABELS.get(source) if source else None


def parse_alert(sender: str, html: str, text: str) -> list[JobCard]:
    source = source_for_sender(sender)
    if source == "glassdoor":
        return _glassdoor(html)
    if source == "indeed":
        return _indeed(text)
    if source == "linkedin":
        return _linkedin(text)
    return []


_RELEVANT = re.compile(
    r"\b(ai|a\.i\.|artificial|machine[- ]learning|ml|deep[- ]learning|computer[- ]vision|vision|nlp|llm|llms|genai|gen[- ]ai|"
    r"generative|data[- ]scien\w*|instructor|trainer|rag|yolo|cv|neural|robotics?|mlops|agentic|opencv|ocr|image processing|perception)\b", re.I)
_LABELS = {"linkedin": "LinkedIn", "indeed": "Indeed", "glassdoor": "Glassdoor", "wuzzuf": "Wuzzuf"}


def looks_relevant(card: JobCard) -> bool:
    """Cheap keyword gate so unrelated cards never cost an LLM call."""
    return bool(_RELEVANT.search(f"{card.title} {card.snippet}"))


def _letters(text: str | None) -> str:
    return re.sub(r"[\W_]+", "", (text or "").lower())


_NO_COMPANY = {"", "confidential", "confidentialcompany", "undisclosed", "anonymous", "hidden", "unknown", "na", "notspecified"}


def dup_key(card: JobCard) -> str | None:
    """Company and title, to spot one job on two boards. None without a real company name: two unnamed employers are not one."""
    company, title = _letters(card.company), _letters(card.title)
    return None if company in _NO_COMPANY else f"{company}|{title}"


def card_text(card: JobCard) -> str:
    lines = [card.title]
    if card.company:
        lines.append(f"Company: {card.company}")
    if card.location:
        lines.append(f"Location: {card.location}")
    if card.age:
        lines.append(f"Posted: {card.age}")
    if card.snippet:
        lines.append(card.snippet)
    lines.append(f"Link: {card.url}")
    return "\n".join(lines)


def card_note(card: JobCard) -> str:
    label = _LABELS.get(card.source, card.source)
    if card.source == "wuzzuf":
        return "From Wuzzuf. Check the requirements on the page before applying."
    return f"From a {label} job alert. Only the title and a short summary are known, so check the requirements before applying."


_AI_TITLE = re.compile(r"\b(ai|a\.i\.|aiml|artificial intelligence|machine[- ]learning|ml|deep[- ]learning|nlp|llm|llms|genai|gen[- ]ai|"
                       r"generative|data scien\w*|mlops)\b", re.I)
_CV_TITLE = re.compile(r"computer[- ]vision|\bvision\b|image processing|opencv|\byolo\b|\bperception\b", re.I)
_WORKER = re.compile(r"\b(engineer|developer|scientist|specialist|researcher|intern|internship|programmer)\b", re.I)
_NOT_TECH_ROLE = re.compile(r"\b(sales|marketing|artist|editor|creative|graphic|social media|business development|recruit\w*|hr|"
                            r"writer|translator|locali[sz]ation|presales|seo|qa)\b", re.I)
_NOT_TECH_AREA = re.compile(r"\b(content|design\w*|video|customer|quality|test\w*|support|operator|investment|financial|account\w*)\b", re.I)
_TEACHER = re.compile(r"\b(instructor|trainer|teacher|lecturer|mentor|tutor)\b", re.I)
_TEACH_TOPIC = re.compile(r"\b(ai|a\.i\.|artificial|machine[- ]learning|ml|deep[- ]learning|computer[- ]vision|llm|nlp|data scien\w*)\b", re.I)
_WEB_ONLY = re.compile(r"full[- ]?stack|front[- ]?end|back[- ]?end|web developer|mobile|android|\bios\b|wordpress|\.net|\bphp\b|java developer", re.I)
_ML_CORE = re.compile(r"machine[- ]learning|deep[- ]learning|computer[- ]vision|\bnlp\b|\bml\b|data scien\w*|\bllm\b|mlops", re.I)


def _not_tech(title: str) -> bool:
    """A sales, writer or QA role is out. A word that only names the application area (quality, video, support, financial)
    is out too, unless the title is itself a core ML or computer-vision job ("Computer Vision Engineer - Quality Inspection")."""
    if _NOT_TECH_ROLE.search(title):
        return True
    return bool(_NOT_TECH_AREA.search(title)) and not (_ML_CORE.search(title) or _CV_TITLE.search(title))
_LANGS = r"(?:german|french|italian|spanish|dutch|russian|turkish|chinese|japanese|korean|portuguese|polish|swedish)"
_FOREIGN = re.compile(rf"\b{_LANGS}\W+(?:speaker|speaking)\b|\b(?:fluen\w*|proficien\w*|native(?:[- ]level)?)\W+(?:in\W+)?{_LANGS}\b|"
                      rf"\b{_LANGS}\W+(?:language\W+)?(?:is\W+)?(?:required|mandatory|a must)\b", re.I)
_OFF_STACK = re.compile(r"\bc#|asp\.net|\.net core|\bjava se\b|spring boot|\bphp\b", re.I)
_PYTHON = re.compile(r"\bpython\b|pytorch|tensorflow|scikit|sklearn", re.I)
_UNPAID = re.compile(r"\bunpaid\b(?![- ]leave)", re.I)
_YEARS = re.compile(r"(?<![\w/])(?<!within )(?<!over )(?<!past )(?<!last )(?<!for )(\d{1,2})\s*(?:\+|-|–|to)?\s*(?:\d{1,2})?\s*\+?\s*"
                    r"years?\b(?!\s*(?:ago|old|of age|anniversary))", re.I)
_REMOTE = re.compile(r"(?<!not )(?<!non-)(?<!non )\bremote\b(?!\s+sensing)|work from home|\bwfh\b", re.I)


def _category(title: str) -> str:
    if _TEACHER.search(title) and _TEACH_TOPIC.search(title) and not _not_tech(title):
        return "ai_instructor"
    if _not_tech(title) or not _WORKER.search(title):
        return "other"
    if _WEB_ONLY.search(title) and not _ML_CORE.search(title):
        return "other"  # a web developer whose title mentions AI is still a web developer
    if _CV_TITLE.search(title):
        return "cv_engineer"
    return "ai_engineer" if _AI_TITLE.search(title) else "other"


MAX_PLAUSIBLE_YEARS = 15  # "20 years in the market" is about the company, not a requirement


def _min_years(snippet: str | None) -> int | None:
    """The highest minimum the description asks for (a 1-2 year range counts as 1; '15 years ago' is not a requirement)."""
    found = [n for m in _YEARS.finditer(snippet or "") if (n := int(m.group(1))) <= MAX_PLAUSIBLE_YEARS]
    return max(found) if found else None


def _hard_excluded(text: str) -> bool:
    """Needs a language we don't offer, pays nothing, or wants a stack we don't use."""
    return bool(_FOREIGN.search(text) or _UNPAID.search(text) or (_OFF_STACK.search(text) and not _PYTHON.search(text)))


def rescue_candidate(card: JobCard) -> bool:
    """A plain title the rules reject, whose description is clearly about machine learning: worth an LLM look."""
    snippet = card.snippet or ""
    if not has_description(snippet) or _hard_excluded(f"{card.title} {snippet}"):
        return False
    if _not_tech(card.title) or not _WORKER.search(card.title):
        return False
    if len({m.lower() for m in _ML_CORE.findall(snippet)}) < 2:
        return False
    years = _min_years(snippet)
    remote = bool(_REMOTE.search(f"{card.location or ''} {snippet}"))
    return (years is None or years <= get_policy().max_min_years) and location_ok(JobPost(is_job=True, location=card.location, remote=remote))


_OTHER_DESK = re.compile(r"^[^@]*(?:accommodat|accessib|privacy|gdpr|support|no-?reply|abuse|legal|complain|fraud)", re.I)


def _apply_address(snippet: str) -> str | None:
    """The one address in a description that can take an application; None when there is none or it is not clear which."""
    found = {a for a in addresses_in(snippet) if not _OTHER_DESK.search(a)}
    return found.pop() if len(found) == 1 else None


def classify_card(card: JobCard) -> JobPost:
    """Rules, not an LLM: the title gives the role, the description gives the years. Costs no API quota."""
    category = "other" if _hard_excluded(f"{card.title} {card.snippet or ''}") else _category(card.title)
    years = _min_years(card.snippet)
    return JobPost(
        is_job=True, company=card.company, location=card.location,
        remote=bool(_REMOTE.search(f"{card.location or ''} {card.snippet or ''}")),
        apply_email=_apply_address(card.snippet or ""),
        roles=[JobRole(title=card.title, category=category, min_years=years)],
    )
