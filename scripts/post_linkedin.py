"""Post a short job-search progress update to your LinkedIn profile.

Runs only when you start the refresh yourself from the Actions tab (never on the
Monday schedule). It reads data/applications.json and shares totals only, never
company names, roles or notes.

Needs one GitHub secret: LINKEDIN_ACCESS_TOKEN (scopes: openid profile w_member_social).
Without it, the script just prints the post it would have made and exits.
Set DRY_RUN=true to preview without posting even when the token is there.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data" / "applications.json"
API = "https://api.linkedin.com"
# LinkedIn retires API versions after about a year. If posting fails with a 426
# error, change this to a recent month (YYYYMM).
LINKEDIN_VERSION = os.environ.get("LINKEDIN_VERSION") or "202608"

STAGE_ORDER = ["applied", "screen", "round1", "round2", "round3", "final", "offer"]


def stage_index(stage):
    return STAGE_ORDER.index(stage) if stage in STAGE_ORDER else -1


def compute_metrics(apps, today=None):
    """The same totals the dashboard shows, with no names attached."""
    today = today or dt.date.today()
    week_ago = (today - dt.timedelta(days=7)).isoformat()
    screen = STAGE_ORDER.index("screen")
    total = len(apps)
    interviewed = sum(1 for a in apps if stage_index(a.get("stage")) >= screen)
    return {
        "total": total,
        "last7": sum(1 for a in apps if (a.get("dateApplied") or "") > week_ago),
        "interviewed": interviewed,
        "finals": sum(1 for a in apps if stage_index(a.get("stage")) >= STAGE_ORDER.index("final")),
        "offers": sum(1 for a in apps if a.get("stage") == "offer"),
        "rate": round(interviewed / total * 100) if total else 0,
    }


def build_post(m):
    lines = [
        "Job search update",
        "",
        f"Applications sent: {m['total']} ({m['last7']} in the last 7 days)",
        f"Reached an interview: {m['interviewed']} ({m['rate']}% of applications)",
        f"Final rounds: {m['finals']}",
        f"Offers: {m['offers']}",
        "",
        "Still looking, and open to connecting.",
        "",
        "#OpenToWork #JobSearch",
    ]
    return "\n".join(lines)


def escape_commentary(text):
    """LinkedIn's post text treats some characters as markup, so escape them.
    A word like #JobSearch becomes a real LinkedIn hashtag."""
    out = re.sub(r"([\\|{}@\[\]()<>#*_~])", r"\\\1", text)
    return re.sub(r"\\#(\w+)", r"{hashtag|\\#|\1}", out)


def call(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("X-Restli-Protocol-Version", "2.0.0")
    req.add_header("LinkedIn-Version", LINKEDIN_VERSION)
    if body:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return resp.status, dict(resp.headers), json.loads(raw) if raw else {}


def main():
    doc = json.loads(DATA.read_text())
    apps = doc["items"] if isinstance(doc, dict) else doc
    text = build_post(compute_metrics(apps))
    print("---- LinkedIn post ----\n" + text + "\n-----------------------")

    token = os.environ.get("LINKEDIN_ACCESS_TOKEN", "").strip()
    if os.environ.get("DRY_RUN", "").lower() == "true":
        print("Preview only: nothing was posted.")
        return
    if not token:
        print("LINKEDIN_ACCESS_TOKEN secret is not set, so nothing was posted.")
        return

    try:
        _, _, me = call("GET", f"{API}/v2/userinfo", token)
        author = f"urn:li:person:{me['sub']}"
        status, headers, _ = call("POST", f"{API}/rest/posts", token, {
            "author": author,
            "commentary": escape_commentary(text),
            "visibility": "PUBLIC",
            "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                             "thirdPartyDistributionChannels": []},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        })
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        hint = {401: "The token has expired (they last 60 days) or was pasted wrong. Make a new one.",
                403: "The token is missing the w_member_social permission. Make a new one with it ticked.",
                426: "LinkedIn retired the API version. Update LINKEDIN_VERSION in this script."}.get(e.code, "")
        sys.exit(f"LinkedIn said {e.code}: {detail}\n{hint}")
    post_id = {k.lower(): v for k, v in headers.items()}.get("x-restli-id", "")
    print(f"Posted to LinkedIn (HTTP {status}). {post_id}")


if __name__ == "__main__":
    main()
