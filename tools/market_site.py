#!/usr/bin/env python3
"""Check whether a web page can be found, indexed and shared, with evidence for each answer.

    market_site.py https://example.com
    market_site.py https://ours.com https://theirs.com     (side by side)
    market_site.py https://example.com --json

Every check is pass, fail or unknown. A file that could not be read is unknown, never a
failure of the page, and there is no overall score: a missing title and a missing share image
are not worth the same. This covers what a machine can read. Whether the page sells is
`market_check.py`.

The idea of a scripted page audit comes from ai-marketing-claude (MIT). The code is new.
It checks certificates, does not count a decorative image (alt="") as an error, and does not
mistake a site's catch-all HTML page for a robots.txt or a sitemap.

Exit code: 0 nothing failed, 1 something failed, 2 a page could not be read.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

MAX_BYTES = 5_000_000
MAX_SITEMAPS = 10
AGENT = "nougen-market-site/1.0"


@dataclass
class Reply:
    """What came back. `status` is 0 when there was no answer at all."""
    status: int = 0
    url: str = ""
    text: str = ""
    headers: dict = field(default_factory=dict)
    error: str = ""
    cut: bool = False  # longer than MAX_BYTES, so the end is missing


def fetch(url: str) -> Reply:
    request = urllib.request.Request(url, headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(request, timeout=12) as reply:
            raw = reply.read(MAX_BYTES + 1)
            body = raw[:MAX_BYTES].decode(reply.headers.get_content_charset() or "utf-8", "replace")
            return Reply(reply.status, reply.url, body, {k.lower(): v for k, v in reply.headers.items()},
                         cut=len(raw) > MAX_BYTES)
    except urllib.error.HTTPError as error:
        return Reply(error.code, url, error=f"HTTP {error.code}")
    except (OSError, ValueError, LookupError) as error:  # no answer, bad certificate, unknown charset
        return Reply(0, url, error=str(getattr(error, "reason", error)))


class Page(HTMLParser):
    """Only the parts of a page that search engines and link previews read."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.title = self.lang = self.canonical = ""
        self.meta: dict[str, str] = {}
        self.h1: list[str] = []
        self.images = 0
        self.no_alt: list[str] = []
        self.schema: list[str] = []
        self._svg = 0
        self._into: str | None = None
        self._text: list[str] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "").strip() for k, v in attrs}
        if tag == "svg":
            self._svg += 1  # an <svg> has its own <title>
        if self._svg:
            return
        if tag == "br" and self._into:
            self._text.append(" ")
        elif tag == "html":
            self.lang = a.get("lang", "")
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name and a.get("content"):
                self.meta.setdefault(name, a["content"])
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical = self.canonical or a.get("href", "")
        elif tag == "img":
            self.images += 1
            hidden = a.get("aria-hidden") == "true" or a.get("role") in ("presentation", "none")
            if "alt" not in a and not hidden:
                self.no_alt.append(a.get("src") or a.get("data-src") or "(no src)")
            if self._into == "h1":
                self._text.append(a.get("alt", ""))
        elif tag == "h1" or (tag == "title" and not self.title):
            self._into, self._text = tag, []
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._into, self._text = tag, []

    def handle_startendtag(self, tag, attrs):
        if tag != "svg":
            self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._into and not self._svg:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "svg":
            self._svg = max(0, self._svg - 1)
        elif tag == self._into and not self._svg:
            raw = "".join(self._text)
            text = " ".join(raw.split())
            if tag == "title":
                self.title = text
            elif tag == "h1":
                self.h1.append(text)
            else:
                self.schema.append(raw)
            self._into = None


def _same(a: str, b: str) -> bool:
    """The same page, ignoring http/https, a trailing slash, the query and the fragment."""
    x, y = urlsplit(a), urlsplit(b)
    return x.netloc.lower() == y.netloc.lower() and x.path.rstrip("/") == y.path.rstrip("/")


def _is_html(reply: Reply) -> bool:
    return bool(re.match(r"\s*(<!doctype html|<html)", reply.text, re.I))


