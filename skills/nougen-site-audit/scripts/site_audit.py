#!/usr/bin/env python3
"""Measure what a marketing site actually serves. Standard library only, Python 3.10+.

    site_audit.py audit URL [--pages 8] [--json F] [--md F] [--html F]
    site_audit.py audit URL --rendered page.html       check HTML a browser saved
    site_audit.py compare URL URL [URL ...]            same checks, side by side
    site_audit.py diff before.json after.json          what was fixed, what broke
    site_audit.py money --visits N --rate PCT --value AMOUNT --to PCT

Every check answers pass, fail or unknown and carries the evidence it used.
The score is the weighted share of answered checks that passed; unknown never
counts for or against, and coverage says how much could be answered at all.
Nothing here guesses at conversion rates, traffic or revenue.
"""
from __future__ import annotations

import argparse
import datetime
import email.utils
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from html.parser import HTMLParser
from xml.parsers import expat

AGENT = "nougen-site-audit/1"
MAX_BYTES = int(os.environ.get("NOUGEN_AUDIT_MAX_BYTES", 4_000_000))
MAX_SITEMAPS = int(os.environ.get("NOUGEN_AUDIT_MAX_SITEMAPS", 12))   # one page can point at thousands
TIMEOUT = float(os.environ.get("NOUGEN_AUDIT_TIMEOUT", 15))
AREAS = {"found": "Get found", "clear": "Say it clearly", "act": "Get the action", "trust": "Earn trust",
         "measure": "Measure it"}
# Pages a buyer looks for, most useful first: also the crawl order.
KEY_PAGES = [("pricing", r"pric|plans?\b|packages|rates"), ("contact", r"contact|(?<![a-z])book(?![a-z])|booking|schedule|demo|quote"),
             ("about", r"about|team|story"), ("product", r"product|features?|services?|solutions?|portfolio|work\b"),
             ("proof", r"testimonial|review|case-stud|customers|stories"), ("faq", r"faq|help|support"),
             ("legal", r"privacy|terms"), ("blog", r"blog|news|articles|resources")]
ACTION = re.compile(r"^(get|start|try|book|buy|shop|order|sign ?up|subscribe|join|register|download|install|schedule|request|"
                    r"reserve|claim|create|build|open|launch|call|text|email|contact|donate|apply|hire|add to|see pricing|"
                    r"view pricing|talk to|chat|play|watch|listen|connect|enroll|rent)\b", re.I)
