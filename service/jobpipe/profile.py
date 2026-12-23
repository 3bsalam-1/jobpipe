import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

DEFAULT_PROFILE_PATH = Path(__file__).resolve().parents[2] / "profile" / "profile.yaml"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Bullet(_Strict):
    text: str
    tags: list[str] = []
    email: str = ""                 # the same fact in plain English, for application emails


class Experience(_Strict):
    title: str
    company: str
    period: str
    email_name: str = ""            # how an email names this job (no city you hide)
    bullets: list[Bullet]


class Project(_Strict):
    name: str
    description: str
    url: str = ""
    tags: list[str] = []
    # Plain-English text used in application emails (B1 level, facts only):
    email_heading: str = ""
    blurb: str = ""
    points: list[str] = []
    outro: str = ""
    summary_sentence: str = ""     # one sentence used in cover letters
    student: bool = False          # a study project: only for internship and fresh-graduate posts


class EmailText(_Strict):
    """Hand-approved wording for application emails, per role category."""
    headline: dict[str, str]
    intro: dict[str, str]
    other_experience: dict[str, str]
    letter_experience: dict[str, str]
    project: dict[str, str]          # category -> name of the project to feature


class Education(_Strict):
    degree: str
    school: str
    detail: str
    period: str


class Profile(_Strict):
    name: str
    email: str
    phone: str
    location_display: str
    avoid_terms: list[str] = []      # words the writer must never use (a place you hide, a project you removed)
    hide_in_cv: list[str] = []       # words removed from the CV text, with the comma before them
    links: dict[str, str]
    summary: dict[str, str]
    email_text: EmailText
    experience: list[Experience]
    projects: list[Project]
    skills: dict[str, list[str]]
    education: list[Education]
    certifications: list[str]
    languages: list[str]

    @property
    def first_name(self) -> str:
        return self.name.split()[0]


def profile_path() -> Path:
    """JOBPIPE_PROFILE if set, else profile/profile.yaml next to the code (your own file, never committed)."""
    return Path(os.environ.get("JOBPIPE_PROFILE") or DEFAULT_PROFILE_PATH)


def load_profile(path: Path | None = None) -> Profile:
    path = Path(path) if path else profile_path()
    if not path.is_file():
        raise FileNotFoundError(f"No profile at {path}. Copy profile/profile.example.yaml to profile/profile.yaml "
                                "and fill in your own facts, or set JOBPIPE_PROFILE to its path.")
    return Profile.model_validate(yaml.safe_load(path.read_text(encoding="utf8")))
