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
                      r"\u0645\u0646\u062a\u062c|\bapm\b|associate|\bai\b|data|consult|specialist|program|project|operations|system|technical|support|engineer", re.I)
TOP = re.compile(r"\u0645\u0646\u062a\u062c|\bapm\b|product|owner|business analy|\berp\b|odoo|graduate|trainee|\bai\b", re.I)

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


PREF = re.compile(r"prefer|plus\b|advantage|desired|desirable|nice to have|bonus|ideally|an asset|not required|is a plus", re.I)


def pref_near(t, a, b, before=60, after=40):
    """True if the words around t[a:b] say preferred/plus, looking only inside the same sentence."""
    left = t[max(0, a - before): a].split(". ")[-1]
    right = t[b: b + after].split(". ")[0]
    return bool(PREF.search(left + " " + right))


def lang_pref(t, a, b):
    """Preferred/plus words that belong to THIS language mention (stop at the neighbouring language or the sentence end)."""
    right = re.split(r"\. |; |\n", t[b: b + 60])[0]
    nxt = LANG_RE.search(right)
    if nxt:
        right = right[: nxt.start()]
    left = re.split(r"\. |; |\n", t[max(0, a - 50): a])[-1]
    prev = list(LANG_RE.finditer(left))
    if prev:
        left = left[prev[-1].end():]
    return bool(PREF.search(left + " " + right))



# ---- smarter reading (added 2026-12-04): company-history years, Arabic postings ----
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
AR_WORDS = {"سنة": 1, "سنه": 1, "سنتين": 2, "سنتان": 2, "ثلاث": 3, "ثلاثة": 3, "اربع": 4, "أربع": 4, "أربعة": 4, "اربعة": 4,
            "خمس": 5, "خمسة": 5, "ست": 6, "ستة": 6, "سبع": 7, "سبعة": 7}
AR_YEARS = r"(?:سنوات|سنة|سنه|سنين|عام|أعوام|اعوام)"
AR_RANGE = re.compile(r"(\d{1,2})\s*(?:-|إلى|الى|الي|to|–)\s*(\d{1,2})\s*\+?\s*" + AR_YEARS)
AR_NUM = re.compile(r"(?:لا تقل عن|لاتقل عن|على الأقل|علي الاقل|على الاقل|أكثر من|اكثر من|حوالي|خبرة|خبره)?\s*(\d{1,2})\s*\+?\s*" + AR_YEARS)
AR_WORD = re.compile(r"(سنتين|سنتان|(?:ثلاث|ثلاثة|اربع|أربع|أربعة|اربعة|خمس|خمسة|ست|ستة|سبع|سبعة)\s*" + AR_YEARS + ")")
AR_EXP = re.compile(r"خبر[ةه]")
AR_ENTRY = re.compile(r"حديث[يى]? التخرج|حديثي التخرج|خريج جديد|خريجين جدد|بدون خبر[ةه]|لا يشترط (?:وجود )?خبر[ةه]|لا تشترط خبر[ةه]|دون خبر[ةه]|لا تتطلب خبر[ةه]")
AR_PREF = re.compile(r"يفضل|مفضل|ميزة|أفضلية|افضلية|إضافي|اضافي|يعتبر ميزة")
LANG_AR = {"الفرنسية": "French", "الفرنسيه": "French", "الألمانية": "German", "الالمانية": "German", "الإيطالية": "Italian", "الايطالية": "Italian",
           "الإسبانية": "Spanish", "الاسبانية": "Spanish", "التركية": "Turkish", "الروسية": "Russian", "الصينية": "Chinese",
           "الإنجليزية": "English", "الانجليزية": "English", "الإنجليزيه": "English", "الانجليزيه": "English", "العربية": "Arabic"}
LANG_AR_RE = re.compile(r"(?:اللغة|لغة|اللغات)\s*(?:ال)?(?:[؀-ۿ]+\s*(?:و|،|,)\s*)?(" + "|".join(LANG_AR) + ")")

COMPANY_SUBJ = re.compile(r"\b(we|we've|we have|our|ours|us|the company|the group|the firm|founded|established|since (?:19|20)\d\d|history|heritage|legacy|"
                          r"years in (?:the )?(?:market|business|industry|region)|years of (?:excellence|success|history|innovation|growth)|"
                          r"market leader|leading|global leader|worldwide|offices in|employees|clients|customers|countries)\b", re.I)
