

def test_a_sponsored_indeed_job_without_a_job_id_is_read_and_keeps_the_same_id_next_time():
    from jobpipe.alerts import parse_alert
    def mail(token):
        return ("Indeed Job Alert\nSee matching results on Indeed: https://eg.indeed.com/jobs?q=x\n\nAI Engineer\nAcme.ai - Cairo\n"
                f"EGP 10,000 a month\nEasily apply\nBuild LLM apps.\n1 day ago\nhttps://eg.indeed.com/pagead/clk/dl?mo=r&ad={token}\n\n"
                "Do not share this email\n")
    first, again = (parse_alert("donotreply@jobalert.indeed.com", "", mail(t)) for t in ("abc", "xyz"))
    assert [(c.title, c.company, c.location) for c in first] == [("AI Engineer", "Acme.ai", "Cairo")]
    assert first[0].job_id and first[0].job_id == again[0].job_id and "/pagead/" in first[0].url
