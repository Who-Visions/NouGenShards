#!/usr/bin/env python3
"""Check whether a first screen sells, using only evidence it can point to.

    market_check.py check --android window_dump.xml --density 320
    market_check.py check --url https://example.com
    market_check.py check --html page.html
    market_check.py check --screen screen.json      (from `probe`, or written by hand)
    market_check.py probe                           (devtools snippet that prints screen.json)

Options: --claims claims.json   {"12 free credits": "plans.py:10"}
         --seen seen.json       {"transformation": [true, "selfie wipes to costume"], "range": [...]}

Every check is pass, fail or unknown, with the evidence. Unknown never counts for or
against, and there is no score until someone has looked at the picture (--seen), because
the picture is most of a first screen. A number in the copy without a source in --claims is
a failure, not a strength. Only digits are seen: check spelled-out ones ("four million") yourself.

Checklist ideas adapted from ai-marketing-claude (MIT, (c) 2026 Zubair Trabzada); see
skills/nougen-market/SKILL.md. The code and the scoring are new.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from http.client import HTTPException

MAX_BYTES = 3_000_000
SIGN_IN = re.compile(r"\b(sign|log)[ -]?(in|up)\b|\bcontinue with\b|\b(create|make) (an |your )?account\b|\bregister\b", re.I)
GENERIC = re.compile(r"^(submit|click here|learn more|next|ok|go|continue|continue with \w+|sign ?up|sign ?in|"
                     r"sign in with \w+|log ?in|get started|register|download)$", re.I)
OFFER = re.compile(r"\bfree\b|\btrial\b|\bcredits?\b|\bdiscount\b|% off", re.I)
REASSURE = re.compile(r"\bno (credit )?card\b|\bcancel any ?time\b|\bmoney[- ]back\b|\brefund|\bno sign[- ]?up\b|"
                      r"\bdeleted? after\b|\bno password\b", re.I)
# "No refunds" and "refunds are not given" raise a worry, they do not take one away. Only plain refusals count:
# "refunds are not a problem" and "we never refuse a refund" are good news, so an unclear phrase passes.
DENIED_BEFORE = re.compile(r"(?:\b(?:no|(?<!why )not|non|never|cannot|neither|zero|unable to)|n't)(?:\s+|[-\u2010\u2011\u2013])"
                           r"(?:(?:offer|give|issue|provide|accept|process|do|get|receive|eligible for|entitled to|any|an?|be|"
                           r"full|partial|cash|monthly|exchanges?|returns?|cancellations?|or|and)\s+){0,4}$", re.I)
DENIED_AFTER = re.compile(r"\w*(?: requests?| guarantee)?(?:\s*:\s*(?:none|no)\s*(?:[.!]|$)|\s+(?:(?:are|is|will be) )?unavailable\b|"
                          r"\s+(?:(?:(?:are|is|will|can|do|does)\s+)?(?:not|never|no longer)|cannot|(?:are|is|wo|ca|do|does)n't)\s+(?:be\s+)?"
                          r"(?:available|possible|allowed|offered|given|issued|provided|accepted|apply|processed|made)\b)", re.I)
NO_CATCH = re.compile(r"\w*\s+(?:fees?|charges?|costs?|forms?|deadlines?|limits?|hassle)\b", re.I)  # "no refund fees"
QUOTES = str.maketrans("\u2018\u2019\u201c\u201d", "''\"\"")  # one for one, so positions stay right
PRESSURE = re.compile(r"\bonly \d+ (left|spots?|remaining)|\d+ (people|others) (are )?(viewing|watching)|"
                      r"\blast chance\b|\bends (in|soon|tonight)\b|\bhurry\b", re.I)
HYPE = re.compile(r"\b(innovative|cutting[- ]edge|revolutionary|seamless(ly)?|unlock|unleash|elevate|supercharge|"
                  r"game[- ]chang\w+|next[- ]gen\w*|world[- ]class|leverag\w+|empower\w*|transformative)\b", re.I)
SUPERLATIVE = re.compile(r"\b(best|fastest|#1|number one|most (popular|trusted|advanced)|guaranteed)\b", re.I)
NUMBER = re.compile(r"(?<![\d.,])[$€£]?(?!0\d|\d+-bit\b)\d(?:[\d,.]*\d)?(?:\s?(?:%|x\b|k\b|m\b))?", re.I)


# --- readers: each returns {"width", "height", "density", "items": [{"kind", "text", "box"}]} ---

def read_android(xml_text: str, density: int) -> dict:
    """A `uiautomator dump`. A clickable node takes the text of the nodes inside it."""
    root = ET.fromstring(xml_text)
    items: list[dict] = []

    def box(node):
        found = re.findall(r"-?\d+", node.get("bounds", ""))
        return [int(n) for n in found] if len(found) == 4 else None

    def words(node):
        return " ".join(t for n in node.iter("node") if (t := (n.get("text") or n.get("content-desc") or "").strip()))

    def walk(node):
        if node.get("clickable") == "true" and words(node):
            items.append({"kind": "action", "text": words(node), "box": box(node)})
            return
        if (node.get("text") or "").strip():
            items.append({"kind": "text", "text": node.get("text").strip(), "box": box(node)})
        elif (node.get("content-desc") or "").strip():
            items.append({"kind": "image", "text": node.get("content-desc").strip(), "box": box(node)})
        for child in node:
            walk(child)

    walk(root)
    boxes = [i["box"] for i in items if i["box"]] + [b for n in root.iter("node") if (b := box(n))]
    return {"width": max((b[2] for b in boxes), default=0), "height": max((b[3] for b in boxes), default=0),
            "density": density / 160, "items": items}


class _Page(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "footer", "head"}
    KINDS = {"h1": "heading", "button": "action", "a": "action", "p": "text", "li": "text", "h2": "text", "h3": "text"}
    # These may be left unclosed, or closed by the next one, without meaning anything is nested.
    LOOSE = {"p", "li"}
    VOID = {"img", "input", "br", "hr", "meta", "link", "source", "area", "col", "embed", "track", "wbr", "base"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items, self.skip, self.open, self.count = [], [], [], 0

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        self.count += 1
        hidden = ("hidden" in attrs or attrs.get("aria-hidden") == "true"
                  or re.search(r"display\s*:\s*none|visibility\s*:\s*hidden", attrs.get("style", ""), re.I))
        if self.skip and tag in self.LOOSE and self.skip[-1] == tag:
            self.skip.pop()  # a hidden <p> or <li> left unclosed ends where the next one starts
        if tag == "body":
            self.skip.clear()  # </head> may be left out
        elif tag in self.VOID:
            if not self.skip and not hidden:
                self._void(tag, attrs)
        elif tag in self.SKIP or hidden or tag in self.skip:
            self.skip.append(tag)
        elif self.skip:
            return
        elif tag in self.KINDS:
            if tag in self.LOOSE and self.open and self.open[-1][0] == tag:
                self._close()
            self.open.append((tag, [], self.count, attrs.get("aria-label", "").strip()))

    def _void(self, tag, attrs):
        alt = attrs.get("alt", "").strip()
        if tag == "img" and alt:
            self.items.append({"kind": "image", "text": alt, "box": None, "at": self.count})
            if self.open and self.KINDS[self.open[-1][0]] == "action":
                self.open[-1][1].append(alt)  # a linked picture is a button named by its alt text
        elif tag == "input" and attrs.get("type", "").lower() in ("submit", "button", "image"):
            text = (attrs.get("aria-label") or attrs.get("value") or alt).strip()
            if text or attrs["type"].lower() == "submit":
                self.items.append({"kind": "action", "text": text or "Submit", "box": None, "at": self.count})

    def handle_endtag(self, tag):
        if self.skip:
            if tag in self.skip:
                while self.skip.pop() != tag:
                    pass
            return
        if any(o[0] == tag for o in self.open):
            while self._close() != tag:
                pass

    def handle_data(self, data):
        if not self.skip and self.open:
            self.open[-1][1].append(data)

    def _close(self):
        tag, parts, at, label = self.open.pop()
        text = label or " ".join(" ".join(parts).split())
        if text:
            self.items.append({"kind": self.KINDS[tag], "text": text, "box": None, "at": at})
        return tag


def read_html(html: str) -> dict:
    page = _Page()
    page.feed(html)
    while page.open:
        page._close()
    # Nested and unclosed tags finish out of order, so sort by where each one started.
    return {"width": 0, "height": 0, "density": 1, "items": sorted(page.items, key=lambda i: i["at"])}


def fetch(url: str) -> str:
    if not re.match(r"https?://", url, re.I):
        raise SystemExit("--url must start with http:// or https://")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "nougen-market-check/1.0"})
        with urllib.request.urlopen(request, timeout=15) as reply:  # certificates are checked
            return reply.read(MAX_BYTES).decode(reply.headers.get_content_charset() or "utf-8", "replace")
    # OSError: URLError, HTTPError and timeouts. The rest: an address or a character set nobody can use.
    except (OSError, HTTPException, ValueError, LookupError) as error:
        raise SystemExit(f"Could not read {url}: {error}") from error


PROBE = """copy(JSON.stringify({width:innerWidth,height:innerHeight,density:1,items:
[...document.querySelectorAll('h1,h2,p,li,button,a,[role=button],img,video')].map(e=>{const r=e.getBoundingClientRect(),
s=getComputedStyle(e);if(!r.width||!r.height||r.top>=innerHeight||r.bottom<=0||s.visibility=='hidden'||s.opacity==0
||e.closest('nav,footer'))return null;
const t=e.tagName;return{kind:t=='H1'?'heading':/^(IMG|VIDEO)$/.test(t)?'image':/^(BUTTON|A)$/.test(t)||
e.getAttribute('role')=='button'?'action':'text',text:(e.innerText||e.alt||e.getAttribute('aria-label')||'').trim(),
box:[r.left,r.top,r.right,r.bottom].map(Math.round)}}).filter(i=>i&&i.text)}))"""


def validate(screen) -> dict:
    """A hand-written or probed screen, or a plain message about what is wrong with it."""
    def stop(why):
        raise SystemExit(f"--screen: {why}")

    def number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    if not isinstance(screen, dict) or not isinstance(screen.get("items"), list):
        stop('needs "width", "height", "density" and a list of "items"')
    for key, default in (("width", 0), ("height", 0), ("density", 1)):
        if not number(screen.setdefault(key, default)) or screen[key] < 0:
            stop(f'"{key}" must be a number, 0 or more')
    if not screen["density"]:
        stop('"density" must be more than 0')
    for n, item in enumerate(screen["items"], 1):
        if not isinstance(item, dict) or item.get("kind") not in ("heading", "text", "action", "image"):
            stop(f'item {n} needs "kind": heading, text, action or image')
        if not isinstance(item.get("text"), str) or not item["text"].strip():
            stop(f"item {n} has no text")
        box = item.setdefault("box", None)
        if box is not None and not (isinstance(box, list) and len(box) == 4 and all(map(number, box))):
            stop(f'item {n}: "box" must be [left, top, right, bottom]')
    return screen


# --- checks ---

def _source_for(hit: re.Match, claims: dict) -> str | None:
    """The source of a claim whose own words, found in the copy, include this exact spot."""
    text = hit.string.translate(QUOTES).lower()
    start, end = hit.span()
    for claim, source in claims.items():
        if source and claim and any(m.start() <= start and end <= m.end() for m in
                                   re.finditer(re.escape(claim.translate(QUOTES).lower()), text)):
            return source
    return None


def _reassurance(text: str) -> re.Match | None:
    for line in text.translate(QUOTES).splitlines():  # one piece of copy at a time: a "No" above is not about this one
        for m in REASSURE.finditer(line):
            before, after = line[max(0, m.start() - 80):m.start()], line[m.end():m.end() + 80]
            if (NO_CATCH.match(after) or not DENIED_BEFORE.search(before)) and not DENIED_AFTER.match(after):
                return m
    return None


def _area(item: dict) -> int:
    box = item.get("box")
    return (box[2] - box[0]) * (box[3] - box[1]) if box else 0


def check(screen: dict, claims: dict | None = None, seen: dict | None = None) -> dict:
    claims, seen, items = claims or {}, seen or {}, screen["items"]
    actions = [i for i in items if i["kind"] == "action" and not re.match(r"skip to\b", i["text"], re.I)]
    copy = [i for i in items if i["kind"] in ("heading", "text")]
    # Android dumps do not mark headings, so take the text with the most room per letter: the biggest type.
    headline = next((i for i in items if i["kind"] == "heading"), None) or max(
        copy, key=lambda i: _area(i) / len(i["text"]), default=None)
    blob = "\n".join(i["text"] for i in copy + actions)
    # The main action is the largest one. Without a layout nobody can say which that is.
    main = max(actions, key=_area) if actions else None
    out: list[dict] = []

    def add(name, result, evidence, fix=""):
        out.append({"check": name, "result": {True: "pass", False: "fail", None: "unknown"}[result],
                    "evidence": evidence, "fix": "" if result else fix})

    def eyes(name, key, question, fix):
        value = seen.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], bool) and value[1]:
            add(name, value[0], value[1], fix)
        else:
            add(name, None, f"Needs someone to look: {question}", f"Look, then pass --seen with \"{key}\".")

    words = len(headline["text"].split()) if headline else 0
    add("Headline is short", bool(headline) and words <= 10,
        f"{words} words: {headline['text']!r}" if headline else "No headline found", "One promise in 10 words or fewer.")
    eyes("Picture shows the change", "transformation", "is the before and the after both on screen?",
         "Show the input and the result together. A result alone could be any photo.")
    eyes("Shows more than one outcome", "range", "can a newcomer see that it does several things?",
         "Show at least three different results, or let people switch between them.")

    if main and not main.get("box"):
        def without_layout(name, bad, evidence, fix):
            add(name, False if bad else None, evidence if bad else "No layout in this input",
                fix if bad else "Use `probe` in a browser.")
        names = [a["text"] for a in actions]
        without_layout("Main button says what you get", all(GENERIC.match(n) for n in names), f"All are generic: {names[:3]}",
                       "Name the gain, such as \"Try it free\", not the mechanism.")
        without_layout("Something to try before signing in", all(SIGN_IN.search(n) for n in names), "Every action is a sign-in",
                       "Let people touch an example before asking for an account.")
        without_layout("Main button is on the first screen", False, "", "")
        without_layout("Main button is easy to tap", False, "", "")
    elif main:
        add("Main button says what you get", not GENERIC.match(main["text"]), repr(main["text"]),
            "Name the gain, such as \"Try it free\", not the mechanism.")
        previews = [a["text"] for a in actions if not SIGN_IN.search(a["text"])]
        add("Something to try before signing in", bool(previews),
            f"Without an account: {previews[:3]}" if previews else "Every action is a sign-in",
            "Let people touch an example before asking for an account.")
        box = main["box"]
        wide, high = screen["width"], screen["height"]
        on_screen = (box[0] >= 0 and box[1] >= 0 and box[2] <= wide and box[3] <= high) if wide and high else None
        add("Main button is on the first screen", on_screen,
            f"right edge {box[2]} of {wide or 'unknown'}, bottom {box[3]} of {high or 'unknown'}",
            "Fit all of it on the screen without scrolling.")
        tall = (box[3] - box[1]) / screen["density"]
        add("Main button is easy to tap", tall >= 48, f"{tall:.0f} units tall (48 needed)", "Make it at least 48 tall.")
    else:
        add("Main button says what you get", False, "No button or link found", "Add one clear action.")

    offers = [i["text"] for i in copy + actions if OFFER.search(i["text"])]
    concrete = [t for t in offers if any(OFFER.search(s) and NUMBER.search(s) for s in re.split(r"[.!?·\n]", t))]
    add("Offer has a number", bool(concrete), (concrete or offers or ["No offer in the copy"])[0],
        "Say how much: \"4 free previews a month\", not \"free credits\".")
    calm = _reassurance(blob)
    add("Takes away a worry", bool(calm), repr(calm.group(0)) if calm else "Nothing about cost, card or privacy",
        "Answer the first worry beside the button, if it is true.")

    loose, sourced = [], []
    for item in copy + actions:
        for hit in [*NUMBER.finditer(item["text"]), *SUPERLATIVE.finditer(item["text"])]:
            phrase = hit.group(0).strip(" .,")
            source = _source_for(hit, claims)
            (sourced if source else loose).append(f"{phrase!r} in {item['text']!r}" + (f" <- {source}" if source else ""))
    add("Every claim has a source", not loose, "; ".join(loose or sourced) or "No numbers or superlatives used",
        "Add the source to --claims, or remove the claim.")
    pressure = [m for i in copy + actions for m in PRESSURE.finditer(i["text"])]
    unproven = [m.group(0) for m in pressure if not _source_for(m, claims)]
    add("No fake pressure", not unproven, ", ".join(unproven) or ("All sourced" if pressure else "None found"),
        "Remove it unless the limit is real and sourced.")
    hype = sorted({m.group(0).lower() for m in HYPE.finditer(blob)})
    add("Plain words", not hype, ", ".join(hype) or "No filler words", "Replace with what it does.")

    judged = [c for c in out if c["result"] != "unknown"]
    passed = sum(c["result"] == "pass" for c in judged)
    looked = not any(c["result"] == "unknown" and c["evidence"].startswith("Needs someone") for c in out)
    return {"score": round(100 * passed / len(judged)) if looked else None, "passed": passed,
            "judged": len(judged), "total": len(out), "checks": out}


def show(report: dict) -> str:
    head = f"{report['passed']} of {report['judged']} judged checks pass ({report['total'] - report['judged']} not judged)"
    lines = [head + (f", score {report['score']}/100" if report["score"] is not None else ", no score until someone looks at the picture")]
    for c in sorted(report["checks"], key=lambda c: ["fail", "unknown", "pass"].index(c["result"])):
        lines.append(f"  {c['result'].upper():7} {c['check']}: {c['evidence']}")
        if c["fix"]:
            lines.append(f"          fix: {c['fix']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe")
    run = sub.add_parser("check")
    source = run.add_mutually_exclusive_group(required=True)
    for flag in ("--url", "--html", "--android", "--screen"):
        source.add_argument(flag)
    run.add_argument("--density", type=int, default=160, help="Android dpi, from `adb shell wm density`")
    run.add_argument("--claims")
    run.add_argument("--seen")
    run.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "probe":
        print(PROBE)
        return 0

    def load(path):
        with open(path, encoding="utf-8-sig") as handle:
            return handle.read()

    if args.android:
        screen = read_android(load(args.android), args.density)
    elif args.screen:
        screen = validate(json.loads(load(args.screen)))
    else:
        screen = read_html(fetch(args.url) if args.url else load(args.html))
    if not screen["items"]:
        print("Nothing readable found. A page drawn by JavaScript needs `probe` in a browser.", file=sys.stderr)
        return 2
    report = check(screen, json.loads(load(args.claims)) if args.claims else None,
                   json.loads(load(args.seen)) if args.seen else None)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else show(report))
    return 1 if any(c["result"] == "fail" for c in report["checks"]) else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
