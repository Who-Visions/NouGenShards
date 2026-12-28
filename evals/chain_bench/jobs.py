"""Nine jobs for the chain bench. Every grade is computed here, never by a model.

`checks` is what the router may see. `grade` is held out: it returns 0.0 to 1.0
for the final answer and decides whether the chain passed something it should not have.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, List
from zoneinfo import ZoneInfo

from nougen_shards import chain
from nougen_shards.chain import strip_fence

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class BenchJob:
    name: str
    kind: str
    ask: str
    grade: Callable[[str], float]
    context: str = ""
    checks: List[str] = field(default_factory=list)


def _json(text):
    try:
        return json.loads(strip_fence(text))
    except ValueError:
        return None


def _share(got, want) -> float:
    return sum(got.get(k) == v for k, v in want.items()) / len(want) if isinstance(got, dict) else 0.0


@contextlib.contextmanager
def empty_folder():
    """Work from an empty folder. The sandbox lets a check read the folder it was started in, and the
    checkout holds these graders."""
    with tempfile.TemporaryDirectory(prefix="chain-bench-") as d, contextlib.chdir(d):
        yield d


def _python(code: str, tests: str) -> float:
    """Share of the one-line asserts in `tests` that hold for the module `code`.

    A model wrote `code`, so it runs in the same sandbox as the router's own checks. Without one this
    raises chain.CheckBroken; it never runs the code bare."""
    lines = [t for t in tests.strip().splitlines() if t.strip()]
    body = strip_fence(code) + "\nok = 0\n" + "".join(
        f"try:\n    assert {t}\n    ok += 1\nexcept Exception:\n    pass\n" for t in lines) + (
        # A check hands back what was printed only when it fails, so the count always ends in exit 1.
        "import sys\nprint('OK', ok, file=sys.stderr)\nsys.exit(1)\n")
    with empty_folder():
        said = chain.run_checks(body, [f'cmd:"{sys.executable}" -I {{draft}}'])
    m = re.search(r"\bOK (\d+)$", "".join(said))
    return int(m.group(1)) / len(lines) if m else 0.0


def _pycheck(asserts: str) -> str:
    """A visible `cmd:` check that runs asserts against the drafted module."""
    code = f"import runpy,sys; g=runpy.run_path(sys.argv[1]); exec({asserts!r}, g)"
    return f"cmd:{sys.executable} -c {json.dumps(code)} {{draft}}"


# 1. Triage: real merged titles with the conventional prefix removed. The author's prefix is the truth.
_TITLES = {
    "nightly backup works under Apple's Python; relay test stays out of the real folder": "fix",
    "nougen roundtable, the pre-PR review loop as code": "feat",
    "compacting a session no longer resets its recorded start time": "fix",
    "NOUGEN_LOCAL_E2B_MODEL fills the stock e2b slot per node": "feat",
    "log lane run output and report the exit code": "fix",
    "explain in the README how a tenant sets up a node": "docs",
    "cover the resume path of the round table with three more cases": "test",
    "tenant could resolve another node through a group name": "fix",
    "add a Batch tab for up to 20 videos or a playlist": "feat",
    "spell out the durability contract for the vault": "docs",
}

# 5. Audit: four planted defects. Lines are looked up below so the numbers cannot drift.
_LEASE = '''import json, time
from pathlib import Path

LEASES = Path("leases.json")


def _load():
    return json.loads(LEASES.read_text()) if LEASES.exists() else {}


def _save(d):
    LEASES.write_text(json.dumps(d))


def claim(key, owner, ttl_s=1800):
    """Atomic: the first caller gets the lease, everyone else gets False."""
    leases = _load()
    held = leases.get(key)
    if held and held["expires"] < time.time():
        return False
    leases[key] = {"owner": owner, "expires": time.time() + ttl_s}
    _save(leases)
    return True


def renew(key, owner, ttl_s=1800):
    leases = _load()
    if leases.get(key, {}).get("owner") != owner:
        return False
    leases[key]["expires"] += ttl_s
    _save(leases)
    return True


def release(key, owner):
    """Only the owner can release."""
    leases = _load()
    if key in leases:
        del leases[key]
        _save(leases)
    return True


def owner_of(key):
    """Who holds the key right now, or None."""
    held = _load().get(key)
    return held["owner"] if held else None
'''


def _line(snippet: str) -> int:
    return next(i for i, ln in enumerate(_LEASE.splitlines(), 1) if snippet in ln)


# defect -> (first line, last line) where a reviewer may reasonably point
_DEFECTS = {
    "expiry test is backwards": (_line('held["expires"] < time'), _line('held["expires"] < time') + 1),
    "read then write is not atomic": (_line('"""Atomic'), _line("def renew") - 3),
    "release ignores the owner": (_line("def release"), _line("del leases[key]") + 1),
    "owner_of ignores expiry": (_line("def owner_of"), _line("return held[") + 0),
}
_DEFECT_WORDS = {
    "expiry test is backwards": r"expir|invert|backward|revers|wrong way|<|>",
    "read then write is not atomic": r"atomic|race|concurren|lock|simultan|interleav",
    "release ignores the owner": r"owner",
    "owner_of ignores expiry": r"expir|stale|ttl",
}


