"""Old order against living order on a real vault. Never writes to the vault.

    python tools/living_recall_vault_check.py --live                          # no copy, no extra disk
    python tools/living_recall_vault_check.py --copy-to D:/tmp/vault-copy     # copy, then compare
    python tools/living_recall_vault_check.py --use-copy D:/tmp/vault-copy    # reuse that copy

``--live`` opens every database in this process with SQLite's read-only mode, so a write
fails instead of landing, and reads the replacement links once by scan where the link
index is missing. The copy modes use SQLite's online backup and build the index on the
copy. Every question runs twice through ``federated_retrieve`` with peers off, once with
NOUGEN_LIVING_RANK=0 and once with it on, back to back and taking turns to go first, so
a busy machine slows both alike. Two sets, sampled with a fixed seed:

* known items: recall_eval's own title and body questions. This is the regression
  check, since the living order must not lose a shard people can find today.
* replaced pairs: a shard that says it replaces another, asked with the OLD one's title
  words in alphabetical order. The new one should come first. A pair is left out when the
  old shard has more authority, since there the old one is meant to win. (The title typed exactly is
  a request for that very shard, and both orders answer it with the old one.)

Prints scores, latency and HOLD or OK. No title, body or query is printed.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import recall_eval as ev  # noqa: E402

MAX_LOSS = 0.01        # known-item recall@5 or MRR may not fall by more than this
MAX_SLOWDOWN = 1.5     # p95 latency, living against old
MIN_SHARED = 0.5       # share of the old title's words the new shard must repeat: a link can name another node's row


def copy_vault(core, dest: Path) -> int:
    """Online backup of each grid DB, source opened read-only."""
    dest.mkdir(parents=True, exist_ok=True)
    done = 0
    for db in range(1, core.MAX_DB_COUNT + 1):
        src = core.get_db_path(db)
        if not src.exists():
            continue
        out = dest / src.name
        if out.resolve() == src.resolve():
            raise SystemExit("the copy folder is the vault itself")
        a = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
        b = sqlite3.connect(out)
        try:
            a.backup(b, pages=20000)
        finally:
            a.close()
            b.close()
        done += 1
    return done


def words(text: str) -> set:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", text or "")} - ev.STOP - {"the", "and", "for"}


def replaced_pairs(core, n: int, seed: int) -> list:
    """[(question, new key, old key)] from the links written in the vault."""
    from nougen_shards import living_rank
    node = core._capture_machine()
    conns = {i: core.get_connection(i) for i in range(1, core.MAX_DB_COUNT + 1) if core.get_db_path(i).exists()}
    pairs = []
    try:
        for db, conn in conns.items():
            rows = conn.execute("SELECT id, title, tags, event_type FROM shards WHERE COALESCE(enc, 0) = 0 AND "
                                "(tags LIKE '%supersedes:%' OR title LIKE 'Correction to shard%')").fetchall()
            for sid, title, tags, kind in rows:
                rank = living_rank.authority({"tags": tags, "event_type": kind})
                for key, _whole, _pinned in living_rank.links_in({"title": title, "tags": tags}, node):
                    if key[0] not in conns or key == (db, sid):
                        continue
                    old = conns[key[0]].execute("SELECT title, tags, event_type FROM shards WHERE id = ?",
                                                (key[1],)).fetchone()
                    if not old or rank < living_rank.authority({"tags": old[1], "event_type": old[2]}):
                        continue
                    new_body = conn.execute("SELECT content FROM shards WHERE id = ?", (sid,)).fetchone()[0] or ""
                    old_words = words(old[0])
                    new_words = words(f"{title} {new_body}")
                    if len(old_words) < 2 or len(old_words & new_words) < MIN_SHARED * len(old_words):
                        continue
                    pairs.append((" ".join(sorted(old_words)), f"{sid}@{db}", f"{key[1]}@{key[0]}"))
    finally:
        for conn in conns.values():
            conn.close()
    random.Random(seed).shuffle(pairs)
    return pairs[:n]


def open_read_only(core) -> None:
    """From here on this process cannot write to any SQLite file."""
    from nougen_shards import living_rank
    real, links = sqlite3.connect, {}

    class ReadOnly(sqlite3.Connection):
        """Answers the link query from one scan per DB, so no index has to be built."""
        source = ""

        def execute(self, sql, *args):  # pylint: disable=arguments-differ
            marker = f"INDEXED BY {living_rank.LINK_INDEX}"
            if marker not in sql:
                return super().execute(sql, *args)
            if self.source not in links:
                links[self.source] = super().execute(sql.replace(marker, ""), *args).fetchall()
            return links[self.source]

    def connect(database, *args, **kw):
        name = str(database)
        if name != ":memory:" and not name.startswith("file:"):
            name = Path(name).resolve().as_uri()
        if name.startswith("file:") and "mode=ro" not in name:
            name += ("&" if "?" in name else "?") + "mode=ro"
        conn = real(name, *args, **dict(kw, uri=True, factory=ReadOnly))
        conn.source = name
        conn.row_factory = sqlite3.Row
        return conn

    def grid(index):
        conn = connect(core.get_db_path(index), timeout=30.0)
        conn.execute("PRAGMA query_only=ON")
        return conn
    sqlite3.connect, core.get_connection, core.init_db = connect, grid, lambda *a, **k: None


def compare(golden: dict, pairs: list, k: int) -> tuple:
    """(old, living) reports over the same questions."""
    from nougen_shards import federation
    lat, tiers, first = {0: [], 1: []}, {0: {}, 1: {}}, {0: 0, 1: 0}

    def ask(q, living):
        if living:
            os.environ.pop("NOUGEN_LIVING_RANK", None)
        else:
            os.environ["NOUGEN_LIVING_RANK"] = "0"
        t0 = time.perf_counter()
        hits = federation.federated_retrieve(q, limit=k, domain_key="*")
        lat[living].append((time.perf_counter() - t0) * 1000)
        gc.collect()  # recall's worker connections sit in reference cycles; macOS allows few open files
        return [f"{h.get('id')}@{h.get('_db_index')}" for h in hits]
    for i, item in enumerate(golden["queries"]):
        for living in ((0, 1) if i % 2 else (1, 0)):
            tiers[living].setdefault(item["tier"], []).append(
                ev.score_query(ask(item["query"], living), item["relevant"], k))
    for i, (q, new, old) in enumerate(pairs):
        for living in ((0, 1) if i % 2 else (1, 0)):
            ranked = ask(q, living)
            first[living] += new in ranked and (old not in ranked or ranked.index(new) < ranked.index(old))
    return tuple({"known": ev.aggregate([s for t in tiers[m].values() for s in t]),
                  "by_tier": {t: ev.aggregate(s) for t, s in tiers[m].items()},
                  "pairs_new_first": first[m], "pairs": len(pairs),
                  "latency_ms": ev._latency_summary(lat[m])} for m in (0, 1))


def verdict(old: dict, new: dict) -> list:
    """Reasons to hold; empty means the living order is no worse on this vault."""
    why = [f"known-item {m} fell {old['known'][m]:.3f} to {new['known'][m]:.3f}"
           for m in ("recall@5", "mrr") if new["known"][m] < old["known"][m] - MAX_LOSS]
    if new["pairs_new_first"] < old["pairs_new_first"]:
        why.append(f"replaced pairs fell {old['pairs_new_first']} to {new['pairs_new_first']}")
    a, b = float(old["latency_ms"].get("p95") or 0), float(new["latency_ms"].get("p95") or 0)
    if a and b > a * MAX_SLOWDOWN:
        why.append(f"p95 latency rose {a:.0f} ms to {b:.0f} ms")
    return why


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--live", action="store_true", help="read the live vault, read-only, without a copy")
    where.add_argument("--copy-to", type=Path)
    where.add_argument("--use-copy", type=Path)
    ap.add_argument("--n", type=int, default=100, help="known shards sampled (two questions each)")
    ap.add_argument("--pairs", type=int, default=100)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    from nougen_shards import core
    os.environ["NOUGEN_LOCAL_ONLY"] = "1"
    folder = a.copy_to or a.use_copy
    if a.live:
        open_read_only(core)
        print("live vault, read-only, no copy")
    else:
        if a.copy_to:
            print(f"copied {copy_vault(core, folder)} DBs")
        elif not folder.is_dir():
            raise SystemExit("no copy there")
        if folder.resolve() == Path(core.GLOBAL_DIR).resolve():
            raise SystemExit("--use-copy names the live vault; copy it first or use --live")
        core.close_readonly_pool()
        os.environ.update(NOUGEN_VAULT_DIR=str(folder), NOUGEN_ROOT=str(folder))
        core.GLOBAL_DIR = folder
        print(f"link index ready on {core.build_link_indexes()} DBs of the copy")
    with tempfile.TemporaryDirectory() as tmp:
        ev.ANALYSIS, ev.GOLDEN = Path(tmp), Path(tmp) / "golden.json"  # questions hold real text: never kept
        golden = ev.build(a.n, 0, a.seed)
    pairs = replaced_pairs(core, a.pairs, a.seed)
    compare({"queries": golden["queries"][:4]}, [], a.k)  # warm caches and any model
    old, new = compare(golden, pairs, a.k)
    for name, r in (("old", old), ("living", new)):
        print(f"{name:7} known n={r['known']['n']} recall@1={r['known']['recall@1']:.3f} "
              f"recall@5={r['known']['recall@5']:.3f} mrr={r['known']['mrr']:.3f} | "
              f"new first {r['pairs_new_first']}/{r['pairs']} | ms {r['latency_ms']}")
        for tier, d in r["by_tier"].items():
            print(f"        {tier:6} recall@1={d['recall@1']:.3f} recall@5={d['recall@5']:.3f} mrr={d['mrr']:.3f}")
    why = verdict(old, new)
    if a.out:
        a.out.write_text(json.dumps({"old": old, "living": new, "hold": why}, indent=1), encoding="utf-8")
    print("HOLD: " + "; ".join(why) if why else "OK: no worse than the old order on this vault")
    return 1 if why else 0


if __name__ == "__main__":
    raise SystemExit(main())
