import datetime as dt
import post_linkedin as p


def test_metrics_and_post_have_no_names():
    apps = [
        {"company": "Acme", "role": "PM", "dateApplied": "2026-12-05", "stage": "final"},
        {"company": "Beta", "role": "PM", "dateApplied": "2026-11-01", "stage": "rejected"},
        {"company": "Gamma", "role": "PM", "dateApplied": "2026-11-02", "stage": "screen"},
    ]
    m = p.compute_metrics(apps, today=dt.date(2026, 12, 9))
    assert m == {"total": 3, "last7": 1, "interviewed": 2, "finals": 1, "offers": 0, "rate": 67}
    text = p.build_post(m)
    assert "Acme" not in text and "PM" not in text


def test_escape_keeps_hashtags():
    assert p.escape_commentary("(67%) #JobSearch") == r"\(67%\) {hashtag|\#|JobSearch}"
