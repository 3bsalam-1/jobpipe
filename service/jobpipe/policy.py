"""Matching rules that belong to the person, not the code: how many years a job may ask for, which places count as home,
which title words mean "too senior", and how the AI fit check describes the candidate. Loaded from profile/policy.yaml."""
import os
import re
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[2] / "profile" / "policy.yaml"


_MARKS = re.compile("[\u0640\u064b-\u065f\u0670]")  # Arabic stretching and vowel signs
_SPELLINGS = str.maketrans("أإآٱىة", "\u0627\u0627\u0627\u0627\u064a\u0647")


def plain(text: str) -> str:
    """Lower case, with the usual Arabic spelling variants of one word made equal (الإسكندرية = الاسكندريه)."""
    return _MARKS.sub("", text).translate(_SPELLINGS).lower()


def _any_of(words: list[str]) -> str:
    """A pattern for plain() text. Arabic glues "and", "in", "to" and "the" to the next word, so those letters may come first
    ("to the" is written لل)."""
    def one(w: str) -> str:
        if not re.match("[\u0600-\u06ff]", w):
            return re.escape(w)
        bare = re.escape(w.removeprefix("ال"))
        return f"[وف]?(?:[بل]?{re.escape(w)}|ب?ال{bare}|لل{bare})"
    return "|".join(one(w) for w in map(plain, words))


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must fail loudly, not fall back to a default

    max_min_years: int
    home_label: str
    senior_title_words: list[str]
    home_places: list[str]
    ambiguous_places: list[str] = []
    abroad_places: list[str] = []
    judge_candidate: str

    def senior_title(self) -> re.Pattern:
        """For plain() text. "أول" after a name means senior, but "مستوى أول" is a first level and "أول وظيفة" a first job."""
        first = plain("أول")
        words = _any_of([w for w in self.senior_title_words if plain(w) != first])
        if any(plain(w) == first for w in self.senior_title_words):
            words = f"{words}|" * bool(words) + r"(?<!مستوي )(?<!مستوي ال)(?:ال)?اول(?! (?:وظيفه|فرصه|عمل))"
        return re.compile(rf"\b({words})\.?(?!\w)") if words else re.compile(r"(?!)")

    def abroad(self) -> re.Pattern:
        words = _any_of(self.abroad_places)
        return re.compile(rf"\b({words})\b") if words else re.compile(r"(?!)")

    def home(self) -> list[tuple[str, re.Pattern]]:
        return [(plain(w), re.compile(rf"\b(?:{_any_of([w])})\b")) for w in self.home_places]


def policy_path() -> Path:
    return Path(os.environ.get("JOBPIPE_POLICY") or DEFAULT_POLICY_PATH)


def load_policy(path: Path | None = None) -> Policy:
    path = Path(path) if path else policy_path()
    if not path.exists():
        raise FileNotFoundError(f"No policy at {path}. Copy profile/policy.example.yaml to profile/policy.yaml and edit it, "
                                "or set JOBPIPE_POLICY to another file.")
    return Policy.model_validate(yaml.safe_load(path.read_text(encoding="utf8")))


@lru_cache
def get_policy() -> Policy:
    return load_policy()
