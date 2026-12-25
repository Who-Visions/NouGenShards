"""Marketing arithmetic: is a test big enough, did it work, does the price pay, do AI answers name us.

    python tools/market_numbers.py abtest --rate 2 --lift 25 --daily 300
    python tools/market_numbers.py abresult --a 40/2000 --b 62/2000
    python tools/market_numbers.py unit --price 9.99 --cost 2 --churn 8 --free-cost 0.16 --convert 3
    python tools/market_numbers.py answers --log now.csv [--before then.csv] --brand Yuki --domain yuki.example
    python tools/market_numbers.py gaps --assets assets.csv --audiences cosplayer,parent --stages discover,try,pay

Nothing is assumed: a number you do not have is left out, and so is every answer that needs it.
Where the data can not settle a question the result says so, instead of printing a change that
could be chance.

answers log: engine, prompt_id, brands_mentioned, sources_cited (lists separated by ;). One row per answer.
assets file: name, audience, stage, status, link. Only status "live" with a link counts as covered.

Ideas adapted from adaptico-os, OpenAdKit, babel-system and seo-geo-ai-marketing-kit (all MIT);
see skills/nougen-market/SKILL.md. The code is new.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import defaultdict
from statistics import NormalDist

Z95 = NormalDist().inv_cdf(0.975)
FEW_PROMPTS = 10  # below this, resampling prompts says little about anything
FEW_EVENTS = 10
RESAMPLES = 2000


def stop(why: str):
    raise SystemExit(why)


# --- tests ---

def sample_size(rate: float, lift: float, power: float = 0.8) -> int:
    """People per version to notice a relative lift: two-sided 5%, two proportions."""
    p1, p2 = rate / 100, rate / 100 * (1 + lift / 100)
    if not (0 < p1 < 1 and 0 < p2 < 1 and p1 != p2 and 0 < power < 1):
        stop("--rate and the lifted rate must be between 0 and 100 percent, --lift must not be 0")
    mean = (p1 + p2) / 2
    top = (Z95 * math.sqrt(2 * mean * (1 - mean))
           + NormalDist().inv_cdf(power) * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2)))
    return math.ceil((top / (p2 - p1)) ** 2)


def _wilson(hits: int, total: int) -> tuple[float, float]:
    p, z2 = hits / total, Z95 ** 2
    middle, half = p + z2 / (2 * total), Z95 * math.sqrt(p * (1 - p) / total + z2 / (4 * total ** 2))
    return (middle - half) / (1 + z2 / total), (middle + half) / (1 + z2 / total)


def ab_result(a: tuple[int, int], b: tuple[int, int]) -> dict:
    """B against A, with Newcombe's interval for the difference (it holds up for small rates)."""
    pa, pb = a[0] / a[1], b[0] / b[1]
    (la, ua), (lb, ub) = _wilson(*a), _wilson(*b)
    low = pb - pa - math.hypot(pb - lb, ua - pa)
    high = pb - pa + math.hypot(ub - pb, pa - la)
    if min(a[0], b[0], a[1] - a[0], b[1] - b[0]) < FEW_EVENTS:
        verdict = f"too early: each version needs at least {FEW_EVENTS} of each outcome"
    elif low > 0 or high < 0:
        verdict = "B is better" if low > 0 else "A is better"
    else:
        verdict = "not settled: the difference could be chance"
    return {"a_pct": pa * 100, "b_pct": pb * 100, "change_points": (pb - pa) * 100,
            "likely_range_points": [low * 100, high * 100], "verdict": verdict}


# --- price ---

def unit(price: float, cost: float | None = None, churn: float | None = None, spend: float | None = None,
         customers: float | None = None, free_cost: float | None = None, convert: float | None = None) -> dict:
    """What one paying customer is worth each month, and what getting one costs."""
    if price <= 0 or (cost is not None and cost < 0):
        stop("--price must be more than 0 and --cost 0 or more")
    for name, value, top in (("churn", churn, 100), ("convert", convert, 100), ("customers", customers, math.inf)):
        if value is not None and not 0 < value <= top:
            stop(f"--{name} must be more than 0" + (" and at most 100" if top == 100 else ""))
    for name, value in (("spend", spend), ("free-cost", free_cost)):
        if value is not None and value < 0:
            stop(f"--{name} must be 0 or more")
    if (spend is None) != (customers is None):
        stop("--spend and --customers go together")
    if (free_cost is None) != (convert is None):
        stop("--free-cost and --convert go together")
    keeps, out = None if cost is None else price - cost, {}
    if keeps is not None:
        out["keeps_per_month"] = keeps
        if keeps <= 0:
            out["verdict"] = "loses money on every customer; more customers make it worse"
            return out
        out["break_even_return_on_ads"] = price / keeps
    parts = []
    if spend is not None:
        out["ads_per_customer"] = spend / customers
        parts.append(out["ads_per_customer"])
    if free_cost is not None:
        # Everyone who tries for free is paid for by the few who go on to buy.
        out["free_plan_per_customer"] = free_cost * 100 / convert
        parts.append(out["free_plan_per_customer"])
    if churn is not None:
        out["months_kept"] = 100 / churn
        if keeps is not None:
            out["lifetime_keeps"] = keeps * 100 / churn
    if parts:
        out["cost_to_get_one"] = sum(parts)
        if keeps is not None:
            out["months_to_pay_back"] = sum(parts) / keeps
            if churn is not None:
                out["verdict"] = ("pays back" if out["lifetime_keeps"] > sum(parts)
                                  else "never pays back: customers leave first")
    if keeps is None:
        out["not_worked_out"] = "what a customer is worth and whether it pays back: needs --cost (0 if serving one is free)"
    return out