CAND_SUBJ = re.compile(r"\b(you|your|candidate|candidates|applicant|applicants|required|requirement|requirements|must|should|looking for|ideal|"
                       r"minimum|preferred|qualif\w*|to be considered)\b", re.I)


def sentence_at(t, a, b):
    """The sentence (or bullet) around t[a:b]."""
    s0 = max(t.rfind(". ", 0, a), t.rfind("; ", 0, a), t.rfind(" • ", 0, a), t.rfind(" - ", 0, a))
    e = [x for x in (t.find(". ", b), t.find("; ", b), t.find(" • ", b)) if x != -1]
    return t[(s0 + 1 if s0 != -1 else max(0, a - 160)): (min(e) if e else min(len(t), b + 160))]


def company_claim(t, a, b):
    """True when the years belong to the company ('25 years in the market'), not to the candidate."""
    sent = sentence_at(t, a, b)
    seg = t[max(0, a - 40): b + 40].lower()
    if re.search(r"years in (?:the )?(?:market|business|industry|region|field)\b", seg) and not re.search(r"experience (?:of|in)|of experience", seg):
        return True
    if COMPANY_SUBJ.search(sent) and not CAND_SUBJ.search(sent):
        return True
    return False


def ar_ctx(t, a, b):
    """The sentence around t[a:b], split on full stops, newlines and question or exclamation marks."""
    left = re.split(r"[.؟!\n]", t[max(0, a - 60): a])[-1]
    right = re.split(r"[.؟!\n]", t[b: b + 60])[0]
    return left + t[a:b] + right


def arabic_items(t):
    """(lo, hi, pref, label) for Arabic year phrases that sit near the word experience."""
    items = []
    tn = t.translate(AR_DIGITS)
    spans = []
    for m in AR_RANGE.finditer(tn):
        ctx = ar_ctx(tn, m.start(), m.end())
        if AR_EXP.search(ctx):
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo <= hi <= 30:
                items.append((lo, hi, bool(AR_PREF.search(ctx)), "%d-%d yrs" % (lo, hi)))
                spans.append((m.start(), m.end()))
    for m in AR_NUM.finditer(tn):
        if any(a - 3 <= m.start() <= b for a, b in spans):
            continue
        ctx = ar_ctx(tn, m.start(), m.end())
        n = int(m.group(1))
        if AR_EXP.search(ctx) and n <= 25:
            items.append((n, n, bool(AR_PREF.search(ctx)), "%d+ yrs" % n))
    for m in AR_WORD.finditer(tn):
        ctx = ar_ctx(tn, m.start(), m.end())
        if AR_EXP.search(ctx):
            w = re.split(r"\s+", m.group(1))[0]
            n = AR_WORDS.get(w)
            if n:
                items.append((n, n, bool(AR_PREF.search(ctx)), "%d+ yrs" % n))
    return items


def arabic_langs(t):
    """Languages named in Arabic ('إجادة اللغة الفرنسية'): list of (name, preferred)."""
    out = []
    for m in LANG_AR_RE.finditer(t):
        name = LANG_AR[m.group(1)]
        ctx = ar_ctx(t, m.start(), m.end())
        out.append((name, bool(AR_PREF.search(ctx))))
    return out


