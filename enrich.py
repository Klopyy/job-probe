"""Reads the description of each NEW job and pulls out the requirements (years, languages, degree,
graduation year, a short excerpt). Runs on GitHub after the sources are read. Never applies anywhere.
Plain standard library plus bs4 and playwright (already installed by the workflow).
"""
import json
import re
import time

from bs4 import BeautifulSoup

MAX_PAGES = 90          # most jobs read per run
MAX_SECONDS = 1080      # stop reading after 18 minutes
LI_MAX = 60             # most LinkedIn jobs per run
GENERIC_URL = re.compile(r"^https?://[^/]+/?(careers|jobs|careers/all|en/careers)?/?$", re.I)

RELEVANT = re.compile(r"product|owner|business analy|\berp\b|odoo|implementation|functional|analyst|graduate|trainee|intern|"
                      r"associate|\bai\b|data|consult|specialist|program|project|operations|system|technical|support|engineer", re.I)
TOP = re.compile(r"product|owner|business analy|\berp\b|odoo|graduate|trainee|\bai\b", re.I)

LANGS = ["English", "Arabic", "German", "French", "Italian", "Spanish", "Turkish", "Dutch", "Portuguese", "Russian",
         "Chinese", "Mandarin", "Japanese", "Korean", "Polish", "Swedish", "Hindi", "Urdu", "Greek", "Hebrew"]
LANG_RE = re.compile(r"\b(" + "|".join(LANGS) + r")\b", re.I)
LANG_CTX = re.compile(r"fluen|proficien|native|speak|spoken|written|language|communicat|bilingual|command of|excellent|advanced|intermediate", re.I)

WALL = re.compile(r"sign in to (view|see)|join to view|authwall|log in to continue|enable javascript and cookies|access denied|"
                  r"are you a robot|verify you are human|just a moment", re.I)

YR_RANGE = re.compile(r"(\d{1,2})\s*(?:-|to|–|—)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I)
YR_PLUS = re.compile(r"(?:at least|minimum(?: of)?|min\.?|over|more than|up to)?\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)(?:['’]s?)?\s*(?:of\s+)?(?:\w+\s+){0,4}?(?:experience|exp\b|background|work)", re.I)
YR_PLAIN = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?)", re.I)
ENTRY = re.compile(r"fresh graduates?|fresh grads?|no experience (?:is )?(?:required|needed)|entry[- ]level (?:position|role|job)|recent graduates?|new grads?|0\s*-\s*1\s*years?", re.I)
DESC_START = re.compile(r"job description|about the role|about the job|role overview|the role|position overview|job summary|responsibilities|what you(?:'|’)?ll do", re.I)
DEGREE = re.compile(r"bachelor'?s?|b\.?sc\b|\bbs\b|master'?s?|m\.?sc\b|\bmba\b|diploma|university degree|college degree|degree in [a-z ,/&]{3,50}", re.I)
GRAD = re.compile(r"(?:class of|graduat\w*\s+(?:in|by|before|after|from|date)?\s*(?:of\s+)?|graduates? of)\s*(20\d\d)|(20\d\d)\s+(?:graduates?|grads?)", re.I)
HEAD = re.compile(r"(basic qualifications|minimum qualifications|preferred qualifications|requirements?|qualifications?|what you(?:'|’)?ll need|what we(?:'|’)?re looking for|who you are|about you|your profile|candidate profile|must have|skills and experience|required skills)\s*:?", re.I)


def clean(t):
    return re.sub(r"\s+", " ", (t or "").replace("\xa0", " ")).strip()


