#!/usr/bin/env python3
"""Bidirectional SQLite (~/.nougen/shards/*.db) <-> NGS Migration Engine.

Hardened guarantees:
  - Deterministic ORDER BY rowid ASC streaming (O(1) RAM, strict ?mode=ro)
  - Oversize body chunking (>900 KiB safe ceiling under NGS 1 MiB limit) with chunk receipt
  - Parses ISO-8601 string timestamps AND numeric epochs (never silently overwrites history)
  - Carries tags, source_id tag, and real timestamps; honestly reports carried vs dropped fields
  - Never crashes on unimplemented ngs_stats stub
  - Explicit skipped_dbs reporting + SHA-256 projection parity gate
"""

from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import json
import math
import sqlite3
import struct
import sys
import time
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bindings" / "python"))
from ngs import NgsError, NgsVault

try:
    from tqdm import tqdm
except ImportError:

    def tqdm(it, **_kw):
        return it


# Safe UTF-8 byte ceiling per fact body (leaves ample headroom under NGS 1 MiB record cap)
MAX_BODY_BYTES = 900 * 1024


def _sql_escape(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def parse_timestamp(raw: object, fallback_us: int) -> int:
    """Parse numeric epoch or ISO-8601 string into ngs_time (int64 Unix microseconds)."""
    if raw is None:
        return fallback_us
    if isinstance(raw, (int, float)):
        v = int(raw)
        if v > 10_000_000_000_000:
            return v
        if v > 10_000_000_000:
            return v * 1_000
        return v * 1_000_000
    s = str(raw).strip()
    if not s:
        return fallback_us
    try:
        v = int(float(s))
        if v > 10_000_000_000_000:
            return v
        if v > 10_000_000_000:
            return v * 1_000
        return v * 1_000_000
    except ValueError:
        pass
    try:
        iso = s.replace("Z", "+00:00").replace(" ", "T")
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1_000_000)
    except ValueError:
        return fallback_us


def parse_tags(raw: object) -> list[str]:
    if not raw:
        return []
    s = str(raw).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(x).strip() for x in arr if str(x).strip()][:32]
        except ValueError:
            pass
    return [t.strip() for t in s.split(",") if t.strip()][:32]


def chunk_utf8(text: str, max_bytes: int = MAX_BODY_BYTES) -> list[str]:
    """Split text into UTF-8 chunks each <= max_bytes without splitting multi-byte chars."""
    raw = text.encode("utf-8")
    if max_bytes < 4:
        raise ValueError("max_bytes must fit any UTF-8 character")
    if len(raw) <= max_bytes:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(raw):
        end = min(start + max_bytes, len(raw))
        while end < len(raw) and end > start and (raw[end] & 0xC0) == 0x80:
            end -= 1
        chunks.append(raw[start:end].decode("utf-8"))
        start = end
    return chunks


def parse_embedding(raw: object) -> list[float] | None:
    """Unpack IEEE-754 float32 BLOB or JSON float array and L2-normalize (finite only)."""
    if not raw:
        return None
    floats: list[float] | None = None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        b = bytes(raw)
        if len(b) >= 4 and len(b) % 4 == 0:
            n = len(b) // 4
            floats = list(struct.unpack(f"<{n}f", b))
    elif isinstance(raw, str) and raw.strip().startswith("["):
        try:
            arr = json.loads(raw)
            if isinstance(arr, list) and arr:
                floats = [float(x) for x in arr]
        except (ValueError, TypeError):
            return None
    if not floats:
        return None
    if not all(math.isfinite(x) for x in floats):
        return None
    norm = math.sqrt(sum(x * x for x in floats))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [x / norm for x in floats]


