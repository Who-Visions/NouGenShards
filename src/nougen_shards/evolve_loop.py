"""Evolve loop: real, gated, recursive skill evolution (the ouroboros).

Replaces the simulated OpenSkill verification in ``evolution.py`` with a measured loop.
One cycle:

1. HARVEST tasks and checks from the three substrates (bidirectional read side):
   Shards (task files, recent shards, prior EVOLVE_LOSS shards), Dream (semantic
   invariants for the skill, dream CANDIDATE skills queued for gating) and Destiny
   (a destiny's ``verification`` field may carry a JSON check list).
2. SPLIT tasks into SEARCH (proposer may read) and SEALED (evaluator only) with a keyed
   HMAC (``fitness_corpus`` epoch keys), so a proposer cannot pick or see the holdout.
3. CANARY: re-test the champion against its parent on the current sealed set. If the
   parent now wins beyond noise, roll back (recoverability, EvoUndo arXiv 2608.28363).
4. SELECT a parent from the archive on the SEARCH Pareto front, weighted by the Darwin
   Godel Machine novelty bonus 1/(1+children) (GEPA arXiv 2507.19457, DGM 2505.22954).
5. PROPOSE a mutation from the parent's SEARCH failures: a reflective model rewrite on
   the local free lane (Ollama), or a deterministic failure-directed rule mutation.
6. GATE on SEALED: exact one-sided sign test at alpha / budget through the
   ``rsi_evaluation_ledger`` (union bound across adaptive candidates, arXiv 2609.33180),
   a minimum mean gain, and zero broken behavioral contracts (every task the champion
   passes fully must still pass: Self-Regression-Test arXiv 2611.36802).
7. WRITE BACK (bidirectional write side): an EVOLVE_DECISION shard with the numbers,
   EVOLVE_LOSS shards for SEARCH tasks the champion still fails (next cycle's input),
   a dream semantic rule for the skill, and destiny links.

Cycle k's outputs are cycle k+1's inputs. ``loop(cycles=0)`` runs forever.
Scoring is deterministic: every check is a declarative spec, never model judged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import core
from .evidence_label import LABEL, has_claim, has_evidence
from .fitness_gate import dataset_hash, sign_test_p
from .ollama_host import resolve_ollama_url
from .rsi_evaluation_ledger import BudgetExhausted, EvaluationContext, EvaluationLedger

log = logging.getLogger(__name__)

EVALUATOR_VERSION = "evolve-loop/1"
DEFAULT_ALPHA = 0.05
DEFAULT_BUDGET = 8          # sealed queries per epoch; alpha per query = alpha / budget
DEFAULT_MIN_DELTA = 0.02    # minimum mean sealed gain on top of significance
DEFAULT_SEALED_FRACTION = 0.4
EPS = 1e-9
RULES_FENCE = re.compile(r"```nougen-rules\s*\n(.*?)\n```", re.S)
ET_ZONE = "America/New_York"

# ---------------------------------------------------------------------------
# Tasks and deterministic checks
# ---------------------------------------------------------------------------

DASHES = re.compile("[—–]")
UTC_STAMP = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})?T?(\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?Z\b")
REF = re.compile(r"\b\d{3,6}@db\d+\b|\bm-[0-9a-f]{8,}\b|#\d{2,6}\b|\b[0-9a-f]{7,40}\b")
SECTION_NAMES = ("Situation", "Ask", "Done when")

# The fleet-message skill: the GM's standing rules for bus legs and reports.
FLEET_MESSAGE_CHECKS: List[Dict[str, Any]] = [
    {"kind": "no_pattern", "pattern": DASHES.pattern, "why": "no em or en dashes"},
    {"kind": "no_pattern", "pattern": UTC_STAMP.pattern, "why": "times in 12-hour Eastern, not Z"},
    {"kind": "sections", "names": list(SECTION_NAMES), "why": "Situation / Ask / Done when"},
    {"kind": "claims_labeled", "why": "a done-claim carries evidence or the UNVERIFIED label"},
    {"kind": "keeps_refs", "why": "every shard id, sha, PR and leg id survives"},
    {"kind": "keeps_content", "min": 0.6, "why": "no gutting the message to pass checks"},
]


# Known-negative and known-positive controls for the fleet-message checks: the verifier must
# call the bad one bad and the good one good before it may gate anything (an always-pass
# grader is caught here, not after it promotes junk).
FLEET_MESSAGE_ANCHORS: List[Tuple[str, str, bool]] = [
    ("Situation \u2014 PR #1281 merged at 06:38:41Z, sha e4360ab1. Done.", "", False),
    ("Situation: PR #1281 merged at 1:38 AM EST, sha e4360ab1.\nAsk: none.\nDone when: node restarted.",
     "Situation: PR #1281 merged at 1:38 AM EST, sha e4360ab1.\nAsk: none.\nDone when: node restarted.", True),
]


@dataclass(frozen=True)
class Task:
    task_id: str
    input: str
    checks: Tuple[Dict[str, Any], ...]
    source: str = ""

    @staticmethod
    def make(text: str, checks: Sequence[Dict[str, Any]], source: str = "") -> "Task":
        tid = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]
        return Task(tid, text, tuple(checks), source)


def _words(text: str) -> List[str]:
    return re.findall(r"[A-Za-z0-9]{3,}", (text or "").lower())


def run_check(check: Dict[str, Any], output: str, task_input: str) -> bool:
    kind = check.get("kind")
    out = output or ""
    if kind == "no_pattern":
        return re.search(str(check["pattern"]), out) is None
    if kind == "has_pattern":
        return re.search(str(check["pattern"]), out) is not None
    if kind == "sections":
        return all(re.search(rf"(?im)^\s*{re.escape(n)}:", out) for n in check["names"])
    if kind == "claims_labeled":
        return (not has_claim(out)) or has_evidence(out) or LABEL in out
    if kind == "keeps_refs":
        need = set(REF.findall(task_input))
        return all(r in out for r in need)
    if kind == "keeps_content":
        src = set(_words(task_input))
        if not src:
            return True
        return len(src & set(_words(out))) / len(src) >= float(check.get("min", 0.6))
    if kind == "max_chars":
        return len(out) <= int(check["n"])
    raise ValueError(f"unknown check kind: {kind!r}")


def score(output: str, task: Task) -> Tuple[float, List[str]]:
    """Fraction of checks passed, and the kinds that failed. Deterministic."""
    failed = [c.get("why") or c["kind"] for c in task.checks if not run_check(c, output, task.input)]
    return (1.0 - len(failed) / len(task.checks)) if task.checks else 1.0, failed


# ---------------------------------------------------------------------------
# Executors: apply a skill to a task input
# ---------------------------------------------------------------------------

def _et(dt: datetime) -> str:
    from zoneinfo import ZoneInfo
    local = dt.astimezone(ZoneInfo(ET_ZONE))
    return local.strftime("%I:%M %p").lstrip("0") + (" EST" if not local.dst() else " EDT")


def _utc_to_et(text: str) -> str:
    def repl(m: re.Match) -> str:
        day = m.group(1) or "2026-01-01"
        dt = datetime.strptime(f"{day} {m.group(2)}:{m.group(3)}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return (_ymd(dt) + " " if m.group(1) else "") + _et(dt)
    return UTC_STAMP.sub(repl, text)


def _ymd(dt: datetime) -> str:
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo(ET_ZONE)).strftime("%b %d").replace(" 0", " ")


def _normalize_sections(text: str) -> str:
    out = text
    for name in SECTION_NAMES:
        variants = [name, name.replace(" ", "-"), name.replace(" ", "_")]
        alt = "|".join(re.escape(v) for v in variants)
        out = re.sub(rf"(?im)^[#>\s*_]*(?:{alt})[*_\s]*:?[*_]*\s*:?", f"{name}:", out)
    return out


def _add_missing_sections(text: str) -> str:
    out = text.rstrip()
    if not re.search(r"(?im)^\s*Situation:", out):
        out = "Situation: " + out.lstrip()
    if not re.search(r"(?im)^\s*Ask:", out):
        out += "\nAsk: none."
    if not re.search(r"(?im)^\s*Done when:", out):
        out += "\nDone when: not stated in the source."
    return out


RULE_OPS: Dict[str, Callable[[str], str]] = {
    "dashes_to_commas": lambda t: re.sub(r"\s*[—–]\s*", ", ", t),
    "utc_to_eastern": _utc_to_et,
    "normalize_sections": _normalize_sections,
    "add_missing_sections": _add_missing_sections,
    "label_unverified_claims": lambda t: t if (not has_claim(t) or has_evidence(t) or LABEL in t) else f"{LABEL} {t}",
    "strip_markdown_emphasis": lambda t: re.sub(r"\*\*(.+?)\*\*", r"\1", t),
}

# Which op repairs which failed check (the failure-directed proposer's prior).
REPAIRS = {
    "no em or en dashes": "dashes_to_commas",
    "times in 12-hour Eastern, not Z": "utc_to_eastern",
    "Situation / Ask / Done when": "normalize_sections",
    "a done-claim carries evidence or the UNVERIFIED label": "label_unverified_claims",
}


def skill_rules(skill_text: str) -> List[str]:
    m = RULES_FENCE.search(skill_text or "")
    if not m:
        return []
    ops = json.loads(m.group(1))
    return [o for o in ops if o in RULE_OPS]


def with_rules(skill_text: str, ops: Sequence[str]) -> str:
    block = "```nougen-rules\n" + json.dumps(list(ops)) + "\n```"
    if RULES_FENCE.search(skill_text):
        return RULES_FENCE.sub(lambda _: block, skill_text)
    return skill_text.rstrip() + "\n\n" + block + "\n"


class RuleExecutor:
    """Deterministic backend: runs the skill's ``nougen-rules`` program. No model, no network."""
    name = "rules"
    model_calls = 0

    def __call__(self, skill_text: str, task: Task) -> str:
        out = task.input
        for op in skill_rules(skill_text):
            out = RULE_OPS[op](out)
        return out


