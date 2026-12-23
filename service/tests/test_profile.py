from pathlib import Path

from jobpipe.profile import load_profile


def test_location_is_cairo():
    assert load_profile().location_display == "Cairo, Egypt"


def test_a_removed_project_is_not_in_the_facts():
    p = load_profile()
    facts = p.model_copy(update={"avoid_terms": []}).model_dump_json().lower()
    assert "legacy studio" not in facts


def test_variants_have_summaries():
    p = load_profile()
    for key in ("ai_engineer", "cv_engineer", "ai_instructor"):
        assert p.summary[key].strip()


def test_the_profile_path_can_be_chosen_with_an_environment_variable(monkeypatch, tmp_path):
    import shutil

    from jobpipe.profile import load_profile
    example = Path(__file__).resolve().parents[2] / "profile" / "profile.example.yaml"
    mine = tmp_path / "mine.yaml"
    shutil.copy(example, mine)
    mine.write_text(mine.read_text(encoding="utf8").replace("name: Sam Example", "name: Kim Other"), encoding="utf8")
    monkeypatch.setenv("JOBPIPE_PROFILE", str(mine))
    assert load_profile().name == "Kim Other"


def test_a_missing_profile_says_how_to_create_one(monkeypatch, tmp_path):
    import pytest

    from jobpipe.profile import load_profile
    monkeypatch.setenv("JOBPIPE_PROFILE", str(tmp_path / "nope.yaml"))
    with pytest.raises(FileNotFoundError, match="profile.example.yaml"):
        load_profile()


def test_the_example_profile_defines_terms_to_avoid_and_hide():
    from jobpipe.profile import load_profile
    p = load_profile()
    assert p.avoid_terms and p.hide_in_cv and p.first_name == "Sam"