def extract(text):
    """Return dict(yrs, yrs_min, yrs_hi, langs, langs_req, deg, grad, entry, excerpt) from a description text."""
    t = clean(text)
    out = dict(yrs="", yrs_min=None, yrs_hi=None, langs="", langs_req="", deg="", grad="", entry=False, excerpt="")
    if not t:
        return out
    items, spans = [], []   # (lo, hi, pref, label)
    for m in YR_RANGE.finditer(t):
        ctx = t[max(0, m.start() - 70): m.end() + 70].lower()
        if "experience" in ctx or "exp" in ctx or "background" in ctx:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo <= hi <= 30 and not company_claim(t, m.start(), m.end()):
                pref = pref_near(t, m.start(), m.end())
                items.append((lo, hi, pref, "%d-%d yrs" % (lo, hi)))
                spans.append((m.start(), m.end()))
    for m in YR_PLUS.finditer(t):
        n = int(m.group(1))
        if n > 25 or any(a - 5 <= m.start() <= b or a <= m.end() <= b for a, b in spans) or company_claim(t, m.start(), m.end()):
            continue
        pref = pref_near(t, m.start(), m.end())
        items.append((n, n, pref, "%d+ yrs" % n))
    if not items:
        for m in YR_PLAIN.finditer(t):
            ctx = t[max(0, m.start() - 60): m.end() + 60].lower()
            if "experience" in ctx and int(m.group(1)) <= 25 and not company_claim(t, m.start(), m.end()):
                pref = bool(PREF.search(ctx))
                items.append((int(m.group(1)), int(m.group(1)), pref, "%s yrs" % m.group(1)))
    items += arabic_items(t)
    seen_l, labels = set(), []
    for lo, hi, pref, lab in items:
        lab2 = lab + (" (preferred)" if pref else "")
        if lab2 not in seen_l:
            seen_l.add(lab2)
            labels.append(lab2)
    out["yrs"] = ", ".join(labels[:4])
    req = [it for it in items if not it[2]]
    if req:
        low = min(req, key=lambda it: it[0])
        out["yrs_min"], out["yrs_hi"] = low[0], low[1]
    out["entry"] = bool(ENTRY.search(t) or AR_ENTRY.search(t))
    langs, langs_req = [], []
    for m in LANG_RE.finditer(t):
        ctx = t[max(0, m.start() - 80): m.end() + 80]
        if LANG_CTX.search(ctx):
            name = m.group(1).title()
            pref = lang_pref(t, m.start(), m.end())
            langs.append(name + (" (preferred)" if pref else ""))
            if not pref:
                langs_req.append(name)
    for name, pref in arabic_langs(t):
        langs.append(name + (" (preferred)" if pref else ""))
        if not pref:
            langs_req.append(name)
    out["langs"] = ", ".join(dict.fromkeys(langs))
    out["langs_req"] = ", ".join(dict.fromkeys(langs_req))
    degs = [clean(m.group(0)).lower() for m in DEGREE.finditer(t)]
    out["deg"] = "; ".join(dict.fromkeys(degs[:3]))[:90]
    g = GRAD.search(t)
    out["grad"] = (g.group(1) or g.group(2)) if g else ""
    ex = ""
    for m in HEAD.finditer(t):
        seg = t[m.end(): m.end() + 420]
        if len(seg) > 80:
            ex = seg
            break
    if not ex and items:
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


def html_text(h):
    return clean(BeautifulSoup(h or "", "lxml").get_text(" "))


def jget(http_get, url):
    st, body = http_get(url)
    if st != 200:
        return None, st
    try:
        return json.loads(body), st
    except ValueError:
        return None, "not json"


def pick_text(d, keys):
    """Join the text of the listed keys (HTML allowed) found anywhere at the top level of dict d."""
    parts = []
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(html_text(v))
    return clean(" ".join(parts))


def fetch_oracle(j, http_get):
    m = re.match(r"(https://[^/]+)/hcmUI/CandidateExperience/en/sites/([^/]+)/job/(\d+)", j["url"])
    if not m:
        return "", "no oracle id"
    base, site, jid = m.groups()
    url = "%s/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=%%22%s%%22,siteNumber=%s" % (base, jid, site)
    d, st = jget(http_get, url)
    if not d:
        return "", "oracle api %s" % st
    item = (d.get("items") or [d])[0]
    t = pick_text(item, ["ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr", "ShortDescriptionStr"])
    return (t, "ok") if len(t) > 150 else ("", "oracle api empty")


def fetch_workday(j, http_get):
    m = re.match(r"https://([^./]+)\.wd\d+\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/([^?#]+)", j["url"])
    if not m:
        return "", "no workday path"
    tenant, site, path = m.groups()
    host = re.match(r"(https://[^/]+)", j["url"]).group(1)
    d, st = jget(http_get, "%s/wday/cxs/%s/%s/job/%s" % (host, tenant, site, path))
    if not d:
        return "", "workday api %s" % st
    t = html_text((d.get("jobPostingInfo") or {}).get("jobDescription"))
    return (t, "ok") if len(t) > 150 else ("", "workday api empty")


