"""nougen roundtable: the fleet's pre-PR review loop as code.

Three stages, each one command and each resumable:

    plan    peers critique a brief before any code is written
    review  peers review the local diff plus the test output before the PR opens
    final   one non-author verdict at the PR's live head

Every stage asks lanes from at least three model families (Codex/OpenAI,
Antigravity/Gemini, and a NouGenOpen lane). Lanes and their models are
discovered at run time; no model name is written in this file.

Each lane walks a model ladder that starts at its cheapest rung. It climbs one
rung only when a call hits a quota or rate limit, or comes back inconclusive
(no VERDICT line, or VERDICT: UNSURE). The first conclusive verdict stops the
lane. Each rung is tried once, attempts are 30 s apart, and at most one call
per provider is in flight. A credits error (HTTP 402) or a bot check stops the
lane and is reported: it is never retried.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

STAGES = ("plan", "review", "final")
VERDICTS = ("READY", "CHANGES", "UNSURE")
SEVERITIES = ("blocker", "major", "minor", "nit")
ATTEMPT_GAP_S = 30.0
RECALL_TIMEOUT_S = 20.0
CALL_TIMEOUT_S = 900.0

_VERDICT_RE = re.compile(r"^\s*\**\s*VERDICT\s*\**\s*:\s*\**\s*(READY|CHANGES|UNSURE)\b", re.I | re.M)
_FINDING_RE = re.compile(
    r"^\s*[-*]?\s*FINDING\s*:\s*(?P<loc>[^|]+?)\s*\|\s*(?P<sev>[A-Za-z]+)\s*\|\s*(?P<text>.+?)\s*$",
    re.I | re.M,
)
_QUOTA_RE = re.compile(
    r"\b429\b|rate[ _-]?limit|quota|usage limit|too many requests|resource[ _]exhausted|"
    r"capacity|overloaded|try again later|"
    # Claude Code words its plan limits this way, with no "quota" or 429 in the text.
    r"hit your [\w -]*limit|(usage|hour|daily|weekly|monthly|session|plan) limit reached",
    re.I,
)
_STOP_RE = re.compile(
    r"\b402\b|insufficient (credits|balance|funds)|out of credits|payment required|"
    r"credit balance|bot check|captcha|verify you are human|are you a robot|"
    # Account-wide caps every model on the provider shares: climbing cannot help.
    r"free-models-per-day|add \d+ credits|location is not supported|region (is )?not supported",
    re.I,
)
# A model that cannot answer a plain review prompt at all (e.g. tool-call-only
# models in a free catalogue). Skipping it is not an error and not a retry.
_UNUSABLE_RE = re.compile(
    r"requires a non-empty 'tools'|only respond with a tool|empty content|does not support (chat|text)",
    re.I,
)
_EFFORT_RANK = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}


# --------------------------------------------------------------------------
# Lanes and discovery
# --------------------------------------------------------------------------

@dataclass
class CallResult:
    """What one model call returned. `error` is set only when the call failed."""
    text: str = ""
    error: str = ""


Runner = Callable[[str, str, str], CallResult]  # (model, prompt, cwd) -> CallResult


@dataclass
class Lane:
    name: str            # "codex", "antigravity", "open:openrouter"
    family: str          # vendor family, used for the three-family rule
    provider: str        # one in-flight call per provider
    ladder: List[str]    # cheapest first
    runner: Runner
    aliases: Tuple[str, ...] = ()  # names that identify this lane as a commit author


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_ladder(codex_home: Optional[Path] = None) -> List[str]:
    """Codex models, cheapest first, from models_cache.json.

    In the cache, priority 1 is the most capable model, so the cheapest rung is
    the largest priority. Hidden entries and auto-review entries are skipped.
    """
    path = (codex_home or _codex_home()) / "models_cache.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    models = data.get("models", data) if isinstance(data, dict) else data
    keep = []
    for m in models if isinstance(models, list) else []:
        slug = str(m.get("slug") or "")
        if not slug or str(m.get("visibility", "")).lower() in ("hide", "hidden"):
            continue
        if "auto-review" in slug.lower() or "auto review" in str(m.get("display_name", "")).lower():
            continue
        if m.get("supported_in_api") is False:
            continue
        keep.append((int(m.get("priority") or 0), slug))
    keep.sort(key=lambda p: -p[0])
    return [slug for _, slug in keep]


def parse_agy_models(output: str, family: Optional[str] = None) -> List[str]:
    """Parse `agy models` output into a ladder, cheapest first.

    Lines look like "<id>\\t<display name>". The family is the first dash token
    of an id; by default the family of the first listed model is kept, so the
    lane stays one vendor without naming one here. Within the family the rungs
    go up by the effort suffix (low before medium before high), keeping list
    order for ties.
    """
    ids = []
    for line in output.splitlines():
        line = line.strip()
        if not line or "\t" not in line and " " in line and not re.match(r"^[\w.\-:]+\s", line):
            continue
        tok = re.split(r"\s+", line, maxsplit=1)[0]
        if not re.match(r"^[a-z0-9][\w.\-:]*$", tok, re.I) or "-" not in tok:
            continue
        ids.append(tok)
    if not ids:
        return []
    fam = (family or ids[0].split("-", 1)[0]).lower()
    ids = [i for i in ids if i.split("-", 1)[0].lower() == fam]

    def rank(pos_id):
        pos, mid = pos_id
        suffix = mid.rsplit("-", 1)[-1].lower()
        return (_EFFORT_RANK.get(suffix, 3), pos)

    return [mid for _, mid in sorted(enumerate(ids), key=rank)]


def parse_open_models(output: str) -> List[str]:
    """Parse `nougen_open.cli models --provider X` output, catalogue order."""
    out = []
    for line in output.splitlines():
        m = re.match(r"^\s*-\s+(\S+)\s*$", line)
        if m:
            out.append(m.group(1))
    return out


def _run(cmd: Sequence[str], *, stdin: str = "", cwd: Optional[str] = None,
         timeout: float = CALL_TIMEOUT_S) -> CallResult:
    try:
        p = subprocess.run(list(cmd), input=stdin, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return CallResult(error=f"timeout after {timeout:.0f}s")
    except OSError as e:
        return CallResult(error=f"{type(e).__name__}: {e}")
    text = (p.stdout or "").strip()
    if p.returncode != 0:
        return CallResult(text=text, error=((p.stderr or "") + "\n" + text).strip()[-2000:] or f"exit {p.returncode}")
    return CallResult(text=text)


def _codex_runner(model: str, prompt: str, cwd: str) -> CallResult:
    exe = shutil.which("codex")
    if not exe:
        return CallResult(error="codex not on PATH")
    return _run([exe, "exec", "-m", model, "-s", "read-only", "--skip-git-repo-check", "-C", cwd, "-"],
                stdin=prompt, cwd=cwd)


def _agy_runner(model: str, prompt: str, cwd: str) -> CallResult:
    exe = shutil.which("agy")
    if not exe:
        return CallResult(error="agy not on PATH")
    # Prompts carry diffs; pass them by file, not argv (Windows caps argv at 32k).
    # (Not under cwd/.git: in a worktree .git is a file.)
    import tempfile
    fd, name = tempfile.mkstemp(prefix="roundtable-agy-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(prompt)
    pf = Path(name)
    try:
        return _run([exe, "-p", f"Read the file {pf} and do exactly what it asks. Do not edit any file.",
                     "--model", model, "--mode", "plan", "--add-dir", str(pf.parent)], cwd=cwd)
    finally:
        try:
            pf.unlink()
        except OSError:
            pass


def _open_runner(provider: str) -> Runner:
    def run(model: str, prompt: str, cwd: str) -> CallResult:
        code = (
            "import sys,json\n"
            "from nougen_open.providers import BY_NAME\n"
            "from nougen_open.client import query\n"
            f"p=BY_NAME[{provider!r}]\n"
            "keys=p.keys()\n"
            "if not keys: print(json.dumps({'error':'no key'})); sys.exit(0)\n"
            f"r=query(p,{model!r},sys.stdin.read(),keys[0],max_tokens=4096,temperature=0.2,timeout=600)\n"
            "print(json.dumps({'text':r.get('content',''),'error':'' if r.get('success') else r.get('error','')}))\n"
        )
        res = _run([sys.executable, "-c", code], stdin=prompt, cwd=cwd)
        if res.error and not res.text:
            return res
        try:
            d = json.loads(res.text.splitlines()[-1])
            return CallResult(text=d.get("text", ""), error=d.get("error", ""))
        except (ValueError, IndexError):
            return CallResult(error=res.error or "unparseable NouGenOpen output")
    return run


def ladders_file() -> Path:
    return Path(os.environ.get("NOUGEN_ROUNDTABLE_LADDERS")
                or Path.home() / ".nougen" / "roundtable" / "ladders.json")


def apply_ladder_order(lane_name: str, discovered: List[str], order: Optional[dict] = None,
                       notes: Optional[List[str]] = None) -> List[str]:
    """Reorder a discovered ladder by the operator's ladder file.

    The file maps a lane name to models, cheapest first. It is data, kept out of
    code so a rule change ("Gemini coding starts at hydrogen-medium") needs no
    release. Only models discovery actually found are kept, so a stale entry
    cannot invent a model. With no file entry, low-effort rungs are dropped
    (low effort is for classification, not review) unless nothing else is left.
    """
    if order is None:
        try:
            order = json.loads(ladders_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            order = {}
    wanted = order.get(lane_name) if isinstance(order, dict) else None
    if wanted:
        got = [m for m in wanted if m in discovered]
        missing = [m for m in wanted if m not in discovered]
        if missing and notes is not None:
            # A ladder entry this machine cannot call is skipped, never invented;
            # say so, or a renamed model silently shortens the ladder.
            notes.append(f"{lane_name}: ladder file lists {', '.join(missing)}; "
                         "not offered here, skipped")
        if got:
            return got
    no_low = [m for m in discovered if m.rsplit("-", 1)[-1].lower() not in ("low", "minimal", "none")]
    return no_low or discovered


def discover_lanes(*, open_providers: Sequence[str] = ("openrouter",),
                   agy_family: Optional[str] = None) -> Tuple[List[Lane], List[str]]:
    """Find the lanes this machine can call. Returns (lanes, notes)."""
    lanes: List[Lane] = []
    notes: List[str] = []

    if shutil.which("codex"):
        ladder = codex_ladder()
        if ladder:
            lanes.append(Lane("codex", "openai", "openai", apply_ladder_order("codex", ladder, notes=notes), _codex_runner,
                              ("codex", "openai", "chatgpt", "gpt")))
        else:
            notes.append("codex: models_cache.json missing or empty")
    else:
        notes.append("codex: not on PATH")

    if shutil.which("agy"):
        res = _run([shutil.which("agy"), "models"], timeout=60)
        ladder = parse_agy_models(res.text, agy_family)
        if ladder:
            fam = ladder[0].split("-", 1)[0].lower()
            lanes.append(Lane("antigravity", fam, "antigravity", apply_ladder_order("antigravity", ladder, notes=notes),
                              _agy_runner,
                              ("antigravity", "agy", fam)))
        else:
            notes.append(f"antigravity: `agy models` gave no models ({res.error[:120]})")
    else:
        notes.append("antigravity: not on PATH")

    for prov in open_providers:
        res = _run([sys.executable, "-m", "nougen_open.cli", "models", "--provider", prov], timeout=120)
        ladder = parse_open_models(res.text)
        if ladder:
            lanes.append(Lane(f"open:{prov}", f"open:{prov}", prov, ladder, _open_runner(prov),
                              ("nougenopen", prov)))
        else:
            notes.append(f"open:{prov}: no models ({(res.error or 'empty catalogue')[:120]})")
    return lanes, notes


# --------------------------------------------------------------------------
# Parsing answers
# --------------------------------------------------------------------------

@dataclass
class Finding:
    file: str
    line: int
    severity: str
    text: str


def parse_verdict(text: str) -> str:
    """The last VERDICT line wins. No line means UNSURE."""
    found = _VERDICT_RE.findall(text or "")
    return found[-1].upper() if found else "UNSURE"


def has_verdict_line(text: str) -> bool:
    return bool(_VERDICT_RE.search(text or ""))


def parse_findings(text: str) -> List[Finding]:
    out = []
    for m in _FINDING_RE.finditer(text or ""):
        loc = m.group("loc").strip().strip("`")
        fm = re.match(r"^(.*?):(\d+)", loc)
        file, line = (fm.group(1), int(fm.group(2))) if fm else (loc, 0)
        sev = m.group("sev").lower()
        if sev not in SEVERITIES:
            sev = "minor"
        out.append(Finding(file.strip(), line, sev, m.group("text").strip()))
    return out


def classify_error(err: str) -> str:
    """"stop" for credits, account caps and bot checks; "quota" for limits;
    "unusable" for a model that cannot take a plain prompt; else "error"."""
    if not err:
        return ""
    if _UNUSABLE_RE.search(err):
        return "unusable"
    if _STOP_RE.search(err):
        return "stop"
    if _QUOTA_RE.search(err):
        return "quota"
    return "error"


# --------------------------------------------------------------------------
# The ladder
# --------------------------------------------------------------------------

class ProviderGate:
    """At most one call in flight per provider, across every lane and stage."""

    def __init__(self):
        self._locks: Dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.in_flight: Dict[str, int] = {}
        self.max_seen: Dict[str, int] = {}

    def lock(self, provider: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(provider, threading.Lock())

    def enter(self, provider: str):
        with self._guard:
            n = self.in_flight.get(provider, 0) + 1
            self.in_flight[provider] = n
            self.max_seen[provider] = max(self.max_seen.get(provider, 0), n)

    def leave(self, provider: str):
        with self._guard:
            self.in_flight[provider] -= 1


@dataclass
class Attempt:
    rung: int
    model: str
    outcome: str   # "verdict", "inconclusive", "quota", "stop", "error"
    verdict: str
    error: str
    log: str
    seconds: float


@dataclass
class LaneResult:
    lane: str
    family: str
    provider: str
    head: str
    verdict: str = "UNSURE"
    model: str = ""
    final_rung: int = -1
    start_rung: int = 0
    quota_hits: int = 0
    stopped: str = ""
    findings: List[Finding] = field(default_factory=list)
    attempts: List[Attempt] = field(default_factory=list)

    @property
    def conclusive(self) -> bool:
        return self.verdict in ("READY", "CHANGES")


def run_ladder(lane: Lane, prompt: str, *, cwd: str, head: str, log_dir: Path,
               gate: ProviderGate, start_rung: int = 0,
               sleep: Callable[[float], None] = time.sleep,
               gap_s: float = ATTEMPT_GAP_S) -> LaneResult:
    res = LaneResult(lane.name, lane.family, lane.provider, head, start_rung=start_rung)
    log_dir.mkdir(parents=True, exist_ok=True)
    tried = set()
    start = max(0, min(start_rung, len(lane.ladder) - 1)) if lane.ladder else 0
    for rung in range(start, len(lane.ladder)):
        model = lane.ladder[rung]
        if model in tried:
            continue
        tried.add(model)
        if res.attempts:
            sleep(gap_s)
        lock = gate.lock(lane.provider)
        with lock:
            gate.enter(lane.provider)
            t0 = time.monotonic()
            try:
                call = lane.runner(model, prompt, cwd)
            except Exception as e:  # a runner bug must not take the stage down
                call = CallResult(error=f"{type(e).__name__}: {e}")
            finally:
                gate.leave(lane.provider)
            secs = time.monotonic() - t0
        kind = classify_error(call.error)
        verdict = parse_verdict(call.text) if not kind else "UNSURE"
        if kind:
            outcome = kind
        elif has_verdict_line(call.text) and verdict != "UNSURE":
            outcome = "verdict"
        else:
            outcome = "inconclusive"
        log = log_dir / f"{lane.name.replace(':', '_')}-attempt{len(res.attempts) + 1}-rung{rung}.log"
        log.write_text(
            f"lane: {lane.name}\nmodel: {model}\nrung: {rung}\nhead: {head}\noutcome: {outcome}\n"
            f"error: {call.error}\n\n--- answer ---\n{call.text}\n", encoding="utf-8")
        res.attempts.append(Attempt(rung, model, outcome, verdict, call.error[:500], str(log), round(secs, 2)))
        res.model, res.final_rung = model, rung
        if outcome == "quota":
            res.quota_hits += 1
            continue
        if outcome == "unusable":
            continue
        if outcome in ("stop", "error"):
            # Only quota and inconclusive answers climb; anything else ends the lane.
            res.stopped = call.error[:300]
            break
        res.findings = parse_findings(call.text)
        res.verdict = verdict
        if outcome == "verdict":
            break
    return res


# --------------------------------------------------------------------------
# Git, authors, recall
# --------------------------------------------------------------------------

def _git(repo: str, *args: str, timeout: float = 60) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def branch_authors(repo: str, base: str, head: str = "HEAD") -> List[str]:
    """Every author name/email and Co-Authored-By trailer on base..head, lowercased."""
    out = _git(repo, "log", f"{base}..{head}", "--format=%an <%ae>%n%B%n---")
    who = []
    for line in out.splitlines():
        line = line.strip()
        m = re.match(r"(?i)^co-authored-by:\s*(.+)$", line)
        if m:
            who.append(m.group(1).lower())
        elif "<" in line and line.endswith(">") and not line.startswith(("-", "#")):
            who.append(line.lower())
    return sorted(set(who))


def author_lanes(lanes: Sequence[Lane], authors: Sequence[str]) -> List[str]:
    """Lanes whose identity shows up in the branch's authors or trailers."""
    out = []
    for lane in lanes:
        keys = [a.lower() for a in (lane.aliases or (lane.name,))]
        if any(re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", a) for a in authors for k in keys):
            out.append(lane.name)
    return out


def recall_start_rungs(lanes: Sequence[Lane], repo_slug: str, *,
                       search: Optional[Callable[[], str]] = None,
                       timeout: float = RECALL_TIMEOUT_S) -> Dict[str, int]:
    """Starting rung per lane from past runs. Any failure means rung 0.

    A lane starts higher only when every similar past run (same repo, same
    lane) finished above that rung, and the model it finished on is still on
    the ladder.
    """
    starts = {lane.name: 0 for lane in lanes}
    try:
        text = search() if search else _run(["nougen", "search", "roundtable", "--json"], timeout=timeout).text
    except Exception:
        return starts
    runs = []
    for m in re.finditer(r"ROUNDTABLE_JSON:\s*(\{.*?\})\s*(?:$|\n)", text or "", re.M):
        try:
            runs.append(json.loads(m.group(1)))
        except ValueError:
            continue
    if not runs:
        for m in re.finditer(r"ROUNDTABLE_JSON:\s*(\{.*\})", (text or "").replace("\\n", "\n").replace('\\"', '"')):
            try:
                runs.append(json.loads(m.group(1)))
            except ValueError:
                continue
    for lane in lanes:
        finals = []
        for r in runs:
            if r.get("repo") != repo_slug:
                continue
            ln = (r.get("lanes") or {}).get(lane.name)
            if ln and ln.get("final_model") in lane.ladder:
                finals.append(lane.ladder.index(ln["final_model"]))
        if finals and min(finals) > 0:
            starts[lane.name] = min(finals)
    return starts


def capture_shard(report: dict, *, add: Optional[Callable[[str], None]] = None) -> str:
    summary = {
        "repo": report["repo"], "stage": report["stage"], "head": report["head"],
        "overall": report["overall"],
        "lanes": {r["lane"]: {"final_model": r["model"], "final_rung": r["final_rung"],
                              "verdict": r["verdict"], "quota_hits": r["quota_hits"]}
                  for r in report["lanes"]},
    }
    body = (f"roundtable {report['stage']} {report['repo']} @ {report['head'][:12]}: {report['overall']}\n"
            + "\n".join(f"- {k}: {v['final_model']} rung {v['final_rung']} -> {v['verdict']}, "
                        f"quota hits {v['quota_hits']}" for k, v in summary["lanes"].items())
            + "\nROUNDTABLE_JSON: " + json.dumps(summary, sort_keys=True) + "\n")
    ok, why = True, ""
    try:
        if add:
            add(body)
        else:
            p = subprocess.run(["nougen", "add", "--stdin", "--tags", "roundtable"], input=body, text=True,
                               capture_output=True, timeout=60, encoding="utf-8")
            if p.returncode != 0:
                ok, why = False, (p.stderr or p.stdout or f"exit {p.returncode}").strip()[:200]
    except Exception as e:  # never blocks the run, but never silent either
        ok, why = False, f"{type(e).__name__}: {e}"
    report["shard_captured"] = ok
    if not ok:
        report["shard_error"] = why
        print(f"[roundtable] shard capture failed: {why}", file=sys.stderr)
    return body


# --------------------------------------------------------------------------
# Prompts and the merged report
# --------------------------------------------------------------------------

_ANSWER_SHAPE = """
Answer format (required):
- One line per issue: FINDING: <file>:<line> | <blocker|major|minor|nit> | <what is wrong and why>
  (for a plan with no file yet, use the section name as <file> and 0 as <line>)
- Last line: VERDICT: READY, VERDICT: CHANGES, or VERDICT: UNSURE
READY means you would ship it as is. Do not edit files. Be specific; no praise.
"""


def plan_prompt(brief: str) -> str:
    return ("You are a peer reviewer on a pre-code round table. Critique this plan before any code "
            "is written: wrong assumptions, missing cases, simpler designs, risks.\n\n"
            f"=== BRIEF ===\n{brief}\n=== END BRIEF ===\n" + _ANSWER_SHAPE)


def review_prompt(diff: str, test_cmd: str, test_out: str, test_rc: Optional[int]) -> str:
    tests = (f"Test command: {test_cmd}\nExit code: {test_rc}\n--- output (tail) ---\n{test_out[-6000:]}\n"
             if test_cmd else "No test command was given.\n")
    return ("You are a peer reviewer on a pre-PR round table. Review this diff for bugs, regressions, "
            "missing tests and broken repo rules. Cite file:line from the new side of the diff.\n\n"
            f"=== DIFF ===\n{diff}\n=== END DIFF ===\n\n=== TESTS ===\n{tests}=== END TESTS ===\n"
            + _ANSWER_SHAPE)


def final_prompt(pr: str, head: str, diff: str) -> str:
    return (f"You give the one final, non-author verdict on PR {pr} at head {head}. Review the whole "
            f"diff below.\n\n=== DIFF ===\n{diff}\n=== END DIFF ===\n" + _ANSWER_SHAPE)


def merge_report(stage: str, repo: str, head: str, results: Sequence[LaneResult],
                 excluded: Sequence[str] = ()) -> dict:
    groups: Dict[Tuple[str, int], Dict[str, Finding]] = {}
    for r in results:
        for f in r.findings:
            groups.setdefault((f.file, f.line), {})[r.lane] = f
    sev_order = {s: i for i, s in enumerate(SEVERITIES)}
    findings = []
    for (file, line), by_lane in sorted(groups.items(),
                                        key=lambda kv: (min(sev_order[f.severity] for f in kv[1].values()),
                                                        kv[0])):
        sevs = {ln: f.severity for ln, f in by_lane.items()}
        silent = [r.lane for r in results if r.lane not in by_lane and r.conclusive]
        disagree = []
        if len(set(sevs.values())) > 1:
            disagree.append("severity: " + ", ".join(f"{ln}={s}" for ln, s in sorted(sevs.items())))
        if silent and len(results) > 1:
            disagree.append("not raised by: " + ", ".join(sorted(silent)))
        findings.append({
            "file": file, "line": line,
            "severity": min(sevs.values(), key=lambda s: sev_order[s]),
            "lanes": sorted(by_lane), "text": {ln: f.text for ln, f in sorted(by_lane.items())},
            "disagreement": "; ".join(disagree),
        })
    heads = {r.head for r in results}
    verdicts = {r.lane: r.verdict for r in results}
    vdis = ""
    if len(set(verdicts.values())) > 1:
        vdis = ", ".join(f"{ln}={v}" for ln, v in sorted(verdicts.items()))
    overall = "READY" if results and all(v == "READY" for v in verdicts.values()) and len(heads) == 1 \
        and head in heads else ("CHANGES" if any(v == "CHANGES" for v in verdicts.values()) else "UNSURE")
    return {
        "stage": stage, "repo": repo, "head": head, "overall": overall,
        "families": sorted({r.family for r in results}),
        "excluded_authors": list(excluded),
        "verdict_disagreement": vdis,
        "findings": findings,
        "lanes": [{**{k: v for k, v in asdict(r).items() if k not in ("findings",)},
                   "conclusive": r.conclusive} for r in results],
    }


def render_markdown(report: dict) -> str:
    L = [f"## Round table: {report['stage']} at `{report['head'][:12]}` — **{report['overall']}**", ""]
    if report["excluded_authors"]:
        L.append(f"Author lanes excluded: {', '.join(report['excluded_authors'])}")
    if report["verdict_disagreement"]:
        L.append(f"Lanes disagree on the verdict: {report['verdict_disagreement']}")
    L += ["", "### Findings", ""]
    if not report["findings"]:
        L.append("None raised.")
    for f in report["findings"]:
        L.append(f"- `{f['file']}:{f['line']}` **{f['severity']}** — raised by {', '.join(f['lanes'])}")
        for ln, t in f["text"].items():
            L.append(f"  - {ln}: {t}")
        if f["disagreement"]:
            L.append(f"  - disagreement: {f['disagreement']}")
    L += ["", "### Verdicts", "", "| lane | verdict | model | rung | commit | quota hits |",
          "|---|---|---|---|---|---|"]
    for r in report["lanes"]:
        note = f" (stopped: {r['stopped'][:80]})" if r["stopped"] else ""
        L.append(f"| {r['lane']} | {r['verdict']}{note} | {r['model']} | {r['final_rung']} | "
                 f"`{r['head'][:12]}` | {r['quota_hits']} |")
    L += ["", "Overall is READY only when every peer said READY at the same head commit.",
          "<!-- nougen-roundtable -->"]
    return "\n".join(L)


# --------------------------------------------------------------------------
# Stages
# --------------------------------------------------------------------------

@dataclass
class Context:
    repo: str                       # local checkout path
    repo_slug: str                  # owner/name
    run_dir: Path
    lanes: List[Lane]
    gate: ProviderGate = field(default_factory=ProviderGate)
    sleep: Callable[[float], None] = time.sleep
    gap_s: float = ATTEMPT_GAP_S
    search: Optional[Callable[[], str]] = None
    add: Optional[Callable[[str], None]] = None
    min_families: int = 3


def _state_path(ctx: Context, stage: str) -> Path:
    return ctx.run_dir / f"{stage}.json"


def _load_done(ctx: Context, stage: str, head: str) -> Dict[str, LaneResult]:
    """Resume: conclusive lane results already recorded for this head."""
    try:
        data = json.loads(_state_path(ctx, stage).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    done = {}
    for r in data.get("results", []):
        if r.get("head") == head and r.get("verdict") in ("READY", "CHANGES"):
            r = dict(r)
            r["findings"] = [Finding(**f) for f in r.get("findings", [])]
            r["attempts"] = [Attempt(**a) for a in r.get("attempts", [])]
            done[r["lane"]] = LaneResult(**r)
    return done


def _save(ctx: Context, stage: str, head: str, results: Sequence[LaneResult]):
    ctx.run_dir.mkdir(parents=True, exist_ok=True)
    _state_path(ctx, stage).write_text(json.dumps(
        {"stage": stage, "head": head, "results": [asdict(r) for r in results]}, indent=2), encoding="utf-8")


def _check_families(ctx: Context, lanes: Sequence[Lane]):
    fams = {lane.family for lane in lanes}
    if len(fams) < ctx.min_families:
        raise RuntimeError(f"round table needs {ctx.min_families} model families, found {len(fams)}: "
                           f"{', '.join(sorted(fams)) or 'none'}")


def run_peers(ctx: Context, stage: str, prompt: str, head: str) -> dict:
    lanes = list(ctx.lanes)
    _check_families(ctx, lanes)
    starts = recall_start_rungs(lanes, ctx.repo_slug, search=ctx.search)
    done = _load_done(ctx, stage, head)
    results: Dict[str, LaneResult] = dict(done)
    todo = [lane for lane in lanes if lane.name not in done]
    threads = []
    lock = threading.Lock()

    def work(lane: Lane):
        try:
            r = run_ladder(lane, prompt, cwd=ctx.repo, head=head, log_dir=ctx.run_dir / stage,
                           gate=ctx.gate, start_rung=starts.get(lane.name, 0), sleep=ctx.sleep, gap_s=ctx.gap_s)
        except Exception as exc:
            r = LaneResult(lane.name, lane.family, lane.provider, head,
                           stopped=f"review lane failed ({type(exc).__name__})")
        with lock:
            results[lane.name] = r

    for lane in todo:
        t = threading.Thread(target=work, args=(lane,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    ordered = [results.get(lane.name) or LaneResult(lane.name, lane.family, lane.provider, head,
                                                   stopped="no review result") for lane in lanes]
    _save(ctx, stage, head, ordered)
    report = merge_report(stage, ctx.repo_slug, head, ordered)
    capture_shard(report, add=ctx.add)
    return report


def run_final(ctx: Context, pr: str, head: str, diff: str, authors: Sequence[str]) -> dict:
    excluded = author_lanes(ctx.lanes, authors)
    eligible = [lane for lane in ctx.lanes if lane.name not in excluded]
    if not eligible:
        raise RuntimeError("every lane authored this branch; no non-author lane can give the final verdict")
    done = _load_done(ctx, "final", head)
    for lane in eligible:
        if lane.name in done:
            r = done[lane.name]
            break
    else:
        starts = recall_start_rungs(eligible, ctx.repo_slug, search=ctx.search)
        prompt = final_prompt(pr, head, diff)
        r = None
        for lane in eligible:
            r = run_ladder(lane, prompt, cwd=ctx.repo, head=head, log_dir=ctx.run_dir / "final",
                           gate=ctx.gate, start_rung=starts.get(lane.name, 0), sleep=ctx.sleep, gap_s=ctx.gap_s)
            if r.conclusive:
                break
    _save(ctx, "final", head, [r])
    report = merge_report("final", ctx.repo_slug, head, [r], excluded)
    capture_shard(report, add=ctx.add)
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _repo_slug(repo: str) -> str:
    try:
        url = _git(repo, "remote", "get-url", "origin").strip()
    except Exception:
        return Path(repo).resolve().name
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else url


def _parse_pr(spec: str) -> Tuple[str, int]:
    m = re.match(r"^([\w.\-]+/[\w.\-]+)#(\d+)$", spec.strip())
    if not m:
        raise ValueError(f"PR must look like owner/repo#N, got {spec!r}")
    return m.group(1), int(m.group(2))


def _gh(*args: str, stdin: str = "") -> str:
    p = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {p.stderr.strip()[:300]}")
    return p.stdout


def review_key(head: str, dirty: str, base: str = "", test_rc: Optional[int] = None) -> str:
    """Cache key for the review stage: HEAD plus a fingerprint of the other inputs.

    The review prompt also carries uncommitted changes, the base it diffs
    against, and the test result. If any of those change, a re-run must not
    replay old verdicts, so they go into the key. Test output text is left out
    on purpose: timings in it differ on every run.
    """
    extra = "" if not (dirty.strip() or base or test_rc is not None) else f"{base}\0{test_rc}\0{dirty}"
    if not extra:
        return head
    return f"{head}+in-{hashlib.sha256(extra.encode('utf-8')).hexdigest()[:12]}"


def _default_run_dir(slug: str, key: str) -> Path:
    return Path.home() / ".nougen" / "roundtable" / slug.replace("/", "__") / key


def add_parser(subparsers) -> None:
    p = subparsers.add_parser("roundtable", help="Pre-PR review round table: plan, review, final")
    sub = p.add_subparsers(dest="rt_stage")
    common = argparse_common()
    sp = sub.add_parser("plan", parents=[common], help="Peers critique a brief before code is written")
    sp.add_argument("--brief", required=True, help="Path to the brief (markdown)")
    sr = sub.add_parser("review", parents=[common], help="Peers review the local diff and test output")
    sr.add_argument("--base", default="origin/main", help="Base ref for git diff (default origin/main)")
    sr.add_argument("--test-cmd", default="", help="Test command, run in the repo before review")
    sf = sub.add_parser("final", parents=[common], help="One non-author verdict at the PR's live head")
    sf.add_argument("--pr", required=True, help="owner/repo#N")
    sf.add_argument("--post", action="store_true", help="Post the merged report as one PR comment")
    sub.add_parser("lanes", parents=[common], help="Show discovered lanes and ladders")


def argparse_common():
    import argparse
    c = argparse.ArgumentParser(add_help=False)
    c.add_argument("--repo", default=".", help="Local checkout (default .)")
    c.add_argument("--run-dir", help="Where state and attempt logs go")
    c.add_argument("--open-provider", action="append",
                   help="NouGenOpen provider lane(s); default openrouter")
    c.add_argument("--agy-family", help="Antigravity model family (default: first listed)")
    c.add_argument("--json", action="store_true", help="Print the report as JSON")
    return c


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="nougen", description="NouGen round table")
    add_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["roundtable", *(argv if argv is not None else sys.argv[1:])])
    try:
        return cmd_roundtable(args)
    except (RuntimeError, ValueError, OSError) as e:
        print(f"[roundtable] {e}", file=sys.stderr)
        return 2


def cmd_roundtable(args) -> int:
    stage = getattr(args, "rt_stage", None)
    if not stage:
        print("usage: nougen roundtable {plan,review,final,lanes} ...", file=sys.stderr)
        return 2
    repo = str(Path(args.repo).resolve())
    lanes, notes = discover_lanes(open_providers=args.open_provider or ["openrouter"],
                                  agy_family=args.agy_family)
    for n in notes:
        print(f"[roundtable] {n}", file=sys.stderr)
    if stage == "lanes":
        for lane in lanes:
            print(f"{lane.name} ({lane.family}, provider {lane.provider}): {' < '.join(lane.ladder)}")
        return 0

    slug = _repo_slug(repo)
    if stage == "plan":
        brief = Path(args.brief).read_text(encoding="utf-8")
        import hashlib
        head = "brief:" + hashlib.sha256(brief.encode()).hexdigest()[:16]
        ctx = Context(repo, slug, Path(args.run_dir) if args.run_dir else _default_run_dir(slug, head[6:]), lanes)
        report = run_peers(ctx, "plan", plan_prompt(brief), head)
    elif stage == "review":
        head = _git(repo, "rev-parse", "HEAD").strip()
        diff = _git(repo, "diff", f"{args.base}...HEAD")
        dirty = _git(repo, "diff", "HEAD")
        if dirty.strip():
            diff += "\n# --- uncommitted changes ---\n" + dirty
        test_out, rc = "", None
        if args.test_cmd:
            p = subprocess.run(args.test_cmd, shell=True, cwd=repo, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=3600)
            test_out, rc = (p.stdout or "") + (p.stderr or ""), p.returncode
        head = review_key(head, dirty, args.base, rc)
        ctx = Context(repo, slug, Path(args.run_dir) if args.run_dir else _default_run_dir(slug, head[:12]), lanes)
        report = run_peers(ctx, "review", review_prompt(diff, args.test_cmd, test_out, rc), head)
    else:
        pr_repo, num = _parse_pr(args.pr)
        meta = json.loads(_gh("pr", "view", str(num), "-R", pr_repo, "--json", "headRefOid,baseRefName,commits"))
        head = meta["headRefOid"]
        diff = _gh("pr", "diff", str(num), "-R", pr_repo)
        authors = []
        for c in meta.get("commits", []):
            for a in c.get("authors", []):
                authors.append(f"{a.get('name', '')} <{a.get('email', '')}>".lower())
            for line in (c.get("messageBody") or "").splitlines():
                m = re.match(r"(?i)^co-authored-by:\s*(.+)$", line.strip())
                if m:
                    authors.append(m.group(1).lower())
        ctx = Context(repo, pr_repo, Path(args.run_dir) if args.run_dir else _default_run_dir(pr_repo, head[:12]),
                      lanes)
        report = run_final(ctx, args.pr, head, diff, authors)
        if args.post:
            live = json.loads(_gh("pr", "view", str(num), "-R", pr_repo, "--json", "headRefOid"))["headRefOid"]
            if live != head:
                print(f"[roundtable] head moved {head[:12]} -> {live[:12]}; not posting a stale verdict",
                      file=sys.stderr)
            else:
                _gh("pr", "comment", str(num), "-R", pr_repo, "--body-file", "-", stdin=render_markdown(report))

    print(json.dumps(report, indent=2) if args.json else render_markdown(report))
    return 0 if report["overall"] == "READY" else 1