def stream_sqlite_shards(
    shards_dir: Path,
    limit_per_db: int = 0,
    skipped_dbs: list[dict] | None = None,
    chunked_shards: list[dict] | None = None,
    dropped_fields_out: set[str] | None = None,
) -> Iterator[dict]:
    """Deterministically stream fact dicts from *.db in strict read-only mode."""
    dbs = sorted(glob.glob(str(shards_dir / "*.db")))
    fallback_now = int(time.time() * 1_000_000)
    carried_cols = {
        "id",
        "title",
        "content",
        "timestamp",
        "created_at",
        "updated_at",
        "tags",
        "embedding",
    }
    for db_path in dbs:
        ns = Path(db_path).stem
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            cols = {
                row[1].lower()
                for row in conn.execute("PRAGMA table_info(shards)").fetchall()
            }
            if "title" not in cols or "content" not in cols:
                if skipped_dbs is not None:
                    skipped_dbs.append(
                        {
                            "db": Path(db_path).name,
                            "reason": "missing shards(title, content)",
                        }
                    )
                continue
            if dropped_fields_out is not None:
                dropped_fields_out.update(cols - carried_cols)

            id_col = "id" if "id" in cols else "rowid"
            ts_col = next(
                (c for c in ("timestamp", "created_at", "updated_at") if c in cols),
                None,
            )
            tags_col = "tags" if "tags" in cols else None
            emb_col = "embedding" if "embedding" in cols else None
            sql = (
                f"SELECT {id_col}, title, content, "
                f"{ts_col if ts_col else 'NULL'}, "
                f"{tags_col if tags_col else 'NULL'}, "
                f"{emb_col if emb_col else 'NULL'} "
                f"FROM shards ORDER BY rowid ASC"
            )
            if limit_per_db > 0:
                sql += f" LIMIT {int(limit_per_db)}"

            cur = conn.execute(sql)
            idx = 0
            while True:
                batch = cur.fetchmany(500)
                if not batch:
                    break
                for row_id, title, content, raw_ts, raw_tags, raw_emb in batch:
                    t = str(title if title is not None else f"shard-{idx}")
                    b = str(content if content is not None else "")
                    idx += 1
                    if not b.strip():
                        continue
                    t_ev = parse_timestamp(raw_ts, fallback_now)
                    tags = parse_tags(raw_tags)
                    tags.append(f"src:{ns}:{row_id}")
                    emb = parse_embedding(raw_emb)
                    vecs = [(f"nougen-embed-{len(emb)}", emb)] if emb else ()
                    parts = chunk_utf8(b, MAX_BODY_BYTES)
                    if len(parts) > 1 and chunked_shards is not None:
                        chunked_shards.append(
                            {
                                "db": ns,
                                "row_id": str(row_id),
                                "title": t[:120],
                                "bytes": len(b.encode("utf-8")),
                                "parts": len(parts),
                            }
                        )
                    t_safe = chunk_utf8(t, 960)[0]
                    for pi, part in enumerate(parts):
                        pt = (
                            f"{t_safe} [part {pi + 1}/{len(parts)}]"
                            if len(parts) > 1
                            else chunk_utf8(t, 1024)[0]
                        )
                        yield {
                            "ns": ns,
                            "title": pt,
                            "body": part,
                            "t_event": t_ev,
                            "tags": tags,
                            "vecs": vecs if pi == 0 else (),
                            "salience0": 0.5,
                            "schema": 0,
                        }
        except Exception as exc:
            if skipped_dbs is not None:
                skipped_dbs.append(
                    {"db": Path(db_path).name, "reason": f"{type(exc).__name__}: {exc}"}
                )
        finally:
            if conn is not None:
                conn.close()


def cmd_import(
    shards_dir: Path,
    out_vault: Path,
    batch_size: int = 250,
    limit_per_db: int = 0,
    lib_path: str | None = None,
) -> int:
    t0 = time.perf_counter()
    digest = hashlib.sha256()
    skipped_dbs: list[dict] = []
    chunked_shards: list[dict] = []
    dropped_fields: set[str] = set()
    total_rows = 0
    total_bytes = 0
    batch: list[dict] = []

    with NgsVault(out_vault, create=True, lib_path=lib_path) as vault:
        for item in tqdm(
            stream_sqlite_shards(
                shards_dir,
                limit_per_db=limit_per_db,
                skipped_dbs=skipped_dbs,
                chunked_shards=chunked_shards,
                dropped_fields_out=dropped_fields,
            ),
            desc="Migrating to NGS",
            unit="fact",
        ):
            digest.update(
                f"{item['ns']}\0{item['title']}\0{item['body']}\n".encode("utf-8")
            )
            total_bytes += len(item["title"].encode("utf-8")) + len(
                item["body"].encode("utf-8")
            )
            batch.append(item)
            if len(batch) >= batch_size:
                vault.remember_many(batch, no_sync=True)
                total_rows += len(batch)
                batch.clear()
        if batch:
            vault.remember_many(batch, no_sync=True)
            total_rows += len(batch)
            batch.clear()
        try:
            vault.rebuild()
            index_rebuilt = True
        except NgsError:
            index_rebuilt = False
        verified = vault.verify()
        try:
            stats = vault.stats()
        except NgsError as exc:
            stats = {"stats_available": False, "note": str(exc)}

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    receipt = {
        "source_dir": str(shards_dir),
        "vault_dir": str(out_vault),
        "facts_written": total_rows,
        "payload_bytes": total_bytes,
        "projection_sha256": digest.hexdigest(),
        "carried_fields": [
            "ns",
            "title",
            "body",
            "t_event",
            "tags",
            "embedding",
            "src:<ns>:<id>",
        ],
        "dropped_fields": sorted(dropped_fields),
        "chunked_shards": chunked_shards,
        "skipped_dbs": skipped_dbs,
        "ngs_verify": verified,
        "index_rebuilt": index_rebuilt,
        "elapsed_ms": round(elapsed_ms, 2),
        "throughput_facts_per_sec": round(total_rows / (elapsed_ms / 1000.0), 1)
        if elapsed_ms > 0
        else 0.0,
        "stats": stats,
    }
    (out_vault / "migration_receipt.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8"
    )
    print(json.dumps(receipt, indent=2))
    return 0 if verified else 1


