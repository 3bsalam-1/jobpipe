"""Job-specific picks from the owner's own confirmed profile. Nothing is written by a model and nothing is invented:
a skill is used only if it is already in profile.yaml AND the post asks for it. Plain keyword matching, so it costs
no LLM quota and gives the same answer every time."""
import re
from functools import lru_cache

from jobpipe.profile import Bullet, Experience, Profile

# Spellings a post may use for a skill the profile names differently. Anything not listed matches its own name.
_ALIASES = {
    "scikit-learn": r"scikit[- ]?learn|sklearn", "RAG": r"\bRAG\b|retrieval[- ]augmented",
    "Hugging Face Transformers": r"hugging ?face|\btransformers\b", "PyTorch": r"py ?torch|\btorch\b",
    "TensorFlow": r"tensor ?flow", "OCR pipelines": r"\bOCR\b|text recognition",
    "object detection": r"object detection", "YOLOv8": r"\byolo\w*", "OpenAI API": r"open ?ai",
    "prompt engineering": r"prompt(?:ing)? (?:engineering|design)", "MCP": r"\bMCP\b|model context protocol",
    "CNN architectures": r"\bCNNs?\b|convolutional", "GGUF quantization": r"gguf|quantiz",
    "ChromaDB": r"chroma ?db", "PyPI packaging": r"pypi", "FastAPI": r"fast ?api", "OpenCV": r"opencv|\bcv2\b",
    "Git": r"\bgit\b|github", "Jupyter": r"jupyter|notebooks?", "SQL": r"\bSQL\b", "GitHub Actions": r"github actions",
}
_NEVER = {"Render"}   # an ordinary English verb in job posts
# True for almost every post, so they carry no information in a "your post mentions" line.
GENERIC = {"Python", "Git", "SQL", "Linux", "Bash", "Jupyter", "NumPy", "Pandas", "Matplotlib", "pytest"}


@lru_cache(maxsize=None)
def _pattern(skill: str) -> re.Pattern:
    body = _ALIASES.get(skill) or r"(?<![A-Za-z0-9])" + re.escape(skill) + r"(?![A-Za-z0-9])"
    return re.compile(body, re.IGNORECASE)


def matched_skills(profile: Profile, post_text: str) -> list[str]:
    """Profile skills that the post mentions, in the order the profile lists them."""
    if not post_text:
        return []
    return [s for items in profile.skills.values() for s in items if s not in _NEVER and _pattern(s).search(post_text)]


def specific_skills(profile: Profile, post_text: str) -> list[str]:
    return [s for s in matched_skills(profile, post_text) if s not in GENERIC]


def item_hits(profile: Profile, post_text: str, item_text: str) -> int:
    """How many of the post's specific skills a CV bullet or project talks about."""
    return sum(1 for s in specific_skills(profile, post_text) if _pattern(s).search(item_text))


_ENTRY_LEVEL = re.compile(r"\bintern(?:ship)?s?\b|\b(?:fresh|recent|new)(?:ly)?[\s-]+grad|\bfreshers?\b|\btrainees?\b|حديثي? التخرج|حديثى التخرج|متدرب",
                          re.IGNORECASE)
WORK_POINTS = 3
_CATEGORY_TAGS = {"ai_engineer": {"llm", "rag"}, "cv_engineer": {"cv", "ocr"}, "ai_instructor": {"instructor"}}


def wants_study_project(post_text: str) -> bool:
    """A graduation project helps for an internship or a fresh-graduate post. Elsewhere real work says more."""
    return bool(_ENTRY_LEVEL.search(post_text))


def work_points(profile: Profile, category: str, post_text: str, picked: list[str] | None = None,
                limit: int = WORK_POINTS) -> list[tuple[Experience, list[Bullet]]]:
    """The jobs and facts an email should lead with: the writer's picks, then what the post asks for. Teaching facts lead
    an instructor application and come last in an engineering one. Empty when the profile has no plain work lines."""
    picked = picked or []
    tags = _CATEGORY_TAGS.get(category, set())
    facts = [(e, b) for e in profile.experience for b in e.bullets if b.email and e.email_name]

    def rank(fact: tuple[Experience, Bullet]) -> tuple:
        b = fact[1]
        return (("instructor" in b.tags) != (category == "ai_instructor"), picked.index(b.text) if b.text in picked else len(picked),
                -item_hits(profile, post_text, f"{b.text} {b.email}"), -len(tags & set(b.tags)))

    jobs: list[tuple[Experience, list[Bullet]]] = []
    for e, b in sorted(facts, key=rank)[:limit]:
        same = next((points for job, points in jobs if job is e), None)
        if same is None:
            jobs.append((e, [b]))
        else:
            same.append(b)
    return jobs


def tailored_line(profile: Profile, post_text: str, limit: int = 4) -> str:
    skills = specific_skills(profile, post_text)[:limit]
    if not skills:
        return ""
    names = skills[0] if len(skills) == 1 else ", ".join(skills[:-1]) + " and " + skills[-1]
    return f"Your post mentions {names}. I have worked with these in my own projects."
