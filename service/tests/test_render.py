from io import BytesIO

from pypdf import PdfReader

from jobpipe.profile import load_profile
from jobpipe.render import render_cover_letter, render_cv
from jobpipe.schemas import JobPost, JobRole


def _text(pdf: bytes) -> str:
    return "\n".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)


class FakeLLM:
    def __init__(self, paragraph):
        self.paragraph = paragraph

    def complete_json(self, system, user):
        return {"paragraph": self.paragraph}


def test_cv_pdf_has_header_cairo_and_no_removed_project():
    pdf = render_cv(load_profile(), "ai_engineer")
    assert pdf.startswith(b"%PDF")
    text = _text(pdf)
    assert "Cairo, Egypt" in text and "Legacy Studio" not in text


def _first_listed_project(p, text):
    found = [(text.index(pr.name), pr.name) for pr in p.projects if pr.name in text]
    return min(found)[1]


def test_cv_variants_list_the_most_relevant_project_first():
    from jobpipe.render import CATEGORY_TAGS
    p = load_profile()
    for category in ("cv_engineer", "ai_engineer"):
        wanted = CATEGORY_TAGS[category]
        expected = max(p.projects, key=lambda pr: sum(t in wanted for t in pr.tags)).name  # first max wins
        assert _first_listed_project(p, _text(render_cv(p, category))) == expected


def test_cv_summary_matches_variant():
    p = load_profile()
    assert "Example Academy" in _text(render_cv(p, "ai_instructor"))


def test_cover_letter_contains_name_and_role():
    role = JobRole(title="AI Instructor", category="ai_instructor")
    job = JobPost(is_job=True, roles=[role], apply_email="a@b.com")
    pdf = render_cover_letter(load_profile(), job, role)
    text = _text(pdf)
    assert pdf.startswith(b"%PDF") and "Sam Example" in text and "AI Instructor" in text


import pytest

from jobpipe.render import CVTooLongError


def _pages(pdf: bytes) -> int:
    return len(PdfReader(BytesIO(pdf)).pages)


@pytest.mark.parametrize("category", ["ai_engineer", "cv_engineer", "ai_instructor"])
def test_cv_is_always_one_page(category):
    assert _pages(render_cv(load_profile(), category)) == 1


def test_one_page_cv_keeps_the_most_relevant_project_for_the_role():
    p = load_profile()
    top = max(p.projects, key=lambda pr: sum(t in ("cv", "ocr") for t in pr.tags))
    assert top.name in _text(render_cv(p, "cv_engineer"))


def test_cv_that_cannot_fit_one_page_raises_instead_of_sending_two_pages():
    p = load_profile()
    fullest = max(p.experience, key=lambda e: len(e.bullets))  # independent of the order the jobs are listed in
    long_exp = fullest.model_copy(update={"bullets": fullest.bullets * 40})
    huge = p.model_copy(update={"experience": [long_exp] * 40})
    with pytest.raises(CVTooLongError):
        render_cv(huge, "ai_engineer")


def _link_targets(pdf: bytes) -> set[str]:
    out = set()
    for page in PdfReader(BytesIO(pdf)).pages:
        for annot in page.get("/Annots") or []:
            obj = annot.get_object()
            if obj.get("/A") and "/URI" in obj["/A"]:
                out.add(str(obj["/A"]["/URI"]))
    return out


def test_cv_contact_links_are_clickable_words_not_raw_urls():
    p = load_profile()
    pdf = render_cv(p, "ai_engineer")
    assert set(p.links.values()) <= _link_targets(pdf)
    assert f"mailto:{p.email}" in _link_targets(pdf)
    text = _text(pdf)
    for label in p.links:
        assert label in text
    assert "https://" not in text and "LinkedIn:" not in text


def test_cover_letter_header_links_are_clickable_too():
    p = load_profile()
    job = JobPost(is_job=True, apply_email="a@b.co")
    pdf = render_cover_letter(p, job, JobRole(title="AI Engineer", category="ai_engineer"))
    assert set(p.links.values()) <= _link_targets(pdf)


# --- house style, taken from the owner's own CV document ---
# Calibri (rendered with its metric-compatible twin Carlito), text #434343, headings with a #1f4e79 rule, US Letter.

def _fonts(pdf: bytes) -> set[str]:
    """BaseFont names of fonts actually selected with a Tf operator (reportlab declares an unused Helvetica)."""
    import re
    names = set()
    for page in PdfReader(BytesIO(pdf)).pages:
        used = set(re.findall(r"(/F[\w+]+) [\d.]+ Tf", page.get_contents().get_data().decode("latin-1")))
        for key, ref in (page["/Resources"].get("/Font") or {}).items():
            if str(key) in used:
                names.add(str(ref.get_object()["/BaseFont"]))
    return names


def _content(pdf: bytes) -> str:
    return "\n".join(p.get_contents().get_data().decode("latin-1") for p in PdfReader(BytesIO(pdf)).pages)


