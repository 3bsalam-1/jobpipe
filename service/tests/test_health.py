import os
import time

from jobpipe.health import Health, beat, heartbeat_is_fresh


def test_a_problem_is_reported_once_it_repeats_and_not_again_until_it_clears():
    h = Health(threshold=2)
    assert h.record("wuzzuf", "blocked") is None            # one bad poll can be a blip
    msg = h.record("wuzzuf", "blocked")
    assert msg and "wuzzuf" in msg and "blocked" in msg
    assert h.record("wuzzuf", "blocked") is None             # already told
    assert h.record("wuzzuf", "other problem") is None
    back = h.record("wuzzuf", None)
    assert back and "working again" in back
    assert h.record("wuzzuf", None) is None                  # nothing to say when it was never reported


def test_a_blip_that_clears_in_time_is_never_reported():
    h = Health(threshold=2)
    assert h.record("wuzzuf", "blocked") is None
    assert h.record("wuzzuf", None) is None
    assert h.record("wuzzuf", "blocked") is None             # the count started again


def test_each_source_is_tracked_on_its_own_and_threshold_one_reports_at_once():
    h = Health(threshold=1)
    assert h.record("indeed", "no jobs") is not None
    assert h.record("linkedin", "no jobs") is not None
    assert h.record("indeed", "no jobs") is None


def test_heartbeat_file_age_decides_if_a_container_is_healthy(tmp_path):
    assert heartbeat_is_fresh(tmp_path, "approver", 120) is False        # never beat
    beat(tmp_path, "approver")
    assert heartbeat_is_fresh(tmp_path, "approver", 120) is True
    old = time.time() - 600
    os.utime(tmp_path / "heartbeat-approver", (old, old))
    assert heartbeat_is_fresh(tmp_path, "approver", 120) is False
    assert heartbeat_is_fresh(tmp_path, "approver", 3600) is True
