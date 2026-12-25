"""Site checker: a file it could not read is unknown, and a catch-all HTML page is not a real file."""
import importlib.util
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("market_site", ROOT / "tools" / "market_site.py")
ms = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ms  # dataclass looks its module up by name
spec.loader.exec_module(ms)

URL = "https://shop.test/hats"
GOOD = """<!doctype html><html lang="en"><head><title>Hats that fit</title>
<meta name="description" content="Find a hat."><meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="canonical" href="/hats"><meta property="og:title" content="Hats"><meta property="og:image" content="https://shop.test/og.png">
<script type="application/ld+json">{"@graph": [{"@type": "Store"}, {"@type": ["Product", "Thing"]}]}</script></head>
<body><h1>Hats</h1><img src="a.png" alt="A red hat"><img src="line.png" alt=""></body></html>"""
MAP = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://shop.test/hats/</loc></url></urlset>'


def site(html=GOOD, headers=None, **files):
    """A pretend website. Files left out are 404; pass a Reply to choose the answer."""
    pages = {URL: ms.Reply(200, URL, html, headers or {}),
             "https://shop.test/og.png": ms.Reply(200, "", "", {"content-type": "image/png"}),
             "https://shop.test/sitemap.xml": MAP, "https://shop.test/robots.txt": "User-agent: *\nDisallow: /admin"}
    pages.update({"https://shop.test/" + k.replace("_", "."): v for k, v in files.items()})

    def get(url):
        found = pages.get(url)
        if found is None:
            return ms.Reply(404, url, error="HTTP 404")
        return found if isinstance(found, ms.Reply) else ms.Reply(200, url, found)
    return get


def results(get):
    return {c["check"]: c["result"] for c in ms.check(URL, get)["checks"]}


def test_a_good_page_passes_everything():
    report = ms.check(URL, site())
    assert {c["result"] for c in report["checks"]} == {"pass"}
    assert report["checks"][-1]["evidence"] == "Store, Product, Thing"


def test_an_empty_page_fails_and_optional_parts_are_unknown():
    got = results(site("<html><body></body></html>"))
    assert [k for k, v in got.items() if v == "fail"] == [
        "Has a title", "Has a description", "One main heading", "Names itself as the main copy",
        "Looks right when shared", "Fits phones", "Says its language"]
    assert got["Images have alt text"] == got["Structured data is readable"] == "unknown"


@pytest.mark.parametrize("html,headers,expected", [
    (GOOD.replace("<title>", '<meta name="robots" content="NoIndex, follow"><title>'), {}, "fail"),
    (GOOD, {"x-robots-tag": "none"}, "fail"),
    (GOOD, {"x-robots-tag": "googlebot: noindex"}, "fail"),
    (GOOD, {"x-robots-tag": "bingbot: noindex"}, "pass"),
    (GOOD, {"x-robots-tag": "index, max-image-preview:none"}, "pass"),
])
def test_noindex_in_the_page_or_the_header(html, headers, expected):
    assert results(site(html, headers))["Allowed in search results"] == expected


@pytest.mark.parametrize("robots,expected", [
    ("User-agent: *\nDisallow: /hats", "fail"),
    ("User-agent: Googlebot\nAllow: /\n\nUser-agent: *\nDisallow: /", "pass"),
    ("\ufeffUser-agent: *\nDisallow: /", "fail"),
    ("User-agent: *\nDisallow: /*hats$", "fail"),
    ("User-agent: *\nDisallow: /*shoes$", "pass"),
    ("User-agent: *\nDisallow: /hat$", "pass"),
    ("User-agent: *\nDisallow: /\nAllow: /hats", "pass"),  # longest rule wins, whatever the order
    ("User-agent: *\nDisallow: /hats\nAllow: /hats", "pass"),  # a tie goes to Allow
    ("User-agent: *\nAllow: /\nDisallow: /hats", "fail"),
    ("User-agent: *\nDisallow:", "pass"),
    ("User-agent: Googlebot\nUser-agent: Bingbot\nDisallow: /hats # sale", "fail"),
    ("User-agent: Googlebot-Image\nDisallow: /", "pass"),
    ("User-agent: Googlebot\nDisallow: /a\n\nUser-agent: *\nDisallow: /\n\nUser-agent: googlebot\nDisallow: /hats", "fail"),
    ("<!DOCTYPE html><html>app</html>", "fail"),
    (ms.Reply(404, error="HTTP 404"), "pass"),
    (ms.Reply(503, error="HTTP 503"), "unknown"),
    (ms.Reply(0, error="timed out"), "unknown"),
])
def test_robots(robots, expected):
    assert results(site(robots_txt=robots))["Crawlers may read it"] == expected


