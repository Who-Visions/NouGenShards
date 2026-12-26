"""Run: python -m unittest -v test_site_audit   (loopback only, no internet)"""
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "skills", "nougen-site-audit", "scripts")]
import site_audit as sa  # noqa: E402

GOOD = """<!doctype html><html lang=en><head><title>Fix leaky roofs in Brooklyn</title>
<meta name=description content="Book a roof repair."><meta name=viewport content="width=device-width">
<link rel=canonical href="/"><meta property="og:title" content=a><meta property="og:image" content=b>
<script type="application/ld+json">{"@graph":[{"@type":"LocalBusiness"}]}</script></head><body>
<h1>Roof repair, done this week</h1><h2>How it works</h2><p>%s</p><img src=a.png alt=""><img src=b.png alt="A roof">
<a href="/pricing">See pricing</a><a href="/contact">Contact us</a><a href="/privacy">Privacy</a><a href="/gone">Old page</a>
<a href="/secret">Secret</a><a href="https://elsewhere.example/">Else</a></body></html>""" % ("word " * 60)
PRICING = """<html lang=en><head><title>Pricing</title><meta name=robots content="noindex"></head><body><h1>Pricing</h1><h3>Plans</h3>
<p>%s</p><img src=x.png><form action="/buy"><input name=email placeholder=Email><label>Name <input name=who></label>
<input type=submit value=Submit></form></body></html>""" % ("word " * 60)
SHELL = "<html><head><title>App</title></head><body><div id=root></div><script src=/a.js></script></body></html>"


class Site:
    def __init__(self, pages):
        self.hits, self.pages, outer = [], pages, self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                status, kind, body, extra = pages.get(self.path, (404, "text/html", "gone", {}))
                self.send_response(status)
                self.send_header("Content-Type", kind)
                for k, v in extra.items():
                    for one in v if isinstance(v, list) else [v]:      # a list sends the header once per value
                        self.send_header(k, one)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def ok(body, kind="text/html"):
    return (200, kind, body, {})


def result(report, cid, path=None):
    found = [c for c in report["checks"] if c["id"] == cid and (path is None or c["page"].endswith(path))]
    return found[0]["result"] if found else None


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site({"/": ok(GOOD), "/pricing": ok(PRICING), "/contact": ok(GOOD), "/privacy": ok(GOOD), "/secret": ok(GOOD),
                         "/robots.txt": ok("User-agent: *\nDisallow: /secret\n", "text/plain"),
                         "/sitemap.xml": ok("<urlset><url><loc>/x</loc></url></urlset>", "application/xml")})
        cls.r = sa.audit(cls.site.url, 10, allow_local=True)

    @classmethod
    def tearDownClass(cls):
        cls.site.close()

    def test_finds_real_faults_and_passes_real_strengths(self):
        r = self.r
        for cid in ("indexable", "image-alt", "form-1-labels", "heading-order", "mobile-viewport"):
            self.assertEqual(result(r, cid, "/pricing"), "fail", cid)
        for cid in ("one-h1", "title", "description", "image-alt", "clear-action", "heading-order"):
            self.assertEqual(result(r, cid, self.site.url), "pass", cid)
        for cid, want in (("sitemap", "pass"), ("robots-file", "pass"), ("no-dead-links", "fail"), ("structured-data", "pass"),
                          ("privacy-page", "pass"), ("specific-buttons", "fail"), ("unique-titles", "fail"), ("https", "fail")):
            self.assertEqual(result(r, cid), want, cid)

    def test_missing_analytics_is_unknown_not_a_failure(self):
        self.assertEqual(result(self.r, "analytics"), "unknown")

    def test_robots_and_other_hosts_are_left_alone(self):
        self.assertNotIn("/secret", self.site.hits)
        self.assertTrue(any("secret" in s for s in self.r["not_read"]))
        self.assertFalse(any("elsewhere" in p["url"] for p in self.r["pages"]))

    def test_reports_render_and_escape(self):
        r = json.loads(json.dumps(self.r))
        r["checks"].append({"id": "x", "area": "found", "weight": 3, "result": "fail", "evidence": "<script>|a", "fix": "f", "page": ""})
        self.assertNotIn("<script>", sa.to_html(r))
        self.assertIn(r"\<script\>\|a", sa.to_md(r))