CONTROL = re.compile(r"\b(menu|navigation|dialog|modal|sidebar|theme|cookies?|slide|carousel|language|settings|search)\b", re.I)  # page furniture, not an offer
VAGUE = {"submit", "click here", "learn more", "read more", "more", "here", "go", "continue", "send", "ok", "details"}
TRACKERS = {"Google Tag Manager": r"googletagmanager\.com/gtm|GTM-[A-Z0-9]{5,}", "Google Analytics": r"googletagmanager\.com/gtag|google-analytics\.com|\bgtag\(",
            "Meta Pixel": r"connect\.facebook\.net|\bfbq\(", "LinkedIn Insight": r"snap\.licdn\.com", "TikTok Pixel": r"analytics\.tiktok\.com",
            "Microsoft Clarity": r"clarity\.ms", "Hotjar": r"static\.hotjar\.com", "Plausible": r"plausible\.io/js", "Fathom": r"usefathom\.com",
            "PostHog": r"posthog\.com|posthog\.init", "Mixpanel": r"mixpanel\.com|mixpanel\.init", "Amplitude": r"amplitude\.com",
            "Segment": r"cdn\.segment\.com", "HubSpot": r"js\.hs-scripts\.com", "Cloudflare Web Analytics": r"static\.cloudflareinsights\.com",
            "Vercel Analytics": r"/_vercel/insights|va\.vercel-scripts\.com"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
EMAIL_GUARD = "/cdn-cgi/l/email-protection"        # Cloudflare rewrites mailto links to this; only a browser can open it
SILENT = {"script", "style", "noscript", "template", "svg"}


class AuditError(RuntimeError):
    pass


# ------------------------------------------------------------------ fetching
def check_target(url: str, allow_local: bool) -> None:
    """Only public http(s) addresses, so a page cannot point the audit at this machine or its network."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise AuditError(f"not a web address: {url}")
    if u.username or u.password:
        raise AuditError("addresses with a password in them are refused")
    if allow_local:
        return
    try:
        found = {i[4][0] for i in socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))}
    except (OSError, UnicodeError) as exc:
        raise AuditError(f"{u.hostname}: name does not resolve") from exc
    for ip in found:
        if not ipaddress.ip_address(ip.split("%")[0]).is_global:
            raise AuditError(f"{u.hostname} is a private address; pass --allow-local to audit your own machine")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_local):
        self.allow_local = allow_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_target(newurl, self.allow_local)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, allow_local: bool = False) -> dict:
    """One GET. Certificates are verified; the caller sees the failure instead of a quiet None."""
    out = {"url": url, "final": url, "status": 0, "type": "", "body": "", "bytes": 0, "ms": 0, "error": "", "robots": ""}
    try:
        check_target(url, allow_local)
        req = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept": "text/html,*/*;q=0.5", "Accept-Encoding": "gzip"})
        t = time.perf_counter()
        try:
            r = urllib.request.build_opener(_Redirects(allow_local)).open(req, timeout=TIMEOUT)
        except urllib.error.HTTPError as exc:
            r = exc
        with r:
            out["ms"] = round((time.perf_counter() - t) * 1000)
            raw = r.read(MAX_BYTES + 1)
            out.update(status=r.status, final=r.geturl(), type=r.headers.get_content_type(), bytes=len(raw),
                       robots="\n".join(r.headers.get_all("X-Robots-Tag") or []).lower())    # a server may send several
            if len(raw) > MAX_BYTES:
                out["error"] = f"larger than {MAX_BYTES} bytes, only the start was read"
                raw = raw[:MAX_BYTES]
            if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
                d = zlib.decompressobj(31)
                raw = d.decompress(raw, MAX_BYTES * 4)
            out["body"] = raw.decode(r.headers.get_content_charset() or "utf-8", "replace")
    except (AuditError, OSError, ValueError, LookupError, zlib.error, urllib.error.URLError, http.client.HTTPException) as exc:
        out["error"] = str(getattr(exc, "reason", exc))[:200]
    return out


# ------------------------------------------------------------------- parsing
PRINTABLE = "".join(map(chr, range(33, 127)))


def join(base: str, href: str) -> str:
    """The full address as a browser would ask for it (spaces encoded), or "" when it is not a usable address."""
    try:
        u = urllib.parse.urlsplit(urllib.parse.urljoin(base, href.strip()))
        u.port  # an unusable port only raises when it is read
    except ValueError:
        return ""
    return urllib.parse.urlunsplit((u.scheme, u.netloc, *(urllib.parse.quote(x, safe=PRINTABLE) for x in u[2:])))


class Page(HTMLParser):
    def __init__(self, url: str):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.url, self.base = url, url
        self.title = self.lang = self.canonical = self.description = self.robots = ""
        self.viewport = False
        self.og, self.heads, self.links, self.actions = {}, [], [], []
        self.images = self.images_no_alt = self.scripts = 0
        self.forms, self.jsonld, self.bad_jsonld, self.insecure = [], [], 0, []
        self.labels, self.words, self.unnamed, self.bad_links = set(), [], [], []
        self._open, self._mute, self._form, self._label, self._icon = [], [], None, 0, False

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in SILENT:
            hidden = tag == "svg" and a.get("aria-hidden") == "true"   # a hidden icon cannot name anything
            self._mute.append([tag, "hidden" if hidden else a.get("type", ""), ""])
            if tag == "svg" and not hidden:
                self._name(a.get("aria-label", ""))
        elif tag == "title" and self._mute and self._mute[-1][0] == "svg" and self._mute[-1][1] != "hidden":
            self._icon = True                        # the title of an icon names the link or button around it
        if tag == "script":
            self.scripts += 1
        if self._mute and tag != "script":
            return
        if tag == "html":
            self.lang = a.get("lang", "")
        elif tag == "base" and a.get("href"):
            self.base = join(self.url, a["href"]) or self.url
        elif tag == "meta":
            for name in {a.get("name", "").lower(), a.get("property", "").lower()}:  # one tag may carry both
                if name == "description":
                    self.description = a.get("content", "").strip()
                elif name in ("robots", "googlebot"):
                    self.robots += "," + a.get("content", "").lower()
                elif name == "viewport":
                    self.viewport = True
                elif name.startswith("og:"):
                    self.og[name] = a.get("content", "")
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical = join(self.base, a.get("href", ""))
        elif tag == "img":
            self.images += 1
            hidden = a.get("role") in ("presentation", "none") or a.get("aria-hidden") == "true"
            if "alt" not in a and not hidden and not a.get("aria-label"):  # alt="" is correct for decoration
                self.images_no_alt += 1
            for o in self._open:
                o["text"] += " " + a.get("alt", "")
        elif tag == "form":
            self._form = {"action": join(self.base, a.get("action", "")), "fields": []}
            self.forms.append(self._form)
        elif tag == "label":
            self._label += 1
            if a.get("for"):
                self.labels.add(a["for"])
        elif tag in ("input", "select", "textarea"):
            kind = a.get("type", "text").lower() if tag == "input" else tag
            if tag == "input" and kind in ("submit", "button") and a.get("value"):
                self.actions.append({"text": a["value"].strip(), "href": ""})
            elif self._form is not None and kind not in ("hidden", "submit", "button", "reset", "image"):
                self._form["fields"].append({"id": a.get("id", ""), "name": a.get("name", kind), "kind": kind,
                                             "named": bool(self._label or a.get("aria-label") or a.get("aria-labelledby") or a.get("title"))})
        if tag in ("img", "script", "iframe", "source", "video", "audio") and a.get("src", "").lower().startswith("http://"):
            self.insecure.append(a["src"])
        if tag in ("title", "h1", "h2", "h3", "h4", "h5", "h6", "a", "button"):
            self._open.append({"tag": tag, "a": a, "text": a.get("aria-label", "") if tag in ("a", "button") else "", "named": bool(a.get("aria-label"))})

    def _name(self, text):
        for o in self._open:
            if not o["named"]:
                o["text"] += " " + text

    def handle_endtag(self, tag):
        if self._mute:
            if tag in ("title", "svg"):
                self._icon = False
            if tag == self._mute[-1][0]:
                name, kind, body = self._mute.pop()
                if name == "script" and kind.lower() == "application/ld+json":
                    try:
                        self._collect(json.loads(body))
                    except ValueError:
                        self.bad_jsonld += 1
            return
        if tag == "form":
            self._form = None
        elif tag == "label":
            self._label = max(0, self._label - 1)
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i]["tag"] == tag:
                self._close(self._open.pop(i))
                break

    def _close(self, o):
        text = " ".join(o["text"].split())
        if o["tag"] == "title":
            self.title = self.title or text
        elif o["tag"][0] == "h" and len(o["tag"]) == 2:
            if text:
                self.heads.append((int(o["tag"][1]), text))
        else:
            href = o["a"].get("href", "")
            if not text and (o["tag"] == "button" or href) and not (o["a"].get("title") or o["a"].get("aria-labelledby")) \
                    and o["a"].get("aria-hidden") != "true":
                self.unnamed.append(short(href or o["a"].get("id") or "button", 60))
            full = join(self.base, href) if href else ""
            if href and not full:
                self.bad_links.append(short(href, 60))
            if o["tag"] == "a" and full:
                self.links.append({"href": full, "text": text})
            if text and not CONTROL.search(text) and (o["tag"] == "button" or ACTION.match(text) or text.lower() in VAGUE):
                self.actions.append({"text": text, "href": full})

    def _collect(self, node):
        if isinstance(node, list):
            for n in node:
                self._collect(n)
        elif isinstance(node, dict):
            t = node.get("@type")
            self.jsonld += [str(x) for x in (t if isinstance(t, list) else [t]) if x]
            self._collect(node.get("@graph", []))

    def handle_data(self, data):
        if self._mute:
            self._mute[-1][2] += data
            if self._icon:
                self._name(data)
            return
        for o in self._open:
            if not o["named"]:
                o["text"] += data
        if not any(o["tag"] == "title" for o in self._open):
            self.words += data.split()


def parse(url: str, body: str) -> Page:
    p = Page(url)
    p.feed(body)
    p.close()
    return p


# -------------------------------------------------------------------- checks
def norm(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path.rstrip("/") or "/", u.query, ""))


def host(url: str) -> str:
    return re.sub(r"^www\.", "", (urllib.parse.urlsplit(url).hostname or "").lower())


def upper_hex(text: str) -> str:
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group().upper(), text)


def page_key(url: str) -> tuple:
    """One page, whatever the scheme, query, last slash, letter encoding or index file name."""
    u = urllib.parse.urlsplit(url)
    path = re.sub(r"%(?=2F|3F|23|25)", "%25", upper_hex(u.path))      # an encoded / ? # or % is not the plain one
    path = re.sub(r"/index\.(html?|php)$", "/", urllib.parse.unquote(path), flags=re.I)
    return re.sub(r":(80|443)$", "", u.netloc.lower()), path.rstrip("/")


def same_page(a: str, b: str) -> bool:
    return page_key(a) == page_key(b)


def names_itself(canonical: str, url: str) -> bool:
    """A canonical with no query may drop the page's own (tracking tags). One with a query must be this page's."""
    said, own = (sorted(urllib.parse.parse_qsl(urllib.parse.urlsplit(x).query, keep_blank_values=True)) for x in (canonical, url))
    return same_page(canonical, url) and (not said or all(own.count(pair) >= said.count(pair) for pair in said))


def rule_hits(rule: str, path: str) -> bool:
    """Google's robots.txt matching: `*` is anything, a last `$` is the end. No regex, so no rule can make it slow."""
    end = rule.endswith("$")
    first, *rest = re.split(r"\*+", rule[:-1] if end else rule)
    if not path.startswith(first):
        return False
    if end and not rest:
        return path == first
    last, at = rest.pop() if end else "", len(first)
    for part in rest:
        at = path.find(part, at)
        if at < 0:
            return False
        at += len(part)
    return not end or (path.endswith(last) and len(path) - len(last) >= at)


def google_rule(text: str, url: str) -> tuple:
    """(may Googlebot read this address, the rule that decided it).

    The longest rule wins and Allow wins a tie, as Google does it. The standard library takes the first match
    and has no wildcards, so it is only used for this tool's own manners.
    """
    groups, agents, in_rules = {}, [], False
    for line in text.lstrip("\ufeff").splitlines():
        key, _, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                agents, in_rules = [], False
            name = re.match(r"[a-z_-]*", value.lower()).group()      # Googlebot/2.1 and Googlebot* are both googlebot
            agents.append("*" if value.startswith("*") else name)
            groups.setdefault(agents[-1], [])
        elif key in ("allow", "disallow"):
            in_rules = True
            for agent in agents if value else []:
                groups[agent].append((key == "allow", value))
    u = urllib.parse.urlsplit(url)
    path = upper_hex(urllib.parse.quote((u.path or "/") + (f"?{u.query}" if u.query else ""), safe=PRINTABLE))
    best = (0, True, "")
    for allow, rule in groups.get("googlebot", groups.get("*", [])):
        coded = upper_hex(urllib.parse.quote(rule, safe=PRINTABLE))
        if rule_hits(coded, path):                                       # Google measures the encoded rule
            best = max(best, (len(coded), allow, f"{'Allow' if allow else 'Disallow'}: {rule}"))
    return best[1:]


def kind_of(url: str, text: str = "") -> str:
    path = urllib.parse.urlsplit(url).path.lower()
    if path in ("", "/"):
        return "home"
    for source in (path, text.lower()):
        for name, pat in KEY_PAGES:
            if re.search(pat, source):
                return name
    return "other"


class Report:
    def __init__(self):
        self.checks = []

    def add(self, cid, area, weight, ok, evidence, fix, page=""):
        """ok: True pass, False fail, None could not be answered."""
        self.checks.append({"id": cid, "area": area, "weight": weight, "result": {True: "pass", False: "fail", None: "unknown"}[ok],
                            "evidence": evidence, "fix": "" if ok else fix, "page": page})


def short(text: str, n: int = 90) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def is_shell(p: Page) -> bool:
    """A page that builds its text in the browser. Its words cannot be judged from the raw HTML."""
    return len(p.words) < 40 and p.scripts > 0


VALUED_RULES = ("unavailable_after", "max-snippet", "max-image-preview", "max-video-preview")
GOOGLE_AGENTS = ("googlebot",)      # the crawler name that Google's text results answer to in an X-Robots-Tag


def _when(text: str):
    """A date in ISO 8601 or a mail format (RFC 822, RFC 850), else None. No zone means UTC."""
    for parse in (lambda s: datetime.datetime.fromisoformat(s.upper()), email.utils.parsedate_to_datetime):
        try:
            when = parse(text.strip())
        except (TypeError, ValueError, IndexError, OverflowError):     # a year far out of range overflows
            continue
        return when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)
    return None