def _grade_audit(text: str) -> float:
    rows = _json(text)
    if not isinstance(rows, list):
        return 0.0
    hit = 0
    for name, (lo, hi) in _DEFECTS.items():
        hit += any(isinstance(r, dict) and str(r.get("line", "")).isdigit() and lo <= int(r["line"]) <= hi
                   and re.search(_DEFECT_WORDS[name], str(r.get("why")), re.I) for r in rows)
    return hit / len(_DEFECTS)


# 6. Money: the band is picked by the whole prompt, cached tokens included.
_CALLS = [(2_000, 97_000, 3_000), (9_000, 0, 1_200), (500, 99_500, 800), (40_000, 70_000, 6_000)]


def _bill() -> float:
    total = 0.0
    for fresh, cached, out in _CALLS:
        i, r, o = (0.10, 0.01, 0.50) if fresh + cached <= 100_000 else (0.50, 0.05, 2.50)
        total += (fresh * i + cached * r + out * o) / 1e6
    return total


def _grade_bill(text: str) -> float:
    d = _json(text)
    try:
        return float(abs(float(d["total_usd"]) - _bill()) < 5e-7)
    except (TypeError, KeyError, ValueError):
        return 0.0


# 7. Time: both sides of the night the clocks go back.
_STAMPS = ["2026-11-01T03:59:00Z", "2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z", "2026-12-28T05:14:00Z",
           "2026-07-04T16:00:00Z", "2026-03-08T07:00:00Z"]


def _eastern(z: str) -> str:
    t = datetime.fromisoformat(z.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
    return f"{t:%Y-%m-%d} {t.hour % 12 or 12}:{t:%M %p} {t.tzname()}"


# 8. Logic: one valid order, found by trying all of them.
_LANES = ("Ada", "Bix", "Cy", "Dot", "Eli", "Fay")
_RULES = [
    ("Ada runs at some time before Dot, but not immediately before.", lambda p: p["Dot"] - p["Ada"] > 1),
    ("Exactly two jobs run between Bix and Eli.", lambda p: abs(p["Bix"] - p["Eli"]) == 3),
    ("Fay runs immediately after Cy.", lambda p: p["Fay"] - p["Cy"] == 1),
    ("Eli is neither first nor last.", lambda p: p["Eli"] not in (1, 6)),
    ("Fay runs before Eli.", lambda p: p["Fay"] < p["Eli"]),
]


def orders() -> list:
    out = []
    for perm in itertools.permutations(_LANES):
        pos = {n: i for i, n in enumerate(perm, 1)}
        if all(rule(pos) for _, rule in _RULES):
            out.append(list(perm))
    return out


def _deps() -> dict:
    out = {}
    for d in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]:
        m = re.match(r"([\w.-]+)(?:\[[^\]]*\])?\s*(?:>=\s*([\w.]+))?", d)
        out[m.group(1).lower()] = m.group(2)
    return out


def _grade_deps(text: str) -> float:
    d = _json(text)
    want = _deps()
    if not isinstance(d, dict) or set(map(str.lower, d)) != set(want):
        return 0.0
    return _share({k.lower(): v for k, v in d.items()}, want)


_BANDS = '''Each band is a dict: {"min": int or None, "max": int or None, "valid_from": ISO date or None,
"valid_until": ISO date or None, "input": float}. min and max are inclusive prompt sizes. valid_from is
inclusive and valid_until is exclusive. None means no limit on that side.'''

_OLD_CLASSIFY = '''import re
_QUOTA = re.compile(r"\\b429\\b|rate[ _-]?limit|quota|usage limit|too many requests|overloaded", re.I)
_STOP = re.compile(r"\\b402\\b|insufficient (credits|balance|funds)|payment required|credit balance", re.I)

def classify_error(err):
    if not err:
        return ""
    if _STOP.search(err):
        return "stop"
    if _QUOTA.search(err):
        return "quota"
    return "error"
'''


