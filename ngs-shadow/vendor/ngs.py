"""Production Python ctypes binding for NouGenShards (ngs.h Draft 0.3.2, ABI 3002).

Exact byte-for-byte ABI match verified by check/python_abi_check.py against a
compiled C11 sizeof/offsetof probe of ngs.h.
"""
from __future__ import annotations

import ctypes
import math
import os
import sys
from pathlib import Path
from typing import Iterator, Optional, Sequence

NGS_OK = 0
NGS_NOTFOUND = 2
NGS_CORRUPT = 4
NGS_SEMANTIC = 2
NGS_OPEN_READONLY = 0x0001
NGS_OPEN_READWRITE = 0x0002
NGS_OPEN_CREATE = 0x0004
NGS_WRITE_NO_SYNC = 0x0001
NGS_MARK_NOT_USED = 0
NGS_MARK_USED = 1
NGS_FUSE_ZSCORE = 0
NGS_FUSE_RRF = 1
NGS_TIME_MIN = -(1 << 63)
NGS_TIME_MAX = (1 << 63) - 1
NGS_TIME_NOW = NGS_TIME_MIN + 1
NGS_N_ARMS = 5
UINT64_MAX = (1 << 64) - 1


class NgsId(ctypes.Structure):
    _fields_ = [("b", ctypes.c_uint8 * 32)]

    def hex(self) -> str:
        return bytes(self.b).hex()

    @classmethod
    def from_hex(cls, h: str) -> "NgsId":
        raw = bytes.fromhex(h)
        if len(raw) != 32:
            raise ValueError(f"Expected 32-byte hex id, got {len(raw)} bytes")
        obj = cls()
        ctypes.memmove(obj.b, raw, 32)
        return obj


class NgsPubkey(ctypes.Structure):
    _fields_ = [("b", ctypes.c_uint8 * 32)]


class NgsStr(ctypes.Structure):
    _fields_ = [("p", ctypes.c_void_p), ("n", ctypes.c_size_t)]


def ngs_str(b: bytes) -> tuple[NgsStr, ctypes.Array]:
    """Return (NgsStr, backing_buffer). Keep backing_buffer alive for the C call."""
    if not b:
        empty = ctypes.create_string_buffer(0)
        return NgsStr(None, 0), empty
    buf = ctypes.create_string_buffer(b, len(b))
    return NgsStr(ctypes.cast(buf, ctypes.c_void_p).value, len(b)), buf


def _decode_str(s: NgsStr) -> str:
    if not s.p or s.n == 0:
        return ""
    return ctypes.string_at(s.p, s.n).decode("utf-8", errors="replace")