INDEX = '<sitemapindex><sitemap><loc>https://shop.test/two.xml</loc></sitemap></sitemapindex>'
IMAGES = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:i="http://www.google.com/schemas/sitemap-image/1.1">'
          '<url><loc>https://shop.test/other</loc><i:image><i:loc>https://shop.test/hats</i:loc></i:image></url></urlset>')


@pytest.mark.parametrize("files,expected", [
    ({"sitemap_xml": INDEX, "two_xml": MAP}, "pass"),
    ({"sitemap_xml": INDEX, "two_xml": ms.Reply(0, error="timed out")}, "unknown"),
    ({"sitemap_xml": MAP.replace("/hats/", "/shoes")}, "fail"),
    ({"sitemap_xml": IMAGES}, "fail"),
    ({"sitemap_xml": "<!doctype html><html><p>app</html>"}, "fail"),
    ({"sitemap_xml": ms.Reply(404, error="HTTP 404")}, "fail"),
    ({"sitemap_xml": ms.Reply(503, error="HTTP 503")}, "unknown"),
    ({"sitemap_xml": ms.Reply(200, "", MAP[:60], cut=True)}, "unknown"),
    ({"sitemap_xml": INDEX.replace("two", "sitemap")}, "fail"),  # an index that lists itself must still end
    ({"sitemap_xml": None, "robots_txt": "Sitemap: https://shop.test/two.xml", "two_xml": MAP}, "pass"),
])
def test_sitemap(files, expected):
    assert results(site(**files))["In the sitemap"] == expected


def test_only_a_missing_alt_counts_not_a_decorative_one():
    html = GOOD.replace("</body>", '<img src="b.png"><img src="c.png" aria-hidden="true"></body>')
    row = next(c for c in ms.check(URL, site(html))["checks"] if c["check"] == "Images have alt text")
    assert row["result"] == "fail" and row["evidence"] == "1 of 4 have none: ['b.png']"


def test_an_icon_title_is_not_the_page_title():
    page = ms.Page("<body><svg><title>Menu</title></svg><h1>Hats<br><svg><title>x</title></svg><b>now</b></h1>")
    assert page.title == "" and page.h1 == ["Hats now"]


def test_share_image_must_be_a_full_address_that_loads():
    name = "Looks right when shared"
    assert results(site(GOOD.replace("https://shop.test/og.png", "/og.png")))[name] == "fail"
    assert results(site(GOOD.replace("og.png", "gone.png")))[name] == "fail"
    assert results(site(og_png=ms.Reply(0, error="timed out")))[name] == "unknown"
    assert results(site(og_png=ms.Reply(200, "", "<html>", {"content-type": "text/html"})))[name] == "fail"


def test_canonical_elsewhere_and_broken_structured_data_fail():
    got = results(site(GOOD.replace('href="/hats"', 'href="https://shop.test/"').replace('{"@graph"', '{@graph')))
    assert got["Names itself as the main copy"] == got["Structured data is readable"] == "fail"


def test_a_page_that_did_not_load_is_an_error_with_no_checks(monkeypatch, capsys):
    monkeypatch.setattr(ms, "check", lambda u: {"url": u, "error": "HTTP 500", "checks": []})
    assert ms.main(["shop.test"]) == 2
    assert "COULD NOT READ: HTTP 500" in capsys.readouterr().out
    report = ms.Reply(200, URL, "%PDF", {"content-type": "application/pdf"})
    monkeypatch.undo()
    assert "Not a web page" in ms.check(URL, lambda _: report)["error"]


def test_a_page_cut_short_is_not_judged():
    report = ms.check(URL, lambda _: ms.Reply(200, URL, GOOD[:200], cut=True))
    assert "larger than 5 MB" in report["error"] and report["checks"] == []


def test_robots_matches_the_query_and_encoded_paths():
    def allowed(rule, url):
        return ms._robots(f"User-agent: *\nDisallow: {rule}", url)[0]
    assert not allowed("/*?sort=", "https://shop.test/hats?sort=price")
    assert allowed("/*?sort=", "https://shop.test/hats")
    assert not allowed("/caf\u00e9", "https://shop.test/caf%C3%A9/menu")
    assert not allowed("/", "https://shop.test")


def test_cli_compares_sites_and_refuses_other_schemes(monkeypatch, capsys):
    real = ms.check
    monkeypatch.setattr(ms, "check", lambda u: real(URL, site(GOOD if "good" in u else "<h1>Hi</h1>")))
    assert ms.main(["https://good.test"]) == 0
    capsys.readouterr()
    assert ms.main(["https://good.test", "https://bare.test"]) == 1
    table = capsys.readouterr().out.split("Side by side")[1]
    assert "Has a title" in table and "fail" in table
    assert ms.main(["https://good.test", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["error"] == ""
    for bad in ("file:///etc/passwd", "https://"):
        with pytest.raises(SystemExit):
            ms.main([bad])