def _robots(text: str, url: str) -> tuple[bool, str, list[str]]:
    """Whether Googlebot may read `url`, the rule that decided it, and the sitemaps listed.

    Follows Google's matching (RFC 9309): `*` and a final `$` are wildcards, the longest rule wins and
    Allow wins a tie. The standard library's parser takes the first match and has no wildcards.
    """
    groups: dict[str, list[tuple[bool, str]]] = {}
    agents: list[str] = []
    maps: list[str] = []
    in_rules = False
    for line in text.lstrip("\ufeff").splitlines():
        key, _, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "sitemap" and value:
            maps.append(value)
        elif key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            agents.append(value.split("/")[0].strip().lower())
            groups.setdefault(agents[-1], [])
        elif key in ("allow", "disallow"):
            in_rules = True
            for agent in agents if value else []:
                groups[agent].append((key == "allow", value))

    def plain(path):
        return quote(path, safe="/%?&=*$:;,+@!~'()[]-._")

    parts = urlsplit(url)
    path = plain((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    best = (0, True, "")
    for allow, rule in groups.get("googlebot", groups.get("*", [])):
        body, end = (plain(rule[:-1]), r"\Z") if rule.endswith("$") else (plain(rule), "")
        if re.match(".*".join(re.escape(p) for p in re.split(r"\*+", body)) + end, path, re.S):
            best = max(best, (len(rule), allow, f"{'Allow' if allow else 'Disallow'}: {rule}"))
    return best[1], best[2], maps


def _schema_types(blocks: list[str]) -> tuple[list[str], int]:
    """Type names in the page's JSON-LD, and how many blocks are not valid JSON."""
    types, broken = [], 0

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            types.extend(str(k) for k in (kind if isinstance(kind, list) else [kind] if kind else []))
            walk(node.get("@graph", []))

    for block in blocks:
        try:
            walk(json.loads(block))
        except ValueError:
            broken += 1
    return types, broken


def _sitemap(start: list[str], get) -> tuple[list[str], str, bool]:
    """Page addresses from a sitemap or a sitemap index, a problem if any, and whether all of it was read."""
    pages, queue, seen, problem = [], list(start), set(), ""
    while queue and len(seen) < MAX_SITEMAPS:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        reply = get(url)
        if reply.status != 200:
            problem = problem or f"{url}: {reply.error or reply.status}"
            continue
        if reply.cut or url.endswith(".gz"):
            problem = problem or f"{url}: {'too large' if reply.cut else 'compressed'}, not read"
            continue
        try:
            root = ET.fromstring(reply.text.strip().encode("utf-8"))
        except ET.ParseError:
            problem = problem or f"{url}: {'an HTML page, not a sitemap' if _is_html(reply) else 'not valid XML'}"
            continue
        # Only <url><loc> and <sitemap><loc>. Image and video entries have a <loc> of their own.
        found = [c.text.strip() for entry in root for c in entry
                 if c.tag.rsplit("}", 1)[-1] == "loc" and "sitemap-image" not in c.tag and c.text]
        (queue if root.tag.endswith("sitemapindex") else pages).extend(found)
    return pages, problem, not queue and not problem


def check(url: str, get=fetch) -> dict:
    reply = get(url)
    out: list[dict] = []

    def add(name, result, evidence, fix=""):
        out.append({"check": name, "result": {True: "pass", False: "fail", None: "unknown"}[result],
                    "evidence": evidence, "fix": fix if result is False else ""})

    if reply.status != 200:
        return {"url": url, "error": reply.error or f"HTTP {reply.status}", "checks": out}
    kind = reply.headers.get("content-type", "text/html")
    if "html" not in kind.lower():
        return {"url": url, "error": f"Not a web page ({kind})", "checks": out}
    if reply.cut:  # what is missing may be past the end, so no answer about the content would be honest
        return {"url": url, "error": f"Page is larger than {MAX_BYTES // 1_000_000} MB, not judged", "checks": out}

    page, here = Page(reply.text), reply.url
    root = "{0.scheme}://{0.netloc}".format(urlsplit(here))

    add("Secure address", here.startswith("https://"), here, "Serve it over https and redirect http there.")

    rules = ", ".join(v for v in (page.meta.get("robots"), page.meta.get("googlebot"),
                                  reply.headers.get("x-robots-tag")) if v)
    # Whole rules only: "max-image-preview:none" does not hide the page, and "bingbot: noindex" is not for Google.
    blocked = any(re.fullmatch(r"(googlebot\s*:\s*)?(noindex|none)", rule.strip(), re.I) for rule in rules.split(","))
    add("Allowed in search results", not blocked, rules or "No rule against it",
        "Remove noindex, unless this page should stay out of search.")

    robots = get(root + "/robots.txt")
    maps: list[str] = []
    if robots.status == 200 and not _is_html(robots):
        allowed, rule, maps = _robots(robots.text, here)
        add("Crawlers may read it", allowed, f"robots.txt {'allows' if allowed else 'blocks'} Googlebot here"
            + (f" ({rule})" if rule else ""),
            "Change the Disallow rule in robots.txt.")
    elif robots.status == 200:
        add("Crawlers may read it", False, "/robots.txt returns an HTML page, not rules",
            "Serve a real text file, or a 404.")
    elif 400 <= robots.status < 500 and robots.status != 429:
        add("Crawlers may read it", True, f"No robots.txt ({robots.status}), so nothing is blocked")
    else:
        add("Crawlers may read it", None, f"robots.txt: {robots.error or robots.status}")

    pages, problem, whole = _sitemap(maps or [root + "/sitemap.xml"], get)
    listed = any(_same(p, here) for p in pages)
    count = f"{len(pages)} pages listed"
    if listed:
        add("In the sitemap", True, count)
    elif pages and whole:
        add("In the sitemap", False, f"{count}, not this one", "Add this page to the sitemap.")
    elif pages:
        add("In the sitemap", None, f"{count} so far, not this one; {problem or 'more sitemaps not read'}")
    elif not problem or re.search(r"HTTP 4(04|10)|not a sitemap|not valid XML", problem):
        add("In the sitemap", False, problem or "The sitemap is empty", "Publish a sitemap that lists the public pages.")
    else:
        add("In the sitemap", None, problem)

    size = len(page.title)
    add("Has a title", bool(page.title), f"{size} characters: {page.title!r}" + (", may be cut off" if size > 60 else "")
        if page.title else "No <title>", "Add one: subject first, about 50 to 60 characters.")
    about = page.meta.get("description", "")
    add("Has a description", bool(about), f"{len(about)} characters: {about!r}" if about else "No meta description",
        "Add about 150 characters that earn the click.")
    heads = [h for h in page.h1 if h]
    add("One main heading", len(heads) == 1, f"{len(heads)}: {heads[:3]}" if heads else "No <h1> in the page source",
        "Use exactly one <h1> that says what the page is.")

    if page.canonical:
        target = urljoin(here, page.canonical)
        add("Names itself as the main copy", _same(target, here), f"canonical is {target}",
            "Point it at this page, unless this page is meant to be a duplicate.")
    else:
        add("Names itself as the main copy", False, "No canonical link", "Add <link rel=\"canonical\"> with this page's address.")

    card, image = page.meta.get("og:title", ""), page.meta.get("og:image", "")
    missing = [n for n, v in (("og:title", card), ("og:image", image)) if not v]
    if missing:
        add("Looks right when shared", False, "Missing " + " and ".join(missing), "Add a share title and a 1200 by 630 image.")
    elif not re.match(r"https?://", image, re.I):
        add("Looks right when shared", False, f"og:image is not a full address: {image}", "Use the full https:// address.")
    else:
        shown = get(image)
        good = shown.headers.get("content-type", "").startswith("image/") if shown.status == 200 else (
            False if shown.status in (404, 410) else None)
        add("Looks right when shared", good, f"{card!r} with {image}" + ("" if good else f" ({shown.error or 'not an image'})"),
            "Fix the og:image address.")

    add("Fits phones", "width=device-width" in page.meta.get("viewport", "").replace(" ", ""),
        page.meta.get("viewport") or "No viewport tag", "Add <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">.")
    add("Says its language", bool(page.lang), page.lang or "No lang on <html>", "Add lang, such as <html lang=\"en\">.")
    add("Images have alt text", not page.no_alt if page.images else None,
        f"{len(page.no_alt)} of {page.images} have none" + (f": {page.no_alt[:3]}" if page.no_alt else "")
        if page.images else "No images in the page source", "Describe each one, or use alt=\"\" if it is decoration.")
    types, broken = _schema_types(page.schema)
    add("Structured data is readable", None if not page.schema else not broken,
        f"{broken} of {len(page.schema)} blocks are not valid JSON" if broken else ", ".join(types) or "None on the page (optional)",
        "Fix the JSON; search engines skip a broken block.")

    return {"url": here, "error": "", "checks": out}


def show(reports: list[dict]) -> str:
    lines = []
    for r in reports:
        if r["error"]:
            lines += [f"{r['url']}\n  COULD NOT READ: {r['error']}", ""]
            continue
        tally = {k: sum(c["result"] == k for c in r["checks"]) for k in ("pass", "fail", "unknown")}
        lines.append(f"{r['url']}\n  {tally['pass']} pass, {tally['fail']} fail, {tally['unknown']} unknown")
        for c in sorted(r["checks"], key=lambda c: ["fail", "unknown", "pass"].index(c["result"])):
            lines.append(f"  {c['result'].upper():7} {c['check']}: {c['evidence']}")
            if c["fix"]:
                lines.append(f"          fix: {c['fix']}")
        lines.append("")
    read = [r for r in reports if not r["error"]]
    if len(read) > 1:
        names = [urlsplit(r["url"]).netloc + urlsplit(r["url"]).path.rstrip("/") for r in read]
        wide = [max(len(n), 7) for n in names]
        lines.append(f"{'Side by side':32}" + "  ".join(n.ljust(w) for n, w in zip(names, wide, strict=True)))
        for row in zip(*(r["checks"] for r in read), strict=True):
            lines.append(f"{row[0]['check']:32}" + "  ".join(c["result"].ljust(w) for c, w in zip(row, wide, strict=True)))
    return "\n".join(line.rstrip() for line in lines).rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", nargs="+")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    urls = [u if "://" in u else "https://" + u for u in args.url]
    if bad := [u for u in urls if urlsplit(u).scheme.lower() not in ("http", "https") or not urlsplit(u).netloc]:
        parser.error(f"not a web address: {bad[0]}")
    reports = [check(u) for u in urls]
    print(json.dumps(reports, indent=2, ensure_ascii=False) if args.json else show(reports))
    if any(r["error"] for r in reports):
        return 2
    return int(any(c["result"] == "fail" for r in reports for c in r["checks"]))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
