"""Draft fit grade for each new job, using ib00's rules (playbook v4). Claude confirms or corrects it.
Adds to each job: prio (1A, 1, 2, 3 or -), fit_draft (A, B, X or -), fit_why (short reason).
X = breaks a hard exclusion. - = not one of the target roles. A = eligible for A. B = listed, needs a look.
"""
import json
import os
import re

OK_LANGS = {"english", "arabic"}
P_PRODUCT = re.compile(r"\bproduct\b", re.I)
P_AI = re.compile(r"\bai\b|artificial intelligence|machine learning|\bml\b|\bllm\b|generative|genai|automation|data product|\u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064a", re.I)
P_ONE = re.compile(r"product (owner|manager|analyst|operations|specialist|associate|management|graduate|intern)|technical product|(associate|junior|jr\.?|assistant) product|product (owner|manager)", re.I)
P_TWO = re.compile(r"\berp\b|odoo|business analy|systems? analy|implementation (specialist|consultant|engineer|analyst)|functional (consultant|specialist|analyst|support)|\bbusiness systems\b|dynamics 365|\bd365\b|netsuite|techno[- ]functional|sap (functional|consultant|analyst|fico|fi/co|mm|sd|hcm)|oracle (fusion|cloud|erp) (functional|analyst|consultant)", re.I)
P_THREE = re.compile(r"(junior|jr\.?|assistant|associate).*(project|program)|data analy|\bbi\b|business intelligence|graduate|trainee|intern\b|internship|analyst|solutions? (analyst|consultant)|customer success|business operations|\bbiz ?ops\b|strategy (and|&) operations|product support|technical account|digital transformation|process (analyst|improvement)|crm (analyst|specialist)|salesforce (admin|analyst|business)|power platform|low[- ]code|\brpa\b", re.I)

# Product family: product manager / owner / analyst / operations and the like, APM, and the Arabic titles. Always priority 1.
_ROLE = r"(manager|management|owner|ownership|analyst|operations|ops|specialist|associate|intern|internship|trainee|coordinator|executive|officer|lead|strategist|graduate)"
P_FAMILY = re.compile(
    r"\bproducts?[\s\-]+" + _ROLE + r"\b"
    r"|\b(head|director|vp|chief) of products?\b"
    r"|\b(manager|owner|analyst|associate|intern|trainee|specialist)\s*[,\-:(\u2013|]\s*(\w+\s+)?products?\b(?!\s+(engineer|design|market))"
    r"|\b(technical|digital|ai|associate|junior|jr\.?|assistant) products?\b(?!\s+(engineer|design|market|develop|support|sales))"
    r"|(?-i:\bAPM\b)(?!\s*(engineer|consultant|monitoring|developer|terminals|specialist))"
    "|(\u0645\u062f\u064a\u0631[\u0629]?|\u0645\u0633[\u0624\u0626\u0648]+\u0648?\u0644|\u0645\u0627\u0644\u0643|\u0645\u062d\u0644\u0644|[\u0623\u0627]\u062e\u0635\u0627\u0626\u064a|\u0645\u0646\u0633\u0642|[\u0625\u0627]\u062f\u0627\u0631\u0629|\u0645\u062a\u062f\u0631\u0628)\\s+(\u0627\u0644)?\u0645\u0646\u062a\u062c",
    re.I)


def is_product_family(title):
    return bool(P_FAMILY.search(title or ""))


def prio(title):
    product = P_PRODUCT.search(title) or is_product_family(title)
    if product and P_AI.search(title):
        return "1A"
    if product or P_ONE.search(title):
        return "1"
    if P_TWO.search(title):
        return "2"
    if P_THREE.search(title):
        return "3"
    return "-"


# Employers ib00 says are fully remote and hire in the Middle East for most roles (2026-12-04): the location never rules a role out.
REMOTE_EMPLOYERS = ("canonical", "buckhill")

LOC_OK = re.compile(r"egypt|\begy\b|cairo|giza|alexandria|sharm|remote|home[- ]based|anywhere|worldwide|emea|mena|middle east|africa|\bwfh\b", re.I)


def load_rules():
    try:
        return json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules.json")))
    except (OSError, ValueError):
        return {}


RULES = load_rules()


def learned(j):
    """Rules from ib00's earlier decisions (rules.json). Returns (grade, reason) or None."""
    title = (j.get("title") or "").lower()
    src = (j.get("src") or "").lower()
    blob = " ".join([src, title, (j.get("info") or "").lower(), (j.get("company") or "").lower()])
    for r in RULES.get("excluded_employers", []):
        if r["match"].lower() in blob:
            return "X", r["reason"]
    for r in RULES.get("handled_roles", []):
        if r["src"].lower() in src and r["title"].lower() in title:
            return "X", r["reason"]
    for r in RULES.get("reject_titles", []):
        if re.search(r["pattern"], title, re.I):
            return r.get("grade", "X"), r["reason"]
    for r in RULES.get("lessons", []):
        if re.search(r["pattern"], title, re.I) and (not r.get("src") or r["src"].lower() in src):
            return r.get("grade", "B"), r["reason"]
    return None


def apply(j):
    p = prio(j.get("title", ""))
    j["prio"] = p
    hit = learned(j)
    if hit and (hit[0] == "X" or p != "-"):
        if hit[0] == "X":
            j["fit_draft"], j["fit_why"] = "X", hit[1]
            return j
        j["rule_cap"] = hit
    loc = (j.get("loc") or "").strip()
    remote_ok = any(x in (j.get("src") or "").lower() for x in REMOTE_EMPLOYERS)
    if p != "-" and loc and not remote_ok and not LOC_OK.search(loc) and not LOC_OK.search(j.get("title", "")):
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
    cap = j.pop("rule_cap", None)
    if cap and j["fit_draft"] == "A":
        j["fit_draft"], j["fit_why"] = "B", "capped at B: " + cap[1]
    return j
