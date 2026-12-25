"""Check words before they go out: unsourced claims, fake pressure, filler, and platform length limits.

    python tools/market_copy.py draft.md --claims claims.json
    python tools/market_copy.py listing.json --as play-store --claims claims.json

listing.json: {"title": "...", "short": "..."}, or a list of texts for a slot that takes several.
A FIX must change before publishing. A LOOK is a phrase readers skip: a person decides.
Every limit below was read from the platform's own page on 2026-12-25; the page is named beside it.

Ideas adapted from adaptico-os and OpenAdKit (both MIT); see skills/nougen-market/SKILL.md.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from market_check import HYPE, NUMBER, PRESSURE, SUPERLATIVE, _source_for  # noqa: E402

FILLER = re.compile(r"\b(in today's (\w+[- ]?){1,3}(world|landscape|market)|look no further|take \w+ [\w ]{1,30}to the next level|"
                    r"at the end of the day|say goodbye to|whether you're an? [^.!?\n]{1,40} or an? |we've got you covered|"
                    r"one[- ]stop shop|the possibilities are endless|gone are the days|harness the power|a wide range of|"
                    r"here's the thing|let that sink in|it's (important|worth) (to note|noting)|not only [^.!?\n]{1,60} but also|"
                    r"(it's|this is|this isn't|it isn't) (not )?just (an? )?[^.!?\n]{1,50}[.,;:] ?(it's|this is)|"
                    r"without further ado|i hope this (email|message) finds you well)", re.I)
BORROWED = re.compile(r"\b(studies|research) (shows?|suggests?|proves?)\b|\bexperts (agree|say|recommend)\b|\bwidely regarded as\b|"
                      r"\b(everyone|everybody) (loves|is talking)\b", re.I)


def wide(text: str) -> int:
    """Google Ads counts each double-width character as 2."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


# The characters X counts as 1; it counts every other one as 2, including the euro sign, bullets and arrows.
X_SINGLE = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
_IN_PATH, _ENDS_PATH = r"a-z0-9=_#/+\-\u00c0-\u024f\u0400-\u04ff", r"a-z0-9=_#/&\-"
_PATH = (rf"(?::\d+)?(?:/(?:[{_IN_PATH}!*';:,.$%\[\]~@|&()]*(?:[{_IN_PATH}]|\([^()\s]*\)))?)?"
         rf"(?:\?[{_ENDS_PATH}!?*'();:+$%\[\].,~|@]*[{_ENDS_PATH}])?")
X_LINK = re.compile(rf"(?<![a-z0-9@$#])https?://(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{{2,}}{_PATH}"
                    rf"|(?<![a-z0-9_@$#./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{{2,}}(?![a-z0-9@+-]){_PATH}", re.I)


def on_x(text: str) -> int:
    """X counts any link as 23, with or without https. This leans high: joined emoji, and names like node.js, count extra."""
    text = X_LINK.sub("x" * 23, unicodedata.normalize("NFC", text))
    return sum(1 if any(low <= ord(c) <= high for low, high in X_SINGLE) else 2 for c in text)


def utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


ADS = "support.google.com/google-ads/answer/7684791"
PLAY = "support.google.com/googleplay/android-developer/answer/9859152"
APPLE = "developer.apple.com/app-store/product-page"
APPLE_VERSION = "developer.apple.com/help/app-store-connect/reference/app-information/platform-version-information"
# slot: (longest, how to count, where it says so)
LIMITS = {
    "google-ad": {"headlines": (30, wide, ADS), "descriptions": (90, wide, ADS), "paths": (15, wide, ADS)},
    "play-store": {"title": (30, len, PLAY), "short": (80, len, PLAY), "full": (4000, len, PLAY)},
    "app-store": {"name": (30, len, APPLE), "subtitle": (30, len, APPLE), "promo": (170, len, APPLE),
                  "keywords": (100, utf8_bytes, f"in bytes, not characters: {APPLE_VERSION}"),
                  "description": (4000, len, APPLE_VERSION)},
    "x": {"post": (280, on_x, "docs.x.com/fundamentals/counting-characters; github.com/twitter/twitter-text config/v3.json")},
}


def lint(text: str, claims: dict | None = None, where: str = "line") -> list[dict]:
    claims, out, fenced = claims or {}, [], False
    for n, raw in enumerate(text.splitlines(), 1):
        if raw.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = re.sub(r"[\u2018\u2019]", "'", raw)
        line = re.sub(r"^[\s>]*(?:#+|[-*+]|\d+[.)])\s+", "", line)  # list and heading marks are not copy
        line = re.sub(r"\]\([^)\s]*\)|https?://\S+", " ", line)
        place = f"{where} {n}" if where == "line" else where

        def add(level, hit, why):
            out.append({"level": level, "where": place, "text": hit.group(0).strip(" .,"), "why": why})
        for pattern, why in ((NUMBER, "claim with no source"), (SUPERLATIVE, "claim with no source"),
                             (PRESSURE, "pressure with no source"), (BORROWED, "names nobody: say who, with a link, or cut it")):
            for hit in pattern.finditer(line):
                if not _source_for(hit, claims):
                    add("FIX", hit, why)
        for pattern, why in ((HYPE, "empty word: say what it does"), (FILLER, "stock phrase: cut it or be specific")):
            for hit in pattern.finditer(line):
                add("LOOK", hit, why)
    return out


def fit(listing: dict, platform: str, claims: dict | None = None) -> list[dict]:
    slots, out = LIMITS[platform], []
    if not isinstance(listing, dict) or not listing:
        raise SystemExit(f"{platform} needs an object with any of: {', '.join(slots)}")
    for slot, value in listing.items():
        if slot not in slots:
            raise SystemExit(f"{platform} has no slot {slot!r}. Use: {', '.join(slots)}")
        texts = value if isinstance(value, list) else [value]
        if not texts or not all(isinstance(t, str) and t.strip() for t in texts):
            raise SystemExit(f"{slot} must be text, or a list of texts, with none empty")
        longest, count, source = slots[slot]
        for n, text in enumerate(texts, 1):
            where = f"{slot} {n}" if isinstance(value, list) else slot
            if (size := count(text)) > longest:
                out.append({"level": "FIX", "where": where, "text": text, "why": f"{size} long, limit {longest} ({source})"})
            out += lint(text, claims, where)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file")
    parser.add_argument("--as", dest="platform", choices=LIMITS)
    parser.add_argument("--claims")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        text = Path(args.file).read_text(encoding="utf-8-sig")
        claims = json.loads(Path(args.claims).read_text(encoding="utf-8-sig")) if args.claims else {}
        found = fit(json.loads(text), args.platform, claims) if args.platform else lint(text, claims)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Could not read the input: {error}") from error
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
    else:
        for f in sorted(found, key=lambda f: f["level"]):
            print(f"{f['level']:4} {f['where']}: {f['text']!r}, {f['why']}")
        print(f"{sum(f['level'] == 'FIX' for f in found)} to fix, {sum(f['level'] == 'LOOK' for f in found)} to look at")
    return int(any(f["level"] == "FIX" for f in found))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