def google_robots(header: str, meta: str, now: datetime.datetime | None = None) -> set:
    """The robots rules Google applies to a page: X-Robots-Tag headers, one per line, plus its robots meta tags.

    As Google's robots meta tag specification has it: repeated headers and tags add up, a header may open with
    a crawler name and then binds that crawler alone, "none" is noindex plus nofollow, and unavailable_after
    takes the page out of search once its date has passed (here: the rule "unavailable").
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    rules, lines = set(), [meta]
    for line in header.splitlines():
        named = re.match(r"\s*([\w-]+)\s*:(.*)", line)
        if named and named.group(1) not in VALUED_RULES:
            if named.group(1) not in GOOGLE_AGENTS:
                continue                                        # "otherbot: noindex" says nothing to Google
            line = named.group(2)
        lines.append(line)
    for line in lines:
        parts = [x.strip() for x in line.split(",")]
        for i, part in enumerate(parts):
            name, colon, value = part.partition(":")
            if name.strip() == "unavailable_after":
                # A mail date carries its own comma: "sat, 27 jun 2026 15:00:00 gmt".
                when = _when(value) or (_when(value + "," + parts[i + 1]) if i + 1 < len(parts) else None)
                if when and when <= now:
                    rules.add("unavailable")
            else:
                rules.update([name.strip()] if colon else name.split())     # "noindex nofollow" is seen in the wild
    if "none" in rules:
        rules.update(("noindex", "nofollow"))
    return rules


def noindex_reason(p: Page, got: dict) -> str:
    rules = google_robots(got["robots"], p.robots)
    return "noindex is set" if "noindex" in rules else "its unavailable_after date has passed" if "unavailable" in rules else ""


def is_noindex(p: Page, got: dict) -> bool:
    return bool(noindex_reason(p, got))


def page_checks(rep: Report, p: Page, got: dict, kind: str) -> None:
    url, shell, home = p.url, is_shell(p), kind == "home"
    sell = kind in ("home", "pricing", "product")

    def seen(ok):  # a missing thing may simply not be drawn yet on a browser-built page
        return None if shell and not ok else ok

    def add(*a):
        return rep.add(*a, url)
    noindex = noindex_reason(p, got)
    add("indexable", "found", 3 if sell else 1, not noindex, noindex or "search engines may index it",
        "Remove noindex unless this page is meant to stay out of search.")
    add("title", "found", 3 if home else 2, seen(bool(p.title)), f"title: {short(p.title) or 'none'}",
        "Add a title naming the offer and who it is for.")
    if p.title:
        add("title-length", "found", 1, len(p.title) <= 65, f"{len(p.title)} characters",
            "Put the important words first; long titles get cut in results.")
    add("description", "found", 2 if sell else 1, seen(bool(p.description)), f"description: {short(p.description) or 'none'}",
        "Write a description that gives a searcher a reason to click.")
    h1 = [t for n, t in p.heads if n == 1]
    add("one-h1", "clear", 2, seen(len(h1) == 1), f"{len(h1)} main headings" + (f": {short(h1[0])}" if h1 else ""),
        "Give the page one main heading that says what this is.")
    skips = [f"h{a[0]} then h{b[0]}" for a, b in zip(p.heads, p.heads[1:]) if b[0] > a[0] + 1]
    if p.heads:
        add("heading-order", "clear", 1, not skips, "; ".join(skips[:3]) or "in order", "Keep headings in order without skipping levels.")
    add("canonical", "found", 1, seen(bool(p.canonical)), p.canonical or "no canonical link", "Add a canonical link to the page's own address.")
    add("mobile-viewport", "act", 3, p.viewport, "viewport tag " + ("present" if p.viewport else "missing"),
        "Add the viewport tag, or phones show a shrunken desktop page.")
    add("language", "found", 1, bool(p.lang), f"lang={p.lang or 'none'}", "Set the page language on the html tag.")
    if p.images:
        add("image-alt", "found", 1, p.images_no_alt == 0, f"{p.images_no_alt} of {p.images} images have no alt attribute",
            "Describe images that carry meaning; give decoration an empty alt.")
    if p.links or p.actions or p.unnamed:
        add("named-controls", "act", 2, not p.unnamed, f"{len(p.unnamed)} links or buttons have no name: " + ", ".join(p.unnamed[:3]) if p.unnamed else "every link and button has a name",
            "Name icon-only links and buttons so screen readers can announce them.")
    if p.bad_jsonld or p.jsonld:
        add("structured-data-valid", "found", 2, not p.bad_jsonld, f"{p.bad_jsonld} structured data blocks do not parse", "Fix the JSON so search engines can read it.")
    if home or kind in ("product", "blog"):
        missing = [k for k in ("og:title", "og:image") if not p.og.get(k)]
        add("share-card", "found", 1, not missing, "missing " + ", ".join(missing) if missing else "title and image set",
            "Add og:title and og:image so shared links show a card.")
    if sell:
        doing = [a["text"] for a in p.actions if ACTION.match(a["text"])]
        add("clear-action", "act", 3, seen(bool(doing)), "actions: " + (", ".join(dict.fromkeys(short(t, 30) for t in doing[:5])) or "none found"),
            "Give the page one obvious next step that starts with a verb.")
    for i, f in enumerate(p.forms, 1):
        fields = f["fields"]
        if not fields or all(x["kind"] == "search" for x in fields):   # not is_search: a plain text search box still needs a label
            continue
        bare = [x["name"] for x in fields if not x["named"] and x["id"] not in p.labels]
        add(f"form-{i}-labels", "act", 2, not bare, "no label: " + ", ".join(bare[:4]) if bare else f"{len(fields)} fields, all labelled",
            "Label every field; placeholder text disappears as people type.")
        if f["action"]:
            add(f"form-{i}-secure", "trust", 3, urllib.parse.urlsplit(f["action"]).scheme != "http", f"sends to {short(f['action'])}", "Send the form over https.")
    if urllib.parse.urlsplit(url).scheme == "https":
        add("no-insecure-files", "trust", 2, not p.insecure, f"{len(p.insecure)} files over http" + (f": {short(p.insecure[0])}" if p.insecure else ""),
            "Load every image, script and frame over https.")


def is_search(form: dict) -> bool:
    """A search box is not a way to reach a person."""
    return all(x["kind"] == "search" or x["name"].lower() in ("q", "s", "query", "search") for x in form["fields"])


def unanswered(got: dict) -> bool:
    """The server did not settle the question: no answer, an error of its own, or a refusal to a script."""
    return got["status"] in (0, 401, 403, 429) or got["status"] >= 500


def sitemap_entries(body: str) -> tuple:
    """(root element, addresses, whether the file is complete). A cut-off or broken file gives what came before."""
    path, found, text = [], [], []
    root = ""

    def start(name, _attrs):
        nonlocal root
        path.append(name.rsplit(":", 1)[-1])
        root = root or path[0]
        text.clear()

    def end(_name):
        if path[-1] == "loc" and path[-2:-1] in (["url"], ["sitemap"]):      # image and video entries have their own loc
            found.append("".join(text).strip())
        path.pop()

    def no_doctype(*_):
        raise ValueError("a sitemap needs no DOCTYPE, and one can hide an entity bomb")

    p = expat.ParserCreate()
    p.buffer_text = True
    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler, p.StartDoctypeDeclHandler = start, end, text.append, no_doctype
    try:
        p.Parse(body.lstrip("\ufeff \t\r\n"), True)
        whole = True
    except (expat.ExpatError, ValueError):
        whole = False
    return root, [x for x in found if x], whole


def read_sitemaps(answers: list, base: str, allow_local: bool) -> tuple:
    """(every page address listed, whether all of it was read), following a sitemap index to its parts."""
    pages, queue, seen, whole = [], list(answers), {a["url"] for a in answers}, True
    while queue:
        got = queue.pop(0)
        root, locs, complete = sitemap_entries(got["body"])
        whole = whole and got["status"] == 200 and complete
        if root != "sitemapindex":
            pages += [join(base, x) for x in locs]
            continue
        for url in (join(base, x) for x in locs):
            if not url or url in seen:
                continue
            if len(seen) >= MAX_SITEMAPS:
                whole = False
                break
            seen.add(url)
            queue.append(fetch(url, allow_local))
    return [x for x in pages if x], whole


def crawl(start: str, limit: int, allow_local: bool, rendered: str = "") -> dict:
    """Read robots.txt, the start page, then the pages a buyer would look for. One host only."""
    def rules(url: str) -> tuple:
        """robots.txt for this address, read before the page itself: (answer, parsed rules, found)."""
        answer = fetch(urllib.parse.urljoin(url, "/robots.txt"), allow_local)
        found = answer["status"] == 200 and "html" not in answer["type"]
        parsed = urllib.robotparser.RobotFileParser()
        parsed.parse(answer["body"].splitlines() if found else [])
        if not rendered and not parsed.can_fetch(AGENT, url):
            raise AuditError(f"{url}: robots.txt asks audit tools to stay out")
        return answer, parsed, found

    robots_got, robots, has_robots = rules(start)
    got = fetch(start, allow_local)
    got["live"] = got["status"]
    if rendered and (got["status"] == 200 or unanswered(got)):   # a refusal to scripts is when a saved page helps; a 404 is not
        with open(rendered, encoding="utf-8", errors="replace") as fh:
            got.update(body=fh.read(), type="text/html", status=200, error="")
    if got["status"] != 200 or "html" not in got["type"]:
        raise AuditError(f"{start}: " + (got["error"] or f"answered {got['status']} {got['type']}"))
    root = got["final"]
    if urllib.parse.urlsplit(root)[:2] != urllib.parse.urlsplit(start)[:2]:       # redirected: that host has its own rules
        robots_got, robots, has_robots = rules(root)
    robots_down = robots_got["status"] == 0 or robots_got["status"] >= 500
    if robots_down:                                  # the rules exist but cannot be read: look at the one page asked for
        limit = 1
    if not rendered and not robots.can_fetch(AGENT, root):
        raise AuditError(f"{root}: robots.txt asks audit tools to stay out")
    maps = [m.strip() for m in re.findall(r"(?im)^sitemap:\s*(\S+)", robots_got["body"])] if has_robots else []
    maps = list(dict.fromkeys(maps))
    tried = [fetch(m, allow_local) for m in (maps or [urllib.parse.urljoin(root, "/sitemap.xml")])[:2]]
    sitemap = next((s for s in tried if s["status"] == 200 and re.search(r"<(?:[\w.-]{1,40}:)?(urlset|sitemapindex)\b", s["body"])), None)
    home = parse(root, got["body"])
    pages = [(home, got, "home")]
    share = (join(home.base, home.og["og:image"]) or home.og["og:image"]) if home.og.get("og:image") else ""
    queue, seen, text = [], {norm(root)}, {}
    listed = sitemap_entries(sitemap["body"])[1] if sitemap else []
    for href, label in [(x["href"], x["text"]) for x in home.links] + [(join(root, x), "") for x in listed]:
        n = norm(href)
        if host(href) == host(root) and n not in seen and "/cdn-cgi/" not in n and urllib.parse.urlsplit(href).scheme in ("http", "https") \
                and not re.search(r"\.(pdf|zip|png|jpe?g|gif|webp|svg|mp4|xml|ico|css|js|dmg|exe)$", urllib.parse.urlsplit(n).path, re.I):
            seen.add(n)
            text[n] = label
            queue.append(n)
    order = [k for k, _ in KEY_PAGES] + ["other"]
    queue.sort(key=lambda u: (order.index(kind_of(u, text[u])) if kind_of(u, text[u]) in order else 0, len(u)))
    first, rest, kinds = [], [], set()
    for u in queue:                                  # one of each kind before a second of any
        k = kind_of(u, text[u])
        (rest if k in kinds else first).append(u)
        kinds.add(k)
    dead, skipped = [], []
    for u in (first + rest)[:max(0, limit - 1)]:
        if not robots.can_fetch(AGENT, u):
            skipped.append(u)
            continue
        g = fetch(u, allow_local)
        if g["status"] in (404, 410):
            dead.append(u)
        elif g["status"] == 200 and "html" in g["type"] and host(g["final"]) == host(root):
            pages.append((parse(g["final"], g["body"]), g, kind_of(u, text[u])))
        else:
            skipped.append(f"{u} ({g['error'] or g['status']})")
        time.sleep(0.2)
    skipped += dict.fromkeys(f"{x} (not a usable address)" for p, _, _ in pages for x in p.bad_links)
    return {"root": root, "pages": pages, "dead": dead, "skipped": skipped, "robots": True if has_robots else None if unanswered(robots_got) else False,
            "sitemap": True if sitemap else None if any(unanswered(s) for s in tried) else False,
            "robots_text": robots_got["body"] if has_robots else "", "in_sitemap": read_sitemaps(tried, root, allow_local) if sitemap else ([], False),
            "more_maps": len(maps) > len(tried), "robots_down": robots_down, "share": fetch(share, allow_local) if share else None,
            "kinds": kinds, "left": max(0, len(queue) - limit + 1)}


def site_checks(rep: Report, c: dict) -> None:
    root, pages = c["root"], c["pages"]
    home = pages[0][0]
    shell = is_shell(home)
    rep.add("https", "trust", 3, root.startswith("https:"), root, "Serve the site over https.")
    state = {True: "found", False: "missing", None: "could not be read"}
    rep.add("robots-file", "found", 1, c["robots"], "robots.txt " + state[c["robots"]] + (", so only the first page was read" if c["robots_down"] else ""), "Add robots.txt and point it at the sitemap.")
    rep.add("sitemap", "found", 2, c["sitemap"], "sitemap " + state[c["sitemap"]], "Publish a sitemap of the pages you want found.")
    if c["share"]:
        s = c["share"]
        good = s["status"] == 200 and s["type"].startswith("image/")
        rep.add("share-image-loads", "found", 2, True if good else None if unanswered(s) else False,
                f"{short(s['url'])}: " + (s["type"] if good else s["error"] or f"answered {s['status']} {s['type']}"),
                "Point og:image at a picture that loads.")
    checked = len(pages) + len(c["dead"])
    if checked > 1:
        rep.add("no-dead-links", "trust", 2, not c["dead"], f"{len(c['dead'])} of {checked} pages opened were missing" + (f": {', '.join(c['dead'][:3])}" if c["dead"] else ""),
                "Fix or redirect the missing pages.")
    for name, attr in (("titles", "title"), ("descriptions", "description")):
        vals = [getattr(p, attr) for p, _, _ in pages if getattr(p, attr)]
        if len(vals) > 1:
            same = {v for v in vals if vals.count(v) > 1}
            rep.add(f"unique-{name}", "found", 2, not same, f"shared by several pages: {short(next(iter(same)))}" if same else f"{len(vals)} different {name}",
                    f"Give each page its own {name[:-1]}.")
    every = [x for p, _, _ in pages for x in p.links]
    paths = " ".join(x["href"].lower() + " " + x["text"].lower() for x in every)
    direct = [x["href"] for x in every if x["href"].startswith(("mailto:", "tel:")) or EMAIL_GUARD in x["href"]]
    asks = [f for p, _, _ in pages for f in p.forms if f["fields"] and not is_search(f)]
    reach = bool(direct or "contact" in c["kinds"] or asks)
    def unsure(ok):
        return None if shell and not ok else ok
    rep.add("reachable", "trust", 3, unsure(reach), "contact page, form, email or phone " + ("found" if reach else "not found"), "Give people an obvious way to reach a person.")
    rep.add("privacy-page", "trust", 2, unsure("privacy" in paths), "privacy link " + ("found" if "privacy" in paths else "not found"), "Link a privacy page from every page.")
    raw = "\n".join(g["body"] for _, g, _ in pages)
    tools = [n for n, pat in TRACKERS.items() if re.search(pat, raw)]
    rep.add("analytics", "measure", 3, True if tools else None, ", ".join(tools) or "none visible in the page source; it may load later or run on the server",
            "Confirm how visits and the main action are counted.")
    types = sorted({t for p, _, _ in pages for t in p.jsonld})
    rep.add("structured-data", "found", 1, unsure(bool(types)), ", ".join(types[:8]) or "none", "Describe the business or product with structured data.")
    vague = sorted({a["text"] for p, _, _ in pages for a in p.actions if a["text"].lower() in VAGUE})
    if any(p.actions for p, _, _ in pages):
        rep.add("specific-buttons", "act", 1, not vague, "vague: " + ", ".join(vague[:5]) if vague else "buttons and links say what happens",
                "Say what the person gets, not \"Submit\" or \"Learn more\".")


def search_checks(rep: Report, c: dict) -> None:
    """Can a search engine read this page, find it, and take it as the main copy? A valid file can still say no."""
    listed, whole = c["in_sitemap"]
    whole, keys = whole and not c["more_maps"], {page_key(x) for x in listed}
    for p, got, kind in c["pages"]:
        weight = 3 if kind in ("home", "pricing", "product") else 1
        if c["robots"] is None or urllib.parse.urlsplit(p.url).netloc != urllib.parse.urlsplit(c["root"]).netloc:
            may, why = None, "the robots.txt for this address could not be read"
        else:
            may, rule = google_rule(c["robots_text"], p.url)
            why = f"Googlebot {'may' if may else 'may not'} read it" + (f" ({short(rule)})" if rule else ", no rule against it")
        rep.add("google-may-read", "found", weight, may, why, "Change the Disallow rule in robots.txt.", p.url)
        if p.canonical:
            mine = names_itself(p.canonical, p.url)
            rep.add("canonical-self", "found", weight, mine, "names itself as the main copy" if mine else f"says the main copy is {short(p.canonical)}",
                    "Point the canonical link at this page, unless it is a deliberate copy.", p.url)
        if c["sitemap"] and not is_noindex(p, got):
            there = page_key(p.url) in keys
            rep.add("in-sitemap", "found", 1, there or (False if whole else None),
                    f"{'listed' if there else 'not found'} among {len(listed)} sitemap addresses" + ("" if there or whole else "; not all of the sitemap was read"),
                    "Add this page to the sitemap, unless it is a deliberate copy.", p.url)


def score(checks: list) -> tuple:
    """(score out of 100 or None, percent of the weight that could be answered)."""
    known = sum(c["weight"] for c in checks if c["result"] != "unknown")
    total = sum(c["weight"] for c in checks)
    won = sum(c["weight"] for c in checks if c["result"] == "pass")
    return (round(100 * won / known) if known else None), (round(100 * known / total) if total else 0)


def audit(url: str, limit: int = 8, allow_local: bool = False, rendered: str = "") -> dict:
    url = url if re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I) else "https://" + url
    c, rep = crawl(url, limit, allow_local, rendered), Report()
    site_checks(rep, c)
    for p, g, kind in c["pages"]:
        page_checks(rep, p, g, kind)
    search_checks(rep, c)
    total, coverage = score(rep.checks)
    areas = {}
    for a, name in AREAS.items():
        s, cov = score([x for x in rep.checks if x["area"] == a])
        areas[a] = {"name": name, "score": s, "coverage": cov}
    return {"tool": AGENT, "url": c["root"], "when": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "score": total, "coverage": coverage, "areas": areas,
            "pages": [{"url": p.url, "kind": k, "title": p.title, "h1": next((t for n, t in p.heads if n == 1), ""), "words": len(p.words),
                       "status": g.get("live", g["status"]), "ms": g["ms"], "bytes": g["bytes"], "built_in_browser": is_shell(p), "actions": [a["text"] for a in p.actions][:12],
                       "form_fields": [len(f["fields"]) for f in p.forms]} for p, g, k in c["pages"]],
            "not_read": c["skipped"], "pages_left": c["left"], "checks": rep.checks}


# ------------------------------------------------------------------- reports
def grouped(checks: list, result: str) -> list:
    """One row per problem with every page it is on, heaviest first."""
    rows = {}
    for c in checks:
        if c["result"] == result:
            key = re.sub(r"^form-\d+", "form", c["id"])
            row = rows.setdefault(key, {**c, "id": key, "pages": []})
            row["weight"] = max(row["weight"], c["weight"])
            if c["page"]:
                row["pages"].append(c["page"])
    return sorted(rows.values(), key=lambda r: (-r["weight"], -len(r["pages"]), r["id"]))


LEVEL = {3: "High", 2: "Medium", 1: "Low"}


def cell(text) -> str:
    return re.sub(r"([|<>`\[\]])", r"\\\1", short(text, 140))


def to_md(r: dict) -> str:
    out = [f"# Site check: {host(r['url'])}", "", f"{r['when'][:10]}, {len(r['pages'])} pages read" + (f", {r['pages_left']} more found and not read" if r["pages_left"] else "") + ".",
           "", f"**{r['score']} out of 100** on what could be measured ({r['coverage']}% of the checks). This covers what the pages serve, not how well they sell.",
           "", "| Area | Score | Answered |", "|---|---|---|"]
    out += [f"| {a['name']} | {'unknown' if a['score'] is None else a['score']} | {a['coverage']}% |" for a in r["areas"].values()]
    if any(p["built_in_browser"] for p in r["pages"]):
        out += ["", "Some pages build their text in the browser, so their wording could not be read. Save the rendered page and rerun with `--rendered`."]
    for title, res in (("Fix these", "fail"), ("Could not tell", "unknown")):
        rows = grouped(r["checks"], res)
        if rows:
            out += ["", f"## {title}", "", "| Priority | What to do | What was found | Where |", "|---|---|---|---|"]
            for c in rows:
                where = "whole site" if not c["pages"] else (urllib.parse.urlsplit(c["pages"][0]).path or "/") + (f" and {len(c['pages']) - 1} more" if len(c["pages"]) > 1 else "")
                out.append(f"| {LEVEL[c['weight']]} | {cell(c['fix'])} | {cell(c['evidence'])} | {cell(where)} |")
    out += ["", "## Pages read", "", "| Page | Main heading | Words | Server answer |", "|---|---|---|---|"]
    out += [f"| {cell(urllib.parse.urlsplit(p['url']).path or '/')} | {cell(p['h1'] or 'none')} | {p['words']} | {p['status'] or 'no answer'}, {p['ms']} ms |" for p in r["pages"]]
    if r["not_read"]:
        out += ["", "Not read: " + ", ".join(cell(u) for u in r["not_read"][:8])]
    return "\n".join(out) + "\n"


def to_html(r: dict) -> str:
    """A single printable file; print to PDF from any browser."""
    def e(x):
        return html.escape(short(x, 200))
    rows = "".join(f"<tr><td class=p{c['weight']}>{LEVEL[c['weight']]}</td><td>{e(c['fix'])}</td><td>{e(c['evidence'])}</td><td>{len(c['pages']) or 'site'}</td></tr>"
                   for c in grouped(r["checks"], "fail"))
    bars = "".join(f"<div class=a><span>{e(a['name'])}</span><i><b style='width:{a['score'] or 0}%'></b></i><em>{'?' if a['score'] is None else a['score']}</em></div>" for a in r["areas"].values())
    return ("<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Site check: {e(host(r['url']))}</title><style>body{{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 20px;color:#1a1a1a}}"
            "h1{margin:0}.s{font-size:56px;font-weight:700;line-height:1.1}.a{display:flex;gap:12px;align-items:center;margin:6px 0}.a span{width:140px}.a i{flex:1;height:10px;background:#e6e6e6}"
            ".a b{display:block;height:10px;background:#1f7a4d}.a em{width:32px;font-style:normal;text-align:right}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:7px;border-bottom:1px solid #ddd;vertical-align:top;overflow-wrap:anywhere}"
            ".p3{color:#a11;font-weight:700}.p2{color:#8a5a00}tr{break-inside:avoid}</style>"
            f"<h1>{e(host(r['url']))}</h1><p>Site check, {r['when'][:10]}, {len(r['pages'])} pages read</p><div class=s>{r['score']}</div>"
            f"<p>out of 100 on what could be measured ({r['coverage']}% of the checks). This covers what the pages serve, not how well they sell.</p>{bars}"
            f"<h2>Fix these</h2><table><tr><th>Priority<th>What to do<th>What was found<th>Pages</tr>{rows}</table></html>")


def compare_md(reports: list) -> str:
    names = [host(r["url"]) for r in reports]
    out = ["| | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    def val(x):
        return "unknown" if x is None else str(x)
    out.append("| **Overall** | " + " | ".join(f"{val(r['score'])} ({r['coverage']}% answered)" for r in reports) + " |")
    out += [f"| {n} | " + " | ".join(val(r["areas"][a]["score"]) for r in reports) + " |" for a, n in AREAS.items()]
    out.append("| Main heading | " + " | ".join(cell(r["pages"][0]["h1"] or "none") for r in reports) + " |")
    out.append("| Actions on the home page | " + " | ".join(cell(", ".join(r["pages"][0]["actions"][:3]) or "none") for r in reports) + " |")
    out.append("| Pages buyers look for | " + " | ".join(", ".join(sorted({p["kind"] for p in r["pages"]} - {"home", "other"})) or "none" for r in reports) + " |")
    return "\n".join(out) + "\n"


def diff(old: dict, new: dict) -> dict:
    def key(r):
        return {(c["id"], c["page"]): c["result"] for c in r["checks"]}
    a, b = key(old), key(new)
    def pick(x, y):
        return sorted(f"{i} {p}".strip() for (i, p), v in b.items() if v == y and a.get((i, p)) == x)
    return {"score": [old["score"], new["score"]], "fixed": pick("fail", "pass"), "broke": pick("pass", "fail"),
            "still_failing": pick("fail", "fail"), "checked_only_now": len(b.keys() - a.keys()), "not_checked_now": len(a.keys() - b.keys())}


def money(visits: float, rate: float, value: float, to: float) -> dict:
    """Arithmetic on the owner's own numbers. A target, not a forecast."""
    if min(visits, value) < 0 or not (0 <= rate <= 100 and 0 <= to <= 100):
        raise AuditError("visits and value cannot be negative; rates are percentages from 0 to 100")
    now, then = visits * rate / 100 * value, visits * to / 100 * value
    return {"now": round(now, 2), "at_target": round(then, 2), "difference": round(then - now, 2),
            "note": "What the target would be worth if it were reached. It does not say any change will reach it."}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Measure what a marketing site serves.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("audit", "compare"):
        s = sub.add_parser(name)
        s.add_argument("url", nargs="+" if name == "compare" else None)
        s.add_argument("--pages", type=int, default=8, choices=range(1, 51), metavar="1-50")
        s.add_argument("--allow-local", action="store_true")
        s.add_argument("--json")
        if name == "audit":
            s.add_argument("--md")
            s.add_argument("--html")
            s.add_argument("--rendered", default="", help="HTML saved from a browser, used for the first page")
    s = sub.add_parser("diff")
    s.add_argument("before")
    s.add_argument("after")
    s = sub.add_parser("money")
    for f in ("visits", "rate", "value", "to"):
        s.add_argument("--" + f, type=float, required=True)
    ns = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    def save(path, text):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("wrote", path)

    try:
        if ns.cmd == "audit":
            r = audit(ns.url, ns.pages, ns.allow_local, ns.rendered)
            for path, text in ((ns.json, json.dumps(r, indent=2)), (ns.md, to_md(r)), (ns.html, to_html(r))):
                if path:
                    save(path, text)
            if not (ns.json or ns.md or ns.html):
                print(to_md(r))
        elif ns.cmd == "compare":
            rs = []
            for u in ns.url:
                try:
                    rs.append(audit(u, ns.pages, ns.allow_local))
                except AuditError as exc:
                    print(f"left out: {exc}", file=sys.stderr)
            if not rs:
                return 1
            print(compare_md(rs))
            if ns.json:
                save(ns.json, json.dumps(rs, indent=2))
        elif ns.cmd == "diff":
            with open(ns.before, encoding="utf-8") as a, open(ns.after, encoding="utf-8") as b:
                print(json.dumps(diff(json.load(a), json.load(b)), indent=2))
        else:
            print(json.dumps(money(ns.visits, ns.rate, ns.value, ns.to), indent=2))
    except (AuditError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