# --- AI answers ---

def _host(source: str) -> str:
    return source.split("://")[-1].split("/")[0].split(":")[0].removeprefix("www.")


def _cells(value: str | None) -> set[str]:
    return {part.strip().lower() for part in (value or "").split(";") if part.strip()}


def _tally(rows: list[dict], brands: list[str], domains: list[str]) -> dict[str, list[int]]:
    """prompt -> [answers, answers naming us, all names, our names, all sources, our sources]"""
    us, homes = {b.lower() for b in brands}, [_host(d.lower()) for d in domains]
    out: dict[str, list[int]] = defaultdict(lambda: [0] * 6)
    for row in rows:
        names = _cells(row["brands_mentioned"])
        sources = [_host(s) for s in _cells(row["sources_cited"])]
        named = bool(names & us)
        ours = sum(any(s == h or s.endswith("." + h) for h in homes) for s in sources)
        # With no site to look for, whose source it is can not be known, so none are counted.
        for i, add in enumerate((1, named, len(names - us) + named, named, len(sources) if homes else 0, ours)):
            out[row["prompt_id"]][i] += add
    return out


RATES = {"Answers that name us": (1, 0), "Our share of names": (3, 2), "Our share of sources": (5, 4)}


def _rates(tallies) -> dict[str, float | None]:
    total = [sum(column) for column in zip(*tallies)] or [0] * 6
    return {name: 100 * total[top] / total[of] if total[of] else None for name, (top, of) in RATES.items()}


def answers(rows: list[dict], brands: list[str], domains: list[str], before: list[dict] | None = None) -> dict:
    dice, draws = random.Random(0), defaultdict(list)
    domains = [home for d in domains if (home := _host(d.strip().lower()))]

    def missing(name, otherwise):
        return "unknown: needs --domain" if name == "Our share of sources" and not domains else otherwise

    def resample(prompts, measure):
        """95% range per rate. Answers to one prompt move together, so draw whole prompts, not answers."""
        for _ in range(RESAMPLES if len(prompts) >= FEW_PROMPTS else 0):
            for name, value in measure(dice.choices(prompts, k=len(prompts))).items():
                if value is not None:
                    draws[name].append(value)
        return {name: (sorted(v)[int(0.025 * len(v))], sorted(v)[int(0.975 * len(v)) - 1])
                for name, v in draws.items() if len(v) == RESAMPLES}

    if before is None:
        tally = _tally(rows, brands, domains)
        rates = _rates(tally.values())
        spread = resample(sorted(tally), lambda pick: _rates([tally[p] for p in pick]))

        def likely(name):
            if name not in spread:
                return missing(name, f"unknown: needs {FEW_PROMPTS} prompts with data")
            low, high = spread[name]
            # Redrawing identical prompts only repeats them. That is no evidence the true rate is exactly 0 or 100.
            return [low, high] if low < high else "unknown: every prompt came out the same"
        return {"answers": len(rows), "prompts": len(tally),
                "rates": {name: {"percent": rates[name], "likely_range": likely(name)} for name in RATES}}

    def keyed(table):
        out = defaultdict(list)
        for row in table:
            out[row["engine"].strip().lower(), row["prompt_id"]].append(row)
        return out
    old, new = keyed(before), keyed(rows)
    # Only the same question to the same engine, asked equally often, is a fair comparison.
    shared = sorted(k for k in old.keys() & new.keys() if len(old[k]) == len(new[k]))
    then = _tally([r for k in shared for r in old[k]], brands, domains)
    now = _tally([r for k in shared for r in new[k]], brands, domains)
    prompts = sorted(then)
    was, are = _rates(then.values()), _rates(now.values())

    def move(pick):
        a, b = _rates([then[p] for p in pick]), _rates([now[p] for p in pick])
        return {n: None if a[n] is None or b[n] is None else b[n] - a[n] for n in RATES}
    spread = resample(prompts, move)
    out = {}
    for name in RATES:
        change = None if was[name] is None or are[name] is None else are[name] - was[name]
        row = {"before": was[name], "after": are[name], "change_points": change}
        if change is None:
            row["verdict"] = missing(name, "no data")
        elif name not in spread:
            row["verdict"] = f"too few prompts to tell ({len(prompts)}; need {FEW_PROMPTS})"
        else:
            low, high = spread[name]
            row["likely_range_points"] = [low, high] if low < high else "unknown: every prompt moved the same amount"
            row["verdict"] = "up" if low > 0 else "down" if high < 0 else "could be chance"
        out[name] = row
    return {"compared_pairs": len(shared), "left_out_pairs": len(old.keys() | new.keys()) - len(shared), "rates": out}


