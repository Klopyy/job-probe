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
        if data["row"]:
            L += ["", "first Taleo row html:", "", "    " + re.sub(r"\s+", " ", data["row"])[:2300]]
        if data["card"]:
            L += ["", "first card html:", "", "    " + re.sub(r"\s+", " ", data["card"])[:1700]]
        L.append("")
    open("out/linkprobe.md", "w").write("\n".join(L) + "\n")
