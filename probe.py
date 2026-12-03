"""One-off probe: shows how the job links and ids look on the four sources whose links open lists. Writes out/linkprobe.md."""
import os
import re

TARGETS = [
    ("e& Taleo", "https://etisalatmisr.taleo.net/careersection/ex/jobsearch.ftl?lang=en"),
    ("Noon", "https://joinnoon.com/jobs?page=1&search=&department=&country=eg&city=&employment_type=#open-positions"),
    ("Luciq", "https://www.luciq.ai/careers"),
    ("Accenture", "https://www.accenture.com/sa-en/careers/jobsearch?ct=Cairo"),
]


def run(ctx):
    os.makedirs("out", exist_ok=True)
    L = ["# Link probe", ""]
    for name, url in TARGETS:
        L += ["## " + name, ""]
        pg = ctx.new_page()
        try:
            pg.goto(url, wait_until="domcontentloaded", timeout=50000)
            pg.wait_for_timeout(7000)
            for _ in range(3):
                pg.mouse.wheel(0, 5000)
                pg.wait_for_timeout(1200)
            data = pg.evaluate("""() => {
                const out = {};
                out.anchors = [...document.querySelectorAll('a[href]')].map(a => (a.innerText || '').trim().slice(0, 60) + ' => ' + a.getAttribute('href').slice(0, 140)).filter(s => s.length > 12).slice(0, 400);
                out.frames = [...document.querySelectorAll('iframe')].map(f => f.src).slice(0, 10);
                out.scripts = [...document.querySelectorAll('script[src]')].map(f => f.src).filter(s => /greenhouse|ashby|lever|workable|smartrecruiters|breezy|recruitee|bamboo|teamtailor|personio/i.test(s)).slice(0, 10);
                const html = document.documentElement.outerHTML;
                out.boards = [...new Set((html.match(/https?:\\/\\/[a-z0-9.-]*(greenhouse|ashbyhq|lever\\.co|workable|smartrecruiters|breezy|recruitee|bamboohr|teamtailor|personio)[^"' <)]{0,80}/gi) || []))].slice(0, 12);
                const row = document.querySelector('[id^="requisitionListInterface.reqTitleLinkAction.row1"]');
                out.row = row ? (row.closest('tr') || row.parentElement).outerHTML.slice(0, 2500) : '';
                const r1 = document.querySelector('[id^="requisitionListInterface.reqTitleLinkAction.row1"]');
                const tr = r1 ? (r1.closest('tr') || r1.parentElement) : null;
                out.rowText = tr ? tr.innerText.replace(/\\s+/g, ' ').slice(0, 300) : '';
                out.rowIds = tr ? [...tr.querySelectorAll('[id]')].map(e => e.id.replace('requisitionListInterface.', '')).slice(0, 40) : [];
                out.rowOnclick = tr ? [...tr.querySelectorAll('[onclick]')].map(e => e.getAttribute('onclick').slice(0, 200)).slice(0, 4) : [];
                out.rowHrefs = tr ? [...tr.querySelectorAll('a')].map(a => a.id + ' => ' + (a.getAttribute('href') || '') + ' | ' + (a.getAttribute('onclick') || '').slice(0, 150)).slice(0, 6) : [];
                out.cardCols = [...document.querySelectorAll('.rad-job-cards__column a[href], .rad-job-card a[href], [class*=job-card] a[href]')].map(a => (a.innerText || '').trim().slice(0, 50) + ' => ' + a.getAttribute('href').slice(0, 160)).slice(0, 12);
                const nc = document.querySelector('div.job-card');
                out.noonLen = nc ? nc.innerText.length : 0;
                out.noonText = nc ? nc.innerText.replace(/\\s+/g, ' ').slice(0, 700) : '';
                out.noonAttrs = nc ? [...nc.attributes].map(a => a.name + '=' + a.value.slice(0, 40)).join('; ') : '';
                const card = document.querySelector('div.job-card, [class*=job-card], [class*=jobCard], [class*=job-item]');
                out.card = card ? card.outerHTML.slice(0, 1800) : '';
                return out;
            }""")
        except Exception as e:
            L += ["error: " + repr(e)[:200], ""]
            continue
        finally:
            try:
                pg.close()
            except Exception:
                pass
        jobish = [a for a in data["anchors"] if re.search(r"job|career|detail|position|apply|opening|req", a, re.I)]
        L += ["anchors total %d, job-looking %d" % (len(data["anchors"]), len(jobish)), ""]
        L += ["- " + a.replace("|", "/") for a in jobish[:18]]
        if data["frames"]:
            L += ["", "iframes: " + ", ".join(data["frames"])]
        if data["boards"]:
            L += ["", "job board links found in the page: " + ", ".join(data["boards"])]
        for k in ("rowText", "rowIds", "rowOnclick", "rowHrefs", "cardCols", "noonLen", "noonText", "noonAttrs"):
            if data.get(k):
                L += ["", "%s: %s" % (k, str(data[k]).replace("|", "/"))]
        if data["row"]:
            L += ["", "first Taleo row html:", "", "    " + re.sub(r"\s+", " ", data["row"])[:2300]]
        if data["card"]:
            L += ["", "first card html:", "", "    " + re.sub(r"\s+", " ", data["card"])[:1700]]
        L.append("")
    open("out/linkprobe.md", "w").write("\n".join(L) + "\n")
