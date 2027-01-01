#!/usr/bin/env python3
"""Job scanner for Belal. Runs on GitHub Actions (free), reads every source, keeps a list of jobs
already seen, and writes only the NEW jobs plus a health report for the Claude scan to judge.

Usage: python3 scan.py [baseline|normal]
Files written: state/seen.json, out/latest.md, out/latest.json, out/dropped.txt, out/health.json
Plain Python standard library plus bs4 and lxml and playwright (the workflow installs them).
"""
import html as htmllib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from bs4 import BeautifulSoup

import grade

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TODAY = datetime.now(timezone.utc).date()
MAX_AGE_DAYS = 14

# ---------------------------------------------------------------- helpers

def T(x):
    x = htmllib.unescape(str(x or "")).replace(chr(8211), "-").replace(chr(8212), "-").replace("\xa0", " ")
    return re.sub(r"\s+", " ", x).strip()


def soup(h):
    return BeautifulSoup(h, "lxml")


def to_date(s):
    """Turn many date styles into an ISO date string, or ''."""
    s = T(s)
    if not s:
        return ""
    if re.fullmatch(r"\d{9,10}", s):
        return datetime.fromtimestamp(int(s), timezone.utc).date().isoformat()
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    low = s.lower()
    m = re.search(r"(\d+|a|an)\s*(minute|hour|day|week|month)s?\s*ago", low)
    if m:
        n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        days = {"minute": 0, "hour": 0, "day": n, "week": n * 7, "month": n * 30}[m.group(2)]
        return (TODAY - timedelta(days=days)).isoformat()
    m = re.search(r"posted\s+(\d+)\+?\s*days?\s*ago", low)
    if m:
        return (TODAY - timedelta(days=int(m.group(1)))).isoformat()
    if "today" in low or "just now" in low:
        return TODAY.isoformat()
    if "yesterday" in low:
        return (TODAY - timedelta(days=1)).isoformat()
    for fmt in ("%d-%b-%Y", "%d/%b/%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%B %d,%Y"):
        for cand in re.findall(r"\d{1,2}[-/ ][A-Za-z]{3}[-/ ]\d{4}|[A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}", s):
            try:
                return datetime.strptime(re.sub(r"\s+", " ", cand), fmt).date().isoformat()
            except ValueError:
                continue
    return ""


def job(src, key, title, loc="", posted="", url="", info=""):
    return dict(src=src, key=str(key), title=T(title), loc=T(loc), posted=to_date(posted) or "", posted_text=T(posted)[:40],
                url=url, info=T(info)[:160])


# ---------------------------------------------------------------- never lose a run: time budget, cancel signals, safe files

BUDGET_SECONDS = int(os.environ.get("SCAN_BUDGET_SECONDS") or 65 * 60)  # the workflow itself is killed at 90 minutes
STARTED = time.monotonic()
STOP_SIGNAL = ""       # set when GitHub (or a person) cancels the run
INTERRUPTIBLE = False  # True only while reading a source or enriching: work that may be thrown away


class Stop(KeyboardInterrupt):
    """Raised by the signal handler. A KeyboardInterrupt, so "except Exception" and asyncio do not swallow it."""


def on_signal(signum, frame):
    global STOP_SIGNAL
    STOP_SIGNAL = signal.Signals(signum).name
    if INTERRUPTIBLE:  # GitHub kills the process about 10 seconds after the first signal, so do not wait
        raise Stop()


def stop_reason():
    if STOP_SIGNAL:
        return "run cancelled (%s)" % STOP_SIGNAL
    if time.monotonic() - STARTED > BUDGET_SECONDS:
        return "over the %g minute budget" % round(BUDGET_SECONDS / 60, 1)
    return ""


def interruptible(fn, *args):
    global INTERRUPTIBLE
    INTERRUPTIBLE = True
    try:
        return fn(*args)
    finally:
        INTERRUPTIBLE = False


def write_atomic(path, text):
    """Write to a temporary file in the same folder, then swap it in: a killed run never leaves half a file."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def load_json(path, default):
    """Read a saved JSON file. A missing file gives the default. A damaged one is kept as <path>.bad and the
    last committed version is used instead; if that is unreadable too the run stops rather than start empty."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, type(default)):
            return data
    except ValueError:
        pass
    with open(path, "rb") as f, open(path + ".bad", "wb") as bad:
        bad.write(f.read())
    print("%s is damaged: copied to %s.bad, loading the last committed version" % (path, path), flush=True)
    text = subprocess.run(["git", "show", "HEAD:" + path], capture_output=True, check=True).stdout.decode("utf-8")
    data = json.loads(text)
    if not isinstance(data, type(default)):
        raise ValueError("committed %s is not usable either" % path)
    write_atomic(path, text)
    return data


# Seconds after the start by which each LinkedIn product phase should be done. The rest of the 65 minutes is for everything else.
PHASE_END = {False: 22 * 60, True: 32 * 60}  # False: Egypt product searches, True: remote AI product searches


def li_deadline(src, sources, done):
    """time.monotonic() by which this LinkedIn product search should stop paging: an even share of the time left in its phase."""
    remote = bool(src.get("remote"))
    left = sum(1 for s in sources[done:] if s.get("li") and s.get("product") and bool(s.get("remote")) == remote)
    now = time.monotonic()
    return now + max(20, (STARTED + PHASE_END[remote] - now) / max(1, left))


def bucket_name(name):
    """Sources that search one board share one list of seen jobs."""
    for prefix, bucket in (("LinkedIn", "LinkedIn"), ("Himalayas", "Himalayas"), ("RemoteOK", "RemoteOK"), ("Working Nomads", "Working Nomads"), ("Remotive", "Remotive: product and business"), ("Jobicy", "Jobicy: anywhere and EMEA"), ("We Work Remotely", "We Work Remotely: product")):
        if name.startswith(prefix):
            return bucket
    return name


def skipped_health(name, why):
    return dict(source=name, jobs_read=0, errors=[], note="not read: " + why, proof="", status="SKIPPED (time budget)", seconds=0)


