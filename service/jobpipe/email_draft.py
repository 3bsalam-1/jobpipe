import re

from pydantic import BaseModel, field_validator

from jobpipe.profile import Profile
from jobpipe.schemas import JobPost, JobRole
from jobpipe.tailor import tailored_line, wants_study_project, work_points
from jobpipe.writer import Custom

_NAME_PLACEHOLDER = re.compile(
    r"[\[<(]\s*(?:(?:your|full|applicant'?s?|candidate'?s?)\s+)*name\s*[\]>)]"
    r"|\b(?:your\s+full\s+name|your\s+name|full\s+name|applicant\s+name|candidate\s+name)\b", re.IGNORECASE)
_POSITION_PLACEHOLDER = re.compile(r"[\[<(]\s*(?:position|job\s+title|job\s+position|role|title)\s*[\]>)]", re.IGNORECASE)
_COVER_LETTER = re.compile(r"cover[\s\-]?letter|covering\s+letter|motivation(?:al)?\s+letter", re.IGNORECASE)
_NO_COMPANY = {"confidential", "not specified", "n/a", "na", "undisclosed", "anonymous", "hidden", "unknown", "-"}

_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")
_ADDRESS = re.compile(r"^[^\s,;<>\"'()\[\]\\]+@[^\s,;<>\"'()\[\]\\]+\.[^\s,;<>\"'()\[\]\\]+$")


def clean_subject(subject: str) -> str:
    """One line only: a line break in a subject could add mail headers (a hidden Bcc)."""
    return _CONTROL.sub(" ", subject).strip()


def check_address(address: str) -> str:
    """Exactly one plain address; a line break, comma or semicolon could send the mail to someone else too."""
    if not _ADDRESS.fullmatch(address):
        raise ValueError(f"not a single plain email address: {address!r}")
    return address


class EmailDraft(BaseModel):
    to: str
    subject: str
    body: str

    @field_validator("to")
    @classmethod
    def _one_address(cls, v: str) -> str:
        return check_address(v)

    @field_validator("subject")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return clean_subject(v)


_CV_OR_LETTER = re.compile(r"\bcv\b|r[eé]sum[eé]|curriculum|cover|السيرة|سيرة", re.IGNORECASE)


def other_requests(job: JobPost) -> list[str]:
    """What the post asks for besides a CV and a cover letter; only the owner can add these."""
    return [a for a in job.requested_attachments if not _CV_OR_LETTER.search(a) and not _COVER_LETTER.search(a)]


def needs_cover_letter(job: JobPost, role: JobRole) -> bool:
    asked = any(_COVER_LETTER.search(a) for a in job.requested_attachments)
    return asked or role.category == "ai_instructor"


# A post often says HOW to write the subject ("mentioning AI Engineer in the subject line") instead of giving it.
_SUBJECT_INSTRUCTION = re.compile(r"\b(?:subject|mention\w*|includ\w+|please|send|write|writing|put|state|use)\b", re.IGNORECASE)
_SUBJECT_TEXT = re.compile(
    r"""(?:mention\w*|includ\w+|with|writ\w+|put\w*|stat\w+|using|use)\s+(?:the\s+)?["“'‘]?(?P<x>[^"“”'‘’]{2,60}?)["”'’]?"""
    r"""\s+(?:in|as|on|to)\s+(?:the\s+|your\s+)?(?:email\s+)?subject""", re.IGNORECASE)
_PLACEHOLDER_WORDS = re.compile(r"^(?:the\s+|your\s+)?(?:job\s+|position\s+|full\s+)?(?:title|position|role|name)$", re.IGNORECASE)


def _subject(profile: Profile, job: JobPost, role: JobRole) -> str:
    rule = (job.subject_rule or "").strip().strip('"“”\'').strip()
    if rule and _SUBJECT_INSTRUCTION.search(rule):   # an instruction, never the subject itself
        wanted = _SUBJECT_TEXT.search(rule)
        text = wanted.group("x").strip() if wanted else ""
        return f"{text if text and not _PLACEHOLDER_WORDS.match(text) else role.title} – {profile.name}"
    if rule:
        return _POSITION_PLACEHOLDER.sub(lambda _: role.title, _NAME_PLACEHOLDER.sub(lambda _: profile.name, rule))
    return f"{role.title} – {profile.name}"


_GENERIC_MAILBOXES = {"hr", "jobs", "job", "careers", "career", "recruitment", "recruiter", "recruiting", "talent",
                      "hiring", "info", "contact", "apply", "admin", "team", "support", "hello", "office", "cv",
                      "human", "resources", "join", "us", "people", "ops", "engineering", "sales", "data", "science", "mail",
                      "recruit", "noreply", "no", "reply", "marketing", "finance", "it", "tech", "careers", "work", "staff"}
_HONORIFICS = {"dr", "mr", "mrs", "ms", "miss", "eng", "prof", "mx", "sir", "madam"}


def _first_name(contact_name: str | None) -> str:
    words = [w.strip(".,;:()") for w in (contact_name or "").split()]
    words = [w for w in words if w and w.lower() not in _HONORIFICS]
    if not words or any(w.lower() in _GENERIC_MAILBOXES or w.lower() in {"manager", "department", "n/a", "na", "none"} for w in words):
        return ""
    return words[0] if words[0].isalpha() and len(words[0]) >= 2 else ""


def greeting_name(email: str | None, contact_name: str | None) -> str:
    """'Dear Heba,' when a real first name is known, else 'Dear Hiring Team,'. Never guesses from a joined name or a role mailbox."""
    name = _first_name(contact_name)
    if not name and email:
        parts = re.split(r"[._\-]+", email.split("@")[0].lower())
        if 1 < len(parts) <= 3 and all(p.isalpha() for p in parts) and len(parts[0]) >= 3 \
                and not any(p in _GENERIC_MAILBOXES for p in parts):
            name = parts[0]
    return f"Dear {name.capitalize()}," if name else "Dear Hiring Team,"