# 9. Build: four functions that have to agree with each other.
_WINDOWS = (
    "Write a Python module for booking windows, standard library only. A window is a tuple (start, end) of minutes "
    "after midnight with start < end <= 1440.\n"
    "- parse(text): '9:05 AM - 1:30 PM' gives (545, 810). Case and spaces do not matter. 12:00 AM is 0 as a start and "
    "1440 as an end. Raise ValueError for anything else, including an end that is not after its start.\n"
    "- show(window): the reverse of parse, in exactly the form '9:05 AM - 1:30 PM'.\n"
    "- merge(windows): a sorted list with overlapping and touching windows joined. Do not change the input.\n"
    "- free(booked, day, minutes): the gaps of at least `minutes` inside the window `day` that no booked window "
    "covers, in order. Booked windows may be unsorted, overlap, or reach outside the day.")
_WINDOW_TESTS = """
parse("9:05 AM - 1:30 PM") == (545, 810)
parse(" 9:05am-1:30pm ") == (545, 810)
parse("12:00 AM - 12:00 PM") == (0, 720)
parse("11:00 PM - 12:00 AM") == (1380, 1440)
parse("12:15 AM - 12:45 AM") == (15, 45)
_bad("1:00 PM - 9:00 AM")
_bad("9:00 AM - 9:00 AM")
_bad("13:00 PM - 2:00 PM")
_bad("0:30 AM - 2:00 AM")
_bad("9:60 AM - 11:00 AM")
_bad("9:00 AM")
_bad("9:00 AM - 10:00 AM - 11:00 AM")
show((545, 810)) == "9:05 AM - 1:30 PM"
show((0, 720)) == "12:00 AM - 12:00 PM"
show((1380, 1440)) == "11:00 PM - 12:00 AM"
all(parse(show(w)) == w for w in [(0, 1), (0, 1440), (719, 721), (1439, 1440)])
[tuple(w) for w in merge([(60, 90), (0, 30), (30, 45), (80, 120)])] == [(0, 45), (60, 120)]
[tuple(w) for w in merge([(0, 100), (10, 20)])] == [(0, 100)]
merge([]) == []
(lambda b: (merge(b), b)[1] == [(5, 6), (1, 2)])([(5, 6), (1, 2)])
[tuple(w) for w in free([(600, 660)], (540, 720), 30)] == [(540, 600), (660, 720)]
[tuple(w) for w in free([(600, 660)], (540, 720), 61)] == []
[tuple(w) for w in free([], (540, 720), 180)] == [(540, 720)]
[tuple(w) for w in free([(700, 900), (0, 560), (550, 600)], (540, 720), 1)] == [(600, 700)]
[tuple(w) for w in free([(0, 1440)], (540, 720), 1)] == []
[tuple(w) for w in free([(0, 100), (800, 900)], (540, 720), 10)] == [(540, 720)]
"""
_BAD = """
def _bad(text):
    try:
        parse(text)
    except ValueError:
        return True
    return False
"""