def extract(text):
    """Return dict(yrs, yrs_min, langs, deg, grad, entry, excerpt) from a description text."""
    t = clean(text)
    out = dict(yrs="", yrs_min=None, langs="", deg="", grad="", entry=False, excerpt="")
    if not t:
        return out
    found, lows = [], []
    for m in YR_RANGE.finditer(t):
        ctx = t[max(0, m.start() - 70): m.end() + 70].lower()
        if "experience" in ctx or "exp" in ctx or "background" in ctx:
            found.append("%s-%s yrs" % (m.group(1), m.group(2)))
            lows.append(int(m.group(1)))
    for m in YR_PLUS.finditer(t):
        n = int(m.group(1))
        s = "%d+ yrs" % n
        if n <= 25 and not any(f.startswith("%d-" % n) or f.endswith("-%d yrs" % n) for f in found):
            found.append(s)
            lows.append(n)
    if not found:
        for m in YR_PLAIN.finditer(t):
            ctx = t[max(0, m.start() - 60): m.end() + 60].lower()
            if "experience" in ctx and int(m.group(1)) <= 25:
                found.append("%s yrs" % m.group(1))
                lows.append(int(m.group(1)))
    found = list(dict.fromkeys(found))[:4]
    out["yrs"] = ", ".join(found)
    out["yrs_min"] = min(lows) if lows else None
    out["entry"] = bool(ENTRY.search(t))
    langs = []
    for m in LANG_RE.finditer(t):
        ctx = t[max(0, m.start() - 80): m.end() + 80]
        if LANG_CTX.search(ctx):
            langs.append(m.group(1).title())
    out["langs"] = ", ".join(dict.fromkeys(langs))
    degs = [clean(m.group(0)).lower() for m in DEGREE.finditer(t)]
    out["deg"] = "; ".join(dict.fromkeys(degs[:3]))[:90]
    g = GRAD.search(t)
    out["grad"] = (g.group(1) or g.group(2)) if g else ""
    # excerpt: text after the first requirements-style heading, else the middle of the description
    ex = ""
    for m in HEAD.finditer(t):
        seg = t[m.end(): m.end() + 420]
        if len(seg) > 80:
            ex = seg
            break
    if not ex and found:
        m = YR_RANGE.search(t) or YR_PLUS.search(t) or YR_PLAIN.search(t)
        if m:
            ex = t[max(0, m.start() - 140): m.end() + 200]
    if not ex:
        d = DESC_START.search(t)
        base = t[d.end():] if d and d.start() < len(t) * 0.6 else t
        ex = base[:320]
    out["excerpt"] = clean(ex)[:330]
    return out


def summary(e, status):
    if status != "ok":
        return "not read (%s)" % status
    bits = []
    bits.append("Yrs: %s" % (e["yrs"] or ("entry level" if e["entry"] else "not stated")))
    if e["langs"]:
        bits.append("Lang: %s" % e["langs"])
    if e.get("level"):
        bits.append("Level: %s" % e["level"])
    if e["deg"]:
        bits.append("Degree: %s" % e["deg"])
    if e["grad"]:
        bits.append("Grad: %s" % e["grad"])
    return " | ".join(bits)


def li_id(url):
    m = re.search(r"-(\d{8,})(?:\?|$|/)", url) or re.search(r"/view/(\d{8,})", url) or re.search(r"currentJobId=(\d{8,})", url)
    return m.group(1) if m else ""


def text_of_html(h):
    s = BeautifulSoup(h, "lxml")
    d = s.select_one(".show-more-less-html__markup, .description__text, [class*=jobDescription], [id*=jobDescription], [class*=job-description]")
    node = d or s.find("main") or s.body or s
    for x in node.find_all(["script", "style", "nav", "footer", "header"]):
        x.decompose()
    return clean(node.get_text(" "))


def fetch_linkedin(j, http_get):
    jid = li_id(j["url"])
    if not jid:
        return "", "no id"
    status, body = http_get("https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/" + jid)
    if status == 200 and len(body) > 500:
        t = text_of_html(body)
        if len(t) > 150 and not WALL.search(t[:300]):
            crit = [clean(x.get_text(" ")) for x in BeautifulSoup(body, "lxml").select(".description__job-criteria-text")]
            if crit:
                j["level"] = crit[0][:30]
            return t, "ok"
    return "", "linkedin %s" % status