def read_today(name):
    """True when an earlier run today already read this source (from the source log)."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        with open("out/source_log.csv", encoding="utf-8") as f:
            return any(p[0].startswith(day) and p[1] == name and p[2].startswith("OK") for p in (l.split(",") for l in f) if len(p) > 2)
    except OSError:
        return False


# ---------------------------------------------------------------- product radar

# Any "product" title: never dropped by a junior-level filter alone (seniority is still judged by drop_reason).
PRODUCT_TITLE = re.compile(r"\bproducts?\b|(?-i:\bAPM\b)|\u0645\u0646\u062a\u062c", re.I)
LEFT_OUT = []  # product-family jobs a source filter did not keep, for out/product_radar.md


def is_remote_ai(title):
    return grade.is_product_family(title) and bool(grade.P_AI.search(title))


def remote_ai_md(rows, stamp):
    return radar_md(rows, stamp).replace("# Product radar", "# Remote AI product jobs", 1).replace("product-family jobs read", "remote AI product jobs read", 1)


def leave_out(src, title, loc, url, posted, why):
    title = T(title)
    if grade.is_product_family(title):
        LEFT_OUT.append(dict(src=src, title=title, loc=T(loc)[:100], url=url or "", posted=to_date(str(posted or "")), state="left out: " + why))


def radar_rows(read, listed, dropped_why):
    """Every product-family job read this run: listed as new, seen before, or left out (with the reason)."""
    rows = []
    for j in read:
        if not grade.is_product_family(j["title"]):
            continue
        k = (j["src"], j["key"])
        state = "new" if k in listed else ("left out: " + dropped_why[k]) if k in dropped_why else (
            "left out: " + drop_reason(j)) if drop_reason(j) else "seen before"
        rows.append(dict(src=j["src"], title=j["title"], loc=j["loc"][:100], url=j["url"], posted=j["posted"], state=state, remote=bool(j.get("remote"))))
    out, got = [], {}
    for r in rows + LEFT_OUT:
        k = r["url"] or (r["title"].lower(), r["loc"].lower())
        if k in got:
            got[k]["remote"] = got[k].get("remote") or r.get("remote", False)
            continue
        got[k] = r
        r["prio"] = grade.prio(r["title"])
        out.append(r)
    out.sort(key=lambda r: (not r["state"] == "new", r["state"].startswith("left out"), r["posted"] == "", r["title"].lower()))
    return out


def radar_md(rows, stamp):
    cell = lambda v: str(v).replace("|", "/").replace("\n", " ")
    L = ["# Product radar %s" % stamp, "", "%d product-family jobs read this run: %d new, %d seen before, %d left out." % (
        len(rows), sum(r["state"] == "new" for r in rows), sum(r["state"] == "seen before" for r in rows), sum(r["state"].startswith("left out") for r in rows)),
        "", "| State | Title | Company / location | Posted | Source | Link |", "|---|---|---|---|---|---|"]
    L += ["| %s | %s | %s | %s | %s | %s |" % (cell(r["state"]), cell(r["title"]), cell(r["loc"]), r["posted"], cell(r["src"]), r["url"]) for r in rows]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- parsers: data feeds (JSON)

JUNIOR = re.compile(r"junior|associate|analyst|specialist|officer|executive|trainee|graduate|intern|product|business analy|erp|odoo|implementation|functional", re.I)
SENIOR = re.compile(r"senior|lead|principal|head|director|architect|manager", re.I)
LANG = re.compile(r"german|french|italian|spanish|turkish|dutch|portuguese|swedish|norwegian|danish|polish|russian|urdu|hindi|greek|arabic[- ]speak", re.I)


def p_amazon(body, **k):
    m = re.search(r"<pre[^>]*>(.*?)</pre>", body, re.S)
    data = json.loads(htmllib.unescape(m.group(1)) if m else body)
    out = []
    for j in data.get("jobs", []):
        path = j.get("job_path", "")
        x = job("Amazon", j.get("id_icims") or j.get("id"), j.get("title"), j.get("normalized_location") or j.get("location"),
                j.get("posted_date"), "https://www.amazon.jobs" + path if path.startswith("/") else path, j.get("job_category"))
        x["desc"] = " ".join(str(j.get(k) or "") for k in ("description", "basic_qualifications", "preferred_qualifications"))
        out.append(x)
    return out, "%s Egypt jobs reported" % data.get("hits")


def p_capgemini(body, **k):
    data = json.loads(body)
    out = []
    for j in data.get("data", []):
        title, level = j.get("title", ""), j.get("experience_level", "")
        if not (level.lower().startswith("student") or PRODUCT_TITLE.search(title) or (JUNIOR.search(title) and not SENIOR.search(title))):
            continue
        x = job("Capgemini", j.get("id"), title, j.get("location"), (j.get("updated_at") or "")[:10],
                j.get("apply_job_url"), "%s / %s" % (level, j.get("professional_communities", "")))
        x["desc"] = " ".join(v for k, v in j.items() if isinstance(v, str) and len(v) > 200 and k not in ("apply_job_url",))
        out.append(x)
    return out, "%s jobs reported (kept the junior-style ones)" % data.get("count")


def p_oracle(body, name="", base="", site="", **k):
    item = json.loads(body)["items"][0]
    out = []
    for r in item.get("requisitionList", []):
        out.append(job(name, r.get("Id"), r.get("Title"), r.get("PrimaryLocation"), r.get("PostedDate"),
                       "%s/hcmUI/CandidateExperience/en/sites/%s/job/%s" % (base, site, r.get("Id")), r.get("JobFamily")))
    return out, "%s jobs total" % item.get("TotalJobsCount")


def p_pcsx(body, name="", base="", **k):
    d = json.loads(body)["data"]
    out = []
    for p in d.get("positions", []):
        out.append(job(name, p.get("id"), p.get("name"), ", ".join(p.get("locations") or []), str(p.get("postedTs") or ""),
                       base + (p.get("positionUrl") or ""), p.get("workLocationOption") or ""))
    return out, "count %s" % d.get("count")


def p_smart(body, name="", company="", **k):
    d = json.loads(body)
    out = []
    for p in d.get("content", []):
        loc = (p.get("location") or {}).get("fullLocation", "")
        out.append(job(name, p.get("id"), p.get("name"), loc, p.get("releasedDate"), "https://jobs.smartrecruiters.com/%s/%s" % (company, p.get("id"))))
    return out, "%s total" % d.get("totalFound")


REMOTE_OK = re.compile(r"egypt|cairo|giza|alexandria|remote|home[- ]based|anywhere|worldwide|emea|mena|middle east|africa", re.I)


def p_greenhouse(body, name="", **k):
    d = json.loads(body)
    out = []
    for j in d.get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        out.append(job(name, j.get("id"), j.get("title"), loc, j.get("updated_at"), j.get("absolute_url"), ""))
    return out, "%d jobs on the board" % len(out)


# ---------------------------------------------------------------- parsers: pages (rendered HTML)

def p_taleo(h, **k):
    s = soup(h)
    out, count = [], {}
    dates = {}
    for sp in s.find_all("span", id=re.compile(r"reqPostingDate\.row(\d+)")):
        dates[re.search(r"row(\d+)", sp["id"]).group(1)] = T(sp.get_text())
    for a in s.find_all("a", id=re.compile(r"reqTitleLinkAction\.row(\d+)")):
        row = re.search(r"row(\d+)", a["id"]).group(1)
        title = T(a.get_text())
        d = dates.get(row, "")
        base = "%s|%s" % (title, d)
        count[base] = count.get(base, 0) + 1
        tr = a.find_parent("tr")
        num = tr.find(id=re.compile(r"^\d{5,}$")) if tr else None
        link = ("https://etisalatmisr.taleo.net/careersection/ex/jobdetail.ftl?job=%s&lang=en" % num["id"]) if num else "https://etisalatmisr.taleo.net/careersection/ex/jobsearch.ftl?lang=en"
        out.append(job("e& (Etisalat Misr)", "%s#%d" % (base, count[base]), title, "Egypt", d, link))
    return out, "%d taleo rows" % len(out)


def p_workday(h, name="", **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/job/")):
        href = a["href"]
        if href in seen:
            continue
        seen.add(href)
        card = a
        for _ in range(6):
            nxt = card.parent
            if nxt is None or len(T(nxt.get_text(" ", strip=True))) > 420:
                break
            card = nxt
        txt = T(card.get_text(" | ", strip=True))
        rid = re.search(r"\b(REQ\d+|\d{5,7}WD)\b", txt)
        loc = re.search(r"locations?\s*\|\s*([^|]+)", txt, re.I)
        post = re.search(r"Posted[^|]*", txt)
        base = re.match(r"(https://[^/]+)", s.find("link", rel="canonical")["href"]).group(1) if s.find("link", rel="canonical") else ""
        out.append(job(name, rid.group(1) if rid else href.split("?")[0], T(a.get_text()), loc.group(1) if loc else "",
                       post.group(0) if post else "", href if href.startswith("http") else base + href))
    return out, "workday cards"


def p_deloitte(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"^https://middleeastjobs\.deloitte\.com/careersME/PipelineDetail")):
        m = re.search(r"/(\d+)(?:$|[?%#])", a["href"]) or re.search(r"(\d+)$", a["href"])
        jid = m.group(1) if m else a["href"]
        if jid in seen:
            continue
        seen.add(jid)
        card = a
        for _ in range(5):
            if card.parent is None or len(T(card.parent.get_text(" ", strip=True))) > 380:
                break
            card = card.parent
        txt = T(card.get_text(" | ", strip=True))
        title = T(a.get_text())
        out.append(job("Deloitte", jid, title, "Egypt", txt, a["href"]))
    return out, "deloitte cards"


def p_nestle(h, name="Nestle", **k):
    out = []
    for tr in re.findall(r'<tr[^>]*class="data-row"[^>]*>(.*?)</tr>', h, re.S):
        a = re.search(r'<a[^>]*href="([^"]+)"[^>]*class="jobTitle-link"[^>]*>(.*?)</a>', tr, re.S)
        if not a:
            continue
        loc = re.search(r'class="jobLocation"[^>]*>(.*?)</span>', tr, re.S)
        dt = re.search(r'class="jobDate"[^>]*>(.*?)</span>', tr, re.S)
        href = htmllib.unescape(a.group(1))
        jid = re.search(r"/(\d{6,})/?", href)
        base = {"Nestle": "https://jobdetails.nestle.com", "SAP": "https://careers.sap.com", "Geidea": "https://careers.geidea.net"}.get(name, "")
        out.append(job(name, jid.group(1) if jid else href, T(re.sub(r"<[^>]+>", " ", a.group(2))), T(re.sub(r"<[^>]+>", " ", loc.group(1))) if loc else "",
                       T(re.sub(r"<[^>]+>", " ", dt.group(1))) if dt else "", href if href.startswith("http") else base + href))
    return out, "%d rows" % len(out)


def p_orange(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/job/ICM-")):
        m = re.search(r"ICM-(\d+)", a["href"])
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        out.append(job("Orange Business", m.group(1), T(a.get_text()), "Egypt", "", a["href"]))
    return out, "orange cards"


def p_pg(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/job/R\d+")):
        m = re.search(r"/job/(R\d+)", a["href"])
        if m.group(1) in seen:
            continue
        seen.add(m.group(1))
        out.append(job("P&G", m.group(1), T(a.get_text()), "Egypt", "", a["href"]))
    return out, "pg cards"


def p_talabat(h, **k):
    s = soup(h)
    out = []
    for tile in s.select("div.attrax-vacancy-tile"):
        a = tile.find("a", href=re.compile(r"/job/"))
        if not a:
            continue
        txt = T(tile.get_text(" | ", strip=True))
        loc = re.search(r"Location\s*\|\s*([^|]+)", txt)
        if not REMOTE_OK.search(loc.group(1) if loc else txt):
            leave_out("Talabat", a.get_text(), loc.group(1) if loc else "", a["href"], "", "location not Egypt or remote")
            continue
        m = re.search(r"jid-(\d+)", a["href"])
        out.append(job("Talabat", m.group(1) if m else a["href"], T(a.get_text()), loc.group(1) if loc else "", "",
                       a["href"] if a["href"].startswith("http") else "https://careers.deliveryhero.com" + a["href"]))
    return out, "%d tiles on the page" % len(s.select("div.attrax-vacancy-tile"))


def p_odoo(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/jobs/[a-z0-9-]+-\d+")):
        m = re.search(r"-(\d+)/?$", a["href"].split("?")[0])
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        txt = T(a.get_text(" | ", strip=True))
        card = a.find_parent(["div", "li", "article"]) or a
        ctxt = T(card.get_text(" | ", strip=True))
        ctxt = re.sub(r"(fixed )?days? (on site/)?\d* ?(fixed )?days? of remote work|\d+ days on site/\d+ fixed days of remote work", "", ctxt)
        if not REMOTE_OK.search(ctxt):
            leave_out("Odoo", txt.split(" | ")[0], ctxt[:80], "https://www.odoo.com" + a["href"] if a["href"].startswith("/") else a["href"], "", "location not Egypt or remote")
            continue
        out.append(job("Odoo", m.group(1), txt.split(" | ")[0], ctxt[:200], "", "https://www.odoo.com" + a["href"] if a["href"].startswith("/") else a["href"]))
    return out, "odoo cards (Egypt or remote or EMEA only)"


def p_canonical_page(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/careers/\d+")):
        m = re.search(r"/careers/(\d+)", a["href"])
        if m.group(1) in seen:
            continue
        seen.add(m.group(1))
        out.append(job("Canonical", m.group(1), T(a.get_text()), "", "", "https://canonical.com/careers/" + m.group(1)))
    return out, "%d titles on the page" % len(out)


def p_halan(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/position/")):
        if a["href"] in seen or not T(a.get_text()):
            continue
        seen.add(a["href"])
        card = a
        for _ in range(4):
            if card.parent is None or len(T(card.parent.get_text(" ", strip=True))) > 220:
                break
            card = card.parent
        out.append(job("MNT-Halan", a["href"].rstrip("/").split("/")[-1], T(a.get_text()).split(" ")[0] and T(a.get_text()), "", "", a["href"], T(card.get_text(" | ", strip=True))))
    return out, "halan cards"


def p_vertex(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/vacancies/[a-z0-9-]+")):
        slug = a["href"].rstrip("/").split("/")[-1]
        if slug in seen or slug in ("", "vacancies"):
            continue
        seen.add(slug)
        card = a
        for _ in range(8):
            if card.parent is None or len(T(card.parent.get_text(" ", strip=True))) > 700:
                break
            card = card.parent
        txt = T(card.get_text(" | ", strip=True))
        title = txt.split(" | ")[0]
        out.append(job("Vertextech", slug, title, "Cairo", "", "https://vertextech-eg.com/vacancies/" + slug, txt[len(title):]))
    return out, "vertextech cards"


def p_fawry(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=True):
        txt = T(a.get_text(" ", strip=True))
        m = re.search(r"^(.*?)\s+(Anywhere|Cairo|Giza|Egypt|Alexandria|Remote)\b.*?Posted on (.+)$", txt)
        if not m or a["href"] in seen:
            continue
        seen.add(a["href"])
        out.append(job("Fawry", a["href"], m.group(1), m.group(2), m.group(3), a["href"]))
    return out, "fawry rows"


def p_unilever(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/en/job/")):
        if a["href"] in seen:
            continue
        seen.add(a["href"])
        parts = [T(x) for x in a.get_text("|", strip=True).split("|") if T(x)]
        jid = a["href"].rstrip("/").split("/")[-1]
        out.append(job("Unilever Egypt", jid, parts[0] if parts else "", parts[1] if len(parts) > 1 else "", "", a["href"]))
    return out, "unilever cards"


def p_mastercard(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"/job/")):
        if a["href"] in seen:
            continue
        seen.add(a["href"])
        out.append(job("Mastercard Cairo", a["href"].split("?")[0].rstrip("/").split("/")[-1], T(a.get_text()), "Egypt", "", a["href"]))
    return out, "mastercard cards"


def p_accenture(h, **k):
    s = soup(h)
    lines = [T(x) for x in s.get_text("\n").split("\n") if T(x)]
    links = {}
    for a in s.find_all("a", href=re.compile(r"/careers/jobdetails\?id=")):
        href = a["href"] if a["href"].startswith("http") else "https://www.accenture.com" + a["href"]
        t = re.search(r"[?&]title=([^&]+)", href)
        links.setdefault(T(urllib.parse.unquote_plus(t.group(1))) if t else "", []).append(href)
    n_links = len([1 for v in links.values() for _ in v])
    out = []
    for i, l in enumerate(lines):
        if l == "Expand job details" and i > 0:
            title = lines[i - 1]
            rest = lines[i + 1:i + 4]
            own = links.get(title) or []
            link = own.pop(0) if own else "https://www.accenture.com/sa-en/careers/jobsearch?ct=Cairo"
            out.append(job("Accenture", title + "|" + (rest[0] if rest else ""), title, rest[0] if rest else "", "", link, " ".join(rest[1:3])))
    return out, "accenture cards (%d own links)" % n_links


def p_google(h, **k):
    s = soup(h)
    t = T(s.get_text(" "))
    m = re.search(r"(\d+)\s+jobs? matched", t)
    n = int(m.group(1)) if m else 0
    out = []
    for a in s.find_all("a", href=re.compile(r"/jobs/results/\d+")):
        jid = re.search(r"/results/(\d+)", a["href"]).group(1)
        out.append(job("Google", jid, T(a.get_text()), "", "", a["href"]))
    return out, ("%d jobs matched" % n) if m else "no job total shown on the page"


def p_noon(h, **k):
    s = soup(h)
    out, count = [], {}
    for c in s.select("div.job-card"):
        title = T((c.select_one(".job-card-title") or c).get_text())
        txt = [T(x) for x in c.get_text("|", strip=True).split("|") if T(x)]
        team = txt[0] if txt else ""
        loc = next((x for x in txt if "Egypt" in x), "")
        base = "%s|%s|%s" % (team, title, loc)
        count[base] = count.get(base, 0) + 1
        jid = c.get("data-job-id")
        out.append(job("Noon", "%s#%d" % (base, count[base]), title, loc, "", ("https://joinnoon.com/jobs#job-%s" % jid) if jid else "https://joinnoon.com/jobs", team))
    return out, "noon cards"


def p_vezeeta(h, **k):
    s = soup(h)
    out = []
    for tr in s.find_all("tr"):
        tds = [re.sub(r"^(Job title|Location|Department|Creation Date)\s*", "", T(td.get_text())) for td in tr.find_all("td")]
        if len(tds) >= 4:
            out.append(job("Vezeeta", "%s|%s" % (tds[0], tds[3]), tds[0], tds[1], tds[3], "https://vezeetacareers.zenats.com/", tds[2]))
    return out, "vezeeta rows"


def p_linkedin(h, name="LinkedIn", **k):
    s = soup(h)
    title = T(s.title.get_text()) if s.title else ""
    out = []
    for c in s.select("div.base-search-card"):
        a = c.find("a", href=re.compile(r"/jobs/view/"))
        if not a:
            continue
        m = re.search(r"-(\d{8,})\?", a["href"]) or re.search(r"(\d{8,})", a["href"])
        t_el = c.select_one("h3.base-search-card__title")
        comp = c.select_one("h4.base-search-card__subtitle")
        loc = c.select_one(".job-search-card__location")
        tm = c.find("time")
        out.append(job(name, m.group(1) if m else a["href"], T(t_el.get_text() if t_el else a.get_text()), (T(comp.get_text()) if comp else "") + " | " + (T(loc.get_text()) if loc else ""),
                       tm.get("datetime") if tm and tm.get("datetime") else (T(tm.get_text()) if tm else ""),
                       a["href"].split("?")[0], ""))
    note = "title: " + title[:50]
    if "Sign Up" in title or "Log In" in title or "authwall" in h[:3000].lower():
        note += " (LinkedIn asked for a login, page not readable)"
    return out, note


def section(h, start, end):
    t = [T(x) for x in soup(h).get_text("\n").split("\n") if T(x)]
    on, res = False, []
    for l in t:
        if not on and re.fullmatch(start, l):
            on = True
            continue
        if on and re.search(end, l):
            break
        if on:
            res.append(l)
    return res


def p_rabbit(h, **k):
    raw = section(h, r"Open positions", r"Interested in Rabbit")
    lines, i = [], 0
    while i < len(raw):
        if raw[i] in ("\U0001f4cd", "\U0001f527") and i + 1 < len(raw):
            lines.append(raw[i] + " " + raw[i + 1])
            i += 2
        else:
            lines.append(raw[i])
            i += 1
    out = []
    for n, l in enumerate(lines):
        if l.startswith("Apply"):
            k2 = n - 1
            while k2 >= 0 and (lines[k2].startswith("\U0001f4cd") or lines[k2].startswith("\U0001f527")):
                k2 -= 1
            t = lines[k2] if k2 >= 0 else ""
            if t and t.lower() not in ("locations", "all locations", "role", "all roles", "cairo") and not t.startswith("Apply"):
                out.append(job("Rabbit", t, t, "Cairo", "", "https://www.rabbitmart.com/careers/"))
    return out, "rabbit rows"


def p_luciq(h, **k):
    lines = section(h, r"Open Positions", r"Powered by")
    links = {}
    for a in soup(h).find_all("a", href=re.compile(r"bamboohr\.com/careers/\d+")):
        links[T(a.get_text())] = a["href"]
    return [job("Luciq", l, l, "", "", links.get(l, "https://www.luciq.ai/careers")) for l in lines], "luciq lines (%d with their own link)" % len(links)


def p_paytabs(h, **k):
    s = soup(h)
    t = [T(x) for x in s.get_text("\n").split("\n") if T(x)]
    out = []
    on = False
    for i, l in enumerate(t):
        if l == "Current Vacancies":
            on = True
            continue
        if on and l.startswith("PayTabbers"):
            break
        if on and l.startswith("Posted"):
            title = t[i - 5] if i >= 5 else ""
            out.append(job("PayTabs", title + "|" + t[i - 2], title, t[i - 2] if i >= 2 else "", l, "https://ai.paytabs.com/en/career/", " ".join(t[i - 3:i])))
    return out, "paytabs vacancies"


def p_dell(body, **k):
    item = json.loads(body)["items"][0]
    total = 0
    for f in item.get("locationsFacet", []):
        if "egypt" in str(f.get("Name", "")).lower():
            total += int(f.get("TotalCount") or 0)
    out = []
    if total:
        out.append(job("Dell Technologies", "egypt-%d" % total, "Dell has %d job(s) listed in Egypt, open the Dell page" % total, "Egypt", "",
                       "https://enterpriseplatform.dell.com/hcmUI/CandidateExperience/en/sites/careers/jobs?mode=location"))
    return out, "%s Dell jobs worldwide, %d in Egypt" % (item.get("TotalJobsCount"), total)


def p_ibm(h, **k):
    s = soup(h)
    out, seen = [], set()
    for a in s.find_all("a", href=re.compile(r"careers/JobDetail|/careers/search\?.*jobId|jobId=")):
        if a["href"] in seen:
            continue
        seen.add(a["href"])
        out.append(job("IBM", a["href"], T(a.get_text()), "Egypt", "", a["href"]))
    return out, "ibm list loaded" if out else "IBM job list did not load, needs another method"


def p_buckhill(h, **k):
    n = T(soup(h).get_text(" ")).count("No open positions")
    return [], "%d departments say No open positions (expected 12)" % n


def p_workable(body, name="", **k):
    """Workable public widget feed: every open job of one company in one request, with date, place and full text."""
    d = json.loads(body)
    out = []
    for x in d.get("jobs", []):
        loc = ", ".join(v for v in (x.get("city"), x.get("country")) if v)
        if x.get("telecommuting"):
            loc = (loc + " (remote)").strip()
        j = job(name, x.get("shortcode"), x.get("title"), loc, x.get("published_on") or x.get("created_at") or "",
                x.get("url") or "https://apply.workable.com/j/%s" % x.get("shortcode"), x.get("employment_type") or "")
        j["desc"] = " ".join(str(x.get(f) or "") for f in ("description", "requirements", "benefits"))
        out.append(j)
    return out, "workable feed %d jobs" % len(out)


def p_manatal(body, name="", slug="", **k):
    """Manatal careers-page.com feed (no posting dates). A job in the list is open: closed jobs are removed."""
    d = json.loads(body)
    out = []
    for x in d.get("results", []):
        loc = x.get("location_display") or ", ".join(v for v in (x.get("city"), x.get("country")) if v)
        j = job(name, x.get("hash"), x.get("position_name"), loc, "", "https://careers-page.com/%s/job/%s" % (slug, x.get("hash")), x.get("organization_name") or "")
        j["desc"] = str(x.get("description") or "")
        out.append(j)
    return out, "manatal feed %d of %s jobs" % (len(out), d.get("count"))


def p_ashby(body, name="", **k):
    """Ashby public job-board feed."""
    out = []
    for x in json.loads(body).get("jobs", []):
        if x.get("isListed") is False:
            continue
        loc = ", ".join(v for v in [x.get("location")] + [s.get("location") for s in x.get("secondaryLocations") or []] if v)
        country = ((x.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""
        loc = ", ".join(v for v in (loc, country, "(remote)" if x.get("isRemote") else "") if v)
        j = job(name, x.get("id"), x.get("title"), loc, x.get("publishedAt"), x.get("jobUrl"), x.get("department") or "")
        j["desc"] = str(x.get("descriptionPlain") or "")
        out.append(j)
    return out, "ashby feed %d jobs" % len(out)


def p_teamtailor(body, name="", **k):
    """Teamtailor jobs.json feed."""
    out = []
    for x in json.loads(body).get("items", []):
        post = x.get("_jobposting") or {}
        places = post.get("jobLocation") or []
        places = places if isinstance(places, list) else [places]
        loc = "; ".join(", ".join(v for v in ((p.get("address") or {}).get("addressLocality"), {"EG": "Egypt"}.get((p.get("address") or {}).get("addressCountry"), (p.get("address") or {}).get("addressCountry"))) if v) for p in places)
        if post.get("jobLocationType") == "TELECOMMUTE":
            loc = (loc + " (remote)").strip()
        j = job(name, x.get("id"), x.get("title"), loc, x.get("date_published"), x.get("url"), "")
        j["desc"] = T(BeautifulSoup(x.get("content_html") or "", "lxml").get_text(" "))
        out.append(j)
    return out, "teamtailor feed %d jobs" % len(out)


def p_pinpoint(body, name="", **k):
    """Pinpoint jobs.json feed."""
    out = []
    for x in json.loads(body).get("data", []):
        loc = (x.get("location") or {}).get("name") or ""
        if x.get("workplace_type") == "remote":
            loc += " (remote)"
        j = job(name, x.get("id"), x.get("title"), loc, "", x.get("url"), x.get("employment_type_text") or "")
        j["desc"] = T(BeautifulSoup(" ".join(str(x.get(f) or "") for f in ("description", "key_responsibilities", "skills_knowledge_expertise")), "lxml").get_text(" "))
        out.append(j)
    return out, "pinpoint feed %d jobs" % len(out)


def p_whitecarrot(h, name="", **k):
    """Whitecarrot careers page: one card per job."""
    out = []
    for a in soup(h).select('a[data-testid^="career-job-item"]'):
        title = a.find("h3")
        parts = [T(x) for x in a.get_text("|", strip=True).split("|") if T(x)]
        loc = next((p for p in parts if "," in p and len(p) < 80), "")
        href = a.get("href", "")
        out.append(job(name, href.rstrip("/").split("/")[-1], title.get_text() if title else (parts[0] if parts else ""), loc, "", href, ""))
    return out, "whitecarrot cards %d" % len(out)


def p_wnsearch(body, name="", **k):
    """Working Nomads site search (the same one their own job page uses)."""
    d = [h.get("_source") or {} for h in json.loads(body)["hits"]["hits"]]
    out = keep_remote(name, [(x.get("slug"), x.get("title"), x.get("company"), ", ".join(x.get("locations") or []), x.get("pub_date"),
                              "https://www.workingnomads.com/jobs/%s" % x.get("slug"), "", x.get("description")) for x in d])
    return out, "workingnomads search: %d listed, kept %d" % (len(d), len(out))


REMOTE_MARK = re.compile(r"remote|anywhere|worldwide|home[- ]based|distributed|global|emea|any location|egypt|cairo", re.I)


def ats_rows(ats, body):
    """(key, title, place, is_remote, posted, url, description) from a Greenhouse, Ashby, Lever or Workable board."""
    import html
    d = json.loads(body)
    rows = d if isinstance(d, list) else d.get("jobs", [])
    for x in rows:
        if ats == "greenhouse":
            place = (x.get("location") or {}).get("name") or ""
            yield x.get("id"), x.get("title"), place, False, x.get("first_published") or x.get("updated_at"), x.get("absolute_url"), html.unescape(x.get("content") or "")
        elif ats == "ashby":
            if x.get("isListed") is False:
                continue
            place = ", ".join(v for v in [x.get("location")] + [s.get("location") for s in x.get("secondaryLocations") or []] if v)
            yield x.get("id"), x.get("title"), place, bool(x.get("isRemote")), x.get("publishedAt"), x.get("jobUrl"), x.get("descriptionPlain") or ""
        elif ats == "lever":
            c = x.get("categories") or {}
            place = ", ".join(c.get("allLocations") or [c.get("location") or ""])
            ms = x.get("createdAt")
            posted = datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat() if ms else ""
            yield x.get("id"), x.get("text"), place, x.get("workplaceType") == "remote", posted, x.get("hostedUrl"), x.get("descriptionPlain") or ""
        elif ats == "workable":
            place = ", ".join(v for v in (x.get("city"), x.get("country")) if v)
            yield x.get("shortcode"), x.get("title"), place, bool(x.get("telecommuting")), x.get("published_on"), x.get("url"), x.get("description") or ""


def p_ats(body, name="", ats="", company="", **k):
    """A remote-first company's own job board. Same title screen as the remote boards, then the Egypt test."""
    out, n = [], 0
    for key, title, place, is_remote, posted, url, desc in ats_rows(ats, body):
        n += 1
        title = T(title)
        if not (remote_title_ok(title) and (WWR_JUNIOR.search(title) or PRODUCT_TITLE.search(title))):
            continue
        desc = T(BeautifulSoup(desc, "lxml").get_text(" "))
        if not (is_remote or REMOTE_MARK.search(place + " " + title)):
            ok, why = False, "not a remote job: " + place[:60]
        else:
            ok, why = remote_open(place, title + " " + desc)
        if not ok:
            leave_out(name, title, "%s | %s" % (company, place), url, posted, "blocked by region, " + why)
            continue
        j = job(name, key or url, title, "Remote (%s)" % (place[:80] or "worldwide"), str(posted or ""), url or "", company)
        j["desc"] = desc
        out.append(j)
    return out, "%s board: %d listed, kept %d" % (ats, n, len(out))


