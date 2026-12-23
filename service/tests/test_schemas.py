from jobpipe.schemas import JobPost


def test_null_remote_roles_and_attachments_from_the_llm_are_tolerated():
    job = JobPost.model_validate({"is_job": True, "remote": None, "roles": None, "requested_attachments": None,
                                  "language": None})
    assert job.remote is False and job.roles == [] and job.requested_attachments == [] and job.language == "en"
