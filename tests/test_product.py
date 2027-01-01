"""Run: python -m unittest discover -s tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import grade
import scan

FAMILY = ["Product Manager", "Associate Product Manager", "Junior Product Manager", "APM", "APM Program 2026", "Product Owner",
          "Technical Product Owner", "Product Analyst", "Product Operations Specialist", "AI Product Manager", "Product Intern",
          "Product Management Trainee", "Digital Product Owner", "Products Manager", "Head of Product", "Manager, Product",
          "Associate - Product Management", "مدير منتج", "مديرة المنتج", "مدير المنتجات", "مسؤول منتج", "مسئول المنتجات",
          "مالك المنتج", "محلل منتجات", "أخصائي منتج", "اخصائي المنتجات", "إدارة المنتجات", "متدرب منتج"]
NOT_FAMILY = ["Production Engineer", "APM Engineer", "Apm Consultant", "APM Terminals Planner", "Business Analyst",
              "Account Manager", "Product Designer", "مدير مبيعات", "مشرف انتاج"]


class Priority(unittest.TestCase):
    def test_family_titles_are_priority_one(self):
        for t in FAMILY:
            with self.subTest(t):
                self.assertTrue(grade.is_product_family(t))
                self.assertIn(grade.prio(t), ("1", "1A"))

    def test_other_titles_are_not_product_family(self):
        for t in NOT_FAMILY:
            with self.subTest(t):
                self.assertFalse(grade.is_product_family(t))

    def test_other_priorities_unchanged(self):
        self.assertEqual(grade.prio("Business Analyst"), "2")
        self.assertEqual(grade.prio("Customer Success Executive"), "3")
        self.assertEqual(grade.prio("Accountant"), "-")
        self.assertEqual(grade.prio("AI Product Manager"), "1A")
        self.assertEqual(grade.prio("Production Engineer"), "-")

    def test_arabic_title_grades_like_english(self):
        j = grade.apply(dict(src="LinkedIn", title="مدير منتج", loc="Company | Cairo, Egypt"))
        self.assertEqual(j["prio"], "1")
        self.assertNotIn(j["fit_draft"], ("-", "X"))


class Filters(unittest.TestCase):
    def rows(self, *titles, place="Worldwide"):
        return [(t, t, "Co", place, "2026-12-26", "https://x/" + str(i), "", "") for i, t in enumerate(titles)]

    def test_junior_filter_never_drops_a_product_title(self):
        kept = [j["title"] for j in scan.keep_remote("R", self.rows("Product Manager", "APM", "مدير منتج", "Operations Manager"))]
        self.assertEqual(kept, ["Product Manager", "APM", "مدير منتج"])

    def test_left_out_product_job_reaches_the_radar(self):
        scan.LEFT_OUT.clear()
        scan.keep_remote("R", self.rows("Product Owner", place="USA only"))
        rows = scan.radar_rows([], set(), {})
        self.assertEqual(rows[0]["title"], "Product Owner")
        self.assertIn("left out", rows[0]["state"])
        scan.LEFT_OUT.clear()

    def test_radar_states(self):
        scan.LEFT_OUT.clear()
        mk = lambda k, t: scan.job("LinkedIn", k, t, "C | Cairo", "2026-12-26", "https://x/" + k)
        read = [mk("1", "Product Manager"), mk("2", "Product Owner"), mk("3", "Senior Product Manager"), mk("4", "Accountant")]
        rows = scan.radar_rows(read, {("LinkedIn", "1")}, {})
        self.assertEqual({r["title"]: r["state"].split(":")[0] for r in rows},
                         {"Product Manager": "new", "Product Owner": "seen before", "Senior Product Manager": "left out"})


class Paging(unittest.TestCase):
    def pages_read(self, location, known):
        calls = []

        def fake_get(url):
            calls.append(url)
            return 200, "base-search-card %d" % int(url.rsplit("=", 1)[1])

        def fake_parse(body, **k):
            start = int(body.split()[1])
            return [dict(key=str(n)) for n in range(start, start + 10)], ""

        old = scan.http_get, scan.p_linkedin, scan.time.sleep
        scan.http_get, scan.p_linkedin, scan.time.sleep = fake_get, fake_parse, lambda s: None
        scan.LI_SEEN.clear()
        scan.LI_SEEN.update(str(n) for n in known)
        try:
            scan.li_guest("https://www.linkedin.com/jobs/search?keywords=x&location=%s&f_TPR=r604800" % location, {}, 100, 1e12)
        finally:
            scan.http_get, scan.p_linkedin, scan.time.sleep = old
            scan.LI_SEEN.clear()
        return len(calls)

    def test_new_jobs_are_read_to_the_limit(self):
        self.assertEqual(self.pages_read("Egypt", []), 10)

    def test_known_jobs_end_a_list_early(self):
        self.assertEqual(self.pages_read("Egypt", range(100)), 2)
        self.assertEqual(self.pages_read("Cairo%2C%20Egypt", range(100)), 1)


class OpenToEgypt(unittest.TestCase):
    def test_open(self):
        for place in ("", "Remote", "Worldwide", "Anywhere in the World", "Remote, EMEA", "Home based - EMEA", "MENA", "Middle East", "Africa",
                      "Cairo, Egypt", "Europe, Middle East", "Any Location", [], ["Egypt", "Spain"]):
            with self.subTest(place):
                self.assertTrue(scan.remote_open(place)[0])

    def test_blocked(self):
        for place in ("US only", "USA - Remote", "United Kingdom", "Remote, EU only", "Remote, AMER", "South Africa", "Germany", ["United States"]):
            with self.subTest(place):
                self.assertFalse(scan.remote_open(place)[0])

    def test_posting_text(self):
        self.assertFalse(scan.remote_open("Worldwide", "Candidates must be located in Germany.")[0])
        self.assertFalse(scan.remote_open("Remote", "This role is US only.")[0])
        self.assertTrue(scan.remote_open("Remote", "Join us only if you love building.")[0])
        self.assertTrue(scan.remote_open("Remote", "You must be based in EMEA.")[0])
        self.assertTrue(scan.remote_open("Lisbon", "We are contractor friendly.")[0])

    def test_work_from_anywhere_does_not_override_a_country(self):
        self.assertFalse(scan.remote_open("USA", "Work from anywhere.")[0])

    def test_remote_ai_product_titles_are_1a(self):
        for t in ("AI Product Manager", "AI Product Owner", "Associate AI Product Manager", "Generative AI Product Manager",
                  "LLM Product Manager", "ML Product Manager", "Product Manager, Machine Learning"):
            with self.subTest(t):
                self.assertEqual(grade.prio(t), "1A")
                self.assertTrue(scan.is_remote_ai(t))

    def test_company_board(self):
        scan.LEFT_OUT.clear()
        body = '{"jobs": [{"id": 1, "title": "AI Product Manager", "location": {"name": "Remote, EMEA"}, "absolute_url": "u1"}, {"id": 2, "title": "AI Product Manager", "location": {"name": "Remote, US"}, "absolute_url": "u2"}]}'
        kept = scan.p_ats(body, name="Remote company: X", ats="greenhouse", company="X")[0]
        self.assertEqual([j["url"] for j in kept], ["u1"])
        self.assertIn("blocked by region", scan.LEFT_OUT[0]["state"])
        scan.LEFT_OUT.clear()


class Order(unittest.TestCase):
    def test_product_searches_come_first(self):
        flags = [bool(s.get("product")) for s in scan.SOURCES]
        self.assertEqual(flags, sorted(flags, reverse=True))
        names = [s["name"] for s in scan.SOURCES]
        for q in scan.LI_PRODUCT_SEARCHES:
            self.assertIn("LinkedIn: %s week" % q, names)
        self.assertEqual(len(names) - len(set(names)), 1)  # "Deloitte" is listed twice on purpose


if __name__ == "__main__":
    unittest.main()