def p_rfj(body, name="", **k):
    """Remote First Jobs product RSS. The feed gives no region, so a job is kept only when its text says it is open."""
    from email.utils import parsedate_to_datetime
    out, n = [], 0
    for it in BeautifulSoup(body, "xml").find_all("item"):
        n += 1
        def tx(tag):
            e = it.find(tag)
            return T(e.get_text()) if e else ""
        title, _, company = tx("title").rpartition(" at ")
        if not title:
            title, company = company, ""
        if not PRODUCT_TITLE.search(title):
            continue
        desc = tx("description")
        try:
            posted = parsedate_to_datetime(tx("pubDate")).date().isoformat()
        except Exception:
            posted = ""
        ok, why = remote_open("", title + " " + desc)
        if ok and not (SAYS_OPEN_RE.search(desc) or CONTRACTOR_RE.search(desc)):
            ok, why = False, "region not stated on the feed, check the link"
        if not ok:
            leave_out(name, title, "%s | Remote" % company, tx("link"), posted, "blocked by region, " + why)
            continue
        j = job(name, tx("guid") or tx("link"), title, "Remote (open)", posted, tx("link"), company)
        j["desc"] = desc
        out.append(j)
    return out, "remotefirstjobs: %d listed, kept %d" % (n, len(out))