def fetch_workday_page(j, ctx):
    """Open the posting in the real browser and take the job data the page itself loads (works when the plain request is rate limited)."""
    m = re.match(r"(https://([^./]+)\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/([^?#]+)", j["url"])
    if not m:
        return "", "no workday path"
    host, tenant, site, path = m.groups()
    pg = ctx.new_page()
    box = {}

    def on_resp(r):
        try:
            if "/wday/cxs/" in r.url and "/job/" in r.url and r.status == 200 and "d" not in box:
                box["d"] = r.json()
        except Exception:
            pass
    pg.on("response", on_resp)
    try:
        pg.goto(j["url"], wait_until="domcontentloaded", timeout=40000)
        for _ in range(12):
            if "d" in box:
                break
            pg.wait_for_timeout(1000)
        if "d" not in box:
            try:
                box["d"] = pg.evaluate("u => fetch(u, {headers: {'Accept': 'application/json'}}).then(r => r.ok ? r.json() : null)",
                                       "%s/wday/cxs/%s/%s/job/%s" % (host, tenant, site, path))
            except Exception:
                pass
        d = box.get("d")
        t = html_text(((d or {}).get("jobPostingInfo") or {}).get("jobDescription"))
        return (t, "ok") if len(t) > 150 else ("", "workday browser read empty")
    except Exception as e:
        return "", "workday browser error " + repr(e)[:40]
    finally:
        try:
            pg.close()
        except Exception:
            pass


GH_BOARDS = {"Canonical": "canonical", "Careem": "careem"}


def fetch_greenhouse(j, http_get):
    board = GH_BOARDS.get(j["src"])
    if not board:
        return "", "no board"
    d, st = jget(http_get, "https://boards-api.greenhouse.io/v1/boards/%s/jobs/%s" % (board, j["key"]))
    if not d:
        return "", "greenhouse api %s" % st
    t = html_text(d.get("content"))
    return (t, "ok") if len(t) > 150 else ("", "greenhouse api empty")


def fetch_smart(j, http_get):
    m = re.match(r"https://jobs\.smartrecruiters\.com/([^/]+)/(\d+)", j["url"])
    if not m:
        return "", "no smartrecruiters id"
    d, st = jget(http_get, "https://api.smartrecruiters.com/v1/companies/%s/postings/%s" % m.groups())
    if not d:
        return "", "smartrecruiters api %s" % st
    secs = ((d.get("jobAd") or {}).get("sections") or {})
    t = clean(" ".join(html_text((v or {}).get("text")) for v in secs.values()))
    return (t, "ok") if len(t) > 150 else ("", "smartrecruiters api empty")


def fetch_api(j, http_get):
    """Returns (text, status) when the source has a data feed, or None when it has none."""
    src, url = j["src"], j.get("url", "")
    if j.get("desc"):
        t = clean(html_text(j["desc"]))
        if len(t) > 150:
            return t, "ok"
    if "/hcmUI/CandidateExperience/" in url:
        return fetch_oracle(j, http_get)
    if ".myworkdayjobs.com/" in url:
        return fetch_workday(j, http_get)
    if src in GH_BOARDS:
        return fetch_greenhouse(j, http_get)
    if "jobs.smartrecruiters.com" in url:
        return fetch_smart(j, http_get)
    return None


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
        if len(t) < 1500:  # some sites (Taleo) show the posting inside a frame
            for fr in pg.frames[1:]:
                try:
                    ft = clean(fr.inner_text("body"))
                    if len(ft) > len(t) * 0.3:
                        t = (t + " " + ft)[:30000]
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


