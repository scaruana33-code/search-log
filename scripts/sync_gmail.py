"""Weekly Gmail sync: detect job-search progress, update data/applications.json,
and email yourself a summary. Classification is keyword-based, so treat it as a
good first pass and correct anything odd in the dashboard."""
import base64, csv, datetime as dt, hashlib, json, os, re, time
from email.mime.text import MIMEText
from email.utils import parseaddr
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

DATA = Path(__file__).resolve().parent.parent / "data" / "applications.json"
# Your own list (e.g. the dashboard's Export CSV). Its rows are locked: the refresh never
# deletes them or changes their stage, outcome or notes.
MANUAL = DATA.with_name("manual.csv")
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "14"))
SEND_SUMMARY = os.environ.get("SEND_SUMMARY", "1") == "1"
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.send"]

RANK = {"applied": 0, "screen": 1, "round1": 2, "round2": 3, "round3": 4, "final": 5, "offer": 6}
INTERVIEW = ["screen", "round1", "round2", "round3", "final"]
# How an application ended, kept apart from the furthest stage so interview rounds stay counted.
# ghosted = LinkedIn "never heard back", disqualified = "not moving forward",
# closed = "no longer accepting applications".
OUTCOMES = ("rejected", "ghosted", "disqualified", "closed")
STAGE_ALIASES = {
    "recruiter screen": "screen", "phone screen": "round1", "1st round": "round1", "first round": "round1",
    "2nd round": "round2", "second round": "round2", "3rd round": "round3", "third round": "round3",
    "onsite": "final", "final round": "final",
    "never heard back": "ghosted", "no response": "ghosted",
    "not moving forward": "disqualified", "disqualified": "disqualified",
    "no longer accepting": "closed", "no longer accepting applications": "closed", "archived": "closed",
}
STILL_ACTIVE = re.compile(r"still (interviewing|in process|active)|in progress|interviewing", re.I)
ATS_DOMAINS = ("greenhouse", "lever.co", "ashby", "workday", "icims", "smartrecruiters",
               "jobvite", "taleo", "dayforce", "successfactors", "workable", "bamboohr")
# LinkedIn sends application updates from this address; its other mail (InMail, newsletters,
# job alerts) mentions "on-site" roles and interviews that aren't yours.
LINKEDIN_JOBS = "jobs-noreply@linkedin.com"
SKIP_SENDERS = ("calendar-notification@google.com",)
NOISE = re.compile(r"\b(careers?|recruiting|talent( acquisition)?|jobs?|hr|no-?reply|team|notifications?|hiring)\b", re.I)

QUERY = (
    'newer_than:{d}d (subject:(application OR applying OR "thank you for applying" OR interview '
    'OR "phone screen" OR "next steps" OR offer OR "your candidacy" OR "your application") '
    'OR from:(greenhouse.io OR lever.co OR ashbyhq.com OR myworkday.com OR icims.com '
    'OR smartrecruiters.com OR jobvite.com OR jobs-noreply@linkedin.com))'
)


def classify(text: str):
    t = text.lower()
    if re.search(r"pleased to offer|offer letter|job offer|extend(ing)? (you )?an offer", t):
        return "offer"
    if re.search(r"unfortunately|not (be )?moving forward|decided to (move|proceed)[a-z ]* with (other|another)"
                 r"|no longer (available|under consideration)|regret to inform|will not be (moving|proceeding)", t):
        return "rejected"
    if re.search(r"final (round|interview)|on-?site interview|interview(ing)? on-?site|panel interview|super ?day", t):
        return "final"
    if re.search(r"(third|3rd) (round|interview)|round 3", t):
        return "round3"
    if re.search(r"(second|2nd) (round|interview)|round 2", t):
        return "round2"
    if re.search(r"(phone|first|1st) (round|interview|screen)|hiring manager (interview|call)|round 1|technical interview", t):
        return "round1"
    if re.search(r"recruiter (screen|call|chat)|intro(ductory)? (call|chat)|schedule a (call|chat)|"
                 r"invite you to (a |an )?(call|interview|chat)|interview (invitation|confirmation|scheduled)", t):
        return "screen"
    if re.search(r"thank you for (applying|your application|your interest)|received your application|"
                 r"application (received|submitted)|we.ve received your|your application (was sent|to)", t):
        return "applied"
    return None