def p_applytojob(h, name="", **k):
    """JazzHR applytojob.com list page (no posting dates)."""
    out = []
    for li in soup(h).select("li.list-group-item"):
        a = li.find("a", href=re.compile(r"/apply/[A-Za-z0-9]{8,12}/"))
        if not a:
            continue
        m = re.search(r"/apply/([A-Za-z0-9]{8,12})/", a["href"])
        loc = li.select_one("ul li")
        out.append(job(name, m.group(1), a.get_text(), loc.get_text() if loc else "", "", a["href"].split("?")[0], ""))
    return out, "applytojob list %d jobs" % len(out)


# Remote job boards (added 2026-12-11). Belal can work from Egypt, so remote roles that allow Egypt are welcome.
REMOTE_KEEP = re.compile(r"product|business analy|analy|\berp\b|odoo|implementation|consult|program|\bai\b|artificial|machine learning|\bml\b|operations|\bops\b|customer success|solutions|associate|graduate|trainee|intern\b|internship|junior|\bjr\b", re.I)
REMOTE_SKIP = re.compile(r"annotat|translat|linguist|language specialist|rater|tutor|transcri|moderator|recruit|sales|closer|developer|engineer|designer|writer|editor|nurse|teacher|driver|accountant|clerk|cashier", re.I)
REMOTE_RESCUE = re.compile(r"implementation|product|business analy|solutions", re.I)
WWR_JUNIOR = re.compile(r"intern\b|internship|junior|\bjr\b|associate|graduate|trainee|entry|apprentice|assistant|practicante|\banalyst", re.I)  # We Work Remotely lists every level, so only junior style titles pass


def remote_title_ok(title):
    """Title screen for the big remote boards: keep target-style titles, skip obvious noise (annotators, sales, developers)."""
    if grade.is_product_family(title):
        return True
    if not REMOTE_KEEP.search(title):
        return False
    return not REMOTE_SKIP.search(title) or bool(REMOTE_RESCUE.search(title))


def p_himalayas(body, name="", **k):
    """Himalayas public API. The search URL already limits to jobs open to Egypt and to entry level, newest first."""
    d = json.loads(body)
    out, n = [], 0
    for x in d.get("jobs", []):
        n += 1
        title = x.get("title") or ""
        if not remote_title_ok(title):
            leave_out(name, title, "Remote", x.get("applicationLink"), x.get("pubDate"), "title screen")
            continue
        link = (x.get("applicationLink") or "").split("?")[0]
        ok, why = remote_open(x.get("locationRestrictions") or [], title + " " + BeautifulSoup(x.get("description") or "", "lxml").get_text(" "))
        if not ok:
            leave_out(name, title, "%s | %s" % (x.get("companyName") or "", "Remote"), link, x.get("pubDate"), "blocked by region, " + why)
            continue
        j = job(name, x.get("guid") or link, title, "Remote (Egypt eligible)", str(x.get("pubDate") or ""), link,
                "%s | %s" % (x.get("companyName") or "", "/".join(x.get("seniority") or [])))
        j["desc"] = T(BeautifulSoup(x.get("description") or "", "lxml").get_text(" "))
        out.append(j)
    return out, "himalayas: %d listed of %s, kept %d" % (n, d.get("totalCount"), len(out))


def p_wwr(body, name="", **k):
    """We Work Remotely RSS. Keeps only roles open to anywhere in the world (or EMEA, Africa, Middle East)."""
    from email.utils import parsedate_to_datetime
    sp = BeautifulSoup(body, "xml")
    out, n = [], 0
    for it in sp.find_all("item"):
        n += 1
        def tx(tag):
            e = it.find(tag)
            return T(e.get_text()) if e else ""
        region = tx("region")
        raw = tx("title")
        company, _, title = raw.partition(": ")
        if not title:
            company, title = "", raw
        ok, why = remote_open(region, title + " " + BeautifulSoup(tx("description"), "lxml").get_text(" "))
        if not ok:
            leave_out(name, title, "%s | %s" % (company, region), tx("link"), "", "blocked by region, " + why)
            continue
        if not remote_title_ok(title):
            continue
        if not (WWR_JUNIOR.search(title) or PRODUCT_TITLE.search(title)):
            continue
        try:
            posted = parsedate_to_datetime(tx("pubDate")).date().isoformat()
        except Exception:
            posted = ""
        link = tx("link") or tx("guid")
        j = job(name, tx("guid") or link, title, "Remote (%s)" % (region or "worldwide"), posted, link, "%s | %s" % (company, tx("type")))
        j["desc"] = T(BeautifulSoup(it.find("description").get_text() if it.find("description") else "", "lxml").get_text(" "))
        out.append(j)
    return out, "wwr: %d listed, kept %d" % (n, len(out))


# ---------------------------------------------------------------- is a remote job open to Egypt?

OPEN_WORD = re.compile(r"\b(anywhere|worldwide|world-wide|global|globally|any location|egypt|cairo|giza|alexandria|emea|mena|middle east|(?<!south )africa)\b", re.I)
# "US", "UK" and "EU" are matched in capitals only, so "join us only if" is not a restriction.
_AREA = r"(?:(?-i:US|U\.S\.|USA|UK|EU)|United States|United Kingdom|European Union|Europe|Canada|LATAM|APAC|North America|Americas|India)"
ONLY_RE = re.compile(r"(?<![\w.])" + _AREA + r"(?:[- ]based)?(?:[- ](?:residents?|candidates?|applicants?))?[- ]only\b"
                     r"|\b(?:authori[sz]ed|eligible) to work in (?:the )?" + _AREA + r"(?![\w.])(?!\s*(?:or|,|and)\b)", re.I)
MUST_RE = re.compile(r"\bmust (?:be )?(?:located|based|resid(?:e|ing)|liv(?:e|ing)) (?:with)?in (?!a |an |one )(?:the )?([A-Za-z][A-Za-z ,/&.\-]{1,50})", re.I)
# For boards that give no location at all: the text has to say plainly that the job is open everywhere.
SAYS_OPEN_RE = re.compile(r"\bwork from anywhere in the world\b|\bremote\b[ ,\-(]{0,3}(worldwide|anywhere|global)\b|\b(worldwide|anywhere|fully global)\b[ ,\-(]{0,3}remote\b|\bopen to (candidates )?(worldwide|anywhere)\b|\b(EMEA|MENA|Middle East|Egypt)\b", re.I)
CONTRACTOR_RE = re.compile(r"contractor[- ]friendly|\bhir(?:e|ing) (?:contractors? |people |talent )?(?:from )?(?:anywhere|worldwide|globally)\b", re.I)


def remote_open(place, text=""):
    """(open, reason) for a remote job. place: the location as the board gives it, or a list of allowed countries."""
    text = T(text)[:20000]
    m = ONLY_RE.search(text)
    if m:
        return False, "the posting says '%s'" % m.group(0)[:50]
    m = MUST_RE.search(text)
    if m and "time" not in m.group(1).lower() and not OPEN_WORD.search(m.group(1)):
        return False, "the posting says '%s'" % m.group(0)[:60]
    if isinstance(place, (list, tuple)):
        if not place:
            return True, "no country limit"
        if OPEN_WORD.search(", ".join(place)):
            return True, "Egypt or its region is on the list"
        return False, "limited to " + ", ".join(place[:3]) + ("" if len(place) <= 3 else " and %d more" % (len(place) - 3))
    place = T(str(place or ""))
    m = ONLY_RE.search(place)
    if m:
        return False, "location says '%s'" % m.group(0)[:50]
    if OPEN_WORD.search(place):
        return True, "open region"
    rest = re.sub(r"100%|\b(fully|remote|first|home[- ]based|work from home|wfh|distributed)\b|[()\[\]\-\u2013,;/|:.]", " ", place, flags=re.I)
    if not rest.strip():
        return True, "no region named"
    if CONTRACTOR_RE.search(text):
        return True, "contractor friendly"
    return False, "location: " + place[:60]


def keep_remote(src, rows):
    """Shared screen for the remote feeds, same rules as We Work Remotely: junior style, target-style title, open to Egypt.
    rows: (key, title, company, place, posted, url, extra info, description html)."""
    out = []
    for key, title, company, place, posted, url, extra, desc in rows:
        title = T(title)
        ok, why = remote_open(place, title + " " + BeautifulSoup(desc or "", "lxml").get_text(" "))
        if not ok:
            leave_out(src, title, "%s | %s" % (company or "", place or ""), url, posted, "blocked by region, " + why)
            continue
        if not (remote_title_ok(title) and (WWR_JUNIOR.search(title) or PRODUCT_TITLE.search(title))):
            continue
        j = job(src, key or url, title, "Remote (%s)" % (T(place)[:80] or "worldwide"), str(posted or ""), url or "",
                "%s | %s" % (company or "", extra or ""))
        j["desc"] = T(BeautifulSoup(desc or "", "lxml").get_text(" "))
        out.append(j)
    return out


def p_remotive(body, name="", **k):
    """Remotive public API."""
    d = json.loads(body).get("jobs", [])
    out = keep_remote(name, [(x.get("id"), x.get("title"), x.get("company_name"), x.get("candidate_required_location"),
                              x.get("publication_date"), x.get("url"), x.get("job_type"), x.get("description")) for x in d])
    return out, "remotive: %d listed, kept %d" % (len(d), len(out))