def _company_phrase(company: str | None) -> str:
    name = (company or "").strip().rstrip(".").strip()
    return f" at {name}" if name and name.lower() not in _NO_COMPANY else ""


def _short_link(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def _work_block(profile: Profile, category: str, post_text: str, custom: Custom | None = None) -> str:
    jobs = work_points(profile, category, post_text, custom.bullet_texts if custom else None)
    if not jobs:
        return ""
    return "My work experience:\n\n" + "\n\n".join(
        "\n".join([job.email_name, *(f"- {b.email}" for b in points)]) for job, points in jobs) + "\n\n"


def _project_block(profile: Profile, category: str, custom: Custom | None = None, post_text: str = "", short: bool = False) -> str:
    """`short`: the email already describes real jobs, so the project gets two points, not a page."""
    wanted = profile.email_text.project.get(category)
    if custom is not None and custom.email_project is not None:
        if custom.email_project == "":
            return ""
        wanted = custom.email_project
    project = next((p for p in profile.projects if p.name == wanted and p.blurb), None)
    chosen = custom is not None and custom.email_project is not None
    if project is None or (project.student and not chosen and not wants_study_project(post_text)):
        return ""
    points = project.points[:2] if short else project.points
    parts = [project.email_heading or project.name, project.blurb, "\n".join(f"- {pt}" for pt in points)]
    if project.outro and not short:
        parts.append(project.outro)
    return "\n\n".join(p for p in parts if p) + "\n\n"


def _line_block(profile: Profile, post_text: str, custom: Custom | None = None) -> str:
    line = custom.pitch if custom else tailored_line(profile, post_text)
    return f"{line}\n\n" if line else ""


def _signature_title(title: str, category: str, default: str) -> str:
    """The job's own title in the signature when the CV header uses it (same safe rule), else the category headline."""
    from jobpipe.render import ROLE_TITLES, job_headline  # imported late: render imports this module
    head = job_headline(title, category)
    if head == ROLE_TITLES[category]:
        return default
    return " ".join(w if len(w) <= 3 or "/" in w else w.capitalize() for w in head.split())


_BEYOND_GRADUATION = "Beyond my graduation project, "


def _other_experience(line: str, project_block: str) -> str:
    """"Beyond my graduation project" only makes sense when the email actually describes that project."""
    if line.startswith(_BEYOND_GRADUATION) and "graduation project" not in project_block.lower():
        rest = line[len(_BEYOND_GRADUATION):]
        return rest[:1].upper() + rest[1:]
    return line


def build_email(profile: Profile, job: JobPost, role: JobRole, post_text: str = "", custom: Custom | None = None) -> EmailDraft:
    """Hand-approved wording from the profile (plain B1 English), led by real work. Only the pitch in `custom` is
    machine-written, and the writer's checker has passed it."""
    category = role.category if role.category in profile.email_text.intro else "ai_engineer"
    text = profile.email_text
    company = _company_phrase(job.company)
    attached = "I have attached my CV" + (" and a cover letter" if needs_cover_letter(job, role) else "")
    work = _work_block(profile, category, post_text, custom)
    project = _project_block(profile, category, custom, post_text, short=bool(work))
    other = "" if work else _other_experience(text.other_experience[category], project) + "\n\n"
    body = (
        f"{greeting_name(job.apply_email, job.contact_name)}\n\n"
        f"I hope you are doing well.\n\n"
        f"I am writing to apply for the {role.title} position{company}.\n\n"
        f"{text.intro[category]}\n\n"
        f"{_line_block(profile, post_text, custom)}"
        f"{work}{project}{other}"
        f"{attached} for your review.\n\n"
        f"Thank you for your time. I look forward to hearing from you.\n\n"
        f"Best regards,\n{profile.name}\n{_signature_title(role.title, category, text.headline[category])}\n"
        f"Email: {profile.email}\n"
        f"Phone: {profile.phone}\n"
        f"LinkedIn: {_short_link(profile.links.get('LinkedIn', ''))}\n"
        f"GitHub: {_short_link(profile.links.get('GitHub', ''))}\n"
        f"Location: {profile.location_display}"
    )
    return EmailDraft(to=job.apply_email, subject=_subject(profile, job, role), body=body)


def cover_letter_paragraphs(profile: Profile, job: JobPost, role: JobRole, post_text: str = "",
                            custom: Custom | None = None) -> list[str]:
    """Same plain wording as the email: real work first. A project is mentioned only for entry-level roles, and a
    study project only for internship and fresh-graduate posts."""
    category = role.category if role.category in profile.email_text.intro else "ai_engineer"
    text = profile.email_text
    company = _company_phrase(job.company)
    paras = [
        greeting_name(job.apply_email, job.contact_name),
        f"I am writing to apply for the {role.title} position{company}.",
        text.intro[category],
    ]
    if line := (custom.pitch if custom else tailored_line(profile, post_text)):
        paras.append(line)
    jobs = work_points(profile, category, post_text, custom.bullet_texts if custom else None)
    paras += [f"{job.email_name}: {' '.join(b.email for b in points)}" for job, points in jobs] or [text.letter_experience[category]]
    featured = next((p for p in profile.projects if p.name == text.project.get(category)), None)
    if featured and featured.summary_sentence and role.min_years is not None and role.min_years <= 1 \
            and (not featured.student or wants_study_project(post_text)):
        paras.append(featured.summary_sentence)
    paras.append("I would be glad to talk about how I can help your team. Thank you for your time.")
    return paras
