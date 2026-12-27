"""Nothing from your own .env or profile may end up in a committed file. Skipped where there is no .env (a fresh clone, CI)."""
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = Path(os.environ.get("JOBPIPE_PRIVATE_DIR") or ROOT)  # where your .env and profile are, when this clone has none
GENERIC = {"location_display", "tags", "skills", "headline", "title", "languages", "degree", "detail", "email_heading"}  # shared by many people
RUN = 7  # this many words in a row from your profile are your wording, not a coincidence
PRIVATE_FILES = re.compile(r"(^|/)\.env(?!\.example$)|\.(session(-journal)?|db|sqlite3?|pdf|docx|pem|key)$|^(data|emails|docs/reviews)/"
                           r"|^profile/(?!.*\.example\.yaml$)|(^|/)(\.wwebjs_|node_modules/|\.venv)", re.I)
PRIVATE_KEYS = re.compile(r"KEY|TOKEN|SECRET|HASH|_ID$|CHANNELS")


def private_values(env_text: str, profile: dict) -> dict[str, str]:
    """Value -> where it comes from. Short values are left out: they match by chance."""
    pairs = (line.split("=", 1) for line in env_text.splitlines() if "=" in line and not line.startswith("#"))
    found = {part.strip(): key for key, value in pairs if PRIVATE_KEYS.search(key) for part in value.strip().strip("\"'").split(",")}
    found |= {str(profile[k]): f"profile {k}" for k in ("email", "phone") if profile.get(k)}
    return {value: key for value, key in found.items() if len(value) >= 6}


def profile_texts(node, path="profile") -> list[tuple[str, str]]:
    """(field, text) for everything in the profile that tells who you are."""
    if isinstance(node, dict):
        return [x for k, v in node.items() if k not in GENERIC for x in profile_texts(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [x for i, v in enumerate(node) for x in profile_texts(v, f"{path}[{i}]")]
    return [(path, node)] if isinstance(node, str) else []


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def copied(profile: dict, files: dict[str, str]) -> list[str]:
    """Profile fields whose wording, dates or names are in a file. Names the field, never the text."""
    flat = {name: " " + " ".join(_words(text)) + " " for name, text in files.items()}
    found = set()
    for field, text in profile_texts(profile):
        words = _words(text)
        if len("".join(words)) < 6 or words == ["remote"]:
            continue
        runs = [words[i:i + RUN] for i in range(max(1, len(words) - RUN + 1))]
        found |= {f"{field} in {name}" for name, body in flat.items() if any(f" {' '.join(run)} " in body for run in runs)}
    return sorted(found)


def leaks(values: dict[str, str], files: dict[str, str]) -> list[str]:
    """Names the setting and the file, never the value itself: test output gets pasted into bug reports."""
    return sorted(f"{key} in {name}" for value, key in values.items() for name, text in files.items() if value in text)


def test_it_finds_a_planted_value_and_does_not_print_it():
    values = private_values("BOT_TOKEN=abc123456\nWHATSAPP_CHANNELS=99887766@x,1\nSUMMARY_HOUR=21", {"email": "me@home.example"})
    assert leaks(values, {"a.py": "x = 'abc123456'", "b.md": "me@home.example 99887766@x"}) == [
        "BOT_TOKEN in a.py", "WHATSAPP_CHANNELS in b.md", "profile email in b.md"]


def test_it_finds_copied_wording_dates_and_names():
    mine = {"experience": [{"company": "Northwind Labs", "period": "Mar 2019 – May 2020", "title": "AI Engineer", "bullets": [
        {"text": "Built a very particular thing for a very particular client in one week", "tags": ["llm"]}]}]}
    files = {"a.md": "we built a very particular\nthing for a very odd client", "b.md": "Mar 2019 - May 2020", "c.md": "AI Engineer, llm, Labs"}
    assert copied(mine, files) == ["profile.experience[0].bullets[0].text in a.md", "profile.experience[0].period in b.md"]


@pytest.mark.parametrize("name,private", [
    (".env", True), (".env.local", True), (".env.example", False), ("data/jobs.db", True), ("x/me.session", True), ("CV.docx", True),
    ("profile/profile.yaml", True), ("profile/profile.example.yaml", False), ("docs/design.md", False), ("service/jobpipe/profile.py", False)])
def test_which_files_are_private(name, private):
    assert bool(PRIVATE_FILES.search(name)) is private


def test_no_private_file_is_committed():
    """Also with `git add -f`, which ignores .gitignore."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git clone")
    names = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    assert [n for n in names if PRIVATE_FILES.search(n)] == []


def test_no_private_value_is_in_a_committed_file():
    env, profile = PRIVATE / ".env", PRIVATE / "profile" / "profile.yaml"
    if not env.is_file():
        pytest.skip("no .env here")
    names = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    assert names, "git lists no files, so nothing was checked"
    files = {n: (ROOT / n).read_text(encoding="utf8", errors="replace") for n in names if (ROOT / n).is_file()}
    mine = yaml.safe_load(profile.read_text(encoding="utf8")) if profile.is_file() else {}
    assert leaks(private_values(env.read_text(encoding="utf8"), mine), files) == []
    places = files.pop("profile/policy.example.yaml", "")  # lists every home city, so a hidden one may be among them
    assert copied(mine, files) == []
    assert copied({k: v for k, v in mine.items() if k not in ("avoid_terms", "hide_in_cv")}, {"policy example": places}) == []
