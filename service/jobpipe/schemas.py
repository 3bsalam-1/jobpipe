import math
import unicodedata
from typing import Literal

from pydantic import BaseModel, field_validator

FIELD_MAX = 200


def visible(text: str) -> str:
    """Without characters nobody can see: they can reorder a line on the card or break JSON (half an emoji)."""
    return "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Cs"))


def one_line(value):
    """These fields end up in emails and cards and come from strangers' posts: one line, never huge."""
    return " ".join(visible(value).split())[:FIELD_MAX] if isinstance(value, str) else value


def clip(text: str, limit: int) -> str:
    """At most `limit` characters, never ending in part of a word: half an email address is somebody else's address."""
    if len(text) <= limit:
        return text
    if text[limit].isspace():
        return text[:limit]
    return (text[:limit].rsplit(None, 1) or [""])[0]


RoleCategory = Literal["ai_engineer", "cv_engineer", "ai_instructor", "other"]


class JobRole(BaseModel):
    title: str
    category: RoleCategory
    min_years: int | None = None
    max_years: int | None = None

    _one_line = field_validator("title", mode="before")(one_line)

    @field_validator("min_years", "max_years", mode="before")
    @classmethod
    def _whole_years(cls, v):
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError("not a number of years")
        return int(v) if isinstance(v, float) else v  # "1.5 years" counts as 1


class JobPost(BaseModel):
    is_job: bool
    roles: list[JobRole] = []
    location: str | None = None
    remote: bool = False
    apply_email: str | None = None
    subject_rule: str | None = None
    requested_attachments: list[str] = []
    language: Literal["en", "ar", "mixed"] = "en"
    company: str | None = None
    contact_name: str | None = None

    @field_validator("apply_email", "subject_rule", "location", "company", "contact_name", mode="before")
    @classmethod
    def _first_of_a_list(cls, v):
        return one_line((v[0] if v else None) if isinstance(v, list) else v)  # a post with two addresses: use the first

    @field_validator("requested_attachments", mode="after")
    @classmethod
    def _clean_items(cls, v):
        return [clean for item in v if (clean := one_line(item))]

    @field_validator("language", mode="before")
    @classmethod
    def _null_language_is_en(cls, v):
        return "en" if v is None else v

    @field_validator("remote", mode="before")
    @classmethod
    def _null_remote_is_false(cls, v):
        return False if v is None else v

    @field_validator("roles", "requested_attachments", mode="before")
    @classmethod
    def _null_list_is_empty(cls, v):
        return [] if v is None else [item for item in v if item is not None] if isinstance(v, list) else v