def p_jobicy(body, name="", **k):
    """Jobicy public API."""
    d = json.loads(body).get("jobs", [])
    out = keep_remote(name, [(x.get("id"), x.get("jobTitle"), x.get("companyName"), x.get("jobGeo"),
                              x.get("pubDate"), x.get("url"), x.get("jobLevel"), x.get("jobDescription")) for x in d])
    return out, "jobicy: %d listed, kept %d" % (len(d), len(out))


def p_remoteok(body, name="", **k):
    """RemoteOK JSON feed. The first item is a legal notice, not a job."""
    d = [x for x in json.loads(body) if x.get("position")]
    out = keep_remote(name, [(x.get("id"), x.get("position"), x.get("company"), x.get("location"),
                              x.get("date"), x.get("url"), "", x.get("description")) for x in d])
    return out, "remoteok: %d listed, kept %d" % (len(d), len(out))


def p_workingnomads(body, name="", **k):
    """Working Nomads public API (a plain list, no job ids, so the link is the key)."""
    d = json.loads(body)
    out = keep_remote(name, [(x.get("url"), x.get("title"), x.get("company_name"), x.get("location"),
                              x.get("pub_date"), x.get("url"), x.get("category_name"), x.get("description")) for x in d])
    return out, "workingnomads: %d listed, kept %d" % (len(d), len(out))


# ---------------------------------------------------------------- source table

PARSERS = {k[2:]: v for k, v in list(globals().items()) if k.startswith("p_")}

ORASCOM = "https://fa-esco-saasfaprod1.fa.ocs.oraclecloud.com"
EEHO = "https://eeho.fa.us2.oraclecloud.com"
LI = "https://www.linkedin.com/jobs/search?"
LI_PRODUCT_PLACES = ("Egypt", "Alexandria%2C%20Egypt", "Giza%2C%20Egypt")
LI_PLACES = ("Egypt", "Cairo%2C%20Egypt", "Giza%2C%20Egypt", "Alexandria%2C%20Egypt", "Egypt&f_WT=2")  # the last one: remote only
LI_PRODUCT_SEARCHES = ("product manager", "product owner", "associate product manager", "junior product manager", "technical product owner",
                       "junior product owner", "product analyst", "product operations", "ai product", "product intern", "product trainee", "digital product")


def li_product(label, query, extra=""):
    return dict(name="LinkedIn: %s week" % label, kind="page", urls=[LI + "keywords=%s&location=%s&f_TPR=r604800%s" % (query, loc, extra) for loc in LI_PLACES],
                parser="linkedin", args=dict(name="LinkedIn"), li=True, product=True, li_limit=100, min=0, zero_ok=True)

