#!/usr/bin/env python3
"""Reversed invariants of a terminal coding-agent CLI, probed against the native `nougen` CLI.

Source studied: the public command reference of Antigravity CLI (slash commands, default key
bindings, startup flags, subcommands, settings keys). Per the remix doctrine we take the
IDEAS (the behavioural contract), never the expression: every statement below is written in
our own words, and nothing is copied from the reference. The provenance table in the generated
document says what was taken, how it was transformed and what remains open.

Each invariant is probed against the real argparse tree (`nougen_shards.cli.get_parser()`), so
the result is measured, not asserted. Status values:

  PASS     the native CLI satisfies the invariant
  PARTIAL  it satisfies part of it
  GAP      in scope and absent
  N/A      out of scope by design (the native CLI is a memory CLI, not an interactive TUI)
  MANUAL   cannot be probed from the parser (live behaviour); declared, not scored

Usage:
  python tools/cli_parity.py                 print the table and the score
  python tools/cli_parity.py --json          machine-readable
  python tools/cli_parity.py --markdown      the generated invariants document
  python tools/cli_parity.py --write-doc     rewrite docs/cli-parity/agent-cli-invariants.md
  python tools/cli_parity.py --strict        exit 1 if any in-scope GAP remains

Environment: NOUGEN_CLI_PARITY_MIN (float 0-1) sets the minimum coverage `--strict` accepts
(default 0, so `--strict` only fails on an unmet minimum when you set one).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "cli-parity" / "agent-cli-invariants.md"
STATUSES = ("PASS", "PARTIAL", "GAP", "N/A", "MANUAL")
SOURCE = "Antigravity CLI command reference (public docs)"

Result = Tuple[str, str]  # (status, detail)


# --------------------------------------------------------------------------- introspection
def _subparsers(parser: argparse.ArgumentParser) -> Dict[str, argparse.ArgumentParser]:
    out: Dict[str, argparse.ArgumentParser] = {}
    for action in parser._actions:  # noqa: SLF001 - argparse has no public listing API
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            out.update(action.choices)
    return out


def _flags(parser: argparse.ArgumentParser) -> set:
    found = set()
    for action in parser._actions:  # noqa: SLF001
        found.update(action.option_strings)
    return found


def _positionals(parser: argparse.ArgumentParser) -> List[str]:
    return [a.dest for a in parser._actions if not a.option_strings and a.dest != "help"]  # noqa: SLF001


def _sub(parser, name):
    return _subparsers(parser).get(name)


def _walk(parser, path=("nougen",)):
    """Yield (command path, parser) for the root and every nested subcommand, once each."""
    seen = set()
    stack = [(path, parser)]
    while stack:
        cur, sp = stack.pop()
        if id(sp) in seen:
            continue
        seen.add(id(sp))
        yield cur, sp
        for name, child in sorted(_subparsers(sp).items(), reverse=True):
            stack.append((cur + (name,), child))


def _all_flags(parser) -> set:
    found = set()
    for _path, sp in _walk(parser):
        found |= _flags(sp)
    return found


def _paths_with_flag(parser, flags, families=()) -> list:
    """Command paths carrying one of `flags`, limited to the named top-level command families.

    A flag name alone is not evidence (`--timeout` on `auth` says nothing about a one-shot run), so a
    nested match only counts inside the families an invariant explicitly names.
    """
    return [" ".join(path) for path, sp in _walk(parser)
            if len(path) > 1 and path[1] in families and set(flags) & _flags(sp)]


# --------------------------------------------------------------------------- probes
def has_sub(name: str, status_if: str = "PASS", detail: str = "", families: Tuple[str, ...] = ()) -> Callable:
    def probe(p) -> Result:
        if _sub(p, name):
            return status_if, detail or f"`nougen {name}`"
        nested = [" ".join(path) for path, _sp in _walk(p)
                  if len(path) > 2 and path[-1] == name and path[1] in families]
        if nested:
            return "PARTIAL", f"only nested, not top level: `{nested[0]}`"
        return "GAP", f"no `nougen {name}`"
    return probe


def has_flag(sub: str, flags: Tuple[str, ...], present: str = "PASS", also: Tuple[str, ...] = ()) -> Callable:
    def probe(p) -> Result:
        sp = _sub(p, sub)
        have = [f for f in flags if sp is not None and f in _flags(sp)]
        if have:
            return present, f"`nougen {sub}` has {', '.join(have)}"
        elsewhere = _paths_with_flag(p, flags, also)
        if elsewhere:
            return "PARTIAL", f"on `{elsewhere[0]}`, not on `nougen {sub}`"
        return "GAP", (f"no `nougen {sub}`" if sp is None else f"`nougen {sub}` lacks {'/'.join(flags)}")
    return probe


def chat_query(p) -> Result:
    sp = _sub(p, "chat")
    if sp is None:
        return "GAP", "no `nougen chat`"
    return ("PASS", "`nougen chat <query>` answers once and exits") if "query" in _positionals(sp) else ("GAP", "chat has no positional query")


def chat_formats(p) -> Result:
    sp = _sub(p, "chat")
    if sp is None:
        return "GAP", "no `nougen chat`"
    f = _flags(sp)
    if "--output-format" in f:
        return "PASS", "chat has --output-format"
    return ("PARTIAL", "chat has --json only; no stream format") if "--json" in f else ("GAP", "chat has no machine output")


def config_probe(p) -> Result:
    """Names alone are not evidence: `config set` once printed success and saved nothing. Measure the round trip."""
    sp = _sub(p, "config")
    if sp is None:
        return "GAP", "no `nougen config`"
    choices = set()
    for action in sp._actions:  # noqa: SLF001
        if getattr(action, "choices", None):
            choices |= set(action.choices)
    wanted = {"set", "get", "list", "unset"}
    got = choices & wanted
    if not wanted <= got:
        return "PARTIAL", f"config offers {sorted(got) or ['nothing']}; missing {sorted(wanted - got)}"
    try:
        from nougen_shards import user_config as uc
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            uc.set_value("parity_probe", 7, path)
            persisted = path.exists() and uc.get("parity_probe", path=path) == 7
            gone = uc.unset("parity_probe", path) and uc.get("parity_probe", default="absent", path=path) == "absent"
    except Exception as exc:  # noqa: BLE001 - a broken store is a measurement, not a crash
        return "PARTIAL", f"config subcommands exist but the store failed: {type(exc).__name__}"
    if persisted and gone:
        return "PASS", "config set/get/list/unset; a value persists to disk and an unset key falls back to absent"
    return "PARTIAL", "config subcommands exist but a set value did not persist (a stub?)"


def permissions_probe(p) -> Result:
    return (("PARTIAL", "`nougen agent-permissions` writes allow rules to the host; no ask or deny tiers")
            if _sub(p, "agent-permissions") else ("GAP", "no permission-rule command"))


def no_bypass_probe(p) -> Result:
    risky = {f for f in _all_flags(p) if "skip-permissions" in f or f in ("--yolo", "--no-verify")}
    return ("PASS", "no blanket permission-bypass flag exists") if not risky else ("GAP", f"bypass flags: {sorted(risky)}")


def version_probe(p) -> Result:
    return ("PASS", "`nougen --version`") if "--version" in _flags(p) else ("GAP", "no --version")


def usage_probe(p) -> Result:
    sp = _sub(p, "usage")
    if sp is None:
        return "GAP", "no `nougen usage`"
    f = _flags(sp)
    return ("PASS", "`nougen usage --period --json`") if {"--period", "--json"} <= f else ("PARTIAL", "usage lacks --period or --json")


def hook_probe(p) -> Result:
    return ("PASS", "`nougen hook install|uninstall|status|run` with six lifecycle events (superset)") if _sub(p, "hook") else ("GAP", "no hook command")


def model_effort(p) -> Result:
    sp = _sub(p, "chat")
    f = _flags(sp) if sp else set()
    if {"--model", "--effort"} <= f:
        return "PASS", "chat has --model and --effort"
    return ("PARTIAL", "chat has --model; no reasoning-effort control") if "--model" in f else ("GAP", "no model selection")


def skills_reload_probe(_p) -> Result:
    """Measured, not declared: write a skill, discover it, add another, invalidate, discover again."""
    try:
        from nougen_shards import skills
    except Exception as exc:  # noqa: BLE001 - any import failure is a gap, never a crash
        return "GAP", f"skills module not importable: {type(exc).__name__}"
    missing = [n for n in ("discover", "invalidate_cache", "get") if not callable(getattr(skills, n, None))]
    if missing:
        return "PARTIAL", f"skills module lacks {', '.join(missing)}"
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def make(name: str) -> None:
            (root / name).mkdir()
            text = "\n".join(["---", f"name: {name}", "description: parity probe", "---", "body", ""])
            (root / name / "SKILL.md").write_text(text, encoding="utf-8")

        try:
            make("alpha")
            first = {sk.name for sk in skills.discover([root])}
            make("beta")
            skills.invalidate_cache()
            second = {sk.name for sk in skills.discover([root])}
        except Exception as exc:  # noqa: BLE001
            return "PARTIAL", f"skills.discover raised {type(exc).__name__} on a probe skill"
    if "alpha" in first and {"alpha", "beta"} <= second:
        return "PASS", "skills.discover() sees a SKILL.md added on disk after invalidate_cache(), no restart (30 s cache TTL otherwise)"
    return "PARTIAL", f"discover() saw {sorted(first)} then {sorted(second)}"


def session_admin(p) -> Result:
    if _sub(p, "conversations"):
        return "PASS", "`nougen conversations`"
    return ("PARTIAL", "`nougen handoff` records and indexes session handoffs; no list/clean/compact of conversations"
            ) if _sub(p, "handoff") else ("GAP", "no session administration")


# --------------------------------------------------------------------------- the invariants
# (id, area, statement in our words, what the native CLI maps to, probe or fixed result)
INV: List[Tuple[str, str, str, str, object]] = [
    ("P1", "One-shot mode", "A single flag or argument runs exactly one turn without a TUI, prints the answer and exits.", "nougen chat <query>", chat_query),
    ("P2", "One-shot mode", "The output format of a one-shot run is selectable: plain text, one JSON document, or a stream of JSON events.", "nougen chat --json", chat_formats),
    ("P3", "One-shot mode", "A caller can pass a JSON schema (inline or by path) and the answer must conform to it.", "nougen router json --schema", has_flag("chat", ("--json-schema", "--schema"), also=("router",))),
    ("P4", "One-shot mode", "A one-shot run can be bounded by a time limit, with zero meaning wait for the turn to finish.", "none (recall budget only)", has_flag("chat", ("--print-timeout", "--timeout"))),
    ("P5", "One-shot mode", "A one-shot run can read its input as a stream of JSON messages.", "none", has_flag("chat", ("--input-format",))),
    ("S1", "Sessions", "The most recent conversation can be continued with one flag.", "none", has_flag("chat", ("-c", "--continue"))),
    ("S2", "Sessions", "Any earlier conversation can be resumed by its identifier.", "none", has_flag("chat", ("--conversation", "--resume"))),
    ("S3", "Sessions", "Saved conversations can be listed, cleaned and compacted from the shell.", "nougen handoff (cross-agent notes only)", session_admin),
    ("S4", "Sessions", "A conversation can be forked, renamed and rewound to an earlier message.", "TUI only", ("N/A", "interactive conversation editing; the native CLI keeps no live conversation")),
    ("M1", "Modes and permissions", "Execution mode (ask-first, auto-accept edits, autonomous, plan-only) is set by flag or setting and can be cycled.", "none", has_flag("chat", ("--mode",))),
    ("M2", "Modes and permissions", "Tool use is governed by allow, ask and deny rules, and a deny rule wins in every mode.", "nougen agent-permissions", permissions_probe),
    ("M3", "Modes and permissions", "Any flag that bypasses every permission check carries an unmistakably dangerous name.", "no such flag", no_bypass_probe),
    ("M4", "Modes and permissions", "Commands can be confined to an OS-level sandbox that is switchable by setting.", "host harness", ("N/A", "the native CLI runs no arbitrary commands for the user; the host agent owns the sandbox")),
    ("C1", "Settings", "One JSON settings file holds every option; an absent key means its documented default; flags override it for one session.", "nougen config set", config_probe),
    ("C2", "Settings", "The settings file has a published JSON schema so editors can validate and autocomplete it.", "none", ("GAP", "no schema file shipped for the nougen config file")),
    ("C3", "Settings", "An interactive settings editor and a keybinding editor are reachable from the prompt.", "TUI only", ("N/A", "no TUI by design")),
    ("X1", "Command surface", "Model choice and reasoning effort are per-session flags.", "nougen chat --model --agent", model_effort),
    ("X2", "Command surface", "The persona or agent for a session is selectable by name.", "nougen chat --agent", has_flag("chat", ("--agent", "-a"))),
    ("X3", "Command surface", "Quota or usage can be read as a report with a selectable window and a machine format.", "nougen usage", usage_probe),
    ("X4", "Command surface", "The available models are listable from the shell.", "nougen models", has_sub("models")),
    ("X5", "Command surface", "The version is printable.", "nougen --version", version_probe),
    ("X6", "Command surface", "Release notes are viewable from the shell.", "none", has_sub("changelog")),
    ("X7", "Command surface", "The tool can update itself from the shell.", "none", has_sub("update")),
    ("X8", "Command surface", "Tool servers and plugins are managed from the shell (add, remove, list, enable, disable).", "nougen connect (different scope)", has_sub("mcp")),
    ("E1", "Extensibility", "Scripts run on lifecycle events (session start and end, before and after a tool call, prompt, stop).", "nougen hook", hook_probe),
    ("E2", "Extensibility", "Skills load from disk and can be reloaded without restarting.", "nougen_shards.skills (+ /skills in chat)", skills_reload_probe),
    ("R1", "Autonomy", "A goal can be handed over and the agent runs unattended until the goal is verified complete.", "none", has_sub("goal")),
    ("R2", "Autonomy", "Several named workers and a verifier coordinate on a shared board.", "fleet relay and Coach lanes, outside the CLI", ("MANUAL", "live multi-agent behaviour; exercised by the relay, not the parser")),
    ("R3", "Autonomy", "A one-shot timer or a recurring cron schedule can wake the agent with an instruction.", "none in the CLI", has_sub("schedule")),
    ("U1", "Utilities", "A background daemon for remote control has start, status and stop.", "none", has_sub("remote-control")),
    ("U2", "Utilities", "Typeahead over commands with aliases and categories, voice input and vim-style editing exist in the prompt.", "TUI only", ("N/A", "no TUI by design")),
]


def evaluate(parser: argparse.ArgumentParser) -> List[dict]:
    rows = []
    for iid, area, statement, native, probe in INV:
        status, detail = probe if isinstance(probe, tuple) else probe(parser)
        assert status in STATUSES, (iid, status)
        rows.append({"id": iid, "area": area, "invariant": statement, "native": native, "status": status, "detail": detail})
    return rows


def score(rows: List[dict]) -> dict:
    n = {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES}
    scored = n["PASS"] + n["PARTIAL"] + n["GAP"]
    cov = (n["PASS"] + 0.5 * n["PARTIAL"]) / scored if scored else 0.0
    return {"counts": n, "scored": scored, "coverage": round(cov, 3)}


def render_markdown(rows: List[dict]) -> str:
    s = score(rows)
    c = s["counts"]
    out = [
        "# Agent CLI invariants, reversed and measured against `nougen`",
        "",
        "<!-- generated by tools/cli_parity.py --write-doc; do not edit by hand -->",
        "",
        f"Source studied: {SOURCE}. We take the ideas (the behavioural contract), not the expression: every statement is written in our own words.",
        "",
        f"**Coverage: {s['coverage']:.0%}** over {s['scored']} in-scope invariants "
        f"(PASS {c['PASS']}, PARTIAL {c['PARTIAL']}, GAP {c['GAP']}); {c['N/A']} out of scope by design, {c['MANUAL']} manual.",
        "Coverage counts PASS as 1 and PARTIAL as 0.5. Run `python tools/cli_parity.py` to re-measure against the live CLI.",
        "",
    ]
    area = None
    for r in rows:
        if r["area"] != area:
            area = r["area"]
            out += ["", f"## {area}", "", "| id | invariant | native | status | measured |", "| --- | --- | --- | --- | --- |"]
        out.append(f"| {r['id']} | {r['invariant']} | {r['native']} | {r['status']} | {r['detail']} |")
    gaps = [r for r in rows if r["status"] == "GAP"]
    out += ["", "## In-scope gaps, in order of leverage", ""]
    for r in gaps:
        out.append(f"- **{r['id']}** {r['invariant']}")
    out += [
        "",
        "## Provenance",
        "",
        "| element | influence source | what was taken (idea/mechanic) | how transformed | license/authority | open questions |",
        "| --- | --- | --- | --- | --- | --- |",
        f"| the invariant list | {SOURCE} | the behavioural contract of flags, modes, settings, sessions and lifecycle hooks | restated as testable sentences in our words, grouped by area, scored against the live argparse tree | idea level only; no text, tables or option descriptions copied | whether live behaviour (not just flag presence) matches; only flag presence is probed here |",
        "| the probe | original code | none | argparse introspection of `nougen_shards.cli.get_parser()` | ours, Apache-2.0 like the repo | none |",
        "",
    ]
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--write-doc", action="store_true")
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT / "src"))
    from nougen_shards.cli import get_parser  # imported late so --help works without the package

    rows = evaluate(get_parser())
    s = score(rows)
    if a.markdown:
        print(render_markdown(rows))
        return 0
    if a.write_doc:
        DOC.parent.mkdir(parents=True, exist_ok=True)
        DOC.write_text(render_markdown(rows), encoding="utf-8", newline="\n")
        print(f"wrote {DOC.relative_to(ROOT)}")
        return 0
    if a.json:
        print(json.dumps({"score": s, "rows": rows}, indent=2))
    else:
        for r in rows:
            print(f"{r['id']:<3} {r['status']:<7} {r['invariant'][:70]:<70}  {r['detail'][:60]}")
        c = s["counts"]
        print(f"\ncoverage {s['coverage']:.0%}  PASS {c['PASS']}  PARTIAL {c['PARTIAL']}  GAP {c['GAP']}  N/A {c['N/A']}  MANUAL {c['MANUAL']}")
    if a.strict:
        floor = float(os.environ.get("NOUGEN_CLI_PARITY_MIN", "0") or 0)
        return 1 if s["coverage"] < floor or (floor == 0 and s["counts"]["GAP"]) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