def skip_sender(addr, me):
    a = addr.lower()
    if a == me.lower() or a in SKIP_SENDERS:
        return True   # your own replies and calendar invites would add duplicate rows
    return "linkedin.com" in a and a != LINKEDIN_JOBS


def body_text(payload):
    parts = [payload] + payload.get("parts", [])
    out = []
    while parts:
        p = parts.pop(0)
        parts.extend(p.get("parts", []))
        if p.get("mimeType") == "text/plain" and p.get("body", {}).get("data"):
            out.append(base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", "ignore"))
    # The opening carries the message; later text is often a job description or footer
    # ("this role is on-site", "unfortunately we can't reply to this inbox").
    return " ".join(out)[:1500]


def company_role(subject, sender_name, sender_addr):
    m = re.match(r"your application to (.+?) at (.+)$", subject.strip(), re.I)  # LinkedIn format
    if m:
        return m.group(2).strip(), m.group(1).strip()
    company = None
    m = re.search(r"\b(?:at|with|to)\s+([A-Z][\w&.\-]*(?:\s[A-Z][\w&.\-]*){0,3})", subject)
    if m:
        company = m.group(1).strip()
    domain = sender_addr.split("@")[-1].lower()
    if not company:
        name = NOISE.sub("", sender_name).strip(" -|,")
        company = name or domain.split(".")[-2].title()
    role = ""
    m = re.search(r"(?:for|:|-|–)\s+(?:the\s+)?(.+?)(?:\s+(?:at|position|role|opportunity)\b|\s*[-|(]|$)", subject)
    if m and 3 < len(m.group(1)) < 80:
        role = m.group(1).strip()
    return company, role


def make_id(company, role, date):
    return hashlib.md5(f"{company}|{role}|{date}".lower().encode()).hexdigest()[:8]


def norm_company(name):
    n = re.sub(r"[^a-z0-9& ]", " ", (name or "").lower())
    n = re.sub(r"\b(the|inc|llc|ltd|corp|corporation|co|company|group|usa|us|global|headquarters)\b", " ", n)
    return " ".join(n.split())


def norm_stage(value):
    v = (value or "").strip().lower()
    v = STAGE_ALIASES.get(v, v)
    return v if v in RANK or v in OUTCOMES else None


def iso_date(value):
    v = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def load_manual(path):
    """Rows from your own CSV, locked against the email pipeline."""
    if not path.exists():
        return []
    rows = []
    for r in csv.DictReader(path.read_text(encoding="utf-8-sig").splitlines()):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        company = r.get("company")
        if not company:
            continue
        stage = norm_stage(r.get("stage")) or "applied"
        outcome = norm_stage(r.get("outcome"))
        outcome = outcome if outcome in OUTCOMES else None
        if stage in OUTCOMES:          # older exports put the outcome in the stage column
            outcome = outcome or stage
            stage = None
        peak = norm_stage(r.get("peak"))
        if peak in RANK and (stage is None or RANK[peak] > RANK[stage]):
            stage = peak
        notes = r.get("notes", "")
        if outcome and STILL_ACTIVE.search(notes):
            outcome = None             # archived on LinkedIn, but you're still interviewing
        applied = iso_date(r.get("dateapplied")) or dt.date.today().isoformat()
        role = r.get("role") or "Unknown role"
        rows.append({"id": make_id(company, role, applied), "company": company, "role": role,
                     "source": r.get("source") or "ats", "dateApplied": applied,
                     "stage": stage or ("rejected" if outcome == "rejected" else "applied"),
                     "stageDate": iso_date(r.get("stagedate")) or iso_date(r.get("peakdate")),
                     "outcome": outcome, "notes": notes, "locked": True})
    return rows


EXPORT_NAME = re.compile(r"search-log.*\.csv(\.(csv|txt))?$", re.I)


def adopt_export(root):
    """Dashboard exports uploaded with their download name (search-log-2026-12-09.csv),
    in the main folder or in data/, become data/manual.csv. The newest wins, the rest are
    removed. Returns the file it used, or None."""
    found = [p for d in (root, root / "data") if d.exists() for p in d.iterdir()
             if p.is_file() and EXPORT_NAME.match(p.name)]
    if not found:
        return None
    def when(p):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", p.name)
        return (m.group(1) if m else "", p.name)
    found.sort(key=when)
    newest = found[-1]
    manual = root / "data" / "manual.csv"
    manual.write_bytes(newest.read_bytes())
    for p in found:
        p.unlink()
    return newest.name


def merge_manual(apps, manual):
    """Your locked rows, plus email rows for applications newer than your list."""
    keys = {(norm_company(m["company"]), m["role"].lower()) for m in manual}
    dates = {}
    for m in manual:
        dates.setdefault(norm_company(m["company"]), []).append(dt.date.fromisoformat(m["dateApplied"]))
    # Your list covers everything up to its newest application, so older email rows are
    # copies of rows you already have (usually with worse company/role names).
    cutoff = max((m["dateApplied"] for m in manual), default="")
    kept = []
    for a in apps:
        if a["dateApplied"] <= cutoff:
            continue
        if a.get("locked"):
            continue                   # re-read from the CSV below, so edits there win
        company = norm_company(a["company"])
        if (company, a["role"].lower()) in keys:
            continue                   # same application as one of yours
        # Email subjects rarely give the exact title, so a same-company row within a month
        # of one of yours is treated as the same application.
        d = dt.date.fromisoformat(a["dateApplied"])
        if any(abs((d - md).days) <= 30 for md in dates.get(company, [])):
            continue
        kept.append(a)
    return kept + manual


def upsert(apps, company, role, source, date, stage):
    same = [a for a in apps if norm_company(a["company"]) == norm_company(company)]
    match = None
    if role:
        match = next((a for a in same if a["role"].lower() == role.lower()), None)
    elif same:
        match = sorted(same, key=lambda a: a["dateApplied"])[-1]
    if match and match.get("locked"):
        return                         # your row: email never overrides it
    if not match:
        entry = {"id": make_id(company, role, date), "company": company, "role": role or "Unknown role",
                 "source": source, "dateApplied": date, "stage": "applied", "stageDate": None}
        apps.append(entry)
        match = entry
    cur = match["stage"]
    rank = -1 if stage == "rejected" else RANK[stage]
    cur_rank = -1 if cur == "rejected" else RANK[cur]
    if rank > cur_rank or (stage == "rejected" and cur == "applied"):
        match["stage"] = stage
        match["stageDate"] = None if stage == "applied" else date
    # Rejections never overwrite a reached interview stage, so rounds stay counted.


TRACKER_URL = "https://scaruana33-code.github.io/search-log/"


def summary(apps):
    today = dt.date.today()
    since = (today - dt.timedelta(days=7)).isoformat()
    applied = [a for a in apps if a["dateApplied"] >= since]
    events = [a for a in apps if a["stage"] in INTERVIEW and (a["stageDate"] or "") >= since]
    offers = [a for a in apps if a["stage"] == "offer" and (a["stageDate"] or "") >= since]
    lines = [f"Job search summary, week ending {today.isoformat()}", "",
             f"Full tracker: {TRACKER_URL}", "",
             f"Applications submitted: {len(applied)}",
             f"Interview events: {len(events)}",
             f"Offers: {len(offers)}", "", "Conversion by source (all time):"]
    for src in ("ats", "linkedin", "networking", "recruiter"):
        pool = [a for a in apps if a["source"] == src]
        if not pool:
            lines.append(f"  {src:<11} no applications"); continue
        iv = sum(1 for a in pool if a["stage"] in INTERVIEW or a["stage"] == "offer")
        of = sum(1 for a in pool if a["stage"] == "offer")
        lines.append(f"  {src:<11} {len(pool)} applied, {iv / len(pool):.0%} interviewed, {of / len(pool):.0%} offer")
    rounds = sum(RANK[a["stage"]] for a in apps if a["stage"] in RANK and a["stage"] != "applied")
    lines += ["", f"Avg. interview rounds per application: {rounds / len(apps):.2f}" if apps else ""]
    return "\n".join(lines)


def main():
    creds = Credentials(None, refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
                        client_id=os.environ["GOOGLE_CLIENT_ID"],
                        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
                        token_uri="https://oauth2.googleapis.com/token", scopes=SCOPES)
    gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
    me = gmail.users().getProfile(userId="me").execute()["emailAddress"]

    adopted = adopt_export(DATA.parent.parent)
    if adopted:
        print(f"Used {adopted} as data/manual.csv")
    doc = json.loads(DATA.read_text()) if DATA.exists() else {"items": []}
    manual = load_manual(MANUAL)
    apps = merge_manual(doc["items"] if isinstance(doc, dict) else doc, manual)

    ids, token = [], None
    while True:
        r = gmail.users().messages().list(userId="me", q=QUERY.format(d=LOOKBACK_DAYS),
                                          maxResults=100, pageToken=token).execute()
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token or len(ids) >= 500:
            break

    # Pace the reads and retry with backoff: a 90-day backfill can trip Gmail's per-user rate limit.
    msgs = []
    for i in ids:
        msgs.append(gmail.users().messages().get(userId="me", id=i, format="full").execute(num_retries=6))
        time.sleep(0.1)
    msgs.sort(key=lambda m: int(m["internalDate"]))

    for m in msgs:
        h = {x["name"].lower(): x["value"] for x in m["payload"]["headers"]}
        subject = h.get("subject", "")
        name, addr = parseaddr(h.get("from", ""))
        if skip_sender(addr, me):
            continue
        stage = classify(subject + " " + m.get("snippet", "") + " " + body_text(m["payload"]))
        if not stage:
            continue
        date = dt.datetime.fromtimestamp(int(m["internalDate"]) / 1000, dt.timezone.utc).date().isoformat()
        company, role = company_role(subject, name, addr)
        if "linkedin.com" in addr.lower():
            source = "linkedin"
        elif stage in INTERVIEW and not any(d in addr.lower() for d in ATS_DOMAINS):
            source = "recruiter"   # first seen via a human interview email, no prior application
        else:
            source = "ats"
        upsert(apps, company, role, source, date, stage)

    apps = merge_manual(apps, manual)   # drop rows the emails just re-created for dates your list covers
    DATA.write_text(json.dumps({"updated": dt.datetime.now(dt.timezone.utc).isoformat(), "items": apps}, indent=1))
    print(f"Scanned {len(msgs)} messages; {len(apps)} applications tracked.")

    if SEND_SUMMARY:
        mail = MIMEText(summary(apps))
        # Extra recipients come from the SUMMARY_RECIPIENTS secret (comma-separated), kept out of this public repo.
        extra = [a.strip() for a in os.environ.get("SUMMARY_RECIPIENTS", "").split(",") if a.strip()]
        mail["to"] = ", ".join([me] + [a for a in extra if a.lower() != me.lower()])
        mail["from"], mail["subject"] = me, "Your weekly job-search summary"
        raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
        gmail.users().messages().send(userId="me", body={"raw": raw}).execute()
        print(f"Summary email sent to you and {len(extra)} other recipient(s)")


if __name__ == "__main__":
    main()