# kind: http (plain request) or page (real browser). urls may hold {n} for page numbers (pages: list of n).
SOURCES = [
    dict(name="Amazon", kind="http", urls=["https://www.amazon.jobs/en/search.json?normalized_country_code[]=EGY&sort=recent&result_limit=100&offset=0"], parser="amazon", min=20),
    dict(name="Capgemini", kind="http", urls=["https://cg-jobstream-api.azurewebsites.net/api/job-search?country_code=eg-en&page=1&size=100", "https://cg-jobstream-api.azurewebsites.net/api/job-search?country_code=eg-en&page=2&size=100"], parser="capgemini", min=3),
    dict(name="Orascom", kind="http", urls=[ORASCOM + "/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList&finder=findReqs;siteNumber=CX_1,limit=25,sortBy=POSTING_DATES_DESC"], parser="oracle", args=dict(name="Orascom", base=ORASCOM, site="CX_1"), min=1),
    dict(name="Oracle (eeho)", kind="http", urls=[EEHO + "/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList&finder=findReqs;siteNumber=CX_45001,limit=25,locationId=300000000106827,sortBy=POSTING_DATES_DESC"], parser="oracle", args=dict(name="Oracle (eeho)", base=EEHO, site="CX_45001"), min=1),
    dict(name="Vodafone", kind="http", urls=["https://jobs.vodafone.com/api/pcsx/search?domain=vodafone.com&query=&location=Egypt&start=%d" % n for n in (0, 10, 20, 30, 40)], parser="pcsx", args=dict(name="Vodafone", base="https://jobs.vodafone.com"), min=1),
    dict(name="Microsoft", kind="http", urls=["https://apply.careers.microsoft.com/api/pcsx/search?domain=microsoft.com&query=&location=Egypt&start=%d&sort_by=timestamp" % n for n in (0, 10, 20)], parser="pcsx", args=dict(name="Microsoft", base="https://apply.careers.microsoft.com"), min=1),
    dict(name="valU", kind="http", urls=["https://api.smartrecruiters.com/v1/companies/ValU1/postings?limit=100"], parser="smart", args=dict(name="valU", company="ValU1"), min=1),
    dict(name="Canonical", kind="http", urls=["https://boards-api.greenhouse.io/v1/boards/canonical/jobs"], parser="greenhouse", args=dict(name="Canonical"), min=20),
    dict(name="Careem", kind="http", urls=["https://boards-api.greenhouse.io/v1/boards/careem/jobs"], parser="greenhouse", args=dict(name="Careem"), min=0, zero_ok=True, remote_filter=True),
    dict(name="e& (Etisalat Misr)", kind="page", urls=["https://etisalatmisr.taleo.net/careersection/ex/jobsearch.ftl?lang=en"], parser="taleo", next_clicks=4, min=5),
    dict(name="PwC ETIC", kind="page", urls=["https://pwc.wd3.myworkdayjobs.com/en-US/Global_Campus_Careers?q=Cairo", "https://pwc.wd3.myworkdayjobs.com/en-US/Global_Campus_Careers?q=Egypt"], parser="workday", args=dict(name="PwC ETIC"), next_workday=True, min=1),
    dict(name="Valeo", kind="page", urls=["https://valeo.wd3.myworkdayjobs.com/en-US/valeo_jobs?locationCountry=d865e83093ad42319653b08e61f7db49"], parser="workday", args=dict(name="Valeo"), next_workday=True, min=5),
    dict(name="Deloitte", kind="page", urls=["https://middleeastjobs.deloitte.com/careersME/SearchJobs/Egypt?pipelineRecordsPerPage=6&pipelineOffset=%d" % n for n in range(0, 60, 6)], parser="deloitte", min=5, stop_when_empty=True),
    dict(name="Deloitte", kind="page", urls=["https://middleeastjobs.deloitte.com/careersME/SearchJobs/?9570=%%5B25581143%%5D&9570_format=11920&listFilterMode=1&pipelineRecordsPerPage=6&pipelineOffset=%d" % n for n in range(0, 60, 6)], parser="deloitte", min=0, zero_ok=True, stop_when_empty=True),
    dict(name="Nestle", kind="page", urls=["https://jobdetails.nestle.com/search/?q=&locationsearch=Egypt&sortColumn=referencedate&sortDirection=desc&startrow=%d" % n for n in (0, 10, 20, 30)], parser="nestle", args=dict(name="Nestle"), min=5, stop_when_empty=True),
    dict(name="SAP", kind="page", urls=["https://careers.sap.com/search/?q=&locationsearch=Egypt&sortColumn=referencedate&sortDirection=desc"], parser="nestle", args=dict(name="SAP"), min=0, zero_ok=True),
    dict(name="Orange Business", kind="page", urls=["https://orange.jobs/gb/en/egypt-business-results?from=%d" % n for n in range(0, 80, 10)], parser="orange", min=5, stop_when_empty=True),
    dict(name="P&G", kind="page", urls=["https://www.pgcareers.com/global/en/search-results?qcountry=Egypt"], parser="pg", more_clicks=4, min=1),
    dict(name="Talabat", kind="page", urls=["https://careers.deliveryhero.com/talabat-jobs"], parser="talabat", more_clicks=4, min=0, zero_ok=True),
    dict(name="Odoo", kind="page", urls=["https://www.odoo.com/jobs?all_countries=1"] + ["https://www.odoo.com/jobs/page/%d?all_countries=1" % n for n in range(2, 7)], parser="odoo", min=0, zero_ok=True, stop_when_empty=False),
    dict(name="Canonical (page check)", kind="page", urls=["https://canonical.com/careers/all"], parser="canonical_page", min=50, check_only=True),
    dict(name="Dell Technologies", kind="http", urls=["https://enterpriseplatform.dell.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.workLocation,flexFieldsFacet.values&finder=findReqs;siteNumber=CX_1001,facetsList=LOCATIONS%3BWORK_LOCATIONS%3BTITLES%3BCATEGORIES,limit=1"], parser="dell", min=0, zero_ok=True),
    dict(name="IBM", kind="page", urls=["https://www.ibm.com/careers/search?field_keyword_05[0]=Egypt"], parser="ibm", min=1),
    dict(name="Mastercard", kind="page", urls=["https://careers.mastercard.com/us/en/search-results?qcountry=Egypt"], parser="mastercard", min=0, zero_ok=True),
    dict(name="Unilever Egypt", kind="page", urls=["https://careers.unilever.com/en/search-jobs/Egypt/34155/2/357994/27/30/50/12"], parser="unilever", min=0, zero_ok=True),
    dict(name="Accenture", kind="page", urls=["https://www.accenture.com/sa-en/careers/jobsearch?ct=Cairo"], parser="accenture", min=0, zero_ok=True),
    dict(name="Google", kind="page", urls=["https://www.google.com/about/careers/applications/jobs/results?has_remote=true&location=Cairo%2C%20Egypt&location=Egypt"], parser="google", min=0, zero_ok=True),
    dict(name="Noon", kind="page", urls=["https://joinnoon.com/jobs?page=1&search=&department=&country=eg&city=&employment_type=#open-positions", "https://joinnoon.com/jobs?page=2&search=&department=&country=eg&city=&employment_type=#open-positions", "https://joinnoon.com/jobs?page=3&search=&department=&country=eg&city=&employment_type=#open-positions"], parser="noon", min=3, stop_when_empty=True),
    dict(name="Vezeeta", kind="page", urls=["https://vezeetacareers.zenats.com/"], parser="vezeeta", min=0, zero_ok=True),
    dict(name="MNT-Halan", kind="page", urls=["https://jobs.halan.com/"], parser="halan", min=1),
    dict(name="Fawry", kind="page", urls=["https://www.fawry.com/jobs/"], parser="fawry", min=0, zero_ok=True),
    dict(name="Vertextech", kind="page", urls=["https://vertextech-eg.com/vacancies"], parser="vertex", min=1),
    dict(name="Rabbit", kind="page", urls=["https://www.rabbitmart.com/careers/"], parser="rabbit", min=0, zero_ok=True),
    dict(name="Luciq", kind="page", urls=["https://www.luciq.ai/careers"], parser="luciq", min=0, zero_ok=True),
    dict(name="PayTabs", kind="page", urls=["https://ai.paytabs.com/en/career/"], parser="paytabs", min=0, zero_ok=True),
    dict(name="Buckhill", kind="page", urls=["https://www.buckhill.co.uk/about/careers/departments-and-positions#open-positions"], parser="buckhill", min=0, zero_ok=True, buckhill=True),
    dict(name="Orascom (careers-page)", kind="http", urls=["https://api.manatal.com/open/v3/career-page/orascom-investment-holding/jobs/?page_size=100"], parser="manatal", args=dict(name="Orascom (careers-page)", slug="orascom-investment-holding"), min=1),
    dict(name="Sarmad", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/sarmad?details=true"], parser="workable", args=dict(name="Sarmad"), min=1),
    dict(name="Octopus by RTG", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/robustagroup?details=true"], parser="workable", args=dict(name="Octopus by RTG"), min=5),
    dict(name="Infomineo", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/infomineo?details=true"], parser="workable", args=dict(name="Infomineo"), min=1),
    dict(name="Misr Technology Services", kind="http", urls=["https://misrtechnologyservices.applytojob.com/apply"], parser="applytojob", args=dict(name="Misr Technology Services"), min=1),
    dict(name="Himalayas: product entry", kind="http", urls=["https://himalayas.app/jobs/api/search?q=product&country=EG&seniority=Entry-level&sort=recent&limit=20&offset=%d" % n for n in (0, 20)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True),
    dict(name="Himalayas: analyst entry", kind="http", urls=["https://himalayas.app/jobs/api/search?q=analyst&country=EG&seniority=Entry-level&sort=recent&limit=20&offset=%d" % n for n in (0, 20)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True),
    dict(name="Himalayas: ai entry", kind="http", urls=["https://himalayas.app/jobs/api/search?q=ai&country=EG&seniority=Entry-level&sort=recent&limit=20&offset=%d" % n for n in (0, 20)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True),
    dict(name="Himalayas: operations entry", kind="http", urls=["https://himalayas.app/jobs/api/search?q=operations&country=EG&seniority=Entry-level&sort=recent&limit=20&offset=%d" % n for n in (0, 20)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True),
    dict(name="We Work Remotely: product", kind="http", urls=["https://weworkremotely.com/categories/remote-product-jobs.rss"], parser="wwr", args=dict(name="We Work Remotely"), min=0, zero_ok=True),
    dict(name="Remotive: product and business", kind="http", urls=["https://remotive.com/api/remote-jobs?category=%s" % c for c in ("product", "business")], parser="remotive", args=dict(name="Remotive"), min=0, zero_ok=True),
    dict(name="Jobicy: anywhere and EMEA", kind="http", urls=["https://jobicy.com/api/v2/remote-jobs?count=100&geo=%s" % g for g in ("anywhere", "emea")], parser="jobicy", args=dict(name="Jobicy"), min=0, zero_ok=True),
    dict(name="RemoteOK", kind="http", urls=["https://remoteok.com/api"], parser="remoteok", args=dict(name="RemoteOK"), min=0, zero_ok=True),
    dict(name="Working Nomads", kind="http", urls=["https://www.workingnomads.com/api/exposed_jobs/"], parser="workingnomads", args=dict(name="Working Nomads"), min=0, zero_ok=True),
    dict(name="LinkedIn: business analyst week", kind="page", urls=[LI + "keywords=business%20analyst&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: odoo erp week", kind="page", urls=[LI + "keywords=odoo%20erp&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: graduate program week", kind="page", urls=[LI + "keywords=graduate%20program&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: ai entry week", kind="page", urls=[LI + "keywords=ai%20product%20OR%20ai%20analyst%20OR%20generative%20ai&location=Egypt&f_TPR=r604800&f_E=2%2C3&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: ba erp entry week", kind="page", urls=[LI + "keywords=business%20analyst%20OR%20odoo%20OR%20erp%20OR%20functional%20consultant&location=Egypt&f_TPR=r604800&f_E=2%2C3&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: implementation consultant week", kind="page", urls=[LI + "keywords=implementation%20consultant&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: customer success week", kind="page", urls=[LI + "keywords=customer%20success&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="LinkedIn: business operations analyst week", kind="page", urls=[LI + "keywords=business%20operations%20analyst&location=Egypt&f_TPR=r604800&sortBy=DD"], parser="linkedin", args=dict(name="LinkedIn"), li=True, min=0, zero_ok=True),
    dict(name="Thndr", kind="http", urls=["https://api.ashbyhq.com/posting-api/job-board/thndr"], parser="ashby", args=dict(name="Thndr"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Foodics", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/foodics?details=true"], parser="workable", args=dict(name="Foodics"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Tamara", kind="http", urls=["https://boards-api.greenhouse.io/v1/boards/tamara/jobs"], parser="greenhouse", args=dict(name="Tamara"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Jumia", kind="http", urls=["https://boards-api.greenhouse.io/v1/boards/jumia/jobs"], parser="greenhouse", args=dict(name="Jumia"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Property Finder", kind="http", urls=["https://propertyfinder.teamtailor.com/jobs.json"], parser="teamtailor", args=dict(name="Property Finder"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Dubizzle", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/bayutdubizzle?details=true"], parser="workable", args=dict(name="Dubizzle"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Nawy", kind="http", urls=["https://apply.workable.com/api/v1/widget/accounts/nawy-real-estate?details=true"], parser="workable", args=dict(name="Nawy"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Tabby", kind="http", urls=["https://tabby.pinpointhq.com/jobs.json"], parser="pinpoint", args=dict(name="Tabby"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Brimore", kind="http", urls=["https://api.smartrecruiters.com/v1/companies/brimore/postings?limit=100"], parser="smart", args=dict(name="Brimore", company="brimore"), min=0, zero_ok=True),
    dict(name="Geidea", kind="http", urls=["https://careers.geidea.net/search/?q=&sortColumn=referencedate&sortDirection=desc"], parser="nestle", args=dict(name="Geidea"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Bayzat", kind="page", urls=["https://bayzat.whitecarrot.ai/#open-jobs", "https://bayzat.whitecarrot.ai/?page=2#open-jobs"], parser="whitecarrot", args=dict(name="Bayzat"), min=0, zero_ok=True, remote_filter=True),
    dict(name="Himalayas: product manager", kind="http", urls=["https://himalayas.app/jobs/api/search?q=product%%20manager&country=EG&sort=recent&limit=20&offset=%d" % n for n in (0, 20, 40)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True, product=True),
    dict(name="Himalayas: product owner", kind="http", urls=["https://himalayas.app/jobs/api/search?q=product%%20owner&country=EG&sort=recent&limit=20&offset=%d" % n for n in (0, 20, 40)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True, product=True),
    dict(name="Himalayas: product analyst", kind="http", urls=["https://himalayas.app/jobs/api/search?q=product%%20analyst&country=EG&sort=recent&limit=20&offset=%d" % n for n in (0, 20, 40)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True, product=True),
    dict(name="Himalayas: associate product manager", kind="http", urls=["https://himalayas.app/jobs/api/search?q=associate%%20product%%20manager&country=EG&sort=recent&limit=20&offset=%d" % n for n in (0, 20, 40)], parser="himalayas", args=dict(name="Himalayas"), min=0, zero_ok=True, product=True),
    dict(name="Remotive: product search", kind="http", urls=["https://remotive.com/api/remote-jobs?search=product"], parser="remotive", args=dict(name="Remotive"), min=0, zero_ok=True, product=True),
    dict(name="RemoteOK: product", kind="http", urls=["https://remoteok.com/api?tags=%s" % t for t in ("product", "product%20manager")], parser="remoteok", args=dict(name="RemoteOK"), min=0, zero_ok=True, product=True),
    dict(name="Working Nomads: product search", kind="http", urls=["https://www.workingnomads.com/jobsapi/_search?q=title:product&size=100&_source=title,locations,slug,company,pub_date,description"], parser="wnsearch", args=dict(name="Working Nomads"), min=0, zero_ok=True, product=True),
]

SOURCES += [li_product(q, q.replace(" ", "%20")) for q in LI_PRODUCT_SEARCHES]
SOURCES.append(li_product("product entry", "product%20manager%20OR%20product%20owner%20OR%20product%20analyst", "&f_E=2%2C3"))
for src in SOURCES:
    if src["name"] == "LinkedIn: ai entry week":
        src["product"] = True
    if src["name"] in ("LinkedIn: customer success week", "LinkedIn: business operations analyst week", "LinkedIn: graduate program week"):
        src["daily"] = True  # read in the first scan of the day only, to leave room for the product searches

# ---- remote AI product searches (read right after the Egypt product searches)
def board(name, urls, parser, args, **more):
    return dict(name=name, kind="http", urls=urls, parser=parser, args=args, min=0, zero_ok=True, product=True, remote=True, **more)


for q in ("ai product owner", "ai product manager", "associate ai product manager", "generative ai product", "llm product", "ml product manager"):
    for label, country in (("open to Egypt", "&country=EG"), ("all countries", "")):
        SOURCES.append(board("Himalayas: %s, %s" % (q, label), ["https://himalayas.app/jobs/api/search?q=%s%s&sort=recent&limit=20&offset=%d" % (q.replace(" ", "%20"), country, n) for n in (0, 20, 40)],
                             "himalayas", dict(name="Himalayas")))
SOURCES += [
    board("Remotive: ai product", ["https://remotive.com/api/remote-jobs?search=ai%20product"], "remotive", dict(name="Remotive")),
    board("Jobicy: product and ai", ["https://jobicy.com/api/v2/remote-jobs?count=100&industry=product", "https://jobicy.com/api/v2/remote-jobs?count=100&tag=ai"], "jobicy", dict(name="Jobicy")),
    board("RemoteOK: ai", ["https://remoteok.com/api?tags=ai"], "remoteok", dict(name="RemoteOK")),
    board("We Work Remotely: all other", ["https://weworkremotely.com/categories/all-other-remote-jobs.rss"], "wwr", dict(name="We Work Remotely")),
    board("Working Nomads: ai product", ["https://www.workingnomads.com/jobsapi/_search?q=title:product%20AND%20title:AI&size=100&_source=title,locations,slug,company,pub_date,description"], "wnsearch", dict(name="Working Nomads")),
    board("Remote First Jobs: product", ["https://remotefirstjobs.com/rss/jobs/product.rss"], "rfj", dict(name="Remote First Jobs")),
]
ATS_URL = {"greenhouse": "https://boards-api.greenhouse.io/v1/boards/%s/jobs?content=true", "ashby": "https://api.ashbyhq.com/posting-api/job-board/%s",
           "lever": "https://api.lever.co/v0/postings/%s?mode=json", "workable": "https://apply.workable.com/api/v1/widget/accounts/%s?details=true"}
for c in load_json(os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote_companies.json"), []):
    SOURCES.append(board("Remote company: " + c["name"], [ATS_URL[c["ats"]] % c["slug"]], "ats", dict(name="Remote company: " + c["name"], ats=c["ats"], company=c["name"])))

LI_REMOTE_PLACES = ("Worldwide", "EMEA", "Middle%20East", "Africa", "Egypt")
for q in ("ai product manager", "ai product owner", "generative ai product"):
    SOURCES.append(dict(name="LinkedIn: remote %s week" % q, kind="page", urls=[LI + "keywords=%s&location=%s&f_TPR=r604800&f_WT=2" % (q.replace(" ", "%20"), loc) for loc in LI_REMOTE_PLACES],
                        parser="linkedin", args=dict(name="LinkedIn"), li=True, product=True, remote=True, li_limit=100, min=0, zero_ok=True))

for src in SOURCES:
    if src["name"].split(":")[0] in ("Himalayas", "Remotive", "Jobicy", "RemoteOK", "Working Nomads", "We Work Remotely", "Jobicy", "RemoteOK", "Working Nomads") or src["name"] in ("RemoteOK", "Working Nomads"):
        src["remote"] = True

# Read order: product searches first (the time budget never skips them), then cheap and important, so a cut-short run still covers them.
LI_CORE = ("business analyst", "ba erp entry")
SLOW_PAGES = ("Capgemini", "Deloitte", "Orange Business", "Odoo", "Nestle")


def read_order(src):
    if src.get("product"):
        if src.get("remote"):
            return (2, 0) if src.get("li") else (1, 0)
        return (0, 0) if src.get("li") else (3, 0)
    if src["name"] in SLOW_PAGES:
        return (8, 0)
    if src["kind"] == "http":
        return (4, 0)  # plain requests, seconds each: employer feeds and remote boards
    if src.get("li"):
        label = src["name"].split(": ", 1)[1].rsplit(" week", 1)[0]
        return (6, LI_CORE.index(label)) if label in LI_CORE else (7, 0)
    return (5, 0)


SOURCES.sort(key=read_order)

# ---------------------------------------------------------------- rules (title level only, nothing is hidden: dropped titles are listed)

EXCLUDE_TITLE = re.compile(r"\b(senior|sr\.?|lead|principal|head of|director|architect|vp|vice president|chief|staff|distinguished|fellow)\b|\b2027\b|project coordinator", re.I)
EXCLUDE_LANG = LANG


def drop_reason(j):
    t = j["title"]
    if EXCLUDE_TITLE.search(t):
        return "senior or 2027 or coordinator title"
    if EXCLUDE_LANG.search(t):
        return "language the candidate lacks"
    return ""


# ---------------------------------------------------------------- fetching

def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json,text/html,*/*", "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:
        return 0, repr(e)[:200]


LI_SEEN = set()  # job ids already read by product searches in this run


def li_guest(url, args, limit=40, deadline=None):
    """LinkedIn public guest list first (plain request, no login wall, same cards). None means: use the browser instead.
    Reads pages of about 10 until the limit or the end of the list."""
    base = url.replace("https://www.linkedin.com/jobs/search?", "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?")
    if base == url:
        return None
    product = deadline is not None  # product searches: short waits, no browser fallback, a time share
    # The city and remote lists mostly repeat the Egypt list, and the searches repeat each other: leave a list once it adds nothing.
    patience = 2 if re.search(r"location=Egypt&f_TPR", url) else 1  # pages in a row with only known jobs
    got, ids, start, stale, short = [], set(), 0, 0, ""
    time.sleep(3 if product else 6)  # be gentle: LinkedIn answers 429 (too many requests) when searches come back to back
    while start < limit:
        status, body = http_get(base + "&start=%d" % start)
        for wait in ((20,) if product else (15, 30, 45)):
            if status != 429:
                break
            time.sleep(wait)
            status, body = http_get(base + "&start=%d" % start)
        if status != 200:
            short = ", stopped at %d by HTTP %s" % (start, status)
            break
        g = p_linkedin(body, **args)[0] if "base-search-card" in body else []
        fresh = [j for j in g if j["key"] not in ids]
        if not fresh:
            if not got and product:
                return [], "guest list, no results"
            break
        ids.update(j["key"] for j in fresh)
        got += fresh
        start += len(g)
        if product:
            stale = stale + 1 if all(j["key"] in LI_SEEN for j in fresh) else 0
            if stale >= patience:
                break
        if product and time.monotonic() > deadline:
            short = ", stopped at %d, time share used" % start
            break
        time.sleep(1.5)
    if product:
        LI_SEEN.update(ids)
        if not got:
            return [], "guest list, nothing read" + short
    return (got, "guest list, %d jobs%s" % (len(got), short)) if got else None


MORE_RE = re.compile(r"^\s*(load more|show more|see more|view more|more jobs|show all|load more jobs|see more jobs)\s*$", re.I)


def render(ctx, url, src):
    """Open one page in the real browser and return its HTML (several snapshots joined for click-through lists)."""
    pg = ctx.new_page()
    htmls = []
    try:
        pg.goto(url, wait_until="domcontentloaded", timeout=50000)
        pg.wait_for_timeout(5000)
        for _ in range(7 if src.get("li") else 3):
            pg.mouse.wheel(0, 6000)
            pg.wait_for_timeout(1400)
        htmls.append(pg.content())
        if src.get("next_clicks"):  # Taleo style: Next link
            for _ in range(src["next_clicks"]):
                btn = pg.locator("a, button").filter(has_text=re.compile(r"^\s*Next\s*$")).first
                try:
                    if btn.count() == 0 or not btn.is_visible():
                        break
                    btn.click(timeout=4000)
                except Exception:
                    break
                pg.wait_for_timeout(3500)
                htmls.append(pg.content())
        if src.get("next_workday"):
            for _ in range(3):
                btn = pg.locator('button[data-uxi-widget-type="stepToNextButton"]').first
                try:
                    if btn.count() == 0 or not btn.is_enabled():
                        break
                    btn.click(timeout=4000)
                except Exception:
                    break
                pg.wait_for_timeout(3500)
                htmls.append(pg.content())
        if src.get("more_clicks"):
            for _ in range(src["more_clicks"]):
                done = False
                for el in pg.locator("button, a, [role=button]").filter(has_text=MORE_RE).all()[:12]:
                    try:
                        if el.is_visible():
                            el.click(timeout=3000)
                            done = True
                            break
                    except Exception:
                        continue
                if not done:
                    break
                pg.wait_for_timeout(3000)
            htmls.append(pg.content())
        return htmls
    finally:
        if not STOP_SIGNAL:  # after a cancel the browser may not answer, and there is no time to wait
            try:
                pg.close()
            except Exception:
                pass


EMPTY_RE = re.compile(r"\b(no (open |current |matching |available |active )?(jobs|positions|vacancies|openings|results|roles)( found| available| matched)?|0 (jobs|results|positions|vacancies|openings)|nothing (found|matches)|currently (have )?no )", re.I)
EXPLICIT_ZERO = re.compile(r"\b0 jobs matched", re.I)


def proof_of(kind, note, n_jobs, empty_seen):
    """What shows that the list was really read. Returns a short text, or "" when nothing confirms it."""
    if n_jobs:
        return "%d jobs read" % n_jobs
    if EXPLICIT_ZERO.search(note or ""):
        return "page says 0 jobs"
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", note or "") if x.replace(",", "").isdigit()]
    if any(n > 0 for n in nums):
        return "site reports %d in its list" % max(nums)  # the list was there, the rules kept none
    if empty_seen:
        return "page says no jobs"
    if kind == "http" and re.search(r"count\s+0\b|\b0 total|0 jobs on the board", note or ""):
        return "feed answered with an empty list"
    return ""


def read_source(src, ctx):
    """Return (jobs, health dict)."""
    name = src["name"]
    parser = PARSERS[src["parser"]]
    args = dict(src.get("args", {}))
    jobs, notes, errors = [], [], []
    walled = []  # LinkedIn locations that gave nothing but the sign-up page
    empty_seen = False
    left_before = len(LEFT_OUT)
    deadline = src.get("deadline")
    for n_url, url in enumerate(src["urls"]):
        if deadline and jobs and time.monotonic() > deadline:
            notes.append("time share used, %d of %d places not read" % (len(src["urls"]) - n_url, len(src["urls"])))
            break
        try:
            if src["kind"] == "http":
                status, body = http_get(url)
                for wait in (20, 40, 60):  # rate limited or busy: pause and try again
                    if status not in (429, 503):
                        break
                    time.sleep(wait)
                    status, body = http_get(url)
                if status != 200:
                    errors.append("%s on %s" % (status, url[:70]))
                    continue
                got, note = parser(body, **args)
            else:
                got, note = [], ""
                guest_try = li_guest(url, args, src.get("li_limit", 40), deadline) if src.get("li") else None
                if guest_try:
                    got, note = guest_try
                for h in ([] if guest_try else render(ctx, url, src)):
                    g, note = parser(h, **args)
                    got += g
                    if not g:
                        try:
                            if EMPTY_RE.search(BeautifulSoup(h, "lxml").get_text(" ")[:200000]):
                                empty_seen = True
                        except Exception:
                            pass
            if src.get("li") and not got and "login" in note:  # judged after all locations are read
                walled.append((urllib.parse.unquote(url.split("location=")[1].split("&")[0]), note))
            else:
                notes.append(note)
            jobs += got
            if src.get("stop_when_empty") and not got:
                break
            if src["kind"] == "http":
                time.sleep(1)
        except Exception as e:
            errors.append("%s on %s" % (repr(e)[:100], url[:70]))
    uniq, seen = [], set()
    for j in jobs:
        if j["key"] in seen:
            continue
        seen.add(j["key"])
        uniq.append(j)
    if walled:  # the source is unreadable only if no location gave jobs
        notes = ["sign-up page for " + " and ".join(w for w, _ in walled)] + notes if jobs else notes + [n for _, n in walled]
    if src.get("li") and src.get("remote"):  # LinkedIn "remote" results still name a country: only Egypt or its region counts
        keep = []
        for j in uniq:
            place = j["loc"].split("|")[-1]
            ok = bool(OPEN_WORD.search(place))
            if ok:
                keep.append(j)
            else:
                leave_out(j["src"], j["title"], j["loc"], j["url"], j["posted"], "blocked by region, LinkedIn remote job listed in " + T(place)[:40])
        read_n, uniq = len(uniq), keep
        notes.insert(0, "%d read, %d open to Egypt" % (read_n, len(keep)))
    if src.get("remote"):
        for j in uniq:
            j["remote"] = True
        for r in LEFT_OUT[left_before:]:
            r["remote"] = True
    if deadline and not jobs and any("HTTP" in n for n in notes):
        errors.append("LinkedIn refused this search (%s)" % next(n for n in notes if "HTTP" in n)[-40:])
    if src.get("remote_filter"):
        for j in uniq:
            if not REMOTE_OK.search(j["loc"] + " " + j["title"]):
                leave_out(j["src"], j["title"], j["loc"], j["url"], j["posted"], "location not Egypt or remote")
        uniq = [j for j in uniq if REMOTE_OK.search(j["loc"] + " " + j["title"])]
    health = dict(source=name, jobs_read=len(uniq), errors=errors[:3], note="; ".join(dict.fromkeys(n for n in notes if n))[:160])
    health["proof"] = proof_of(src["kind"], health["note"], len(uniq), empty_seen)
    if errors and not uniq:
        health["status"] = "UNREADABLE"
    elif "login" in health["note"].lower():
        health["status"] = "UNREADABLE"
    elif len(uniq) < src.get("min", 0) and not src.get("zero_ok"):
        health["status"] = "SUSPICIOUS (fewer jobs than usual)"
    elif src.get("buckhill"):
        n = re.search(r"(\d+) departments", health["note"])
        health["status"] = "ALERT: Buckhill may have an open position (fully remote, Middle East ok), open the page" if (not n or int(n.group(1)) != 12) else "OK (no open positions)"
    elif not uniq and not health["proof"]:
        health["status"] = "UNVERIFIED (0 jobs and nothing on the page confirms the list was read)"
    elif src.get("zero_ok") and uniq:
        health["status"] = "OK (has jobs now)"
    else:
        health["status"] = "OK"
    return uniq, health


# ---------------------------------------------------------------- main

def main(mode):
    os.makedirs("state", exist_ok=True)
    os.makedirs("out", exist_ok=True)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    seen = load_json("state/seen.json", {})
    history = load_json("out/history.json", [])
    def timer_note(action):
        """Proof that GitHub's timer fired: one line per scheduled start in out/timer.json (last 20)."""
        try:
            try:
                tl = json.load(open("out/timer.json"))
            except (OSError, ValueError):
                tl = []
            tl.append(dict(fired=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), action=action))
            write_atomic("out/timer.json", json.dumps(tl[-20:], indent=0))
        except Exception:
            pass
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        timer_note("timer fired")
    if mode == "normal" and os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        try:  # backup timers: skip when a real run finished less than 3 hours ago
            last = history[-1]["run"]
            age = datetime.now(timezone.utc) - datetime.strptime(last, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
            if age < timedelta(hours=3):
                print("backup timer: last run %s is only %s old, nothing to do" % (last, str(age)[:7]), flush=True)
                timer_note("skipped, last run %s is under 3 hours old" % last)
                return
        except Exception as e:
            print("backup check failed, running anyway", repr(e)[:80], flush=True)
    from playwright.sync_api import sync_playwright
    all_new, dropped, health, kept_total = [], [], [], 0
    read_jobs, dropped_why = [], {}
    cutoff = (TODAY - timedelta(days=MAX_AGE_DAYS)).isoformat()
    p = sync_playwright().start()  # not "with": after a cancel the files are written without waiting for the browser
    browser = p.chromium.launch(headless=False, args=["--disable-blink-features=AutomationControlled"])
    ctx = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 850}, locale="en-US")
    if mode == "linkprobe":
        import probe
        probe.run(ctx)
        browser.close()
        return
    if mode == "enrichtest":
        import enrich
        def live():
            res = []
            for src in SOURCES:
                if src["name"] in ("e& (Etisalat Misr)", "Accenture", "Noon", "Luciq"):
                    jj, hh = read_source(src, ctx)
                    for _try in range(2):
                        if jj:
                            break
                        time.sleep(8)
                        jj, hh = read_source(src, ctx)
                    print("live", src["name"], len(jj), jj[0]["url"] if jj else "-", str(hh)[:150], flush=True)
                    enrich.LIVE_NOTES.append("%s: %d jobs, first link %s | %s" % (src["name"], len(jj), jj[0]["url"] if jj else "-", str(hh)[:150]))
                    enrich.LIVE_NOTES.append("%s: %d of %d links are direct (not the list page); examples: %s" % (src["name"], len([x for x in jj if "jobdetail" in x["url"] or "#job-" in x["url"] or "jobdetails" in x["url"] or "bamboohr" in x["url"]]), len(jj), " ; ".join("%s -> %s" % (x["title"][:30], x["url"][-60:]) for x in jj[:4])))
                    res.append((src["name"], jj))
            return res
        enrich.selftest(ctx, http_get, live)
        browser.close()
        return
    for n_src, src in enumerate(SOURCES):
        if src.get("li") and src.get("product"):
            src = dict(src, deadline=li_deadline(src, SOURCES, n_src))
        if src.get("daily") and mode == "normal" and read_today(src["name"]):
            health.append(dict(source=src["name"], jobs_read=0, errors=[], note="already read in an earlier run today", proof="", status="NOT DUE (first scan of the day only)", seconds=0))
            continue
        why_stop = stop_reason()
        if src.get("product") and not STOP_SIGNAL:
            why_stop = ""  # the time budget never skips product searches
        if why_stop:  # not read, so nothing goes into seen: the next run catches these jobs
            health.append(skipped_health(src["name"], why_stop))
            continue
        t0 = time.time()
        try:
            jobs, h = interruptible(read_source, src, ctx)
        except Stop:
            health.append(skipped_health(src["name"], stop_reason()))
            print(health[-1], flush=True)
            continue
        except Exception as e:
            jobs, h = [], dict(source=src["name"], jobs_read=0, errors=[repr(e)[:150]], note="", status="UNREADABLE")
        h["seconds"] = round(time.time() - t0, 1)
        if src.get("check_only"):
            health.append(h)
            print(h, flush=True)
            continue
        health.append(h)
        bucket = seen.setdefault(bucket_name(src["name"]), {})
        read_jobs += jobs
        readable = h["status"] != "UNREADABLE"
        for j in jobs:
            if j["posted"] and j["posted"] < cutoff and mode == "baseline" and False:
                continue
            is_new = j["key"] not in bucket
            if not is_new:
                continue
            if readable:
                bucket[j["key"]] = dict(first=TODAY.isoformat(), title=j["title"][:80])
            why = drop_reason(j)
            if j["posted"] and j["posted"] < cutoff:
                why = why or "older than %d days" % MAX_AGE_DAYS
            if why:
                dropped.append("%s | %s | %s | %s | %s" % (j["src"], j["title"], j["loc"], j["posted"], why))
                dropped_why[(j["src"], j["key"])] = why
            else:
                all_new.append(j)
        print(h, flush=True)
    if mode != "baseline" and all_new and not stop_reason():
        try:
            import enrich
            enrich.MAX_SECONDS = min(enrich.MAX_SECONDS, BUDGET_SECONDS - (time.monotonic() - STARTED))
            interruptible(enrich.run, all_new, ctx, http_get)
        except Stop:
            print("enrich stopped: " + stop_reason(), flush=True)
        except Exception as e:
            print("enrich failed", repr(e)[:200], flush=True)
    for j in all_new:
        j.pop("desc", None)
    try:
        import grade
        for j in all_new:
            grade.apply(j)
    except Exception as e:
        print("grade failed", repr(e)[:200], flush=True)
    read_stats, tot_read, tot_tried = {}, 0, 0
    try:
        for j in all_new:
            st = j.get("req_status", "")
            if not st or st.startswith("skipped") or st == "not tried":
                continue
            r = read_stats.setdefault(j["src"], [0, 0])
            r[1] += 1
            if st == "ok":
                r[0] += 1
        for h in health:
            r = read_stats.get(h["source"]) or next((v for k, v in read_stats.items() if k.startswith(h["source"])), None)
            if r:
                h["req_read"], h["req_tried"] = r
        tot_read = sum(v[0] for v in read_stats.values())
        tot_tried = sum(v[1] for v in read_stats.values())
    except Exception as e:
        print("read stats failed", repr(e)[:100], flush=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    all_new.sort(key=lambda j: (j["src"], j["posted"] or "0"), reverse=False)
    radar = radar_rows(read_jobs, {(j["src"], j["key"]) for j in all_new}, dropped_why)
    write_atomic("out/product_radar.md", radar_md(radar, stamp))
    remote_ai = [r for r in radar if r.get("remote") and is_remote_ai(r["title"])]
    write_atomic("out/remote_ai_po.md", remote_ai_md(remote_ai, stamp))
    ai_open = [r for r in remote_ai if not r["state"].startswith("left out: blocked by region")]
    ai_line = "Remote AI product: %d jobs read, %d open to Egypt, %d new (out/remote_ai_po.md)." % (len(remote_ai), len(ai_open), sum(r["state"] == "new" for r in remote_ai))
    write_atomic("out/latest.json", json.dumps(dict(run=stamp, mode=mode, new=all_new, remote_ai=remote_ai, radar=radar, health=health), indent=0))
    write_atomic("out/health.json", json.dumps(health, indent=1))
    try:  # one line per source per normal run, kept for about a month, so problems can be seen over time
        if mode == "normal":
            old_lines = []
            try:
                old_lines = open("out/source_log.csv", encoding="utf-8").read().splitlines()
            except OSError:
                pass
            if not old_lines:
                old_lines = ["run,source,status,jobs_read,proof,why"]
            else:  # older lines had no proof column: add it so every line has the same columns
                fixed = ["run,source,status,jobs_read,proof,why"]
                for ln in old_lines[1:]:
                    if ln.count(",") == 4:
                        a, b, c, d, e = ln.split(",", 4)
                        ln = ",".join([a, b, c, d, "not recorded", e])
                    fixed.append(ln)
                old_lines = fixed
            for h in health:
                why = (h["errors"][0] if h.get("errors") else h.get("note", ""))
                why = re.sub(r"https?://\S+", "", why).replace(",", ";").replace("\n", " ").strip()[:90]
                old_lines.append("%s,%s,%s,%d,%s,%s" % (stamp, h["source"].replace(",", ";"), h["status"].split(" (")[0].replace(",", ";"), h["jobs_read"], (h.get("proof") or "none").replace(",", ";"), why))
            keep = [old_lines[0]] + old_lines[1:][-3500:]
            write_atomic("out/source_log.csv", "\n".join(keep) + "\n")
    except Exception as e:
        print("source log failed", repr(e)[:100], flush=True)
    history.append(dict(run=stamp, mode=mode, new=all_new, req_read=tot_read, req_tried=tot_tried))
    history = history[-6:]
    write_atomic("out/history.json", json.dumps(history, indent=0))
    write_atomic("out/dropped.txt", "\n".join(dropped) + "\n")
    bad = [h for h in health if h["status"].startswith(("UNREADABLE", "SUSPICIOUS", "ALERT", "UNVERIFIED"))]
    skipped = [h["source"] for h in health if h["status"].startswith("SKIPPED")]
    not_due = sum(h["status"].startswith("NOT DUE") for h in health)
    L = ["# Scan output %s (%s)" % (stamp, mode), "", ai_line, ""]
    if len(skipped) > 0.2 * len(health):
        L += ["**INCOMPLETE RUN: %d of %d sources were not read (%s). The next run catches their jobs.**" % (len(skipped), len(health), stop_reason() or "stopped early"), ""]
    L += ["New jobs after the cheap rules: %d. Dropped by the rules (listed in dropped.txt): %d. Sources read: %d. Problems: %d." % (len(all_new), len(dropped), len(health) - len(skipped) - not_due, len(bad)), "",
          "Product radar: %d product-family jobs read (out/product_radar.md)." % len(radar), ""]
    if bad:
        L += ["## Sources with problems (say so in the report)", ""] + ["- %s: %s %s %s" % (h["source"], h["status"], "; ".join(h["errors"]), h["note"]) for h in bad] + [""]
    L += ["## New jobs", "", "| Source | Title | Location | Posted | Draft fit | Requirements (read from the job page) | Link |", "|---|---|---|---|---|---|---|"]
    for j in all_new:
        L.append("| %s | %s | %s | %s | %s | %s | %s |" % (j["src"], j["title"].replace("|", "/"), j["loc"].replace("|", "/")[:60], j["posted"] or j["posted_text"], ("%s %s" % (j.get("fit_draft", ""), j.get("fit_why", ""))).strip().replace("|", "/")[:60], (j.get("req") or j["info"]).replace("|", "/")[:200], j["url"]))
    L += ["", "## Requirement excerpts (text after the Requirements heading, for jobs that are worth a closer look)", ""]
    for j in all_new:
        if j.get("excerpt"):
            L.append("- %s | %s: %s" % (j["src"], j["title"].replace("|", "/")[:60], j["excerpt"].replace("|", "/")[:330]))
    L += ["", "## Requirements read rate", ""]
    if tot_tried:
        L.append("Requirements were read for %d of %d jobs opened (%d percent)." % (tot_read, tot_tried, round(100.0 * tot_read / tot_tried)))
        gaps = ["%s: %d of %d" % (k, v[0], v[1]) for k, v in sorted(read_stats.items()) if v[1] >= 2 and v[0] / v[1] < 0.5]
        L.append("Sources where fewer than half were readable (requirements not verified, open the links): " + ("; ".join(gaps) if gaps else "none"))
    else:
        L.append("No jobs needed reading this run.")
    L += ["", "## Health of every source", "", "| Source | Status | Jobs read | Requirements read | Note |", "|---|---|---|---|---|"]
    for h in health:
        L.append("| %s | %s | %s | %s | %s |" % (h["source"], h["status"], h["jobs_read"], ("%d of %d" % (h["req_read"], h["req_tried"])) if h.get("req_tried") else "-", (h["note"] or "; ".join(h["errors"])).replace("|", "/")[:100]))
    L += ["", "## Known gaps (not readable directly, covered by other tools)", "",
          "- Wuzzuf: blocked from GitHub, read with Firecrawl. Indeed: Indeed connector.",
          "- EY: certificate error on their site, use jobs_search for ey.com. KPMG: no job list, use jobs_search for kpmg.com. Breadfast: its job feed is dead, use jobs_search for breadfast.com.",
          "- IBM: see its row above if it says the list did not load."]
    write_atomic("out/latest.md", "\n".join(L) + "\n")
    R = ["# Recent new jobs, last %d runs (newest run last). Skip any job you already judged." % len(history), "",
         "| Run | Source | Title | Location | Posted | Requirements | Link |", "|---|---|---|---|---|---|---|"]
    for r in history:
        for j in r["new"]:
            R.append("| %s | %s | %s | %s | %s | %s | %s |" % (r["run"][5:16], j["src"], j["title"].replace("|", "/"), j["loc"].replace("|", "/")[:50], j["posted"] or j["posted_text"], (j.get("fit_draft", "") + " " + (j.get("req") or j["info"])).replace("|", "/")[:130], j["url"]))
    write_atomic("out/recent.md", "\n".join(R) + "\n")
    write_atomic("state/seen.json", json.dumps(seen, indent=0))  # last: if killed before this, jobs repeat instead of vanish
    print("%s took %d s" % (ai_line, time.monotonic() - STARTED), flush=True)
    print("done: %d new, %d dropped, %d problems, %d skipped" % (len(all_new), len(dropped), len(bad), len(skipped)), flush=True)
    if STOP_SIGNAL:
        os._exit(0)  # everything is saved; closing the browser could outlast the few seconds left
    browser.close()
    p.stop()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "normal")