def fetch_page(j, ctx):
    pg = ctx.new_page()
    try:
        pg.goto(j["url"], wait_until="domcontentloaded", timeout=30000)
        pg.wait_for_timeout(3500)
        html = pg.content()
        t = text_of_html(html)
        if len(t) < 200:
            try:
                t = clean(pg.inner_text("body"))
            except Exception:
                pass
        if WALL.search(t[:400]) and len(t) < 1500:
            return "", "login or bot wall"
        if len(t) < 200:
            return "", "empty page"
        return t[:30000], "ok"
    except Exception as e:
        return "", "error " + repr(e)[:50]
    finally:
        try:
            pg.close()
        except Exception:
            pass


def read_one(j, ctx, http_get):
    url = j.get("url", "")
    if not url.startswith("http"):
        return "", "no link"
    if "linkedin.com" in url:
        t, st = fetch_linkedin(j, http_get)
        if st == "ok":
            return t, st
        t2, st2 = fetch_page(j, ctx)
        return (t2, st2) if st2 == "ok" else ("", st + " / " + st2)
    if GENERIC_URL.match(url):
        return "", "generic careers link"
    return fetch_page(j, ctx)


def run(jobs, ctx, http_get):
    """Add j['req'] (short text), j['yrs'], j['yrs_min'], j['langs'], j['excerpt'], j['req_status'] to each job."""
    t0 = time.time()
    order = sorted(range(len(jobs)), key=lambda i: (0 if TOP.search(jobs[i]["title"]) else 1 if RELEVANT.search(jobs[i]["title"]) else 2, i))
    done, li_done = 0, 0
    sigs = set()
    for i in order:
        j = jobs[i]
        j.update(req="", yrs="", yrs_min=None, langs="", excerpt="", req_status="not tried")
        if done >= MAX_PAGES or time.time() - t0 > MAX_SECONDS:
            j["req_status"] = "skipped (run limit)"
            j["req"] = "not read (run limit)"
            continue
        if not RELEVANT.search(j["title"]):
            j["req_status"] = "skipped (title not relevant)"
            j["req"] = "not read (title not in the target areas)"
            continue
        is_li = "linkedin.com" in j.get("url", "")
        if is_li and li_done >= LI_MAX:
            j["req_status"] = "skipped (linkedin limit)"
            j["req"] = "not read (linkedin limit)"
            continue
        text, st = read_one(j, ctx, http_get)
        done += 1
        if is_li:
            li_done += 1
            time.sleep(1.2)
        if st == "ok":
            sig = text[:300]
            if sig in sigs:
                st, text = "same text as another job (list page), open the link", ""
            sigs.add(sig)
        e = extract(text) if st == "ok" else extract("")
        e["level"] = j.get("level", "")
        j.update(yrs=e["yrs"], yrs_min=e["yrs_min"], langs=e["langs"], excerpt=e["excerpt"], req_status=st,
                 deg=e["deg"], grad=e["grad"], entry=e["entry"], req=summary(e, st))
        print("enrich", j["src"], "|", j["title"][:40], "|", st, "|", j["req"][:90], flush=True)
    return jobs


def selftest(ctx, http_get):
    """Pick up to 14 jobs from the last runs (mixed sources) and write out/enrichtest.md."""
    try:
        hist = json.load(open("out/history.json"))
    except (OSError, ValueError):
        hist = []
    pool, seen_src = [], {}
    for r in reversed(hist):
        for j in r["new"]:
            if seen_src.get(j["src"], 0) >= 2:
                continue
            if not RELEVANT.search(j["title"]):
                continue
            seen_src[j["src"]] = seen_src.get(j["src"], 0) + 1
            pool.append(dict(j))
    pool = pool[:14]
    run(pool, ctx, http_get)
    L = ["# Requirement reading test", "", "| Source | Title | Status | Requirements | Excerpt |", "|---|---|---|---|---|"]
    for j in pool:
        L.append("| %s | %s | %s | %s | %s |" % (j["src"], j["title"].replace("|", "/")[:50], j["req_status"], j["req"].replace("|", "/"), j["excerpt"].replace("|", "/")[:160]))
    import os
    os.makedirs("out", exist_ok=True)
    open("out/enrichtest.md", "w").write("\n".join(L) + "\n")