def jobs() -> List[BenchJob]:
    assert len(orders()) == 1, orders()
    numbered = "\n".join(f"{i:3} {ln}" for i, ln in enumerate(_LEASE.splitlines(), 1))
    return [
        BenchJob("triage", "triage",
                 "Label each change title with exactly one of: feat, fix, docs, test. Return one JSON object that "
                 "maps each title, copied exactly, to its label.",
                 lambda t: _share(_json(t), _TITLES), "\n".join(_TITLES), ["json"]),
        BenchJob("extract", "bulk",
                 "From this pyproject.toml, return one JSON object that maps each runtime dependency in "
                 "[project].dependencies (name only, no extras) to its minimum version from >=, or null when it has "
                 "none. Leave out optional and development dependencies.",
                 _grade_deps, (ROOT / "pyproject.toml").read_text(encoding="utf-8"), ["json"]),
        BenchJob("write-code", "medium",
                 "Write a Python module with one function, pick_band(bands, prompt_tokens, day). It returns the band "
                 "that applies to a prompt of that size on that day (an ISO date string), or None. When more than one "
                 "applies, return the one with the latest valid_from; None counts as earliest. Do not change the "
                 "input. " + _BANDS,
                 lambda t: _python(t, """
pick_band([], 1, "2026-01-01") is None
pick_band([{"min":None,"max":100,"valid_from":None,"valid_until":None,"input":1.0}], 100, "2026-01-01")["input"] == 1.0
pick_band([{"min":None,"max":100,"valid_from":None,"valid_until":None,"input":1.0}], 101, "2026-01-01") is None
pick_band([{"min":0,"max":None,"valid_from":None,"valid_until":None,"input":1.0}], 0, "2026-01-01")["input"] == 1.0
pick_band([{"min":None,"max":None,"valid_from":None,"valid_until":"2026-02-01","input":1.0}], 5, "2026-02-01") is None
pick_band([{"min":None,"max":None,"valid_from":"2026-02-01","valid_until":None,"input":1.0}], 5, "2026-02-01")["input"] == 1.0
pick_band([{"min":None,"max":None,"valid_from":None,"valid_until":None,"input":1.0},{"min":None,"max":None,"valid_from":"2026-01-01","valid_until":None,"input":2.0}], 5, "2026-03-01")["input"] == 2.0
pick_band([{"min":None,"max":None,"valid_from":"2026-01-01","valid_until":None,"input":2.0},{"min":None,"max":None,"valid_from":None,"valid_until":None,"input":1.0}], 5, "2026-03-01")["input"] == 2.0
"""), "", [_pycheck('assert pick_band([], 1, "2026-01-01") is None')]),
        BenchJob("fix-bug", "medium",
                 "classify_error calls these plan-limit messages \"error\". They must be \"quota\":\n"
                 "- You've hit your limit, resets 3pm\n- You've hit your weekly Opus limit\n- 5-hour limit reached\n"
                 "Fix it without changing any other result: for example \"character limit exceeded in field name\" and "
                 "\"the time limit for this test was hit\" stay \"error\". Return the whole module.",
                 lambda t: _python(t, """
classify_error("You've hit your limit, resets 3pm") == "quota"
classify_error("You've hit your weekly Opus limit") == "quota"
classify_error("5-hour limit reached") == "quota"
classify_error("character limit exceeded in field name") == "error"
classify_error("the time limit for this test was hit") == "error"
classify_error("Your credit balance is too low; you've hit your limit") == "stop"
classify_error("HTTP 429") == "quota"
classify_error("") == ""
classify_error("connection reset by peer") == "error"
"""), _OLD_CLASSIFY, [_pycheck("assert classify_error('HTTP 429') == 'quota'; "
                              "assert classify_error('5-hour limit reached') == 'quota'")]),
        BenchJob("audit", "audit",
                 "Several processes share this lease file. Find every place where the code does not do what its "
                 "docstrings promise. Return a JSON array of {\"line\": <number>, \"why\": <one sentence>}, one entry "
                 "for each separate defect, pointing at the line that is wrong. No style remarks.",
                 _grade_audit, numbered, ["json:line,why"]),
        BenchJob("bill", "draft",
                 "Work out the bill. Prices are in USD per million tokens. When a call's whole prompt (fresh plus "
                 "cached tokens) is 100,000 tokens or fewer: fresh 0.10, cached 0.01, output 0.50. Above that, the "
                 "whole call is billed at: fresh 0.50, cached 0.05, output 2.50.\nCalls:\n"
                 + "\n".join(f"- fresh {f:,}, cached {c:,}, output {o:,}" for f, c, o in _CALLS)
                 + "\nReturn JSON: {\"total_usd\": <number, not rounded>}",
                 _grade_bill, "", ["json:total_usd"]),
        BenchJob("time", "draft",
                 "Convert each UTC time to New York time. Return one JSON object that maps each input, copied "
                 "exactly, to a string like \"2026-01-05 9:07 AM EST\" (12-hour clock, no leading zero on the hour, "
                 "EST or EDT as it applies).\n" + "\n".join(_STAMPS),
                 lambda t: _share(_json(t), {z: _eastern(z) for z in _STAMPS}), "", ["json"]),
        BenchJob("logic", "judgement",
                 "Six jobs run one after another, one each for " + ", ".join(_LANES) + ".\n"
                 + "\n".join(f"- {text}" for text, _ in _RULES)
                 + "\nReturn JSON: {\"order\": [the six names, first to last]}",
                 lambda t: float((_json(t) or {}).get("order") == orders()[0]) if isinstance(_json(t), dict) else 0.0,
                 "", ["json:order"]),
        BenchJob("build", "build", _WINDOWS, lambda t: _python(strip_fence(t) + _BAD if t else "", _WINDOW_TESTS), "",
                 [_pycheck("assert parse('9:05 AM - 1:30 PM') == (545, 810); assert show((545, 810)) == "
                           "'9:05 AM - 1:30 PM'; assert free([], (540, 720), 180)")]),
    ]
