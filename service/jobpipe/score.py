from typing import Literal

from pydantic import BaseModel

from jobpipe.policy import Policy, get_policy, plain
from jobpipe.schemas import JobPost, JobRole

TARGET_PRIORITY = ["ai_engineer", "cv_engineer", "ai_instructor"]


class Decision(BaseModel):
    action: Literal["apply", "skip"]
    role: JobRole | None = None
    reasons: list[str] = []


def location_ok(job: JobPost, policy: Policy | None = None) -> bool:
    policy = policy or get_policy()
    if job.remote or not job.location:
        return True
    loc = plain(job.location)
    hits = {k for k, rx in policy.home() if rx.search(loc)}
    if policy.abroad().search(loc):
        return bool(hits - {plain(w) for w in policy.ambiguous_places})  # abroad counts unless an unambiguous home place is named too
    return bool(hits)


def score_job(job: JobPost, max_min_years: int | None = None, policy: Policy | None = None) -> Decision:
    policy = policy or get_policy()
    max_min_years = policy.max_min_years if max_min_years is None else max_min_years
    senior = policy.senior_title()
    if not job.is_job:
        return Decision(action="skip", reasons=["not_a_job"])
    targets = [r for r in job.roles if r.category in TARGET_PRIORITY]
    reasons: list[str] = []
    if not targets:
        reasons.append("no_target_role")
    eligible = [r for r in targets if (r.min_years is None and not senior.search(plain(r.title)))
                or (r.min_years is not None and r.min_years <= max_min_years)]
    if targets and not eligible:
        reasons.append("experience_too_high")
    if not job.apply_email:
        reasons.append("no_apply_email")
    if not location_ok(job, policy):
        reasons.append("location_not_egypt_or_remote")
    best = min(eligible, key=lambda r: (TARGET_PRIORITY.index(r.category), r.min_years or 0)) if eligible else None
    if reasons == ["no_apply_email"]:
        return Decision(action="skip", role=best, reasons=reasons)  # a real match we cannot email
    if reasons:
        return Decision(action="skip", reasons=reasons)
    return Decision(action="apply", role=best, reasons=["fits"])
