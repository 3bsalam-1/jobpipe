"""CV and cover-letter PDFs in the house style of the owner's own CV:
Calibri (rendered with its metric-compatible twin Carlito), text #434343, bold headings with a #1f4e79 rule,
underlined links, US Letter, a centred name block."""
import re
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer

from jobpipe.email_draft import cover_letter_paragraphs
from jobpipe.profile import Profile
from jobpipe.schemas import JobPost, JobRole, RoleCategory
from jobpipe.tailor import item_hits, specific_skills
from jobpipe.writer import Custom

_FONT_DIR = Path(__file__).parent / "fonts"
pdfmetrics.registerFont(TTFont("Carlito", str(_FONT_DIR / "Carlito-Regular.ttf")))
pdfmetrics.registerFont(TTFont("Carlito-Bold", str(_FONT_DIR / "Carlito-Bold.ttf")))
pdfmetrics.registerFontFamily("Carlito", normal="Carlito", bold="Carlito-Bold",
                              italic="Carlito", boldItalic="Carlito-Bold")

TEXT = colors.HexColor("#434343")
RULE = colors.HexColor("#1f4e79")

CATEGORY_TAGS: dict[str, list[str]] = {
    "cv_engineer": ["cv", "ocr"],
    "ai_engineer": ["llm", "rag", "agents", "backend"],
    "ai_instructor": ["instructor", "cv", "llm", "agents"],
}
_HEADLINE_FIELD = re.compile(
    r"\b(ai|ml|ai/ml|machine learning|deep learning|data scien\w*|data analy\w*|data engineer\w*|computer vision|nlp|llm|"
    r"generative ai|genai|vision|python)\b", re.I)
_HEADLINE_BLOCKED = re.compile(
    r"\b(senior|sr|lead|principal|staff|head|director|manager|architect|intern|internship|trainee|instructor|trainer|"
    r"teacher|developer|full[- ]?stack|devops|sales|marketing)\b", re.I)


def job_headline(title: str | None, category: RoleCategory) -> str:
    """The CV headline: the job's own title when it is a plain AI, ML, data or vision role, else the category default.
    Titles with a level the owner does not hold (senior, lead, manager) or a different job (developer, intern) are never used."""
    default = ROLE_TITLES[category]
    if category == "ai_instructor":
        return default
    clean = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    clean = re.split(r"\s[-\u2013\u2014|:]\s|\s[|/]\s", clean)[0]
    clean = _latin(clean)
    if not clean or len(clean.split()) > 5 or len(clean) > 40:
        return default
    if not _HEADLINE_FIELD.search(clean) or _HEADLINE_BLOCKED.search(clean):
        return default
    return clean.upper()


ROLE_TITLES = {"ai_engineer": "AI ENGINEER", "cv_engineer": "COMPUTER VISION ENGINEER",
               "ai_instructor": "AI INSTRUCTOR", "other": "AI ENGINEER"}


class CVTooLongError(Exception):
    """The CV does not fit on one page even at the tightest layout."""


class _Look:
    """Paragraph styles scaled from the body size (the docx body is 9.5pt, name 17pt, headings 10.5pt)."""

    def __init__(self, size: float):
        def style(name, **kw):
            base = dict(fontName="Carlito", fontSize=size, leading=size * 1.17, textColor=TEXT)
            base.update(kw)
            return ParagraphStyle(name, **base)

        self.NAME = style("name", fontName="Carlito-Bold", fontSize=size + 7.5, leading=(size + 7.5) * 1.2,
                          alignment=TA_CENTER, spaceAfter=1)
        self.ROLE = style("role", fontName="Carlito-Bold", fontSize=size + 1, leading=(size + 1) * 1.2,
                          alignment=TA_CENTER, spaceAfter=2)
        self.CENTER = style("center", fontSize=size - 0.5, leading=(size - 0.5) * 1.2, alignment=TA_CENTER,
                            spaceAfter=1)
        self.H2 = style("h2", fontName="Carlito-Bold", fontSize=size + 1, leading=(size + 1) * 1.2,
                        spaceBefore=size * 0.55, spaceAfter=0)
        self.BODY = style("body", spaceAfter=1)
        self.JOB = style("job", fontName="Carlito-Bold", spaceBefore=size * 0.47, spaceAfter=0.5)
        self.BULLET = style("bullet", leftIndent=10, bulletIndent=2, bulletFontName="Carlito", spaceAfter=1)


_DEFAULT = _Look(9.5)

# Fit ladder for the one-page CV rule: (font size, max bullets per job, max projects).
# Font shrinks a little first, then content is cut, least relevant to the role first.
_FIT_LEVELS = [
    (9.5, None, None),
    (9.5, None, 5),
    (9.5, None, 4),
    (9.0, None, 4),
    (9.0, 4, 4),
    (8.5, 4, 4),
    (8.5, 3, 3),
    (8.5, 2, 3),
    (8.0, 2, 2),
]


def _relevance(tags: list[str], category: str) -> int:
    wanted = CATEGORY_TAGS.get(category, [])
    return sum(1 for t in tags if t in wanted)


def _build(flow: list) -> bytes:
    buf = BytesIO()
    SimpleDocTemplate(buf, pagesize=LETTER, leftMargin=11 * mm, rightMargin=11 * mm,
                      topMargin=9 * mm, bottomMargin=9 * mm).build(flow)
    return buf.getvalue()


def _link(label: str, url: str) -> str:
    href = escape(url, {'"': "&quot;"})
    return f'<a href="{href}" color="#434343"><u>{escape(label)}</u></a>'


