"""Channel posts get the AI fit check as a warning: it never removes a card."""
import pytest

from jobpipe.llm import LLMError
from tests.test_review_round2 import Fixed, fixed  # noqa: F401
from tests.test_api import HDR, SpyBot


def run(tmp_path, verdict, address="hr@acme.com"):
    process, llm, bot = fixed(tmp_path)
    llm.address, seen, normal = address, [], llm.complete_json

    def complete(system, user):
        if "JOB FIT CHECK" in system:
            seen.append(user)
            if isinstance(verdict, Exception):
                raise verdict
            return verdict
        return normal(system, user)
    llm.complete_json = complete
    status = process(f"Junior AI Engineer in Cairo, {address or 'apply at https://acme.com/jobs'}. Also hiring an accountant.")["status"]
    return status, "\n".join(x[1] for x in bot.calls if x[0] == "message"), seen


def test_a_doubtful_job_still_arrives_with_a_warning_at_the_top(tmp_path):
    status, card, seen = run(tmp_path, {"fit": False, "category": "other", "reason": "needs 5 years"})
    assert status == "draft" and card.startswith("⚠️ AI check: this may not fit you: needs 5 years")
    assert len(seen) == 1 and "Junior AI Engineer" in seen[0] and "only this role" in seen[0]


def test_a_manual_card_gets_the_warning_too(tmp_path):
    status, card, _ = run(tmp_path, {"fit": False, "category": "other", "reason": "web work"}, address=None)
    assert status == "manual" and "⚠️ AI check: this may not fit you: web work" in card


def test_a_fitting_job_says_so_without_a_warning(tmp_path):
    status, card, _ = run(tmp_path, {"fit": True, "category": "ai_engineer", "reason": "junior AI role"})
    assert status == "draft" and "AI check: junior AI role" in card and "⚠️" not in card


@pytest.mark.parametrize("verdict", [LLMError("down"), {"nonsense": 1}])
def test_without_an_answer_the_card_still_arrives(tmp_path, verdict):
    status, card, _ = run(tmp_path, verdict)
    assert status == "draft" and "AI check unavailable" in card


def test_the_warning_is_repeated_on_the_card_of_a_redo(tmp_path):
    process, llm, bot = fixed(tmp_path)
    llm.address, normal = "hr@acme.com", llm.complete_json
    llm.complete_json = lambda s, u: {"fit": False, "reason": "needs 5 years"} if "JOB FIT CHECK" in s else normal(s, u)
    job_id = process("Junior AI Engineer in Cairo, hr@acme.com. Python and RAG.")["job_id"]
    bot.calls.clear()
    process.client.post(f"/jobs/{job_id}/redo", json={"notes": "shorter"}, headers=HDR).raise_for_status()
    assert any(x[0] == "message" and x[1].startswith("⚠️ AI check: this may not fit you: needs 5 years") for x in bot.calls)