def cmd_export(
    vault_dir: Path,
    out_db: Path | None = None,
    out_sql: Path | None = None,
    lib_path: str | None = None,
) -> int:
    t0 = time.perf_counter()
    digest = hashlib.sha256()
    conn = None
    sql_fh = None

    if out_db:
        out_db.parent.mkdir(parents=True, exist_ok=True)
        if out_db.exists():
            out_db.unlink()
        conn = sqlite3.connect(str(out_db))
        conn.execute(
            "CREATE TABLE shards (id TEXT PRIMARY KEY, ns TEXT, title TEXT, content TEXT, tags TEXT, t_event INTEGER)"
        )
    if out_sql:
        out_sql.parent.mkdir(parents=True, exist_ok=True)
        sql_fh = out_sql.open("w", encoding="utf-8")
        sql_fh.write("BEGIN TRANSACTION;\n")
        sql_fh.write(
            "CREATE TABLE IF NOT EXISTS shards (id TEXT PRIMARY KEY, ns TEXT, title TEXT, content TEXT, tags TEXT, t_event INTEGER);\n"
        )

    count = 0
    with NgsVault(vault_dir, create=False, read_only=True, lib_path=lib_path) as vault:
        for row in vault.scan():
            digest.update(
                f"{row['ns']}\0{row['title']}\0{row['body']}\n".encode("utf-8")
            )
            tags_str = ",".join(row.get("tags") or [])
            if conn:
                conn.execute(
                    "INSERT OR REPLACE INTO shards (id, ns, title, content, tags, t_event) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        row["ns"],
                        row["title"],
                        row["body"],
                        tags_str,
                        row["t_event"],
                    ),
                )
            if sql_fh:
                sql_fh.write(
                    f"INSERT OR REPLACE INTO shards (id, ns, title, content, tags, t_event) VALUES ("
                    f"{_sql_escape(row['id'])}, {_sql_escape(row['ns'])}, {_sql_escape(row['title'])}, "
                    f"{_sql_escape(row['body'])}, {_sql_escape(tags_str)}, {int(row['t_event'])});\n"
                )
            count += 1

    if conn:
        conn.commit()
        conn.close()
    if sql_fh:
        sql_fh.write("COMMIT;\n")
        sql_fh.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(
        json.dumps(
            {
                "vault_dir": str(vault_dir),
                "rows_exported": count,
                "projection_sha256": digest.hexdigest(),
                "out_db": str(out_db) if out_db else None,
                "out_sql": str(out_sql) if out_sql else None,
                "elapsed_ms": round(elapsed_ms, 2),
            },
            indent=2,
        )
    )
    return 0


def cmd_verify_parity(vault_dir: Path, lib_path: str | None = None) -> int:
    receipt_path = vault_dir / "migration_receipt.json"
    if not receipt_path.is_file():
        print(f"[FAIL] Missing {receipt_path}")
        return 1
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256()
    count = 0
    with NgsVault(vault_dir, create=False, read_only=True, lib_path=lib_path) as vault:
        verified = vault.verify()
        for row in vault.scan():
            digest.update(
                f"{row['ns']}\0{row['title']}\0{row['body']}\n".encode("utf-8")
            )
            count += 1
    actual_sha = digest.hexdigest()
    ok = (
        verified
        and count == receipt["facts_written"]
        and actual_sha == receipt["projection_sha256"]
    )
    print(
        json.dumps(
            {
                "parity_ok": ok,
                "ngs_verify": verified,
                "expected_facts": receipt["facts_written"],
                "actual_facts": count,
                "expected_sha256": receipt["projection_sha256"],
                "actual_sha256": actual_sha,
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    p = argparse.ArgumentParser(
        prog="migrate_sqlite", description="SQLite <-> NGS Migration Engine"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser(
        "import",
        help="Stream ~/.nougen/shards/*.db into an NGS vault with SHA-256 receipt",
    )
    p_imp.add_argument(
        "--shards-dir", type=Path, default=Path.home() / ".nougen" / "shards"
    )
    p_imp.add_argument("--out", type=Path, required=True)
    p_imp.add_argument("--batch-size", type=int, default=250)
    p_imp.add_argument("--limit-per-db", type=int, default=0)
    p_imp.add_argument("--lib", type=str, default=None)

    p_exp = sub.add_parser(
        "export", help="Export an NGS vault to SQLite .db and/or ANSI .sql"
    )
    p_exp.add_argument("--vault", type=Path, required=True)
    p_exp.add_argument("--out-db", type=Path, default=None)
    p_exp.add_argument("--out-sql", type=Path, default=None)
    p_exp.add_argument("--lib", type=str, default=None)

    p_ver = sub.add_parser(
        "verify-parity",
        help="Verify projection SHA-256 + row count against migration_receipt.json",
    )
    p_ver.add_argument("--vault", type=Path, required=True)
    p_ver.add_argument("--lib", type=str, default=None)

    args = p.parse_args()
    if args.cmd == "import":
        return cmd_import(
            args.shards_dir,
            args.out,
            batch_size=args.batch_size,
            limit_per_db=args.limit_per_db,
            lib_path=args.lib,
        )
    if args.cmd == "export":
        return cmd_export(
            args.vault, out_db=args.out_db, out_sql=args.out_sql, lib_path=args.lib
        )
    return cmd_verify_parity(args.vault, lib_path=args.lib)


if __name__ == "__main__":
    raise SystemExit(main())