def _header(profile: Profile, look: _Look, role_title: str | None = None) -> list:
    contact = "  |  ".join([escape(profile.location_display), escape(profile.phone),
                            _link(profile.email, f"mailto:{profile.email}")])
    links = "  |  ".join(_link(label, url) for label, url in profile.links.items())
    flow = [Paragraph(escape(profile.name), look.NAME)]
    if role_title:
        flow.append(Paragraph(escape(role_title), look.ROLE))
    return flow + [Paragraph(contact, look.CENTER), Paragraph(links, look.CENTER)]


def _t(text: str, hide: tuple[str, ...] | list[str] = ()) -> str:
    """CV text for the page: the profile's hide_in_cv words (a place you do not want shown) are removed, and em dashes
    become plain hyphens."""
    for word in hide:
        text = re.sub(rf"\s*,?\s*{re.escape(word)}\b", "", text)
    return escape(text.replace(" \u2014 ", " - ").replace("\u2014", "-"))


def _heading(text: str, look: _Look) -> list:
    return [Paragraph(text.upper(), look.H2),
            HRFlowable(width="100%", thickness=0.75, color=RULE, spaceBefore=1, spaceAfter=2)]


def _rank(items: list[str] | None, key: str) -> int:
    return items.index(key) if items and key in items else 99


def _cv_flow(profile: Profile, category: RoleCategory, look: _Look, max_bullets, max_projects, post_text: str = "",
             custom: Custom | None = None, headline: str | None = None) -> list:
    def t(text: str) -> str:
        return _t(text, profile.hide_in_cv)

    summary = custom.summary if custom else profile.summary.get(category, profile.summary["ai_engineer"])
    flow = _header(profile, look, headline or ROLE_TITLES[category]) + _heading("Professional Summary", look)
    flow += [Paragraph(t(summary), look.BODY)] + _heading("Experience", look)
    for exp in profile.experience:
        flow.append(Paragraph(f"{t(exp.title)} - {t(exp.company)}, {t(exp.period)}", look.JOB))
        bullets = sorted(exp.bullets, key=lambda b: (_rank(custom and custom.bullet_texts, b.text), -item_hits(profile, post_text, b.text), -_relevance(b.tags, category)))[:max_bullets]
        for b in bullets:
            flow.append(Paragraph(t(b.text), look.BULLET, bulletText="•"))
    flow += _heading("Selected Projects", look)
    projects = sorted(profile.projects, key=lambda p: (_rank(custom and custom.project_names, p.name), -item_hits(profile, post_text, f"{p.name} {p.description}"), -_relevance(p.tags, category)))[:max_projects]
    for proj in projects:
        flow.append(Paragraph(f"<b>{t(proj.name)}</b> - {t(proj.description)}", look.BULLET, bulletText="•"))
    flow += _heading("Technical Skills", look)
    asked = set(specific_skills(profile, post_text))
    for group, items in profile.skills.items():
        ordered = sorted(items, key=lambda s: (_rank(custom and custom.skills, s), s not in asked))   # skills the post asks for come first (stable sort)
        flow.append(Paragraph(f"<b>{t(group)}:</b> {t(', '.join(ordered))}", look.BODY))
    flow += _heading("Education & Certifications", look)
    for ed in profile.education:
        flow.append(Paragraph(f"<b>{t(ed.degree)}</b> - {t(ed.school)} | {t(ed.detail)}, "
                              f"{t(ed.period)}", look.BODY))
    for cert in profile.certifications:
        flow.append(Paragraph(t(cert), look.BULLET, bulletText="•"))
    flow.append(Paragraph("<b>Languages:</b> " + t(", ".join(profile.languages)), look.BODY))
    return flow


def render_cv(profile: Profile, category: RoleCategory, post_text: str = "", custom: Custom | None = None,
              headline: str | None = None) -> bytes:
    """Render the CV on exactly one page, or raise CVTooLongError (never return a multi-page CV)."""
    for size, max_bullets, max_projects in _FIT_LEVELS:
        pdf = _build(_cv_flow(profile, category, _Look(size), max_bullets, max_projects, post_text, custom, headline))
        if len(PdfReader(BytesIO(pdf)).pages) == 1:
            return pdf
    raise CVTooLongError("CV does not fit on one page")


def _latin(text: str | None) -> str:
    """Carlito has no Arabic glyphs (they print as blank boxes), so keep only the Latin part of names in the PDF."""
    kept = "".join(ch for ch in (text or "") if ord(ch) < 0x250 or 0x2000 <= ord(ch) <= 0x206F)
    return re.sub(r"\s+", " ", re.sub(r"\(\s*\)", "", kept)).strip(" -,;:|")


def render_cover_letter(profile: Profile, job: JobPost, role: JobRole, post_text: str = "", custom: Custom | None = None) -> bytes:
    look = _Look(10.5)
    job = job.model_copy(update={"company": _latin(job.company) or None, "contact_name": _latin(job.contact_name) or None})
    role = role.model_copy(update={"title": _latin(role.title) or "AI Engineer"})
    paras = cover_letter_paragraphs(profile, job, role, post_text, custom)
    flow = _header(profile, look, job_headline(role.title, role.category)) + [Spacer(1, 14)]
    for para in paras:
        flow += [Paragraph(escape(para), look.BODY), Spacer(1, 7)]
    flow += [Spacer(1, 4), Paragraph("Best regards,", look.BODY), Paragraph(escape(profile.name), look.BODY)]
    return _build(flow)
