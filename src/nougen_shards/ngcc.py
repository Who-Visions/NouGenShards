"""NouGen Context Compiler (NGCC): compile one pipeline stage's context packet.

Absorbs the ICM method (github.com/RinDig/Interpretable-Context-Methodology, MIT;
arXiv 2603.16021), not the package. Layers are emitted most-stable first so the
prompt prefix is byte-identical across runs and the provider cache can hold it:

    L0 identity   L1 routing   L2 stage contract   L3 reference shards  | L4 live tail
    \\_____________________ cached prefix ________________________/

Rules (GM elevation m-0a6b619cffe092aa985e, 2026-12-09):
  * nothing per-run (timestamps, nonces, run ids) goes into L0-L3;
  * L3 is ordered by shard id, never by score: score only decides inclusion;
  * every recalled shard passes ``subconscious.rerank`` (24h falsifier + own-insight down-rank);
  * if recall misses its deadline, the last good L3 block for this contract version is served.
"""
from __future__ import annotations

import hashlib
import json
import os
import concurrent.futures as cf
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import subconscious

RecallFn = Callable[[str], List[Dict[str, Any]]]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tokens(text: str) -> int:
    return (len(text) + 3) // 4


@dataclass(frozen=True)
class StageInput:
    """One row of an ICM Inputs table: where to look, which part, and why."""
    source: str            # recall query, or a file path
    scope: str = ""        # section/scope: the main lever on token count
    why: str = ""


@dataclass(frozen=True)
class StageContract:
    stage: str
    version: str
    inputs: Sequence[StageInput]
    process: Sequence[str]
    outputs: Sequence[str]
    permissions: Sequence[str] = ()
    token_budget: int = 8000
    checkpoint: bool = False   # human review: creative stages only

    def render(self) -> str:
        d = asdict(self)
        d["inputs"] = [asdict(i) for i in self.inputs]
        return json.dumps(d, sort_keys=True, separators=(",", ":"))


@dataclass
class CompiledPacket:
    stage: str
    contract_version: str
    prefix: str
    tail: str
    prefix_hash: str
    l3_hash: str
    shard_refs: List[str] = field(default_factory=list)
    permissions: List[str] = field(default_factory=list)
    token_budget: int = 0
    tokens: int = 0
    l3_source: str = "recall"      # recall | fallback | empty
    dropped_falsified: int = 0
    over_budget: bool = False

    @property
    def text(self) -> str:
        return self.prefix + self.tail


def _default_cache_dir() -> Path:
    return Path(os.environ.get("NGCC_CACHE_DIR", Path.home() / ".nougen" / "ngcc"))


def _cache_path(contract: StageContract, cache_dir: Path) -> Path:
    key = _sha(f"{contract.stage}|{contract.version}")[:24]
    return cache_dir / f"l3_{key}.json"


def _shard_id(s: Dict[str, Any]) -> str:
    sid = s.get("id", s.get("shard_id", ""))
    db = s.get("db", s.get("source", ""))
    return f"{sid}@db{db}" if db not in ("", None) else str(sid)


def _render_l3(shards: List[Dict[str, Any]]) -> str:
    rows = sorted(shards, key=_shard_id)
    return "\n".join(
        f"[{_shard_id(s)}] {s.get('title', '')}\n{s.get('content', s.get('text', ''))}" for s in rows
    )


def _recall_l3(contract: StageContract, recall: RecallFn, per_input: int):
    pulled: Dict[str, Dict[str, Any]] = {}
    before = 0
    for inp in contract.inputs:
        got = recall(f"{inp.source} {inp.scope}".strip()) or []
        ranked = subconscious.rerank(list(got))
        before += len(got) - len(ranked)   # removed by the falsifier only
        for s in ranked[:per_input]:
            pulled.setdefault(_shard_id(s), s)
    kept = list(pulled.values())
    return kept, before


def compile_stage(
    contract: StageContract,
    *,
    identity: str,
    routing: str,
    recall: RecallFn,
    live: str = "",
    deadline_s: float = 20.0,
    per_input: int = 5,
    cache_dir: Optional[Path] = None,
) -> CompiledPacket:
    """Resolve, scope, assemble and validate one stage's packet."""
    cache_dir = Path(cache_dir) if cache_dir else _default_cache_dir()
    cpath = _cache_path(contract, cache_dir)

    shards: List[Dict[str, Any]] = []
    source = "recall"
    dropped = 0
    pool = cf.ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_recall_l3, contract, recall, per_input)
        shards, dropped = fut.result(timeout=deadline_s)
        l3 = _render_l3(shards)
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix(".tmp")
        tmp.write_text(json.dumps({"l3": l3, "refs": sorted(_shard_id(s) for s in shards)}))
        os.replace(tmp, cpath)
        refs = sorted(_shard_id(s) for s in shards)
    except (cf.TimeoutError, Exception):
        if cpath.exists():
            cached = json.loads(cpath.read_text())
            l3, refs, source = cached["l3"], cached["refs"], "fallback"
        else:
            l3, refs, source = "", [], "empty"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    prefix = "\n\n".join([
        "## L0 identity\n" + identity.strip(),
        "## L1 routing\n" + routing.strip(),
        "## L2 stage contract\n" + contract.render(),
        "## L3 reference\n" + l3,
    ]) + "\n\n"
    tail = "## L4 live\n" + live.strip() + "\n" if live else ""
    tokens = _tokens(prefix + tail)
    return CompiledPacket(
        stage=contract.stage,
        contract_version=contract.version,
        prefix=prefix,
        tail=tail,
        prefix_hash=_sha(prefix),
        l3_hash=_sha(l3),
        shard_refs=refs,
        permissions=list(contract.permissions),
        token_budget=contract.token_budget,
        tokens=tokens,
        l3_source=source,
        dropped_falsified=dropped,
        over_budget=tokens > contract.token_budget,
    )