class NgsVec(ctypes.Structure):
    _fields_ = [
        ("model_id", NgsStr),
        ("dim", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("v", ctypes.POINTER(ctypes.c_float)),
    ]


class NgsOpenOpts(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("flags", ctypes.c_int32),
        ("node_seckey", ctypes.c_void_p),
        ("segment_bytes", ctypes.c_uint64),
        ("group_commit_ms", ctypes.c_uint32),
        ("checkpoint_every", ctypes.c_uint32),
        ("shard_vec_split", ctypes.c_uint32),
        ("root_pubkey", ctypes.POINTER(NgsPubkey)),
    ]


class NgsFactIn(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("ns", NgsStr),
        ("kind", ctypes.c_int32),
        ("t_event", ctypes.c_int64),
        ("valid_from", ctypes.c_int64),
        ("title", NgsStr),
        ("body", NgsStr),
        ("tags", ctypes.POINTER(NgsStr)),
        ("n_tags", ctypes.c_size_t),
        ("attrs_cbor", ctypes.c_void_p),
        ("attrs_len", ctypes.c_size_t),
        ("schema", ctypes.c_uint16),
        ("vecs", ctypes.POINTER(NgsVec)),
        ("n_vecs", ctypes.c_size_t),
        ("supersedes", ctypes.POINTER(NgsId)),
        ("salience0", ctypes.c_float),
        ("tokenizer_ids", ctypes.POINTER(NgsStr)),
        ("token_counts", ctypes.POINTER(ctypes.c_uint32)),
        ("n_token_counts", ctypes.c_size_t),
    ]


class NgsFact(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("id", NgsId),
        ("ns", NgsStr),
        ("kind", ctypes.c_int32),
        ("writer", NgsPubkey),
        ("seq", ctypes.c_uint64),
        ("t_event", ctypes.c_int64),
        ("t_record", ctypes.c_int64),
        ("valid_from", ctypes.c_int64),
        ("valid_to", ctypes.c_int64),
        ("superseded_by", NgsId),
        ("title", NgsStr),
        ("body", NgsStr),
        ("tags", ctypes.POINTER(NgsStr)),
        ("n_tags", ctypes.c_size_t),
        ("attrs_cbor", ctypes.c_void_p),
        ("attrs_len", ctypes.c_size_t),
        ("schema", ctypes.c_uint16),
        ("redacted", ctypes.c_int32),
        ("prev", NgsId),
        ("body_hash", ctypes.c_uint8 * 32),
        ("sig", ctypes.c_uint8 * 64),
    ]


class NgsScanOpts(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("ns", NgsStr),
        ("writer", ctypes.POINTER(NgsPubkey)),
        ("since", ctypes.c_int64),
        ("until", ctypes.c_int64),
        ("include_derived", ctypes.c_int32),
        ("limit", ctypes.c_uint64),
        ("offset", ctypes.c_uint64),
    ]


class NgsQuery(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("ns", NgsStr),
        ("kinds", ctypes.c_uint32),
        ("text", NgsStr),
        ("vec", ctypes.POINTER(NgsVec)),
        ("since", ctypes.c_int64),
        ("until", ctypes.c_int64),
        ("tags", ctypes.POINTER(NgsStr)),
        ("n_tags", ctypes.c_size_t),
        ("k", ctypes.c_uint32),
        ("deadline_ms", ctypes.c_uint32),
        ("fusion", ctypes.c_int32),
        ("weights", ctypes.POINTER(ctypes.c_float)),
        ("flags", ctypes.c_int32),
        ("token_budget", ctypes.c_uint32),
        ("tokenizer_id", NgsStr),
        ("min_confidence", ctypes.c_float),
    ]


class NgsHit(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("id", NgsId),
        ("kind", ctypes.c_int32),
        ("ns", NgsStr),
        ("title", NgsStr),
        ("body", NgsStr),
        ("score", ctypes.c_float),
        ("arm", ctypes.c_float * NGS_N_ARMS),
        ("invalid", ctypes.c_int32),
        ("confidence", ctypes.c_float),
        ("tokens", ctypes.c_uint32),
        ("stub", ctypes.c_int32),
        ("tokens_estimated", ctypes.c_int32),
        ("arms_missing", ctypes.c_uint32),
        ("redacted", ctypes.c_int32),
    ]


class NgsResults(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("hits", ctypes.POINTER(NgsHit)),
        ("n", ctypes.c_size_t),
        ("arms_complete", ctypes.c_uint32),
        ("timed_out", ctypes.c_int32),
        ("elapsed_us", ctypes.c_uint32),
        ("abstained", ctypes.c_int32),
        ("confidence_calibrated", ctypes.c_int32),
        ("best_confidence", ctypes.c_float),
        ("min_confidence", ctypes.c_float),
        ("tokens_used", ctypes.c_uint32),
        ("tokens_budget", ctypes.c_uint32),
        ("fusion", ctypes.c_int32),
        ("weights", ctypes.c_float * NGS_N_ARMS),
        ("hits_stubbed_budget", ctypes.c_uint64),
        ("hits_dropped_budget", ctypes.c_uint64),
    ]


class NgsStats(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("facts", ctypes.c_uint64),
        ("invalidated", ctypes.c_uint64),
        ("links", ctypes.c_uint64),
        ("redacted", ctypes.c_uint64),
        ("log_bytes", ctypes.c_uint64),
        ("derived_bytes", ctypes.c_uint64),
        ("vec_indexes", ctypes.c_uint64),
        ("facts_missing_vec", ctypes.c_uint64),
        ("quarantined_segments", ctypes.c_uint64),
        ("recalls", ctypes.c_uint64),
        ("abstentions", ctypes.c_uint64),
        ("timeouts", ctypes.c_uint64),
        ("abstentions_fallback", ctypes.c_uint64),
    ]


class NgsError(RuntimeError):
    def __init__(self, rc: int, msg: str = ""):
        super().__init__(f"NGS error rc={rc}" + (f": {msg}" if msg else ""))
        self.rc = rc


def discover_library(explicit_path: Optional[str] = None) -> Path:
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p
        raise FileNotFoundError(f"NGS shared library not found: {explicit_path}")

    env = os.environ.get("NGS_LIB_PATH", "").strip()
    if env and Path(env).is_file():
        return Path(env)

    repo_root = Path(__file__).resolve().parents[2]
    names = ["ngs.dll", "libnougenshards.dll"] if sys.platform == "win32" else (
        ["libnougenshards.dylib", "libngs.dylib"] if sys.platform == "darwin" else
        ["libnougenshards.so", "libngs.so"]
    )
    for d in (
        repo_root / "engine" / "build",
        repo_root / "engine" / "ngs-blade" / "target" / "release",
        Path.home() / ".nougen" / "lib",
        Path.cwd(),
    ):
        for name in names:
            cand = d / name
            if cand.is_file():
                return cand
    raise FileNotFoundError(
        f"Could not locate NGS shared library ({', '.join(names)}). "
        f"Build `make shared` in engine/ or set NGS_LIB_PATH."
    )


def load_library(explicit_path: Optional[str] = None) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(discover_library(explicit_path)))
    lib.ngs_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(NgsOpenOpts), ctypes.POINTER(ctypes.c_void_p)]
    lib.ngs_open.restype = ctypes.c_int32
    lib.ngs_close.argtypes = [ctypes.c_void_p]
    lib.ngs_close.restype = ctypes.c_int32
    lib.ngs_remember.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsFactIn), ctypes.c_int32, ctypes.POINTER(NgsId), ctypes.POINTER(NgsId)]
    lib.ngs_remember.restype = ctypes.c_int32
    lib.ngs_remember_many.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsFactIn), ctypes.c_size_t, ctypes.c_int32, ctypes.POINTER(NgsId)]
    lib.ngs_remember_many.restype = ctypes.c_int32
    lib.ngs_verify.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    lib.ngs_verify.restype = ctypes.c_int32
    lib.ngs_rebuild.argtypes = [ctypes.c_void_p]
    lib.ngs_rebuild.restype = ctypes.c_int32
    lib.ngs_checkpoint.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)), ctypes.POINTER(ctypes.c_size_t)]
    lib.ngs_checkpoint.restype = ctypes.c_int32
    lib.ngs_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsStats)]
    lib.ngs_stats.restype = ctypes.c_int32
    lib.ngs_recall.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsQuery), ctypes.POINTER(ctypes.POINTER(NgsResults))]
    lib.ngs_recall.restype = ctypes.c_int32
    lib.ngs_as_of.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.c_int64, ctypes.POINTER(NgsQuery), ctypes.POINTER(ctypes.POINTER(NgsResults))]
    lib.ngs_as_of.restype = ctypes.c_int32
    lib.ngs_mark.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsId), ctypes.c_int32]
    lib.ngs_mark.restype = ctypes.c_int32
    lib.ngs_scan.argtypes = [ctypes.c_void_p, ctypes.POINTER(NgsScanOpts), ctypes.POINTER(ctypes.c_void_p)]
    lib.ngs_scan.restype = ctypes.c_int32
    lib.ngs_iter_next.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(NgsFact))]
    lib.ngs_iter_next.restype = ctypes.c_int32
    lib.ngs_iter_close.argtypes = [ctypes.c_void_p]
    lib.ngs_iter_close.restype = None
    lib.ngs_free.argtypes = [ctypes.c_void_p]
    lib.ngs_free.restype = None
    if hasattr(lib, "ngs_errstr"):
        lib.ngs_errstr.argtypes = [ctypes.c_int32]
        lib.ngs_errstr.restype = ctypes.c_char_p
    if hasattr(lib, "ngs_errmsg"):
        lib.ngs_errmsg.argtypes = [ctypes.c_void_p]
        lib.ngs_errmsg.restype = ctypes.c_char_p
    return lib


