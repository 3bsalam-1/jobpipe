from pathlib import Path

import pytest

from jobpipe.judge import judge_card, system_prompt
from jobpipe.policy import Policy, load_policy, policy_path
from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import location_ok, score_job


def _job(min_years=2, location="Cairo", remote=False):
    return JobPost(is_job=True, apply_email="hr@x.example", location=location, remote=remote,
                   roles=[JobRole(title="AI Engineer", category="ai_engineer", min_years=min_years)])


def _policy(**changes) -> Policy:
    return load_policy().model_copy(update=changes)


def test_the_example_policy_holds_the_default_rules():
    p = load_policy()
    assert p.max_min_years == 3 and "cairo" in p.home_places and "dubai" in p.abroad_places and "senior" in p.senior_title_words
    assert p.home_label == "Egypt" and "Skills:" in p.judge_candidate


def test_a_missing_policy_file_says_how_to_make_one(tmp_path):
    with pytest.raises(FileNotFoundError) as err:
        load_policy(tmp_path / "nope.yaml")
    assert "policy.example.yaml" in str(err.value)


def test_a_misspelt_key_is_an_error_not_a_silent_default(tmp_path):
    f = tmp_path / "p.yaml"
    f.write_text(Path(policy_path()).read_text(encoding="utf8") + "\nmax_min_year: 9\n", encoding="utf8")
    with pytest.raises(Exception):
        load_policy(f)


def test_the_years_limit_comes_from_the_policy():
    assert score_job(_job(min_years=4)).action == "skip"
    assert score_job(_job(min_years=4), policy=_policy(max_min_years=5)).action == "apply"
    assert score_job(_job(min_years=3), policy=_policy(max_min_years=2)).action == "skip"


def test_seniority_words_come_from_the_policy():
    job = _job(min_years=None)
    job.roles[0].title = "Staff AI Engineer"
    assert score_job(job).role is None
    assert score_job(job, policy=_policy(senior_title_words=["director"])).role is not None


def test_the_home_region_comes_from_the_policy():
    germany = _policy(home_places=["berlin"], ambiguous_places=[], abroad_places=["cairo"])
    assert location_ok(_job(location="Berlin"), germany) is True
    assert location_ok(_job(location="Cairo"), germany) is False
    assert location_ok(_job(location="Cairo")) is True


def test_the_judge_prompt_is_built_from_the_policy():
    default = system_prompt()
    assert "3 years or less" in default and "minimum of 3 years is a fit" in default and "4 or more years" in default
    assert "outside Egypt" in default and "Candidate: junior" in default
    other = system_prompt(_policy(max_min_years=5, home_label="Germany", judge_candidate="Candidate: senior, based in Germany."))
    assert "5 years or less" in other and "6 or more years" in other and "outside Germany" in other
    assert "Candidate: senior, based in Germany." in other and "Egypt" not in other


class _Llm:
    def __init__(self):
        self.system = None

    def complete_json(self, system, user):
        self.system = system
        return {"fit": True, "category": "ai_engineer", "reason": "ok"}


def test_judge_card_uses_the_given_policy():
    llm = _Llm()
    judge_card(llm, "AI Engineer", "text", policy=_policy(max_min_years=7))
    assert "7 years or less" in llm.system