def fetch_noon(j, ctx):
    """Noon cards carry only title/team/location; the description opens when the card is clicked. Click it and keep the new text."""
    m = re.search(r"#job-(\w+)", j.get("url", ""))
    if not m:
        return "", "no job id"
    jid = m.group(1)
    pg = ctx.new_page()
    try:
        for n in (1, 2, 3):
            pg.goto("https://joinnoon.com/jobs?page=%d&search=&department=&country=eg&city=&employment_type=" % n, wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(3500)
            card = pg.query_selector('div.job-card[data-job-id="%s"]' % jid)
            if not card:
                continue
            before = pg.inner_text("body")
            card.scroll_into_view_if_needed()
            card.click()
            pg.wait_for_timeout(3000)
            after = pg.inner_text("body")
            seen = set(l.strip() for l in before.split("\n"))
            new = [l.strip() for l in after.split("\n") if l.strip() and l.strip() not in seen]
            t = clean(" ".join(new))
            if len(t) < 200:
                for sel in ("[role=dialog]", ".modal", ".job-details", ".job-description", "[class*=detail]", "[class*=drawer]"):
                    el = pg.query_selector(sel)
                    if el:
                        t2 = clean(el.inner_text())
                        if len(t2) > len(t):
                            t = t2
            if len(t) < 200:
                return "", "noon click opened no description"
            return t[:30000], "ok"
        return "", "noon card not found on pages 1-3"
    except Exception as e:
        return "", "error " + repr(e)[:50]
    finally:
        try:
            pg.close()
        except Exception:
            pass


LIST_PAGE = re.compile(r"jobsearch\.ftl|/careersection/(?!.*jobdetail)", re.I)


def read_one(j, ctx, http_get):
    url = j.get("url", "")
    if not url.startswith("http"):
        return "", "no link", ""
    if "linkedin.com" in url:
        t, st = fetch_linkedin(j, http_get)
        if st == "ok":
            return t, st, "linkedin guest page"
        t2, st2 = fetch_page(j, ctx)
        return (t2, st2, "page") if st2 == "ok" else ("", st + " / " + st2, "")
    if j.get("desc") and len(clean(html_text(j["desc"]))) > 350:
        return clean(html_text(j["desc"])), "ok", "list feed"
    if "joinnoon.com/jobs#job-" in url:
        t, st = fetch_noon(j, ctx)
        return (t, st, "noon card click") if st == "ok" else ("", st, "")
    if LIST_PAGE.search(url) or GENERIC_URL.match(url) or url.rstrip("/").endswith("joinnoon.com/jobs"):
        return "", "link opens a list, not the posting", ""
    api = fetch_api(j, http_get)
    if api and api[1] == "ok":
        return api[0], "ok", "api"
    if ".myworkdayjobs.com/" in url:
        t, st = fetch_workday_page(j, ctx)
        if st == "ok":
            return t, st, "workday data via browser"
        return "", "workday posting not readable (%s / %s)" % (api[1] if api else "no path", st), ""
    t, st = fetch_page(j, ctx)
    if st == "ok":
        return t, st, "page" + (" (feed failed: %s)" % api[1] if api else "")
    return "", ((api[1] + " / ") if api else "") + st, ""


def run(jobs, ctx, http_get):
    """Add j['req'] (short text), j['yrs'], j['yrs_min'], j['langs'], j['excerpt'], j['req_status'] to each job."""
    t0 = time.time()
    order = sorted(range(len(jobs)), key=lambda i: (0 if TOP.search(jobs[i]["title"]) else 1 if RELEVANT.search(jobs[i]["title"]) else 2, i))
    done, li_done = 0, 0
    sigs = {}
    for i in order:
        j = jobs[i]
        j.update(req="", yrs="", yrs_min=None, yrs_hi=None, langs="", langs_req="", excerpt="", req_status="not tried", req_via="")
        if done >= MAX_PAGES or time.time() - t0 > MAX_SECONDS:
            j["req_status"] = "skipped (run limit)"
            j["req"] = "not read (run limit)"
            j.pop("desc", None)
            continue
        if not RELEVANT.search(j["title"]) and not j.get("_live"):
            j["req_status"] = "skipped (title not relevant)"
            j["req"] = "not read (title not in the target areas)"
            j.pop("desc", None)
            continue
        is_li = "linkedin.com" in j.get("url", "")
        if is_li and li_done >= LI_MAX:
            j["req_status"] = "skipped (linkedin limit)"
            j["req"] = "not read (linkedin limit)"
            j.pop("desc", None)
            continue
        text, st, how = read_one(j, ctx, http_get)
        done += 1
        if is_li:
            li_done += 1
            time.sleep(1.2)
        if st == "ok" and how.startswith("page"):
            sig = hash(text)
            if sig in sigs:
                st, text = "same page text as another job (a list or shell), open the link", ""
                first = sigs[sig]
                if first is not None:
                    first.update(req="not read (same page text as another job, a list or shell)", req_status=st, yrs="", yrs_min=None, yrs_hi=None,
                                 langs="", langs_req="", deg="", grad="", entry=False, excerpt="")
                    sigs[sig] = None
            else:
                sigs[sig] = j
        e = extract(text) if st == "ok" else extract("")
        e["level"] = j.get("level", "")
        j.update(yrs=e["yrs"], yrs_min=e["yrs_min"], yrs_hi=e["yrs_hi"], langs=e["langs"], langs_req=e["langs_req"], excerpt=e["excerpt"],
                 req_status=st, req_via=how, deg=e["deg"], grad=e["grad"], entry=e["entry"], req=summary(e, st))
        j.pop("desc", None)
        print("enrich", j["src"], "|", j["title"][:40], "|", st, "|", j["req"][:90], flush=True)
    return jobs


LIVE_NOTES = []


def selftest(ctx, http_get, live=None):
    """Read up to 2 jobs per source from the last runs, grade them, and write out/enrichtest.md (also probes two list feeds)."""
    import os
    import grade
    try:
        hist = json.load(open("out/history.json"))
    except (OSError, ValueError):
        hist = []
    pool, seen_src = [], {}
    for r in reversed(hist):
        for j in r["new"]:
            if seen_src.get(j["src"], 0) >= 2 or not RELEVANT.search(j["title"]):
                continue
            seen_src[j["src"]] = seen_src.get(j["src"], 0) + 1
            pool.append(dict(j))
    pool = pool[:40]
    if live:
        try:
            for name, jobs in live():
                for j in [x for x in jobs if RELEVANT.search(x["title"])][:2] or jobs[:2]:
                    j = dict(j)
                    j["_live"] = 1
                    pool.append(j)
        except Exception as e:
            print("live sample failed", repr(e)[:100], flush=True)
    run(pool, ctx, http_get)
    for j in pool:
        grade.apply(j)
    L = ["# Requirement reading test", "", "| Source | Title | Via | Status | Draft fit | Requirements |", "|---|---|---|---|---|---|"]
    for j in pool:
        L.append("| %s | %s | %s | %s | %s | %s |" % (j["src"] + (" (live)" if j.get("_live") else ""), (j["title"].replace("|", "/")[:45] + ((" [" + j["url"][-42:] + "]") if j.get("_live") else "")), j.get("req_via", ""), j["req_status"][:40],
                                                  (j.get("fit_draft", "") + " " + j.get("fit_why", "")).replace("|", "/")[:70], j["req"].replace("|", "/")[:150]))
    L += ["", "## Live source samples", ""] + ["- " + x.replace("|", "/") for x in LIVE_NOTES]
    L += ["", "## Feed probes (which fields the list feeds carry)", ""]
    for name, url in (("Capgemini", "https://www.capgemini.com/wp-json/macs/v1/jobs?country_code=eg-en&page=1&size=3"),
                      ("Amazon", "https://www.amazon.jobs/en/search.json?normalized_country_code[]=EGY&sort=recent&result_limit=3&offset=0")):
        st, body = http_get(url)
        try:
            m = re.search(r"<pre[^>]*>(.*?)</pre>", body, re.S)
            d = json.loads(m.group(1)) if m else json.loads(body)
            rows = d.get("data") or d.get("jobs") or []
            first = rows[0] if rows else {}
            L.append("- %s: status %s, fields with text longer than 200 chars: %s" % (name, st, ", ".join("%s=%d" % (k, len(v)) for k, v in first.items() if isinstance(v, str) and len(v) > 200) or "none"))
            L.append("- %s: all field names: %s" % (name, ", ".join(first.keys())))
        except Exception as e:
            L.append("- %s: status %s, could not read (%s)" % (name, st, repr(e)[:80]))
    L += ["", "## e& direct probes", ""]
    for u in ("https://etisalatmisr.taleo.net/careersection/ex/jobdetail.ftl?job=260860&lang=en", "https://etisalatmisr.taleo.net/careersection/ex/jobsearch.ftl?lang=en"):
        pg = ctx.new_page()
        try:
            pg.goto(u, wait_until="domcontentloaded", timeout=45000)
            pg.wait_for_timeout(6000)
            body = clean(pg.inner_text("body"))
            frames = [f.url[:90] for f in pg.frames]
            L.append("- %s: text %d chars, rows in html %d, frames %s | start: %s" % (u[-45:], len(body), pg.content().count("reqTitleLinkAction"), frames[:3], body[:900].replace("|", "/")))
            if "jobdetail" in u:
                ee = extract(body)
                L.append("  requirements read: " + summary(ee, "ok")[:200].replace("|", "/"))
        except Exception as ex:
            L.append("- %s: error %s" % (u[-45:], repr(ex)[:90]))
        finally:
            try:
                pg.close()
            except Exception:
                pass
    os.makedirs("out", exist_ok=True)
    open("out/enrichtest.md", "w").write("\n".join(L) + "\n")