class Rules(unittest.TestCase):
    def test_unknown_changes_coverage_not_score(self):
        def c(res, w):
            return {"result": res, "weight": w}
        self.assertEqual(sa.score([c("pass", 1), c("fail", 1)]), (50, 100))
        self.assertEqual(sa.score([c("pass", 1), c("fail", 1), c("unknown", 2)]), (50, 50))
        self.assertEqual(sa.score([c("unknown", 2)]), (None, 0))

    def test_browser_built_page_is_unknown_until_rendered(self):
        s = Site({"/": ok(SHELL)})
        try:
            r = sa.audit(s.url, 1, allow_local=True)
            self.assertEqual(result(r, "one-h1"), "unknown")
            self.assertEqual(result(r, "clear-action"), "unknown")
            with tempfile.TemporaryDirectory() as d:
                f = os.path.join(d, "p.html")
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(GOOD)
                r = sa.audit(s.url, 1, allow_local=True, rendered=f)
            self.assertEqual(result(r, "one-h1"), "pass")
        finally:
            s.close()

    def test_page_furniture_is_not_a_call_to_action(self):
        p = sa.parse("https://x.example/", "<button>Open menu</button><button aria-label='Close menu'>x</button><button>Search</button><a href=/b>Book a shoot</a>")
        self.assertEqual([a["text"] for a in p.actions], ["Book a shoot"])

    def test_icon_only_controls_need_a_name(self):
        p = sa.parse("https://x.example/", "<a href=/ig><svg><path/></svg></a><a href=/yt aria-label=YouTube><i></i></a><a href=/gh title=GitHub></a>"
                     "<a href=/pic><img src=a alt=Work></a><button id=go><i></i></button><a name=anchor></a>")
        self.assertEqual(p.unnamed, ["/ig", "go"])

    def test_cloudflare_email_links_are_contact_not_dead_pages(self):
        s = Site({"/": ok("<h1>Hi</h1><p>" + "word " * 60 + "</p><a href='/cdn-cgi/l/email-protection#ab'>Write to us</a>")})
        try:
            r = sa.audit(s.url, 5, allow_local=True)
            self.assertFalse(any("cdn-cgi" in h for h in s.hits))
            self.assertEqual(result(r, "reachable"), "pass")
            self.assertIsNone(result(r, "no-dead-links"))
        finally:
            s.close()

    def test_unreadable_is_unknown_and_missing_is_a_failure(self):
        big = "<urlset>" + "<url><loc>/x</loc></url>" * 200
        cases = (({}, "fail", "fail"),
                 ({"/robots.txt": (503, "text/plain", "", {}), "/sitemap.xml": (403, "text/html", "", {})}, "unknown", "unknown"),
                 ({"/robots.txt": ok("User-agent: *", "text/plain"), "/sitemap.xml": ok(big, "application/xml")}, "pass", "pass"))
        old, sa.MAX_BYTES = sa.MAX_BYTES, 2000                # the last sitemap is larger than the limit
        try:
            for pages, robots, sitemap in cases:
                s = Site({"/": ok("<h1>Hi</h1><a href=/a>A</a>"), "/a": ok("<h1>A</h1>"), **pages})
                try:
                    r = sa.audit(s.url, 5, allow_local=True)
                    self.assertEqual((result(r, "robots-file"), result(r, "sitemap")), (robots, sitemap))
                    self.assertEqual("/a" in s.hits, robots != "unknown")   # no rules to read, so no crawl
                finally:
                    s.close()
        finally:
            sa.MAX_BYTES = old

    def test_share_image_is_opened(self):
        for answer, want in ((ok("png", "image/png"), "pass"), (ok("<html>", "text/html"), "fail"), ((404, "image/png", "", {}), "fail"), ((503, "", "", {}), "unknown")):
            s = Site({"/": ok("<meta property=og:image content=/i.png><h1>Hi</h1>"), "/i.png": answer})
            try:
                self.assertEqual(result(sa.audit(s.url, 1, allow_local=True), "share-image-loads"), want)
            finally:
                s.close()

    def test_robots_is_read_before_any_page(self):
        s = Site({"/": ok(GOOD), "/robots.txt": ok("User-agent: *\nDisallow: /", "text/plain")})
        try:
            with self.assertRaisesRegex(sa.AuditError, "stay out"):
                sa.audit(s.url, 5, allow_local=True)
            self.assertEqual(s.hits, ["/robots.txt"])
        finally:
            s.close()

    def test_a_redirect_to_another_host_follows_that_hosts_rules(self):
        there = Site({"/": ok(GOOD), "/robots.txt": ok("User-agent: *\nDisallow: /", "text/plain")})
        here = Site({"/": (302, "text/html", "", {"Location": there.url})})
        try:
            with self.assertRaisesRegex(sa.AuditError, "stay out"):
                sa.audit(here.url, 5, allow_local=True)
        finally:
            here.close()
            there.close()

    def test_diff_sees_a_repair(self):
        reports = []
        for block, action in (("{broken", "http://x.example/go"), ('{"@type":"Thing"}', "https://x.example/go")):
            s = Site({"/": ok(f'<h1>Hi</h1><script type="application/ld+json">{block}</script><form action="{action}"><input name=q aria-label=Q></form>')})
            try:
                r = sa.audit(s.url, 1, allow_local=True)
            finally:
                s.close()
            for c in r["checks"]:
                c["page"] = ""
            reports.append(r)
        fixed = sa.diff(*reports)["fixed"]
        self.assertIn("structured-data-valid", fixed)
        self.assertIn("form-1-secure", fixed)

    def test_private_addresses_are_refused_directly_and_by_redirect(self):
        for u in ("http://127.0.0.1/", "http://169.254.169.254/", "http://10.0.0.1/", "http://[::1]/", "file:///etc/passwd", "https://a:b@example.com/"):
            with self.assertRaises(sa.AuditError, msg=u):
                sa.check_target(u, False)
        inner = Site({"/": ok(GOOD)})
        outer = Site({"/": (302, "text/html", "", {"Location": inner.url})})
        real = sa.check_target
        sa.check_target = lambda u, allow: None if u == outer.url else real(u, allow)
        try:
            self.assertIn("private address", sa.fetch(outer.url)["error"])
            self.assertEqual(inner.hits, [])
        finally:
            sa.check_target = real
            inner.close()
            outer.close()

    def test_errors_are_reported(self):
        s = Site({"/": (500, "text/html", "boom", {})})
        try:
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(sa.main(["audit", s.url, "--allow-local"]), 1)
            self.assertIn("500", err.getvalue())
        finally:
            s.close()

    def test_one_odd_link_does_not_end_the_audit(self):
        odd = GOOD.replace("</body>", """<a href="/my page">Our work</a><a href="https://[your-domain]/x">Draft</a>
<a href="http://host:port/">Port</a><form action="https://[your-domain]/y"><input name=email></form></body>""")
        s = Site({"/": ok(odd.replace("content=b>", 'content="https://[your-domain]/z.png">').replace('href="/">', 'href="https://[your-domain]/">')),
                  "/my%20page": ok(PRICING.replace("</body>", '<a href="http://inner:port/">In</a><a href="http://host:port/">Again</a></body>')), "/caf%C3%A9": ok(PRICING),
                  "/sitemap.xml": ok("<urlset><url><loc>http://[bad]/</loc></url><url><loc>/caf\u00e9</loc></url></urlset>", "application/xml")})
        try:
            r = sa.audit(s.url, 10, allow_local=True)
            self.assertIn("/my%20page", s.hits)
            self.assertIn("/caf%C3%A9", s.hits)
            for bad in ("http://host:port/", "http://inner:port/"):
                self.assertEqual(len([x for x in r["not_read"] if x.startswith(bad)]), 1, bad)
            self.assertEqual(result(r, "canonical"), "fail" if sa.join(s.url, "https://[your-domain]/") == "" else "pass")
            sa.to_md(r), sa.to_html(r)
        finally:
            s.close()

    def test_fetch_reports_an_address_it_cannot_send(self):
        self.assertIn("control characters", sa.fetch("http://127.0.0.1:9/my page", allow_local=True)["error"])

    def test_one_meta_tag_can_carry_a_name_and_a_property(self):
        p = sa.parse("https://a.example/", """<meta name="image" property="og:image" content="/i.png">
<meta name="description" property="og:description" content="Words">""")
        self.assertEqual((p.og, p.description), ({"og:image": "/i.png", "og:description": "Words"}, "Words"))

    def test_an_icon_can_name_its_link(self):
        p = sa.parse("https://a.example/", """<title>Home</title><a href="/f"><svg><title>Facebook</title><path/></svg></a>
<a href="/x"><svg aria-label="X"><path/></svg></a><a href="/n"><svg><text>no</text></svg></a>
<a href="/h"><svg aria-hidden="true" aria-label="Hidden"><title>Hidden</title></svg></a><p>after</p>""")
        self.assertEqual(([x["text"] for x in p.links], p.unnamed, p.title, p.words), (["Facebook", "X", "", ""], ["/n", "/h"], "Home", ["after"]))

    def test_search_boxes_and_notebooks_are_not_contact_routes(self):
        def reach(body):
            s = Site({"/": ok(f"<title>t</title><h1>h</h1>{body}")})
            try:
                return result(sa.audit(s.url, 1, allow_local=True), "reachable")
            finally:
                s.close()
        for body in ('<form action="/find"><input name=q></form>', '<form><input type=search name=x></form>', '<a href="/notebooks">Notebooks</a>'):
            self.assertEqual(reach(body), "fail", body)
        for body in ('<form><input type=email name=email></form>', '<a href="/book-a-call">Talk</a>', '<a href="/booking">Go</a>', '<a href="/contact">Hi</a>'):
            self.assertEqual(reach(body), "pass", body)

    def test_a_saved_page_answers_for_a_site_that_refuses_scripts(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.html")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(GOOD)
            for status, works in ((403, True), (404, False)):
                s = Site({"/": (status, "text/html", "no", {})})
                try:
                    if works:
                        r = sa.audit(s.url, 1, allow_local=True, rendered=f)
                        self.assertEqual((r["pages"][0]["status"], result(r, "title")), (403, "pass"))
                        self.assertIn("403, ", sa.to_md(r))
                    else:
                        with self.assertRaises(sa.AuditError):
                            sa.audit(s.url, 1, allow_local=True, rendered=f)
                finally:
                    s.close()

    def test_diff_and_money(self):
        def mk(res):
            return {"score": 1, "checks": [{"id": i, "page": "", "result": x} for i, x in res.items()]}
        d = sa.diff(mk({"a": "fail", "b": "pass", "c": "fail"}), mk({"a": "pass", "b": "fail", "c": "fail", "d": "pass"}))
        self.assertEqual((d["fixed"], d["broke"], d["still_failing"], d["checked_only_now"]), (["a"], ["b"], ["c"], 1))
        self.assertEqual(sa.money(10000, 2, 100, 2.5)["difference"], 5000)
        with self.assertRaises(sa.AuditError):
            sa.money(1, 200, 1, 1)


class Search(unittest.TestCase):
    """A valid robots.txt, sitemap or canonical link can still keep a page out of search."""
    PAGE = "<html lang=en><head><title>T</title>%s</head><body><h1>Hi</h1><p>" + "word " * 60 + "</p>%s</body></html>"

    def run_site(self, pages, start="", limit=5):
        s = Site({})
        try:
            pages = {k: (v if isinstance(v, tuple) else ok(v, "text/html" if "<html" in v else "text/plain" if "robots" in k else "application/xml"))
                     for k, v in pages.items()}
            pages = {k: (v[0], v[1], v[2].replace("@", s.url), v[3]) for k, v in pages.items()}
            s.pages.update(pages)
            return sa.audit(s.url + start, limit, allow_local=True)
        finally:
            s.close()

    def test_google_rules(self):
        def may(text, path):
            return sa.google_rule(text, "https://x.example" + path)[0]
        for rules, path, want in (
                ("User-agent: *\nDisallow: /", "/", False),
                ("User-agent: *\nDisallow:", "/a", True),
                ("User-agent: Googlebot\nDisallow: /\n\nUser-agent: *\nAllow: /", "/a", False),
                ("User-agent: *\nDisallow: /\n\nUser-agent: Googlebot\nAllow: /", "/a", True),
                ("User-agent: Bingbot\nUser-agent: googlebot\nDisallow: /a", "/a/b", False),
                ("User-agent: *\nDisallow: /a\nAllow: /a/b", "/a/b", True),        # longest wins, whatever the order
                ("User-agent: *\nAllow: /a/b\nDisallow: /a", "/a/b", True),
                ("User-agent: *\nDisallow: /a\nAllow: /a", "/a", True),            # a tie goes to Allow
                ("User-agent: *\nDisallow: /*.pdf$", "/x/y.pdf", False),
                ("User-agent: *\nDisallow: /*.pdf$", "/x/y.pdf?a", True),
                ("User-agent: *\nDisallow: /a$", "/ab", True),
                ("User-agent: Googlebot*\nDisallow: /\n\nUser-agent: *\nAllow: /", "/a", False),
                ("User-agent: Googlebot/2.1\nDisallow: /", "/a", False),
                ("User-agent: Googlebot-News\nDisallow: /", "/a", True),
                ("User-agent: *\nDisallow: /caf%c3%a9", "/caf%C3%A9", False),
                ("User-agent: *\nDisallow: /*?src=", "/a?src=nav", False),
                ("\ufeffUser-agent: *  # all\nDisallow: /caf\u00e9 # x", "/caf%C3%A9", False),
                ("User-agent: *\nDisallow: /\u65e5\u672c/\nAllow: /*.html", "/%E6%97%A5%E6%9C%AC/a.html", False)):  # encoded length decides
            self.assertEqual(may(rules, path), want, (rules, path))

    def test_many_stars_stay_fast(self):
        t = time.perf_counter()
        self.assertFalse(sa.rule_hits("/" + "*a" * 200 + "*b$", "/" + "a" * 5000))
        self.assertLess(time.perf_counter() - t, 1)

    def test_same_page(self):
        a = "https://x.example/"
        for b, want in ((a + "index.html", True), ("http://x.example", True), (a + "?src=nav", True), ("https://X.example:443/", True),
                        (a + "b", False), (a + "%2F", False), ("https://y.example/", False)):
            self.assertEqual(sa.same_page(a, b), want, b)

    def test_a_canonical_with_a_query_must_be_this_page(self):
        a = "https://x.example/p"
        for canonical, url, want in ((a, a + "?src=nav", True), (a + "?id=1", a + "?id=2", False), (a + "?id=1", a, False),
                                     (a + "?id=1", a + "?src=nav&id=1", True), (a + "?b=2&c=3", a + "?c=3&b=2", True), (a + "?id=", a, False)):
            self.assertEqual(sa.names_itself(canonical, url), want, (canonical, url))

    def test_a_valid_file_can_still_say_no(self):
        r = self.run_site({"/": self.PAGE % ('<link rel=canonical href="/other">', ""),
                           "/robots.txt": "User-agent: Googlebot\nDisallow: /\n\nUser-agent: *\nAllow: /",
                           "/sitemap.xml": "<urlset><url><loc>@elsewhere</loc></url></urlset>"})
        for cid in ("robots-file", "sitemap", "canonical"):
            self.assertEqual(result(r, cid), "pass", cid)
        for cid in ("google-may-read", "canonical-self", "in-sitemap"):
            self.assertEqual(result(r, cid), "fail", cid)

    def test_a_page_is_not_listed_because_the_one_it_names_is(self):
        r = self.run_site({"/contact": self.PAGE % ('<link rel=canonical href="/">', ""), "/sitemap.xml": "<urlset><url><loc>@</loc></url></urlset>"}, "contact", 1)
        self.assertEqual((result(r, "canonical-self"), result(r, "in-sitemap")), ("fail", "fail"))

    def test_a_healthy_page_passes(self):
        r = self.run_site({"/contact?src=nav": self.PAGE % ('<link rel=canonical href="/contact">', ""),
                           "/sitemap.xml": "<urlset><url><loc><![CDATA[@contact]]></loc></url></urlset><!-- made by a plugin -->"}, "contact?src=nav", 1)
        for cid in ("google-may-read", "canonical-self", "in-sitemap"):
            self.assertEqual(result(r, cid), "pass", cid)

    def test_not_listed_needs_the_whole_sitemap(self):
        page, index = self.PAGE % ("", ""), "<sitemapindex><sitemap><loc>@a.xml</loc></sitemap><sitemap><loc>@b.xml</loc></sitemap></sitemapindex>"
        a, b = "<urlset><url><loc>@a</loc></url></urlset>", "<urlset><url><loc>@</loc></url></urlset>"
        for name, extra, want in (
                ("listed in a part", {"/sitemap.xml": index, "/a.xml": a, "/b.xml": b}, "pass"),
                ("every part read", {"/sitemap.xml": index, "/a.xml": a, "/b.xml": a}, "fail"),
                ("a part is missing", {"/sitemap.xml": index, "/a.xml": a}, "unknown"),
                ("cut off", {"/sitemap.xml": "<urlset><url><loc>@a</loc></url><url><loc>@"}, "unknown"),
                ("a bracket in an address", {"/sitemap.xml": "<urlset><url><loc>@a[1]</loc></url><url><loc>@</loc></url></urlset>"}, "pass"),
                ("empty", {"/sitemap.xml": "<urlset></urlset>"}, "fail"),
                ("third sitemap not read", {"/robots.txt": "Sitemap: @a.xml\nSitemap: @c.xml\nSitemap: @b.xml", "/a.xml": a, "/c.xml": a, "/b.xml": b}, "unknown"),
                ("no sitemap", {}, None)):
            self.assertEqual(result(self.run_site({"/": page, **extra}, limit=1), "in-sitemap"), want, name)

    def test_sitemap_forms(self):
        u = "https://x.example/a"
        for name, body, want in (
                ("prefixed", f"<sm:urlset><sm:url><sm:loc>{u}</sm:loc></sm:url></sm:urlset>", ("urlset", [u], True)),
                ("prefixed children", f"<urlset><sm:url><sm:loc>{u}</sm:loc></sm:url></urlset>", ("urlset", [u], True)),
                ("attribute", f'<urlset><url><loc xml:space="preserve"> {u} </loc></url></urlset>', ("urlset", [u], True)),
                ("escaped and CDATA", f"<urlset><url><loc>{u}?x=1&amp;y=2</loc></url><url><loc><![CDATA[{u}?x&y]]></loc></url></urlset>",
                 ("urlset", [u + "?x=1&y=2", u + "?x&y"], True)),
                ("image", f"<urlset><url><loc>{u}</loc><image:image><image:loc>/i.png</image:loc></image:image></url></urlset>", ("urlset", [u], True)),
                ("commented out", f"<urlset><!-- <url><loc>{u}</loc></url> --></urlset>", ("urlset", [], True)),
                ("cut off", f"<urlset><url><loc>{u}</loc></url><url><loc>{u}b", ("urlset", [u], False)),
                ("byte mark", f"\ufeff<?xml version='1.0' encoding='ISO-8859-1'?><urlset><url><loc>{u}\u00e9</loc></url></urlset>", ("urlset", [u + "\u00e9"], True)),
                ("entity bomb", '<!DOCTYPE x [<!ENTITY a "b">]><urlset><url><loc>&a;</loc></url></urlset>', ("", [], False))):
            self.assertEqual(sa.sitemap_entries(body), want, name)

    def test_hostile_sitemaps_stay_fast(self):
        t = time.perf_counter()
        for body in ("<loc>" + " " * 1_000_000, "<urlset><url><loc>" + "x " * 500_000, "<!--" * 250_000, "<loc>" * 200_000, "<a " + "b" * 1_000_000):
            sa.sitemap_entries(body)
        self.assertLess(time.perf_counter() - t, 5)

    def test_sitemap_reading_is_bounded(self):
        s = Site({"/i.xml": ok("<sitemapindex>" + "".join(f"<sitemap><loc>/{n}.xml</loc></sitemap>" for n in range(50)) + "</sitemapindex>", "application/xml")})
        try:
            _, whole = sa.read_sitemaps([sa.fetch(s.url + "i.xml", True)], s.url, True)
            self.assertFalse(whole)
            self.assertLessEqual(len(s.hits), sa.MAX_SITEMAPS)
        finally:
            s.close()

    def test_robots_rules_as_google_reads_them(self):
        import datetime
        now = datetime.datetime(2026, 12, 26, tzinfo=datetime.timezone.utc)
        for header, meta, want in (
                ("", "noindex", True),
                ("", "none, noarchive", True),                              # "none" then a comma was missed
                ("", "nofollow,none", True),
                ("", "noindex nofollow", True),                             # no comma, still seen in the wild
                ("", "noimageindex, nofollow", False),
                ("", "index, follow", False),
                ("none", "", True),                                         # the header may say none too
                ("noimageindex\nnoindex", "", True),                        # a second header counts
                ("otherbot: noindex, nofollow", "", False),                 # that rule is not for Google
                ("googlebot: noindex", "", True),
                ("googlebot: nofollow\notherbot: noindex, nofollow", "", False),   # Google's own example
                ("unavailable_after: 25 jun 2010 15:00:00 pst", "", True),
                ("unavailable_after: sat, 27 jun 2026 15:00:00 gmt", "", True),
                ("unavailable_after: 2030-01-01", "", False),
                ("unavailable_after: soon", "", False),                     # not a date: the rule is ignored
                ("unavailable_after: 1 jan 9999999999 00:00:00 gmt", "", False),    # a year no calendar holds
                ("unavailable_after: 9999999999-01-01", "", False),
                ("unavailable_after: mon, 32 jan 2026 00:00:00 gmt", "", False),
                ("unavailable_after: 1 jan 9999999999 00:00:00 gmt\nnoindex", "", True),   # the next header still counts
                ("max-snippet:50", "unavailable_after: 2026-01-01t00:00:00z", True),
        ):
            rules = sa.google_robots(header, meta, now)
            self.assertEqual(bool({"noindex", "unavailable"} & rules), want, (header, meta, rules))

    def test_repeated_and_scoped_robots_headers(self):
        page = self.PAGE % ("", "")
        r = self.run_site({"/": (200, "text/html", page, {"X-Robots-Tag": ["noimageindex", "noindex"]})})
        self.assertEqual(result(r, "indexable"), "fail")
        r = self.run_site({"/": (200, "text/html", page, {"X-Robots-Tag": "otherbot: noindex"})})
        self.assertEqual(result(r, "indexable"), "pass")
        r = self.run_site({"/": (200, "text/html", page, {"X-Robots-Tag": "unavailable_after: 25 Jun 2010 15:00:00 PST"})})
        self.assertEqual(result(r, "indexable"), "fail")
        r = self.run_site({"/": ok(self.PAGE % ("<meta name=robots content='none, noarchive'>", ""))})
        self.assertEqual(result(r, "indexable"), "fail")

    def test_noindex_page_is_not_sent_to_the_sitemap(self):
        r = self.run_site({"/": self.PAGE % ("<meta name=robots content=noindex>", ""), "/sitemap.xml": "<urlset><url><loc>@a</loc></url></urlset>"})
        self.assertIsNone(result(r, "in-sitemap"))

    def test_refused_robots_file_is_unknown(self):
        r = self.run_site({"/": self.PAGE % ("", ""), "/robots.txt": (403, "text/plain", "no", {})})
        self.assertEqual(result(r, "google-may-read"), "unknown")


if __name__ == "__main__":
    unittest.main()