# --- campaign gaps ---

def gaps(rows: list[dict], audiences: list[str], stages: list[str]) -> dict:
    def norm(value):
        return (value or "").strip().lower()
    live = {(norm(r["audience"]), norm(r["stage"])) for r in rows if norm(r["status"]) == "live" and norm(r["link"])}
    known = {(norm(a), norm(s)) for a in audiences for s in stages}
    return {"covered": len(known & live), "of": len(known),
            "missing": [f"{a} / {s}" for a in audiences for s in stages if (norm(a), norm(s)) not in live],
            "live_without_link": [r["name"] for r in rows if norm(r["status"]) == "live" and not norm(r["link"])],
            "outside_the_plan": [r["name"] for r in rows if (norm(r["audience"]), norm(r["stage"])) not in known]}


# --- command line ---

def read_csv(path: str, needs: tuple[str, ...]) -> list[dict]:
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            missing = [c for c in needs if c not in (reader.fieldnames or [])]
            rows = [{c: row.get(c) or "" for c in needs} for row in reader] if not missing else []
    except (OSError, UnicodeDecodeError) as error:
        stop(f"Could not read {path}: {error}")
    if missing:
        stop(f"{path} is missing the columns: {', '.join(missing)}")
    if not rows:
        stop(f"{path} has no rows")
    return rows


def _pair(text: str) -> tuple[int, int]:
    try:
        hits, total = (int(part) for part in text.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError("write it as conversions/people, such as 40/2000") from None
    if not 0 <= hits <= total or total < 1:
        raise argparse.ArgumentTypeError("conversions must be between 0 and the number of people")
    return hits, total


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be an ordinary number")
    return value


def _list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _show(value, name: str = "", depth: int = 0) -> list[str]:
    pad, label = "  " * depth, name.replace("_", " ")
    if isinstance(value, dict):
        head = [f"{pad}{label}"] if name else []
        return head + [line for k, v in value.items() for line in _show(v, k, depth + bool(name))]
    if isinstance(value, list):
        value = (" to " if name.startswith("likely") else ", ").join(_text(v) for v in value) or "none"
    return [f"{pad}{label}: {_text(value)}"]


def _text(value) -> str:
    return "no data" if value is None else f"{value:.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("abtest", help="people needed before starting a test")
    p.add_argument("--rate", type=_number, required=True, help="percent who do it today")
    p.add_argument("--lift", type=_number, required=True, help="smallest relative change worth finding, in percent")
    p.add_argument("--daily", type=_number, help="people a day, both versions together")
    p = sub.add_parser("abresult", help="did the test settle it")
    p.add_argument("--a", type=_pair, required=True)
    p.add_argument("--b", type=_pair, required=True)
    p = sub.add_parser("unit", help="what a customer is worth and costs")
    p.add_argument("--price", type=_number, required=True, help="per month")
    p.add_argument("--cost", type=_number,
                   help="cost to serve one paying customer a month, fees included; without it nothing is said about paying back")
    p.add_argument("--churn", type=_number, help="percent who leave each month")
    p.add_argument("--spend", type=_number)
    p.add_argument("--customers", type=_number)
    p.add_argument("--free-cost", type=_number, help="total cost of one free user")
    p.add_argument("--convert", type=_number, help="percent of free users who pay")
    p = sub.add_parser("answers", help="do AI answers name and cite us")
    p.add_argument("--log", required=True)
    p.add_argument("--before")
    p.add_argument("--brand", action="append", required=True, help="repeat for other spellings of the same brand")
    p.add_argument("--domain", action="append", default=[])
    p = sub.add_parser("gaps", help="which audience has nothing live at which stage")
    p.add_argument("--assets", required=True)
    p.add_argument("--audiences", type=_list, required=True)
    p.add_argument("--stages", type=_list, required=True)
    args = parser.parse_args(argv)

    if args.command == "abtest":
        each = sample_size(args.rate, args.lift)
        report = {"people_per_version": each, "people_in_total": 2 * each}
        if args.daily is not None:
            if args.daily <= 0:
                stop("--daily must be more than 0")
            report["days"] = math.ceil(2 * each / args.daily)
    elif args.command == "abresult":
        report = ab_result(args.a, args.b)
    elif args.command == "unit":
        report = unit(args.price, args.cost, args.churn, args.spend, args.customers, args.free_cost, args.convert)
    elif args.command == "answers":
        needs = ("engine", "prompt_id", "brands_mentioned", "sources_cited")
        report = answers(read_csv(args.log, needs), args.brand, args.domain,
                         read_csv(args.before, needs) if args.before else None)
    else:
        report = gaps(read_csv(args.assets, ("name", "audience", "stage", "status", "link")), args.audiences, args.stages)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else "\n".join(_show(report)))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