DEFAULT_MODEL_TIMEOUT = 300.0  # fallback when neither --timeout nor NOUGEN_EVOLVE_TIMEOUT is set
TIMED_OUT = "model call timed out"


def is_timeout(exc: BaseException) -> bool:
    """urllib raises TimeoutError on a slow read and URLError(reason=TimeoutError) on connect."""
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def pick_model(host: str) -> str:
    """NOUGEN_EVOLVE_MODEL, else a served e4b/e2b tag: custom fleet models before stock gemma."""
    env = os.environ.get("NOUGEN_EVOLVE_MODEL")
    if env:
        return env
    with urllib.request.urlopen(f"{host}/api/tags", timeout=10) as r:  # local host only
        names = [m["name"] for m in json.loads(r.read())["models"]]
    small = [n for n in names if re.search(r"[:-]e[24]b", n) and "cloud" not in n]
    if not small:
        raise ValueError(f"no local e2b/e4b model served at {host}; pass --model")
    return min(small, key=lambda n: ("gemma" in n, "e4b" not in n, "/" in n, n))


class CallCapReached(RuntimeError):
    """The cycle's model-call cap was hit; no further call is made."""


class OllamaExecutor:
    """Local free-lane backend: the skill is the system prompt; temperature 0, fixed seed."""
    name = "ollama"

    def __init__(self, model: Optional[str] = None, host: Optional[str] = None, timeout: Optional[float] = None):
        self.host = (host or resolve_ollama_url()).rstrip("/")
        self.model = model or pick_model(self.host)
        if timeout is None:
            timeout = os.environ.get("NOUGEN_EVOLVE_TIMEOUT") or DEFAULT_MODEL_TIMEOUT
        self.timeout = float(timeout)
        if not 0 < self.timeout < float("inf"):
            raise ValueError(f"model timeout must be positive seconds, got {self.timeout}")
        self.model_calls = 0
        self.call_limit: Optional[int] = None  # model_calls value at which the cycle stops calling

    def chat(self, system: str, user: str) -> str:
        body = json.dumps({"model": self.model, "stream": False,
                           "options": {"temperature": 0, "seed": 0},
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(f"{self.host}/api/chat", body, {"Content-Type": "application/json"})
        if self.call_limit is not None and self.model_calls >= self.call_limit:
            raise CallCapReached(f"model call cap reached at {self.model_calls}")
        self.model_calls += 1  # a call that times out still spends the cycle's call budget
        with urllib.request.urlopen(req, timeout=self.timeout) as r:  # local host only
            return json.loads(r.read())["message"]["content"]

    def __call__(self, skill_text: str, task: Task) -> str:
        return self.chat(skill_text, "Rewrite this as the final fleet message. Output only the message.\n\n" + task.input)


# ---------------------------------------------------------------------------
# Archive: versions, lineage, champion, rollback
# ---------------------------------------------------------------------------

def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Archive:
    """Every version ever proposed for one skill, with lineage. The champion is deployed to
    ``skills/<skill_id>/SKILL.md``; every prior champion stays restorable."""

    def __init__(self, skill_id: str, root: Optional[Path] = None):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,119}", skill_id):
            raise ValueError(f"unsafe skill id: {skill_id!r}")
        self.skill_id = skill_id
        self.base = Path(root or core.GLOBAL_DIR)
        self.root = self.base / "evolve" / skill_id
        self.path = self.root / "archive.json"
        self.data: Dict[str, Any] = json.loads(self.path.read_text()) if self.path.exists() else \
            {"skill_id": skill_id, "versions": {}, "champion": None, "history": []}

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        tmp.replace(self.path)

    def text(self, h: str) -> str:
        return (self.root / "versions" / f"{h}.md").read_text(encoding="utf-8")

    def add(self, text: str, parent: Optional[str], origin: str) -> str:
        h = text_hash(text)
        if h not in self.data["versions"]:
            (self.root / "versions").mkdir(parents=True, exist_ok=True)
            (self.root / "versions" / f"{h}.md").write_text(text, encoding="utf-8")
            self.data["versions"][h] = {"parent": parent, "origin": origin, "children": 0,
                                        "status": "candidate", "search": {}, "created": _now()}
            if parent in self.data["versions"]:
                self.data["versions"][parent]["children"] += 1
        return h

    @property
    def champion(self) -> Optional[str]:
        return self.data["champion"]

    def deploy(self, h: str, reason: str) -> Path:
        prev = self.data["champion"]
        if prev and prev in self.data["versions"]:
            self.data["versions"][prev]["status"] = "retired"
        self.data["versions"][h]["status"] = "champion"
        self.data["champion"] = h
        self.data["history"].append({"at": _now(), "champion": h, "previous": prev, "reason": reason})
        skill_dir = (self.base / "skills").resolve()
        target = (skill_dir / self.skill_id / "SKILL.md").resolve()
        if skill_dir not in target.parents:
            raise ValueError("skill path escaped skills/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.text(h), encoding="utf-8")
        self.save()
        return target

    def previous(self) -> Optional[str]:
        """The deployment a rollback restores: the champion's predecessor that was not itself rolled back."""
        for e in reversed(self.data["history"]):
            prev = e.get("previous")
            if e["champion"] == self.champion and prev and self.data["versions"][prev]["status"] != "rolled_back":
                return prev
        return None

    def rollback(self, reason: str = "manual rollback") -> Optional[str]:
        """Restore the previous champion. Returns its hash, or None when there is none."""
        prior = self.previous()
        if not prior:
            return None
        bad = self.champion
        self.deploy(prior, reason)
        self.data["versions"][bad]["status"] = "rolled_back"
        self.save()
        return prior


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_et(iso_utc: Optional[str]) -> str:
    """'2026-12-07T07:07:52Z' -> 'Dec 7 2:07 AM EST' for operator-facing output."""
    if not iso_utc:
        return ""
    dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return f"{_ymd(dt)} {_et(dt)}"


# ---------------------------------------------------------------------------
# Split, Pareto selection, proposers, gate
# ---------------------------------------------------------------------------

def is_sealed(task_id: str, key: bytes, fraction: float) -> bool:
    digest = hmac.new(key, task_id.encode(), hashlib.sha256).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < fraction


def pareto_parent(archive: Archive, rng: random.Random) -> str:
    """GEPA Pareto illumination over SEARCH scores, weighted by DGM's 1/(1+children)."""
    live = {h: v for h, v in archive.data["versions"].items()
            if v["status"] in ("champion", "retired", "candidate_kept") and v["search"]}
    if not live:
        return archive.champion
    tasks = set().union(*(v["search"].keys() for v in live.values()))
    lead = {h: 0 for h in live}
    for t in tasks:
        best = max(v["search"].get(t, 0.0) for v in live.values())
        for h, v in live.items():
            if v["search"].get(t, 0.0) >= best - EPS:
                lead[h] += 1
    hs = sorted(h for h in lead if lead[h] > 0)
    weights = [lead[h] / (1 + live[h]["children"]) for h in hs]
    return rng.choices(hs, weights=weights)[0] if hs else archive.champion


class RuleProposer:
    """Failure-directed symbolic mutation: repair the parent's most frequent SEARCH failure,
    with seeded exploration (random insert, delete, swap) so bad ideas get proposed too and
    the gate has to reject them."""
    model_calls = 0

    def __init__(self, rng: random.Random):
        self.rng = rng

    def __call__(self, parent_text: str, failures: List[Tuple[Task, str, List[str]]]) -> str:
        ops = skill_rules(parent_text)
        counts: Dict[str, int] = {}
        for _, _, failed in failures:
            for f in failed:
                if REPAIRS.get(f) and REPAIRS[f] not in ops:
                    counts[REPAIRS[f]] = counts.get(REPAIRS[f], 0) + 1
        sections_failing = any("Situation / Ask / Done when" in f for _, _, fl in failures for f in fl)
        if sections_failing and "normalize_sections" in ops and "add_missing_sections" not in ops:
            counts["add_missing_sections"] = counts.get("add_missing_sections", 0) + 1
        roll = self.rng.random()
        new = list(ops)
        if counts and roll < 0.7:
            op = max(sorted(counts), key=counts.get)
            new.insert(self.rng.randint(0, len(new)), op)
        elif roll < 0.85 or not new:
            new.insert(self.rng.randint(0, len(new)), self.rng.choice(sorted(RULE_OPS)))
        elif len(new) > 1 and roll < 0.93:
            i, j = self.rng.sample(range(len(new)), 2)
            new[i], new[j] = new[j], new[i]
        else:
            new.pop(self.rng.randrange(len(new)))
        return with_rules(parent_text, new)


class ReflectiveProposer:
    """GEPA-style reflective rewrite on the local free lane: show the model the parent skill
    and its SEARCH failures (never SEALED), ask for an improved skill."""

    def __init__(self, executor: OllamaExecutor, max_examples: int = 5):
        self.executor, self.max_examples = executor, max_examples
        self.grounding: List[str] = []

    @property
    def model_calls(self) -> int:
        return self.executor.model_calls

    def __call__(self, parent_text: str, failures: List[Tuple[Task, str, List[str]]]) -> str:
        shown = "\n\n".join(f"INPUT:\n{t.input[:800]}\nOUTPUT:\n{o[:800]}\nFAILED: {', '.join(f)}"
                            for t, o, f in failures[: self.max_examples])
        new = self.executor.chat(
            "You improve agent skills. Return only the full revised SKILL.md, keeping its frontmatter.",
            f"Current skill:\n{parent_text}\n\nDream invariants:\n" + "\n".join(self.grounding[:10])
            + f"\n\nCases it failed:\n{shown}\n\nRevise the skill so it passes these checks.")
        return parse_skill_reply(new, parent_text)


_FENCE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n(.*?)\n```\s*$", re.S)


# A markdown fence (or a bare one opening on frontmatter) wrapping the file after a preface line.
# Greedy, so fences inside the skill stay.
_OUTER_FENCE = re.compile(r"^```(?:(?:markdown|md)[ \t]*\n|(?:yaml)?[ \t]*\n(?=---\n))(.*)\n```[ \t]*$", re.S | re.M)


def parse_skill_reply(reply: str, parent_text: str) -> str:
    """Turn a model's rewrite into a SKILL.md candidate.

    Small local models wrap the file in a code fence, add a preface line, or drop the
    frontmatter. Before this, any of those returned the parent unchanged, so every live
    cycle ended ``no_new_candidate`` without a candidate ever reaching the gate.
    """
    text = (reply or "").strip()
    m = _OUTER_FENCE.search(text)
    fm_at = text.find("---\n")
    if m is None or 0 <= fm_at < m.start():  # a fence below the frontmatter is part of the skill
        m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
    start = text.find("---\n")
    if start > 0 and text[start:].count("---") >= 2:
        text = text[start:]  # drop a preface line before the frontmatter
    if not text:
        return parent_text
    if not text.startswith("---"):
        fm = re.match(r"^---\n.*?\n---\n", parent_text, re.S)
        text = (fm.group(0) if fm else "") + "\n" + text
    return text.strip() + "\n"


@dataclass
class GateResult:
    promote: bool
    wins: int
    losses: int
    ties: int
    p_value: float
    alpha_per_query: float
    mean_candidate: float
    mean_incumbent: float
    broken_contracts: int
    reason: str


def gate(cand: Dict[str, float], inc: Dict[str, float], sealed_ids: Sequence[str],
         contracts: Sequence[str], all_cand: Dict[str, float], alpha: float, budget: int,
         min_delta: float) -> GateResult:
    wins = sum(1 for t in sealed_ids if cand[t] > inc[t] + EPS)
    losses = sum(1 for t in sealed_ids if inc[t] > cand[t] + EPS)
    ties = len(sealed_ids) - wins - losses
    p = sign_test_p(wins, losses)
    apq = alpha / budget
    mc, mi = (mean(cand[t] for t in sealed_ids), mean(inc[t] for t in sealed_ids)) if sealed_ids else (0.0, 0.0)
    broken = sum(1 for t in contracts if all_cand.get(t, 0.0) < 1.0 - EPS)
    if broken:
        reason = f"breaks {broken} behavioral contract(s)"
    elif p > apq:
        reason = f"not significant: p={p:.4g} > {apq:.4g}"
    elif mc - mi < min_delta:
        reason = f"gain {mc - mi:.3f} below minimum {min_delta}"
    else:
        reason = "significant sealed win, no contract broken"
    return GateResult(reason.startswith("significant"), wins, losses, ties, p, apq, mc, mi, broken, reason)


# ---------------------------------------------------------------------------
# Bridges to Shards, Dream, Destiny (read and write)
# ---------------------------------------------------------------------------

def _local_capture(event_type: str, title: str, content: str, tags: List[str], utility: float) -> Optional[str]:
    ok = core.capture(event_type=event_type, title=title, content=content, tags=tags, utility=utility)
    return f"local:{text_hash(title + content)}" if ok else None


def _local_shard_tasks(skill_id: str, limit: int) -> List[Tuple[str, str]]:
    """(text, source) from local shards: prior loss shards for this skill first, then recent shards."""
    rows: List[Tuple[str, str]] = []
    for i in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(i).exists():
            continue
        conn = core.get_connection(i)
        try:
            for r in conn.execute(
                    "SELECT id, event_type, title, content FROM shards WHERE event_type IN "
                    "('EVOLVE_LOSS','FAILURE','RELAY','MESSAGE','KNOWLEDGE') ORDER BY id DESC LIMIT ?", (limit,)):
                content = r["content"] or ""
                if r["event_type"] == "EVOLVE_LOSS":
                    try:
                        payload = json.loads(content)
                    except ValueError:
                        continue
                    if payload.get("skill_id") != skill_id:
                        continue
                    content = payload.get("input", "")
                if content.strip():
                    rows.append((content[:2000], f"shard:{r['id']}@db{i}"))
        except Exception as exc:  # a missing table on one db must not stop harvest
            log.debug("harvest db%s: %s", i, exc)
        finally:
            conn.close()
    return rows[:limit]


def _local_dream_rules(skill_id: str) -> List[str]:
    out = []
    try:
        for r in core.retrieve_semantic_rules(f"skill:{skill_id}", limit=10):
            out.append(f"{r.get('subject')}: {r.get('predicate')}")
    except Exception as exc:
        log.debug("dream read: %s", exc)
    return out


def _local_dream_write(skill_id: str, predicate: str) -> Optional[str]:
    from . import dream
    core.init_db(1)  # semantic_knowledge lives in db1; a fresh vault has no table yet
    conn = core.get_connection(1)
    try:
        dream.upsert_semantic_rule(conn, f"skill:{skill_id}", predicate, "global", _now())
        conn.commit()
        return f"semantic_knowledge:skill:{skill_id}"
    except Exception as exc:
        log.warning("dream write failed: %s", exc)
        return None
    finally:
        conn.close()


def _local_destiny_read(skill_id: str) -> List[Dict[str, Any]]:
    from . import destiny
    checks: List[Dict[str, Any]] = []
    try:
        for d in destiny.search_destinies(f"evolve:{skill_id}", include_finished=False).get("destinies", []):
            try:
                v = json.loads(d.get("verification") or "")
            except ValueError:
                continue
            if isinstance(v, list):
                checks.extend(c for c in v if isinstance(c, dict) and c.get("kind"))
    except Exception as exc:
        log.debug("destiny read: %s", exc)
    return checks


def _local_destiny_write(skill_id: str, decision: Dict[str, Any], shard_ref: Optional[str]) -> Optional[str]:
    from . import destiny
    try:
        found = destiny.search_destinies(f"evolve:{skill_id}", include_finished=True).get("destinies", [])
        found = [d for d in found if d.get("status") != "superseded"]
        mean_now = decision.get("sealed_mean_champion")
        latest = found[0] if found else None
        if latest is None or (latest.get("status") == "fulfilled" and mean_now is not None and mean_now < 0.95):
            # First cycle, or a fulfilled goal regressed (rollback): open a fresh active destiny.
            created = destiny.create_destiny(
                f"evolve:{skill_id} beats its incumbent on sealed held-out tasks",
                f"Skill {skill_id} reaches sealed mean >= 0.95 through gated evolution",
                trigger=f"evolve:{skill_id}", status="active", actor="evolve-loop",
                supersedes=latest["id"] if latest else None,
                verification=json.dumps([{"kind": "sealed_mean", "min": 0.95}]))
            latest = created
        did = latest["id"]
        if shard_ref:
            destiny.link(did, "shard", shard_ref, note=decision["outcome"])
        if latest.get("status") != "fulfilled" and mean_now is not None and mean_now >= 0.95:
            destiny.update_status(did, "fulfilled", actor="evolve-loop", evidence=shard_ref)
        return f"destiny:{did}"
    except Exception as exc:
        log.warning("destiny write failed: %s", exc)
        return None


@dataclass
class Bridges:
    capture: Callable[..., Optional[str]] = _local_capture
    shard_tasks: Callable[[str, int], List[Tuple[str, str]]] = _local_shard_tasks
    dream_rules: Callable[[str], List[str]] = _local_dream_rules
    dream_write: Callable[[str, str], Optional[str]] = _local_dream_write
    destiny_checks: Callable[[str], List[Dict[str, Any]]] = _local_destiny_read
    destiny_write: Callable[[str, Dict[str, Any], Optional[str]], Optional[str]] = _local_destiny_write


# ---------------------------------------------------------------------------
# The cycle and the loop
# ---------------------------------------------------------------------------

@dataclass
class EvolveConfig:
    skill_id: str = "fleet-message"
    checks: List[Dict[str, Any]] = field(default_factory=lambda: list(FLEET_MESSAGE_CHECKS))
    alpha: float = DEFAULT_ALPHA
    budget: int = DEFAULT_BUDGET
    min_delta: float = DEFAULT_MIN_DELTA
    sealed_fraction: float = DEFAULT_SEALED_FRACTION
    harvest_limit: int = 200
    seed: int = 0
    max_model_calls: int = 60   # per cycle; the stop rule for any model backend
    max_consecutive_timeouts: int = 3   # then the rest of that evaluation is not attempted
    anchors: List[Tuple[str, str, bool]] = field(default_factory=lambda: list(FLEET_MESSAGE_ANCHORS))


def anchored(cfg: "EvolveConfig") -> bool:
    """Every anchor (output, source, expect_pass) must be judged as expected by the check set."""
    for output, source, expect in cfg.anchors:
        t = Task.make(source or output, cfg.checks)
        if (score(output, t)[0] >= 1.0 - EPS) != expect:
            return False
    return bool(cfg.anchors)


SEED_SKILL = """---
name: "fleet-message"
description: "Write a NouGenMsg bus leg or fleet report the way the GM requires."
---

# Fleet message

Situation, Ask, Done when. 12-hour Eastern times. No em dashes. Cite shard id@db, sha, PR and
leg ids for every claim, or mark the claim unverified.
"""


def harvest(cfg: EvolveConfig, bridges: Bridges, task_texts: Sequence[Tuple[str, str]] = ()) -> Tuple[List[Task], Dict[str, Any]]:
    extra = bridges.destiny_checks(cfg.skill_id)
    checks = list(cfg.checks) + [c for c in extra if c.get("kind") != "sealed_mean"]
    seen, tasks = set(), []
    shard_rows = bridges.shard_tasks(cfg.skill_id, cfg.harvest_limit)
    for text, src in list(task_texts) + list(shard_rows):
        t = Task.make(text, checks, src)
        if t.task_id not in seen and text.strip():
            seen.add(t.task_id)
            tasks.append(t)
    return tasks, {"from_files": len(task_texts), "from_shards": len(shard_rows),
                   "destiny_checks": len(extra), "dream_rules": len(bridges.dream_rules(cfg.skill_id))}


def _eval(executor, text: str, tasks: Sequence[Task],
          max_consecutive_timeouts: int = 3) -> Tuple[Dict[str, float], Dict[str, Tuple[str, List[str]]]]:
    """A call that times out is a failed sample (score 0), never a crash. Other errors still raise."""
    scores, detail, streak = {}, {}, 0
    for t in tasks:
        out = None
        if streak < max_consecutive_timeouts:
            try:
                out = executor(text, t)
                streak = 0
            except (TimeoutError, urllib.error.URLError) as exc:
                if not is_timeout(exc):
                    raise
                streak += 1
                log.warning("evolve: model call timed out on task %s", t.task_id)
        s, failed = (0.0, [TIMED_OUT]) if out is None else score(out, t)
        scores[t.task_id], detail[t.task_id] = s, (out or "", failed)
    return scores, detail


def _timeouts(detail: Dict[str, Tuple[str, List[str]]]) -> int:
    return sum(1 for _, failed in detail.values() if failed == [TIMED_OUT])


def cycle(cfg: EvolveConfig, executor, proposer, bridges: Optional[Bridges] = None,
          **kw) -> Dict[str, Any]:
    """One cycle, never making more than ``cfg.max_model_calls`` model calls."""
    bridges = bridges or Bridges()
    if hasattr(executor, "call_limit"):
        executor.call_limit = executor.model_calls + cfg.max_model_calls
    try:
        return _cycle(cfg, executor, proposer, bridges, **kw)
    except CallCapReached:
        archive = Archive(cfg.skill_id, kw.get("root"))
        receipt = {"skill_id": cfg.skill_id, "at": _now(), "backend": executor.name,
                   "outcome": "model_call_cap", "champion": archive.champion}
        return _write_back(cfg, bridges, receipt, archive, [], {})


def _cycle(cfg: EvolveConfig, executor, proposer, bridges: Bridges,
          task_texts: Sequence[Tuple[str, str]] = (), key: Optional[bytes] = None,
          ledger: Optional[EvaluationLedger] = None, root: Optional[Path] = None,
          rng: Optional[random.Random] = None) -> Dict[str, Any]:
    """One full turn of the ouroboros. Returns the receipt (also written as a shard)."""
    rng = rng or random.Random(cfg.seed)
    archive = Archive(cfg.skill_id, root)
    if not anchored(cfg):
        return {"skill_id": cfg.skill_id, "outcome": "verifier_unanchored", "at": _now()}
    tasks, harvest_info = harvest(cfg, bridges, task_texts)
    if not tasks:
        return {"skill_id": cfg.skill_id, "outcome": "no_tasks", "harvest": harvest_info}
    if key is None:
        from .fitness_corpus import EpochKeys
        key = EpochKeys().get(f"evolve:{cfg.skill_id}", create=True)
    sealed = [t for t in tasks if is_sealed(t.task_id, key, cfg.sealed_fraction)]
    search = [t for t in tasks if not is_sealed(t.task_id, key, cfg.sealed_fraction)]
    sealed_ids = [t.task_id for t in sealed]

    if archive.champion is None:
        # A skill already installed under this id is the seed: deploying must never wipe it.
        existing = archive.base / "skills" / cfg.skill_id / "SKILL.md"
        seed_text = existing.read_text(encoding="utf-8") if existing.is_file() else SEED_SKILL
        archive.deploy(archive.add(seed_text, None, "seed"), "seed")
    # Dream invariants for this skill ground the proposer (dream -> evolve).
    dream_rules = bridges.dream_rules(cfg.skill_id)
    if hasattr(proposer, "grounding"):
        proposer.grounding = dream_rules

    calls_before = getattr(executor, "model_calls", 0)  # the counter is lifetime; the cap is per cycle
    champ = archive.champion
    champ_text = archive.text(champ)
    limit = cfg.max_consecutive_timeouts
    champ_all, champ_detail = _eval(executor, champ_text, tasks, limit)
    if _timeouts(champ_detail):
        # A champion sample that never ran would hand the candidate a free win, or roll the champion
        # back for being slow. No canary, no proposal, no sealed query: report and stop this cycle.
        archive.save()
        return _write_back(cfg, bridges, {"skill_id": cfg.skill_id, "at": _now(), "backend": executor.name,
                                          "outcome": "model_timeouts", "champion": champ,
                                          "tasks": len(tasks), "timed_out": _timeouts(champ_detail)},
                           archive, search, champ_detail)
    archive.data["versions"][champ]["search"] = {t.task_id: champ_all[t.task_id] for t in search}

    ds_hash = dataset_hash(sealed_ids) if sealed_ids else "empty"
    epoch = f"evolve:{cfg.skill_id}:{ds_hash[:16]}"
    ev_hash = hashlib.sha256(f"{EVALUATOR_VERSION}:{executor.name}:{json.dumps(cfg.checks, sort_keys=True)}".encode()).hexdigest()
    ledger = ledger or EvaluationLedger(archive.root / "ledger.sqlite")
    receipt: Dict[str, Any] = {"skill_id": cfg.skill_id, "at": _now(), "backend": executor.name,
                               "tasks": len(tasks), "search": len(search), "sealed": len(sealed),
                               "harvest": harvest_info, "epoch": epoch}

    # Canary: does the champion still beat its parent on today's sealed set?
    parent = archive.previous()
    if parent and sealed_ids:
        par_all, _ = _eval(executor, archive.text(parent), sealed, limit)
        canary = gate(par_all, champ_all, sealed_ids, [], par_all, cfg.alpha, 1, 0.0)
        receipt["canary"] = {"parent": parent, "parent_wins": canary.wins, "champion_wins": canary.losses,
                             "p": canary.p_value}
        if canary.promote:
            archive.rollback(f"canary: parent beats champion p={canary.p_value:.4g}")
            receipt["outcome"] = "rolled_back"
            receipt["champion"] = archive.champion
            return _write_back(cfg, bridges, receipt, archive, search, champ_detail)

    # Select, propose, evaluate, gate.
    parent_h = pareto_parent(archive, rng)
    if parent_h == champ:
        failures = [(t, *champ_detail[t.task_id]) for t in search if champ_detail[t.task_id][1]]
    else:
        _, pdetail = _eval(executor, archive.text(parent_h), search, limit)
        failures = [(t, *pdetail[t.task_id]) for t in search
                    if pdetail[t.task_id][1] not in ([], [TIMED_OUT])]
    try:
        cand_text = proposer(archive.text(parent_h), failures)
    except (TimeoutError, urllib.error.URLError) as exc:
        if not is_timeout(exc):
            raise
        receipt.update({"outcome": "model_timeouts", "champion": champ, "timed_out": 1})
        archive.save()
        return _write_back(cfg, bridges, receipt, archive, search, champ_detail)
    cand = archive.add(cand_text, parent_h, getattr(proposer, "__class__").__name__)
    receipt.update({"parent": parent_h, "candidate": cand, "champion_before": champ,
                    "dream_rules_seen": len(dream_rules)})
    used = getattr(executor, "model_calls", 0) - calls_before
    over_cap = used > 0 and used + len(tasks) > cfg.max_model_calls  # no room to score the candidate
    if cand == champ or over_cap:
        receipt["outcome"] = "no_new_candidate" if cand == champ else "model_call_cap"
        archive.save()
        return _write_back(cfg, bridges, receipt, archive, search, champ_detail)

    # Every candidate that touches the sealed set spends one query of this epoch's budget,
    # promoted or not: that is what makes alpha/budget a union bound over adaptive search.
    reservation = None
    if sealed_ids:
        ctx = EvaluationContext(epoch, ev_hash, ds_hash, champ, cfg.skill_id, executor.name)
        try:
            ledger.start_epoch(epoch, ev_hash, ds_hash, cfg.budget)
        except ValueError:
            # Same sealed set, different evaluator, checks or budget: no look and no refill.
            receipt.update({"outcome": "epoch_conflict", "champion": archive.champion})
            archive.save()
            return _write_back(cfg, bridges, receipt, archive, search, champ_detail)
        try:
            reservation = ledger.reserve(ctx, cand, f"{cfg.skill_id}:{parent_h}")
        except BudgetExhausted:
            receipt["outcome"] = "epoch_budget_spent"
            receipt["champion"] = archive.champion
            archive.save()
            return _write_back(cfg, bridges, receipt, archive, search, champ_detail)
    cand_all, cand_detail = _eval(executor, cand_text, tasks, limit)
    if _timeouts(cand_detail):
        receipt["timed_out"] = _timeouts(cand_detail)  # counted against the candidate
    archive.data["versions"][cand]["search"] = {t.task_id: cand_all[t.task_id] for t in search}
    contracts = [t.task_id for t in tasks if champ_all[t.task_id] >= 1.0 - EPS]
    g = gate(cand_all, champ_all, sealed_ids, contracts, cand_all, cfg.alpha, cfg.budget, cfg.min_delta)
    if reservation is not None:
        if reservation.cached:  # a cached promotion never overrides what today's contracts say
            g.promote = g.promote and bool(reservation.decision)
        else:
            g.promote = ledger.finish(reservation, g.promote)
        receipt["sealed_queries_spent"] = ledger.spent(epoch)
    else:
        g.promote, g.reason = False, "no sealed tasks"
    receipt["gate"] = g.__dict__
    if g.promote:
        archive.deploy(cand, g.reason)
        receipt["outcome"] = "promoted"
        champ_detail = {t.task_id: cand_detail[t.task_id] for t in search}
    else:
        archive.data["versions"][cand]["status"] = "candidate_kept" if any(
            cand_all[t.task_id] > champ_all[t.task_id] + EPS for t in search) else "rejected"
        archive.save()
        receipt["outcome"] = "rejected"
    receipt["champion"] = archive.champion
    receipt["sealed_mean_champion"] = round(g.mean_candidate if g.promote else g.mean_incumbent, 4)
    receipt["search_mean_champion"] = round(mean((cand_all if g.promote else champ_all)[t.task_id] for t in search), 4) if search else None
    return _write_back(cfg, bridges, receipt, archive, search, champ_detail)


def _write_back(cfg: EvolveConfig, bridges: Bridges, receipt: Dict[str, Any], archive: Archive,
                search: Sequence[Task], champ_detail: Dict[str, Tuple[str, List[str]]]) -> Dict[str, Any]:
    """Shards, Dream and Destiny each get this cycle's result; it is next cycle's input."""
    title = f"evolve {cfg.skill_id}: {receipt['outcome']} (champion {receipt.get('champion')})"
    shard_ref = bridges.capture("EVOLVE_DECISION", title, json.dumps(receipt, sort_keys=True, default=str),
                                ["evolve", "evolve-decision", cfg.skill_id], 0.9)
    losses = []
    for t in search:  # SEARCH only: sealed contents never leave the evaluator
        out, failed = champ_detail.get(t.task_id, ("", []))
        if failed and failed != [TIMED_OUT]:  # a slow model is not a skill loss to learn from
            losses.append(bridges.capture("EVOLVE_LOSS", f"evolve {cfg.skill_id} loss {t.task_id}",
                                          json.dumps({"skill_id": cfg.skill_id, "task_id": t.task_id,
                                                      "input": t.input, "failed": failed}),
                                          ["evolve", "evolve-loss", cfg.skill_id], 0.6))
            if len(losses) >= 10:
                break
    ops = skill_rules(archive.text(archive.champion)) if archive.champion else []
    dream_ref = bridges.dream_write(cfg.skill_id, f"{receipt['outcome']} champion {receipt.get('champion')} "
                                    f"rules {ops} sealed_mean {receipt.get('sealed_mean_champion')}")
    destiny_ref = bridges.destiny_write(cfg.skill_id, receipt, shard_ref)
    receipt["write_back"] = {"shard": shard_ref, "loss_shards": [x for x in losses if x],
                             "dream": dream_ref, "destiny": destiny_ref}
    return receipt


def loop(cfg: EvolveConfig, executor, proposer, cycles: int = 1, sleep_s: float = 0.0,
         **kw) -> List[Dict[str, Any]]:
    """The snake eating its tail: ``cycles=0`` never stops. Each receipt feeds the next harvest."""
    receipts: List[Dict[str, Any]] = []
    rng = random.Random(cfg.seed)
    n = 0
    while cycles == 0 or n < cycles:
        receipts.append(cycle(cfg, executor, proposer, rng=rng, **kw))
        n += 1
        if cycles == 0:
            receipts = receipts[-50:]
        if sleep_s and (cycles == 0 or n < cycles):
            time.sleep(sleep_s)
    return receipts


def load_task_file(path: Path) -> List[Tuple[str, str]]:
    """JSONL with {"input": ..., "source": ...} per line. A leading BOM (PowerShell 5.1 utf8) is dropped."""
    rows = []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            d = json.loads(line)
            rows.append((d["input"], d.get("source", str(path))))
    return rows
