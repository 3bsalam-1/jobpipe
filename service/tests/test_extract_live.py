"""Opt-in: runs the fixtures against the real LLM. Needs GROQ_API_KEY."""
import os
from pathlib import Path

import pytest

from jobpipe.config import get_settings
from jobpipe.extract import extract_job
from jobpipe.llm import LLMClient

POSTS = Path(__file__).parent / "fixtures" / "posts"
S = get_settings()
pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not S.groq_api_key, reason="no LLM key configured"),
              pytest.mark.skipif(os.environ.get("RUN_LIVE_LLM") != "1", reason="set RUN_LIVE_LLM=1 (each run uses 7 of the 100 daily requests per model)")]

# fixture -> (is_job, apply_email, expected category of best role or None, expected min_years of that role)
EXPECTED = {
    "multi_role": (True, "n.hassan@solutions.example", "ai_engineer", 2),
    "junior_ai": (True, "hana.omar@software-house.example", "ai_engineer", 0),
    "several_fields_arabic_apply": (True, "mona.saad@training-center.example", "ai_engineer", 2),
    "remote_with_subject": (True, "asha.rao@remote-group.example", "ai_engineer", 2),
    "ai_3to5_years": (True, "sana.adel@publishing-group.example", "ai_engineer", 3),
    "non_job_chat": (False, None, None, None),
    "qa_only_5plus": (True, "hr@qa-house.example", None, None),
}


@pytest.mark.parametrize("name", EXPECTED)
def test_fixture_against_real_llm(name):
    is_job, email, category, years = EXPECTED[name]
    job = extract_job((POSTS / f"{name}.txt").read_text(encoding="utf8"), LLMClient(S))
    assert job.is_job is is_job
    assert job.apply_email == email
    if category:
        roles = [r for r in job.roles if r.category == category]
        assert roles and min(r.min_years if r.min_years is not None else 0 for r in roles) == years
    elif is_job:
        assert all(r.category == "other" for r in job.roles)