class NgsVault:
    """High-level Pythonic interface over an ngs* handle (auto-closes on exit or GC)."""

    def __init__(self, path: str | Path, create: bool = True, read_only: bool = False, lib_path: Optional[str] = None):
        self.lib = load_library(lib_path)
        self.path = Path(path)
        self._db = ctypes.c_void_p()
        opts = NgsOpenOpts()
        opts.size = ctypes.sizeof(NgsOpenOpts)
        opts.flags = NGS_OPEN_READONLY if read_only else (NGS_OPEN_READWRITE | (NGS_OPEN_CREATE if create else 0))
        rc = self.lib.ngs_open(str(self.path).encode("utf-8"), ctypes.byref(opts), ctypes.byref(self._db))
        if rc != NGS_OK:
            err = self.lib.ngs_errstr(rc).decode("utf-8", errors="replace") if hasattr(self.lib, "ngs_errstr") else ""
            raise NgsError(rc, f"ngs_open({self.path}) {err}".strip())

    def _err(self, rc: int, op: str) -> NgsError:
        detail = ""
        if hasattr(self.lib, "ngs_errmsg") and self._db and self._db.value:
            raw = self.lib.ngs_errmsg(self._db)
            if raw:
                detail = raw.decode("utf-8", errors="replace")
        return NgsError(rc, f"{op}: {detail}" if detail else op)

    def __enter__(self) -> "NgsVault":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def close(self) -> None:
        if getattr(self, "_db", None) and self._db.value:
            self.lib.ngs_close(self._db)
            self._db = ctypes.c_void_p()

    def remember(
        self,
        title: str,
        body: str,
        ns: str = "default",
        t_event: int = NGS_TIME_NOW,
        schema: int = 0,
        tags: Sequence[str] = (),
        salience0: float = 0.5,
        no_sync: bool = False,
    ) -> str:
        refs = []
        ns_s, b1 = ngs_str(ns.encode("utf-8"))
        t_s, b2 = ngs_str(title.encode("utf-8"))
        b_s, b3 = ngs_str(body.encode("utf-8"))
        refs.extend([b1, b2, b3])

        f = NgsFactIn()
        f.size = ctypes.sizeof(NgsFactIn)
        f.ns = ns_s
        f.kind = NGS_SEMANTIC
        f.t_event = t_event
        f.valid_from = NGS_TIME_NOW
        f.title = t_s
        f.body = b_s
        f.schema = schema
        f.salience0 = salience0
        if tags:
            tag_arr = (NgsStr * len(tags))()
            for idx, tg in enumerate(tags):
                ts, tb = ngs_str(tg.encode("utf-8"))
                tag_arr[idx] = ts
                refs.append(tb)
            f.tags = tag_arr
            f.n_tags = len(tags)
            refs.append(tag_arr)

        out_id = NgsId()
        rc = self.lib.ngs_remember(self._db, ctypes.byref(f), NGS_WRITE_NO_SYNC if no_sync else 0, ctypes.byref(out_id), None)
        if rc != NGS_OK:
            raise self._err(rc, "ngs_remember")
        return out_id.hex()

    def remember_many(
        self,
        items: list[dict],
        no_sync: bool = True,
    ) -> list[str]:
        """Batch-insert facts. Each item dict: {ns, title, body, t_event?, tags?, salience0?, schema?}."""
        n = len(items)
        if n == 0:
            return []
        arr = (NgsFactIn * n)()
        ids = (NgsId * n)()
        refs = []
        for i, item in enumerate(items):
            ns_s, b1 = ngs_str(str(item.get("ns", "default")).encode("utf-8"))
            t_s, b2 = ngs_str(str(item.get("title", "")).encode("utf-8"))
            b_s, b3 = ngs_str(str(item.get("body", "")).encode("utf-8"))
            refs.extend([b1, b2, b3])
            arr[i].size = ctypes.sizeof(NgsFactIn)
            arr[i].ns = ns_s
            arr[i].kind = NGS_SEMANTIC
            arr[i].t_event = int(item.get("t_event", NGS_TIME_NOW))
            arr[i].valid_from = NGS_TIME_NOW
            arr[i].title = t_s
            arr[i].body = b_s
            arr[i].schema = int(item.get("schema", 0))
            arr[i].salience0 = float(item.get("salience0", 0.5))
            tags = item.get("tags") or ()
            if tags:
                tag_arr = (NgsStr * len(tags))()
                for idx, tg in enumerate(tags):
                    ts, tb = ngs_str(str(tg).encode("utf-8"))
                    tag_arr[idx] = ts
                    refs.append(tb)
                arr[i].tags = tag_arr
                arr[i].n_tags = len(tags)
                refs.append(tag_arr)
            vecs = item.get("vecs") or ()
            if vecs:
                vec_arr = (NgsVec * len(vecs))()
                for vi, (model_id, floats) in enumerate(vecs):
                    ms, mb = ngs_str(str(model_id).encode("utf-8"))
                    f_arr = (ctypes.c_float * len(floats))(*floats)
                    vec_arr[vi].model_id = ms
                    vec_arr[vi].dim = len(floats)
                    vec_arr[vi].version = 1
                    vec_arr[vi].v = f_arr
                    refs.extend([mb, f_arr])
                arr[i].vecs = vec_arr
                arr[i].n_vecs = len(vecs)
                refs.append(vec_arr)
        rc = self.lib.ngs_remember_many(self._db, arr, n, NGS_WRITE_NO_SYNC if no_sync else 0, ids)
        if rc != NGS_OK:
            raise self._err(rc, "ngs_remember_many")
        return [ids[i].hex() for i in range(n)]

    def recall(
        self,
        text: str = "",
        k: int = 10,
        ns: str = "",
        vec: Optional[tuple[str, Sequence[float]]] = None,
        deadline_ms: int = 50,
        token_budget: int = 0,
        fusion: int = NGS_FUSE_ZSCORE,
        min_confidence: float = -1.0,
        as_of_valid: Optional[int] = None,
        as_of_record: Optional[int] = None,
    ) -> dict:
        ns_s, b1 = ngs_str(ns.encode("utf-8"))
        tx_s, b2 = ngs_str(text.encode("utf-8"))
        _keepalive: list = [b1, b2]

        q = NgsQuery()
        q.size = ctypes.sizeof(NgsQuery)
        q.ns = ns_s
        q.text = tx_s
        if vec is not None:
            model_id, floats = vec
            f_list = [float(x) for x in floats]
            if not f_list or not all(math.isfinite(x) for x in f_list):
                raise ValueError("recall vec must be non-empty and all-finite")
            norm = math.sqrt(sum(x * x for x in f_list))
            if norm <= 0.0 or not math.isfinite(norm):
                raise ValueError("recall vec must have positive L2 norm")
            f_norm = [x / norm for x in f_list]
            ms, mb = ngs_str(str(model_id).encode("utf-8"))
            f_arr = (ctypes.c_float * len(f_norm))(*f_norm)
            q_vec = NgsVec()
            q_vec.model_id = ms
            q_vec.dim = len(f_norm)
            q_vec.version = 1
            q_vec.v = f_arr
            q.vec = ctypes.pointer(q_vec)
            _keepalive.extend([mb, f_arr, q_vec])
        q.since = NGS_TIME_MIN
        q.until = NGS_TIME_MAX
        q.k = k
        q.deadline_ms = deadline_ms
        q.fusion = fusion
        q.token_budget = token_budget
        q.min_confidence = min_confidence

        res_ptr = ctypes.POINTER(NgsResults)()
        if as_of_valid is not None or as_of_record is not None:
            rc = self.lib.ngs_as_of(
                self._db,
                as_of_valid if as_of_valid is not None else NGS_TIME_NOW,
                as_of_record if as_of_record is not None else NGS_TIME_NOW,
                ctypes.byref(q),
                ctypes.byref(res_ptr),
            )
        else:
            rc = self.lib.ngs_recall(self._db, ctypes.byref(q), ctypes.byref(res_ptr))
        if rc != NGS_OK:
            raise self._err(rc, "ngs_recall")

        try:
            r = res_ptr.contents
            hits = []
            for i in range(r.n):
                h = r.hits[i]
                hits.append({
                    "id": h.id.hex(),
                    "ns": _decode_str(h.ns),
                    "title": _decode_str(h.title),
                    "body": _decode_str(h.body),
                    "score": float(h.score),
                    "arm": [float(h.arm[a]) for a in range(NGS_N_ARMS)],
                    "confidence": float(h.confidence),
                    "tokens": int(h.tokens),
                    "stub": bool(h.stub),
                    "redacted": bool(h.redacted),
                })
            return {
                "hits": hits,
                "arms_complete": int(r.arms_complete),
                "best_confidence": float(r.best_confidence),
                "elapsed_us": int(r.elapsed_us),
                "abstained": bool(r.abstained),
                "timed_out": bool(r.timed_out),
                "tokens_used": int(r.tokens_used),
            }
        finally:
            if res_ptr:
                self.lib.ngs_free(res_ptr)

    def mark(self, fact_id_hex: str, used: bool = True) -> None:
        fid = NgsId.from_hex(fact_id_hex)
        rc = self.lib.ngs_mark(self._db, ctypes.byref(fid), NGS_MARK_USED if used else NGS_MARK_NOT_USED)
        if rc != NGS_OK:
            raise self._err(rc, "ngs_mark")

    def checkpoint(self) -> bytes:
        buf = ctypes.POINTER(ctypes.c_uint8)()
        length = ctypes.c_size_t(0)
        rc = self.lib.ngs_checkpoint(self._db, ctypes.byref(buf), ctypes.byref(length))
        if rc != NGS_OK:
            raise self._err(rc, "ngs_checkpoint")
        try:
            return ctypes.string_at(buf, length.value)
        finally:
            if buf:
                self.lib.ngs_free(buf)

    def verify(self, ckpt: Optional[bytes] = None) -> bool:
        if ckpt:
            return self.lib.ngs_verify(self._db, ckpt, len(ckpt)) == NGS_OK
        return self.lib.ngs_verify(self._db, None, 0) == NGS_OK

    def rebuild(self) -> None:
        """Rebuild derived indexes (keyword inverted index, postings) so recall is warm."""
        rc = self.lib.ngs_rebuild(self._db)
        if rc != NGS_OK:
            raise self._err(rc, "ngs_rebuild")

    def stats(self) -> dict:
        st = NgsStats()
        st.size = ctypes.sizeof(NgsStats)
        rc = self.lib.ngs_stats(self._db, ctypes.byref(st))
        if rc != NGS_OK:
            raise self._err(rc, "ngs_stats")
        return {
            "facts": st.facts,
            "invalidated": st.invalidated,
            "links": st.links,
            "redacted": st.redacted,
            "log_bytes": st.log_bytes,
            "recalls": st.recalls,
            "abstentions": st.abstentions,
            "timeouts": st.timeouts,
        }

    def scan(self, limit: int = UINT64_MAX, offset: int = 0) -> Iterator[dict]:
        opts = NgsScanOpts()
        opts.size = ctypes.sizeof(NgsScanOpts)
        opts.since = NGS_TIME_MIN
        opts.until = NGS_TIME_MAX
        opts.limit = limit
        opts.offset = offset
        it = ctypes.c_void_p()
        rc = self.lib.ngs_scan(self._db, ctypes.byref(opts), ctypes.byref(it))
        if rc != NGS_OK:
            raise self._err(rc, "ngs_scan")
        try:
            while True:
                fact_ptr = ctypes.POINTER(NgsFact)()
                nrc = self.lib.ngs_iter_next(it, ctypes.byref(fact_ptr))
                if nrc != NGS_OK or not fact_ptr:
                    break
                f = fact_ptr.contents
                tags = []
                if f.tags and f.n_tags > 0:
                    for ti in range(f.n_tags):
                        tags.append(_decode_str(f.tags[ti]))
                row = {
                    "id": f.id.hex(),
                    "ns": _decode_str(f.ns),
                    "title": _decode_str(f.title),
                    "body": _decode_str(f.body),
                    "tags": tags,
                    "t_event": f.t_event,
                    "invalidated": bool(f.superseded_by.b[0] != 0),
                    "redacted": bool(f.redacted),
                }
                self.lib.ngs_free(fact_ptr)
                yield row
        finally:
            self.lib.ngs_iter_close(it)
