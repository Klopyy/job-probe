"""Draft fit grade for each new job, using ib00's rules (playbook v4). Claude confirms or corrects it.
Adds to each job: prio (1A, 1, 2, 3 or -), fit_draft (A, B, X or -), fit_why (short reason).
X = breaks a hard exclusion. - = not one of the target roles. A = eligible for A. B = listed, needs a look.
"""
import re

OK_LANGS = {"english", "arabic"}
P_PRODUCT = re.compile(r"\bproduct\b", re.I)
P_AI = re.compile(r"\bai\b|artificial intelligence|machine learning|\bml\b|\bllm\b|generative|genai|automation|data product", re.I)
P_ONE = re.compile(r"product (owner|manager|analyst|operations|specialist|associate|management|graduate|intern)|technical product|(associate|junior|jr\.?|assistant) product|product (owner|manager)", re.I)
P_TWO = re.compile(r"\berp\b|odoo|business analy|systems? analy|implementation (specialist|consultant|engineer|analyst)|functional (consultant|specialist|analyst|support)|\bbusiness systems\b", re.I)
P_THREE = re.compile(r"(junior|jr\.?|assistant|associate).*(project|program)|data analy|\bbi\b|business intelligence|graduate|trainee|intern\b|internship|analyst", re.I)


def prio(title):
    if P_PRODUCT.search(title) and (P_AI.search(title)):
        return "1A"
    if P_ONE.search(title) or P_PRODUCT.search(title):
        return "1"
    if P_TWO.search(title):
        return "2"
    if P_THREE.search(title):
        return "3"
    return "-"


LOC_OK = re.compile(r"egypt|\begy\b|cairo|giza|alexandria|sharm|remote|home[- ]based|anywhere|worldwide|emea|mena|middle east|africa|\bwfh\b", re.I)


def apply(j):
    p = prio(j.get("title", ""))
    j["prio"] = p
    loc = (j.get("loc") or "").strip()
    if p != "-" and loc and not LOC_OK.search(loc) and not LOC_OK.search(j.get("title", "")):
        j["fit_draft"], j["fit_why"] = "X", "location is %s (not Egypt or remote)" % loc[:30]
        return j
    if p == "-":
        j["fit_draft"], j["fit_why"] = "-", "not a target role"
        return j
    why = []
    ymin, yhi = j.get("yrs_min"), j.get("yrs_hi")
    if j.get("req_status") == "ok":
        if ymin is not None and ymin >= 3:
            j["fit_draft"], j["fit_why"] = "X", "needs %s+ years" % ymin
            return j
        bad = [l for l in (j.get("langs_req") or "").split(", ") if l and l.lower() not in OK_LANGS]
        if bad:
            j["fit_draft"], j["fit_why"] = "X", "requires " + ", ".join(bad)
            return j
        g = str(j.get("grad") or "")
        if g.isdigit() and int(g) >= 2027:
            j["fit_draft"], j["fit_why"] = "X", "graduation %s or later" % g
            return j
        if ymin is not None and yhi is not None and yhi >= 3:
            j["fit_draft"], j["fit_why"] = "B", "range %s-%s caps at B" % (ymin, yhi)
        elif ymin is not None or j.get("entry"):
            if p in ("1A", "1", "2"):
                j["fit_draft"], j["fit_why"] = "A", "years ok (%s), role priority %s" % (j.get("yrs") or "entry level", p)
            else:
                j["fit_draft"], j["fit_why"] = "B", "years ok, priority 3 role"
        else:
            j["fit_draft"], j["fit_why"] = "B", "no years stated in the posting"
    else:
        j["fit_draft"], j["fit_why"] = "B", "requirements not read, check the link"
    return j