def _text_fonts(pdf: bytes) -> set[str]:
    # reportlab starts every page with "/F1 12 Tf" (Helvetica) but draws no glyphs with it
    return {f for f in _fonts(pdf) if f != "/Helvetica"}


def test_cv_uses_calibri_style_font_only():
    fonts = _text_fonts(render_cv(load_profile(), "ai_engineer"))
    assert any("Carlito-Regular" in f for f in fonts) and any("Carlito-Bold" in f for f in fonts)
    assert all("Carlito" in f for f in fonts)


def test_cv_text_is_dark_grey_434343_with_blue_heading_rules_1f4e79():
    content = _content(render_cv(load_profile(), "ai_engineer"))
    assert ".262745 .262745 .262745 rg" in content          # #434343 text
    assert ".121569 .305882 .47451 RG" in content           # #1f4e79 rule under headings


def test_cv_page_is_us_letter_like_the_docx():
    box = PdfReader(BytesIO(render_cv(load_profile(), "ai_engineer"))).pages[0].mediabox
    assert (round(float(box.width)), round(float(box.height))) == (612, 792)


@pytest.mark.parametrize("category,title", [("ai_engineer", "AI ENGINEER"),
                                            ("cv_engineer", "COMPUTER VISION ENGINEER"),
                                            ("ai_instructor", "AI INSTRUCTOR")])
def test_cv_has_role_title_line_under_the_name(category, title):
    assert title in _text(render_cv(load_profile(), category))


def test_cover_letter_uses_the_same_font_and_colour():
    p = load_profile()
    job = JobPost(is_job=True, apply_email="a@b.co")
    pdf = render_cover_letter(p, job, JobRole(title="AI Engineer", category="ai_engineer"))
    assert all("Carlito" in f for f in _text_fonts(pdf)) and ".262745 .262745 .262745 rg" in _content(pdf)


def _all_text(pdf: bytes) -> str:
    return "\n".join(p.extract_text() for p in PdfReader(BytesIO(pdf)).pages)


@pytest.mark.parametrize("category", ["ai_engineer", "cv_engineer", "ai_instructor"])
def test_the_cv_says_cairo_everywhere_and_uses_no_em_dashes(category):
    text = _all_text(render_cv(load_profile(), category))
    assert "Springfield" not in text and "—" not in text and "Legacy Studio" not in text


def test_arabic_names_never_reach_the_cover_letter_pdf_as_blank_boxes():
    role = JobRole(title="AI Engineer", category="ai_engineer", min_years=0)
    mixed = JobPost(is_job=True, apply_email="a@b.co", company="شركة التحول (Sustainable Co)", roles=[role])
    text = _all_text(render_cover_letter(load_profile(), mixed, role))
    assert "Sustainable Co" in text and not any("؀" <= ch <= "ۿ" for ch in text)
    only_arabic = JobPost(is_job=True, apply_email="a@b.co", company="شركة التحول", roles=[role])
    assert "position." in _all_text(render_cover_letter(load_profile(), only_arabic, role))  # no dangling "at"


@pytest.mark.parametrize("title,category,expected", [
    ("Data Scientist", "ai_engineer", "DATA SCIENTIST"),
    ("Data Scientist (2-4 Years of Experience)", "ai_engineer", "DATA SCIENTIST"),
    ("AI/ML Engineer (SaaS)", "ai_engineer", "AI/ML ENGINEER"),
    ("Junior AI Engineer - Cairo", "ai_engineer", "JUNIOR AI ENGINEER"),
    ("machine learning engineer", "ai_engineer", "MACHINE LEARNING ENGINEER"),
    ("Computer Vision Engineer", "cv_engineer", "COMPUTER VISION ENGINEER"),
    ("Senior AI Engineer", "ai_engineer", "AI ENGINEER"),
    ("Lead Data Scientist", "ai_engineer", "AI ENGINEER"),
    ("AI Engineer Intern", "ai_engineer", "AI ENGINEER"),
    ("Full Stack Developer", "ai_engineer", "AI ENGINEER"),
    ("مهندس ذكاء اصطناعي", "ai_engineer", "AI ENGINEER"),
    ("Python Instructor", "ai_instructor", "AI INSTRUCTOR"),
    ("", "cv_engineer", "COMPUTER VISION ENGINEER"),
])
def test_cv_headline_follows_a_safe_job_title(title, category, expected):
    from jobpipe.render import job_headline
    assert job_headline(title, category) == expected


def test_cv_and_cover_letter_show_the_job_headline():
    p = load_profile()
    assert "DATA SCIENTIST" in _text(render_cv(p, "ai_engineer", headline="DATA SCIENTIST"))
    assert "AI ENGINEER" in _text(render_cv(p, "ai_engineer"))
    role = JobRole(title="Data Scientist", category="ai_engineer")
    job = JobPost(is_job=True, company="Acme Data")
    assert "DATA SCIENTIST" in _text(render_cover_letter(p, job, role))
