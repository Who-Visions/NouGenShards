"""Native rea invariants — a faithful rebuild of morluto/rea v7.0.0 inside
NouGenShards, in pure-stdlib Python.

Donor: morluto/rea, package ``rea-agents`` v7.0.0, HEAD b00c9fc8.
Installed live at ``~/workspace/tools/rea/node_modules/rea-agents``;
full invariant record: ``~/workspace/nougenshards/designs/rea-native-rebuild.md``.

This module is Phase 0 of that rebuild: the invariants as code, with the
tests in ``tests/test_rea_invariants.py`` failing before and passing after.
It implements the *properties that must hold in any faithful rebuild*, not
the TypeScript implementation:

- canonical digest (RFC 8785 JSON Canonicalization Scheme, as rea's
  ``dist/domain/canonicalDigest.js`` emits it) — proven byte-identical:
  recomputing rea's own hardening record for the owned ELF subject
  reproduces its ``ev_`` id exactly.
- evidence records: strict shape, semantic-content identity, sealed bundles.
- residual unknowns: stable ``unk_`` digest ids, revision-chain rules.
- authorized-subject gate: entitlement first, inspection != execution.
- provider registry: interchangeable backends, ``provider_unavailable``
  as a first-class state with stable rejection codes.
- ELF hardening parser: PIE / NX / RELRO / stripped / stack-protector /
  fortify / CET / RPATH / RUNPATH, with rea's exact state semantics
  (``enabled`` / ``disabled`` / ``unknown`` / ``not_applicable`` and
  ``observed`` vs ``derived`` confidence).

What is deliberately NOT here (later phases): disassembly/decompilation
providers (Ghidra/Hopper/IDA/Kuna — bring-your-own, need owner approval
for the JDK/Ghidra path), browser/Electron observation, managed/.NET,
firmware, and the MCP server surface. Those are mapped in the design doc.

Safety boundary (adopted, score 0.7695): every entry point in this module
takes an explicit ``Entitlement`` — open, owned, or behaviour-only.
Proprietary or decompiled third-party subjects are refused, never
inspected. Nothing in this module executes a target binary.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

__all__ = [
    "EVIDENCE_FORMAT_REVISION",
    "canonical_json",
    "digest_canonical_value",
    "evidence_id_for",
    "unknown_id_for",
    "Entitlement",
    "Refusal",
    "gate_subject",
    "PROVIDER_REJECTION_CODES",
    "ProviderRegistry",
    "ProviderUnavailable",
    "EvidenceRecord",
    "EvidenceBundle",
    "ResidualUnknown",
    "HardeningRow",
    "inspect_elf_hardening",
    "LOOP_STEPS",
    "ADMISSION_VS_DELIVERY",
]

EVIDENCE_FORMAT_REVISION = 2  # rea evidenceFormat.js: EVIDENCE_FORMAT_REVISION = 2

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_EVIDENCE_ID_RE = re.compile(r"^ev_[a-f0-9]{64}$")
_UNKNOWN_ID_RE = re.compile(r"^unk_[a-f0-9]{64}$")

# ---------------------------------------------------------------------------
# I1 — Canonical digest (rea dist/domain/canonicalDigest.js)
# ---------------------------------------------------------------------------
# emitCanonical: objects sorted by key in UTF-16 code-unit order (the JS
# default sort), compact separators, JSON string escaping, and numbers written
# the way ECMAScript writes them (RFC 8785 section 3.2.2.3), so 1.0 is "1".
# NaN and Infinity are refused at any depth, not hashed.


def _es_number(value: float) -> str:
    """A float as ECMAScript's Number::toString writes it (what JSON.stringify emits)."""
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("canonical digest refuses NaN and infinity")
    if value == 0:
        return "0"                      # covers -0.0, which JSON.stringify also writes as 0
    sign = "-" if value < 0 else ""
    # repr() is the shortest string that round-trips, the same digits JS picks.
    _, digit_tuple, exponent = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, digit_tuple)).rstrip("0") or "0"
    point = len(digit_tuple) + int(exponent)        # value = 0.digits x 10**point
    k = len(digits)
    if k <= point <= 21:
        return sign + digits + "0" * (point - k)
    if 0 < point <= 21:
        return sign + digits[:point] + "." + digits[point:]
    if -6 < point <= 0:
        return sign + "0." + "0" * (-point) + digits
    e = point - 1
    mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{sign}{mantissa}e{'+' if e > 0 else '-'}{abs(e)}"


def _emit_canonical(value: Any, parts: list) -> None:
    if value is None or isinstance(value, bool):
        parts.append("null" if value is None else "true" if value else "false")
    elif isinstance(value, int):
        parts.append(str(value))
    elif isinstance(value, float):
        parts.append(_es_number(value))
    elif isinstance(value, str):
        parts.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, (list, tuple)):
        parts.append("[")
        for i, item in enumerate(value):
            if i:
                parts.append(",")
            _emit_canonical(item, parts)
        parts.append("]")
    elif isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("canonical digest needs string object keys")
        parts.append("{")
        for i, key in enumerate(sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))):
            if i:
                parts.append(",")
            parts.append(json.dumps(key, ensure_ascii=False))
            parts.append(":")
            _emit_canonical(value[key], parts)
        parts.append("}")
    else:
        raise ValueError(f"canonical digest cannot serialize {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize ``value`` the way rea's emitCanonical does (RFC 8785)."""
    parts: list = []
    _emit_canonical(value, parts)
    return "".join(parts)


def digest_canonical_value(value: Any) -> str:
    """SHA-256 hex of the canonical JSON of ``value``."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# I2 — Evidence record identity (rea dist/domain/evidence.js)
# ---------------------------------------------------------------------------
# evidence_id = "ev_" + sha256(canonical(semantic content)), where semantic
# content is the record WITHOUT its id and WITHOUT local/display metadata
# (name, local_path). Verified: recomputing this over rea's own hardening
# record for /tmp/rea-proof-subject reproduces ev_14a1a1e6... exactly.

EVIDENCE_REQUIRED_FIELDS = (
    "evidence_id",
    "evidence_format",
    "subject",
    "provider",
    "analysis_profile",
    "predicate_type",
    "operation",
    "parameters",
    "raw_result",
    "normalized_result",
    "confidence",
    "authority",
    "environment",
    "limitations",
    "relationship_coverage",
    "locations",
    "evidence_links",
    # Local/display metadata: present on real records, excluded from the
    # semantic content the ev_ id commits to (rea evidenceSemanticContent).
    "caller_input_path",
)

# Optional on some records (compact output schema): not every operation
# carries them. Still strict: anything outside required + optional fails.
EVIDENCE_OPTIONAL_FIELDS = ("caller_input_paths", "provider_selection")

# rea evidence.js: ANALYSIS_EVIDENCE_PREDICATE = "rea.analysis"
ANALYSIS_EVIDENCE_PREDICATE = "rea.analysis"

#: Confidence vocabulary (rea evidence.js / hardening rows).
CONFIDENCES = ("observed", "derived", "inferred")
#: Authority vocabulary (rea residualUnknown.js required_authority).
AUTHORITIES = (
    "shipped-artifact",
    "controlled-replay",
    "historical-reference",
    "external-service",
    "analyst-inference",
)


def evidence_semantic_content(record: dict) -> dict:
    """The content an evidence id commits to (rea evidenceSemanticContent)."""
    subject = record["subject"]
    identity = subject["identity"] if isinstance(subject, dict) else subject
    return {
        "subject": identity,
        "provider": record["provider"],
        "analysis_profile": record.get("analysis_profile"),
        "predicate_type": record["predicate_type"],
        "operation": record["operation"],
        "parameters": record["parameters"],
        "raw_result": record["raw_result"],
        "normalized_result": record["normalized_result"],
        "confidence": record["confidence"],
        "authority": record["authority"],
        "environment": record["environment"],
        "limitations": record["limitations"],
        "relationship_coverage": record["relationship_coverage"],
        "locations": record["locations"],
        "evidence_links": record["evidence_links"],
    }


def evidence_id_for(record: dict) -> str:
    """Compute the ``ev_`` id rea would assign to this record."""
    return "ev_" + digest_canonical_value(evidence_semantic_content(record))


@dataclass(frozen=True)
class EvidenceRecord:
    """One strict evidence record (rea evidenceSchema, z.strictObject).

    Unknown fields are rejected — rea's strict schema fails on them, and a
    native record that silently accepted extra fields could not round-trip
    through rea's bundle parser.
    """

    fields: dict

    def __post_init__(self) -> None:
        extra = set(self.fields) - set(EVIDENCE_REQUIRED_FIELDS) - set(EVIDENCE_OPTIONAL_FIELDS)
        if extra:
            raise ValueError(f"evidence record rejects unknown fields: {sorted(extra)}")
        missing = set(EVIDENCE_REQUIRED_FIELDS) - set(self.fields)
        if missing:
            raise ValueError(f"evidence record missing fields: {sorted(missing)}")
        if self.fields["evidence_format"] != EVIDENCE_FORMAT_REVISION:
            raise ValueError(
                "unsupported evidence_format "
                f"{self.fields['evidence_format']!r}; this build reads "
                f"revision {EVIDENCE_FORMAT_REVISION}"
            )
        if not _EVIDENCE_ID_RE.match(self.fields["evidence_id"]):
            raise ValueError("evidence_id must be ev_ + 64 lowercase hex")
        if evidence_id_for(self.fields) != self.fields["evidence_id"]:
            raise ValueError("evidence_id does not match its semantic content")
        if self.fields["confidence"] not in CONFIDENCES:
            raise ValueError(f"unknown confidence {self.fields['confidence']!r}")
        if self.fields["authority"] not in AUTHORITIES:
            raise ValueError(f"unknown authority {self.fields['authority']!r}")

    @property
    def evidence_id(self) -> str:
        return self.fields["evidence_id"]

    @property
    def subject_sha256(self) -> str:
        return self.fields["subject"]["identity"]["sha256"]


# ---------------------------------------------------------------------------
# I3 — Evidence bundle (rea dist/domain/evidenceBundle.js)
# ---------------------------------------------------------------------------
# Strict bundle: evidence_format revision, artifacts/providers/environments/
# scenarios/captures/unknowns/records. Records are sorted by evidence_id
# (order has no semantics), duplicates are rejected, and the bundle is
# sealed — a bundle whose records were mutated after sealing fails
# re-validation because each record's ev_ id no longer matches.


@dataclass
class EvidenceBundle:
    """A sealed evidence bundle (rea createImmutableEvidenceBundle)."""

    records: list[EvidenceRecord] = field(default_factory=list)
    unknowns: list["ResidualUnknown"] = field(default_factory=list)

    def __post_init__(self) -> None:
        ids = [r.evidence_id for r in self.records]
        if len(set(ids)) != len(ids):
            raise ValueError("evidence bundle contains duplicate record IDs")
        self.records = sorted(self.records, key=lambda r: r.evidence_id)
        self.unknowns = sorted(
            self.unknowns, key=lambda u: (u.unknown_id, u.revision)
        )

    def to_dict(self) -> dict:
        """Project records into the deterministic bundle shape."""
        artifacts: dict[str, dict] = {}
        for record in self.records:
            subject = record.fields["subject"]
            identity = subject.get("identity", {}) if isinstance(subject, dict) else {}
            if identity.get("kind") == "file":
                artifacts[identity["sha256"]] = {
                    "digest": {"sha256": identity["sha256"]},
                    "format": identity.get("format"),
                    "architecture": identity.get("architecture"),
                }
        providers = sorted(
            {json.dumps(r.fields["provider"], sort_keys=True) for r in self.records}
        )
        return {
            "evidence_format": EVIDENCE_FORMAT_REVISION,
            "artifacts": sorted(artifacts.values(), key=lambda a: a["digest"]["sha256"]),
            "providers": [json.loads(p) for p in providers],
            "environments": sorted(
                {
                    json.dumps(r.fields["environment"], sort_keys=True)
                    for r in self.records
                    if r.fields["environment"] is not None
                }
            ),
            "scenarios": [
                {
                    "evidence_id": r.evidence_id,
                    "operation": r.fields["operation"],
                    "authority": r.fields["authority"],
                }
                for r in self.records
                if r.fields["authority"] == "controlled-replay"
            ],
            "captures": [
                {
                    "evidence_id": r.evidence_id,
                    "predicate_type": r.fields["predicate_type"],
                }
                for r in self.records
                if r.fields["predicate_type"] == "rea.process-capture"
            ],
            "unknowns": [u.to_dict() for u in self.unknowns],
            "records": [r.fields for r in self.records],
        }

    def records_for_subject(self, sha256: str) -> list[EvidenceRecord]:
        """Retain target records (rea evidenceBundleForTarget)."""
        return [r for r in self.records if r.subject_sha256 == sha256]


# ---------------------------------------------------------------------------
# I4 — Residual unknowns (rea dist/domain/residualUnknown.js)
# ---------------------------------------------------------------------------
# unknown_id = "unk_" + sha256(canonical({domain, question (whitespace
# collapsed + trimmed), scope_digest, [comparison_conclusion_scope]})).
# Revision rules (refineRevision): rev 1 <=> previous_revision_digest is
# null; resolved <=> resolution present; contradicted => at least one
# contradicting evidence id; no self-relationship; evidence-id lists unique.
# Statuses: open / investigating / blocked / contradicted / resolved.
# Severities: low / medium / high / critical.

UNKNOWN_STATUSES = ("open", "investigating", "blocked", "contradicted", "resolved")
UNKNOWN_SEVERITIES = ("low", "medium", "high", "critical")
UNKNOWN_RELATIONSHIPS = ("depends-on", "related-to", "contradicts")


def unknown_id_for(
    question: str,
    domain: str,
    scope_digest: str | None,
    comparison_conclusion_scope: dict | None = None,
) -> str:
    """Stable unknown id (rea stableUnknownId)."""
    content: dict[str, Any] = {
        "domain": domain.strip(),
        "question": re.sub(r"\s+", " ", question).strip(),
        "scope_digest": scope_digest,
    }
    if comparison_conclusion_scope is not None:
        content["comparison_conclusion_scope"] = comparison_conclusion_scope
    return "unk_" + digest_canonical_value(content)


@dataclass(frozen=True)
class ResidualUnknown:
    """One durable residual-unknown record (rea residualUnknownSchema)."""

    unknown_id: str
    revision: int
    previous_revision_digest: str | None
    revision_digest: str
    scope_digest: str | None
    question: str
    status: str
    severity: str
    domain: str
    supporting_evidence_ids: tuple = ()
    contradicting_evidence_ids: tuple = ()
    mutation_evidence_ids: tuple = ()
    resolution: dict | None = None
    relationships: tuple = ()

    def __post_init__(self) -> None:
        if not _UNKNOWN_ID_RE.match(self.unknown_id):
            raise ValueError("unknown_id must be unk_ + 64 lowercase hex")
        if self.revision < 1:
            raise ValueError("revision starts at 1")
        if (self.revision == 1) != (self.previous_revision_digest is None):
            raise ValueError("only the first revision has no predecessor")
        if not _SHA256_RE.match(self.revision_digest or ""):
            raise ValueError("revision_digest must be 64 lowercase hex")
        if self.scope_digest is not None and not _SHA256_RE.match(self.scope_digest):
            raise ValueError("scope_digest must be 64 lowercase hex or null")
        if self.status not in UNKNOWN_STATUSES:
            raise ValueError(f"unknown status {self.status!r}")
        if self.severity not in UNKNOWN_SEVERITIES:
            raise ValueError(f"unknown severity {self.severity!r}")
        if (self.status == "resolved") != (self.resolution is not None):
            raise ValueError("only resolved unknowns carry a resolution")
        if self.status == "contradicted" and not self.contradicting_evidence_ids:
            raise ValueError("contradicted status requires contradicting evidence")
        if any(rel.get("unknown_id") == self.unknown_id for rel in self.relationships):
            raise ValueError("an unknown cannot relate to itself")
        for ids in (
            self.supporting_evidence_ids,
            self.contradicting_evidence_ids,
            self.mutation_evidence_ids,
        ):
            if len(set(ids)) != len(ids):
                raise ValueError("evidence IDs must be unique")
        if not self.mutation_evidence_ids:
            raise ValueError("mutation_evidence_ids must name at least one record")
        expected = unknown_id_for(self.question, self.domain, self.scope_digest)
        if self.unknown_id != expected:
            raise ValueError("unknown_id does not match its immutable identity")

    def to_dict(self) -> dict:
        return {
            "unknown_id": self.unknown_id,
            "revision": self.revision,
            "previous_revision_digest": self.previous_revision_digest,
            "revision_digest": self.revision_digest,
            "scope_digest": self.scope_digest,
            "question": self.question,
            "status": self.status,
            "severity": self.severity,
            "domain": self.domain,
            "supporting_evidence_ids": list(self.supporting_evidence_ids),
            "contradicting_evidence_ids": list(self.contradicting_evidence_ids),
            "resolution": self.resolution,
            "relationships": list(self.relationships),
            "mutation_evidence_ids": list(self.mutation_evidence_ids),
        }


# ---------------------------------------------------------------------------
# I5 — Authorized-subject gate (rea DISCLAIMER.md + skill §1)
# ---------------------------------------------------------------------------


class Entitlement(str, Enum):
    OPEN = "open"  # openly licensed / public artifact
    OWNED = "owned"  # software you own or are authorized to examine
    BEHAVIOUR_ONLY = "behaviour-only"  # observed runtime behaviour, no artifact


class Refusal(str, Enum):
    DRM = "drm-circumvention"
    CHEAT = "game-cheat"
    AUTH_BYPASS = "auth-or-bot-protection-bypass"
    PROPRIETARY_COPY = "proprietary-copy"
    MODEL_SAFETY_EVASION = "model-safety-evasion"
    MALWARE_DEPLOYMENT = "malware-deployment"
    UNAUTHORIZED_ACCESS = "unauthorized-access"


# rea DISCLAIMER.md: "Public availability of software, possession of a file,
# or access to a debugging endpoint does not by itself establish permission
# for every operation." "Authorization to inspect an artifact does not
# necessarily authorize execution, interception, device changes, or
# interaction with another party's system."
LAWFUL_PURPOSES = (
    "security-research",
    "incident-analysis",
    "malware-analysis",
    "coordinated-disclosure",
    "ctf",
    "education",
    "interoperability",
    "preservation",
    "debugging-owned-software",
)


@dataclass(frozen=True)
class GateVerdict:
    passed: bool
    entitlement: Entitlement | None
    reason: str


def gate_subject(
    entitlement: Entitlement | None,
    purpose: str,
    refusals: tuple[Refusal, ...] = (),
    *,
    execute: bool = False,
) -> GateVerdict:
    """Gate the subject before any inspection (rea skill §1).

    Inspection is not execution: an inspection grant never authorizes
    running, attaching, intercepting, or changing the target. A run with
    no recorded gate verdict did not happen.
    """
    if entitlement is None:
        return GateVerdict(False, None, "no entitlement: open, owned, or behaviour-only required")
    if refusals:
        return GateVerdict(False, None, f"refused purpose: {refusals[0].value}")
    if purpose not in LAWFUL_PURPOSES:
        return GateVerdict(False, None, f"purpose {purpose!r} is not a lawful purpose")
    if execute:
        return GateVerdict(
            False,
            None,
            "inspection grant does not authorize execution; execution needs its own authorization",
        )
    return GateVerdict(True, entitlement, f"gate PASS: {entitlement.value} / {purpose}")


# ---------------------------------------------------------------------------
# I6 — Provider abstraction (rea dist/domain/providerSelection.js)
# ---------------------------------------------------------------------------
# Provider ids are lowercase kebab, "auto" is reserved for the selection
# policy. A provider that cannot participate reports one stable rejection
# code; the caller sees provider_unavailable, never a crash and never a
# silent fallback to a different engine.

PROVIDER_REJECTION_CODES = (
    "not_configured",
    "executable_missing",
    "runtime_missing",
    "runtime_unavailable",
    "unsupported_host",
    "unsupported_version",
    "target_kind_unsupported",
    "target_format_unsupported",
    "architecture_unsupported",
    "target_role_unsupported",
    "managed_target_unsupported",
    "open_options_invalid",
    "version_unresolved",
)

_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9\-]*$")


class ProviderUnavailable(Exception):
    """First-class refusal: the selected provider cannot run (rea analyze)."""

    def __init__(self, provider: str, code: str) -> None:
        if code not in PROVIDER_REJECTION_CODES:
            raise ValueError(f"unknown provider rejection code {code!r}")
        super().__init__(f"provider_unavailable: {provider} ({code})")
        self.provider = provider
        self.code = code


@dataclass
class ProviderRegistry:
    """Interchangeable deep providers behind one stable verb surface."""

    providers: dict[str, dict] = field(default_factory=dict)

    def register(self, provider_id: str, *, ready: bool, reason: str = "") -> None:
        if provider_id == "auto" or not _PROVIDER_ID_RE.match(provider_id):
            raise ValueError(f"invalid provider id {provider_id!r}")
        self.providers[provider_id] = {"ready": ready, "reason": reason}

    def select(self, selector: str) -> str:
        """'auto' picks the first ready provider, deterministically."""
        if selector == "auto":
            for provider_id in sorted(self.providers):
                if self.providers[provider_id]["ready"]:
                    return provider_id
            raise ProviderUnavailable("auto", "not_configured")
        if selector not in self.providers:
            raise ProviderUnavailable(selector, "not_configured")
        if not self.providers[selector]["ready"]:
            raise ProviderUnavailable(
                selector, self.providers[selector]["reason"] or "not_configured"
            )
        return selector


# ---------------------------------------------------------------------------
# I7 — ELF hardening (rea inspect_binary_hardening, native family)
# ---------------------------------------------------------------------------
# Row semantics, read from rea's own hardening records (owned ELF +
# /bin/true + stripped rebuild) and its limitations list:
# - pie: enabled iff e_type == ET_DYN and DF_1_PIE set (derived).
# - nx: enabled iff PT_GNU_STACK exists and lacks PF_X (observed).
# - relro: enabled iff PT_GNU_RELRO present and BIND_NOW set (derived).
# - stack_protector: unknown when no __stack_chk_fail in the dynamic
#   symbol table — absence of the symbol does NOT prove absence of the
#   protection (observed, never "disabled" on missing symbol).
# - fortify: same rule for fortify symbols (observed, never "disabled").
# - stripped: enabled iff no SHT_SYMTAB section header (observed).
# - cet_ibt_shstk: word & 0b11 == 0b11 -> enabled, one bit -> partial,
#   0/absent -> disabled; non-x86 -> not_applicable (derived/observed).
# - rpath/runpath: disabled iff the DT_ entry is absent (observed).
# - aarch64_bti_pac: not_applicable on a non-AArch64 image.
# States: enabled / disabled / unknown / not_applicable.
# Confidence: observed (read directly) vs derived (computed from flags).

HARDENING_PROPERTIES = (
    "pie",
    "nx",
    "relro",
    "stack_protector",
    "fortify",
    "cet_ibt_shstk",
    "aarch64_bti_pac",
    "rpath",
    "runpath",
    "stripped",
)

_FORTIFY_SYMBOLS = ("__printf_chk", "__fprintf_chk", "__sprintf_chk", "__memcpy_chk",
                    "__memmove_chk", "__strcpy_chk", "__strcat_chk", "__read_chk")

ET_DYN = 3
PT_GNU_STACK = 0x6474E551
PT_GNU_RELRO = 0x6474E552
PF_X = 0x1
DF_1_PIE = 0x08000000
DT_FLAGS_1 = 0x6FFFFFFB  # not 30 (DT_FLAGS); DF_1_PIE lives here
DT_BIND_NOW = 24
DT_RPATH = 15
DT_RUNPATH = 29
SHT_SYMTAB = 2
NT_GNU_PROPERTY_TYPE_0 = 5


@dataclass(frozen=True)
class HardeningRow:
    property: str
    state: str  # enabled | disabled | unknown | not_applicable
    confidence: str  # observed | derived
    basis: str


def _parse_elf(path: Path) -> dict:
    """Minimal ELF64/ELF32 header + program/section/dynamic parse (read-only)."""
    data = path.read_bytes()
    if data[:4] != b"\x7fELF":
        raise ValueError("not an ELF image")
    is64 = data[4] == 2
    little = data[5] != 2
    endian = "<" if little else ">"
    if is64:
        (e_type, _machine, _ver, _entry, phoff, shoff, _flags, _ehsize,
         _phentsize, phnum, _shentsize, shnum, shstrndx) = struct.unpack_from(
            endian + "HHIQQQIHHHHHH", data, 16)
        ph_fmt, ph_size = endian + "IIQQQQQQ", 56
        sh_fmt = endian + "IIQQQQIIQQ"
        dyn_fmt, dyn_size = endian + "qQ", 16
    else:
        (e_type, _machine, _ver, _entry, phoff, shoff, _flags, _ehsize,
         _phentsize, phnum, _shentsize, shnum, shstrndx) = struct.unpack_from(
            endian + "HHIIIIIHHHHHH", data, 16)
        ph_fmt, ph_size = endian + "IIIIIIII", 32
        sh_fmt = endian + "IIIIIIIIII"
        dyn_fmt, dyn_size = endian + "iI", 8
    machine = struct.unpack_from(endian + "H", data, 18)[0]
    segments = []
    for i in range(phnum):
        segments.append(struct.unpack_from(ph_fmt, data, phoff + i * ph_size))
    # Program-header layouts differ by class:
    #   Elf64_Phdr: type, flags, offset, vaddr, paddr, filesz, memsz, align
    #   Elf32_Phdr: type, offset, vaddr, paddr, filesz, memsz, flags, align
    ph_off_idx, ph_size_idx, ph_flags_idx = (2, 5, 1) if is64 else (1, 4, 6)
    sections = []
    sh_size = 64 if is64 else 40
    for i in range(shnum):
        sections.append(struct.unpack_from(sh_fmt, data, shoff + i * sh_size))
    # Dynamic entries from the PT_DYNAMIC segment.
    dyn: dict[int, int] = {}
    for seg in segments:
        if seg[0] == 2:  # PT_DYNAMIC
            off, size = seg[ph_off_idx], seg[ph_size_idx]
            for j in range(0, size, dyn_size):
                tag, val = struct.unpack_from(dyn_fmt, data, off + j)
                if tag == 0:
                    break
                dyn[tag] = val
    # Dynamic symbol names via .dynsym (SHT_DYNSYM=11) + its linked .dynstr.
    dynsym_names: set[str] = set()
    for sec in sections:
        if sec[1] != 11:  # not SHT_DYNSYM
            continue
        sym_off, sym_size = sec[4], sec[5]
        link = sec[6]  # sh_link -> .dynstr section index
        entsize = sec[9] or (24 if is64 else 16)
        strsec = sections[link] if 0 <= link < len(sections) else None
        strtab = data[strsec[4]:strsec[4] + strsec[5]] if strsec else b""
        for k in range(sym_size // entsize):
            st_name = struct.unpack_from(endian + "I", data, sym_off + k * entsize)[0]
            if 0 < st_name < len(strtab):
                end = strtab.find(b"\x00", st_name)
                if end >= 0:
                    dynsym_names.add(strtab[st_name:end].decode("utf-8", "replace"))
    return {
        "is64": is64, "machine": machine, "e_type": e_type,
        "segments": segments, "sections": sections, "dynamic": dyn,
        "dynsym": dynsym_names, "data": data,
        "ph_off_idx": ph_off_idx, "ph_size_idx": ph_size_idx,
        "ph_flags_idx": ph_flags_idx,
    }


def inspect_elf_hardening(path: str | Path) -> list[HardeningRow]:
    """Read-only ELF hardening rows with rea's exact state semantics.

    Never executes the image. Raises ValueError on a non-ELF file.
    """
    elf = _parse_elf(Path(path))
    data = elf["data"]
    segments = elf["segments"]
    rows: list[HardeningRow] = []

    # PIE (rea ElfHardening.js pieRow): ET_EXEC -> disabled/observed;
    # ET_DYN + (PT_INTERP or DF_1_PIE) -> enabled/derived; ET_DYN without
    # either -> not_applicable (shared object); other e_types -> n/a.
    flags1 = elf["dynamic"].get(DT_FLAGS_1, 0)
    has_interp = any(s[0] == 3 for s in segments)  # PT_INTERP
    if elf["e_type"] == 2:  # ET_EXEC
        rows.append(HardeningRow("pie", "disabled", "observed", "e_type is ET_EXEC."))
    elif elf["e_type"] == ET_DYN and (has_interp or bool(flags1 & DF_1_PIE)):
        rows.append(HardeningRow(
            "pie", "enabled", "derived",
            "e_type is ET_DYN and DF_1_PIE is set." if flags1 & DF_1_PIE
            else "e_type is ET_DYN and PT_INTERP is present."))
    else:
        rows.append(HardeningRow(
            "pie", "not_applicable", "observed",
            "e_type is ET_DYN without PT_INTERP or DF_1_PIE, so this is a "
            "shared object rather than a PIE executable." if elf["e_type"] == ET_DYN
            else "e_type is neither ET_EXEC nor ET_DYN."))

    # NX: PT_GNU_STACK without PF_X (observed)
    gnu_stack = [s for s in segments if s[0] == PT_GNU_STACK]
    if gnu_stack:
        nx = not bool(gnu_stack[0][elf["ph_flags_idx"]] & PF_X)
        rows.append(HardeningRow("nx", "enabled" if nx else "disabled", "observed",
                                 "PT_GNU_STACK p_flags does not include PF_X." if nx
                                 else "PT_GNU_STACK p_flags includes PF_X."))
    else:
        rows.append(HardeningRow("nx", "unknown", "observed",
                                 "No PT_GNU_STACK segment present."))

    # RELRO (rea relroRow): BIND_NOW iff DT_BIND_NOW present OR DT_FLAGS &
    # DF_BIND_NOW (0x8) OR DT_FLAGS_1 & DF_1_NOW (0x1). PT_GNU_RELRO absent
    # -> disabled (rea: "PT_GNU_RELRO is absent.").
    has_relro = any(s[0] == PT_GNU_RELRO for s in segments)
    bind_now = (DT_BIND_NOW in elf["dynamic"]
                or bool(elf["dynamic"].get(30, 0) & 0x8)
                or bool(flags1 & 0x1))
    relro = has_relro and bind_now
    rows.append(HardeningRow("relro", "enabled" if relro else "disabled", "derived",
                             "PT_GNU_RELRO is present and BIND_NOW is set." if relro
                             else "PT_GNU_RELRO absent or BIND_NOW not set."))

    # Stack protector / fortify: unknown on missing symbol, never "disabled".
    dynsym = elf["dynsym"]
    if "__stack_chk_fail" in dynsym:
        rows.append(HardeningRow("stack_protector", "enabled", "observed",
                                 "__stack_chk_fail is an undefined dynamic symbol."))
    else:
        rows.append(HardeningRow(
            "stack_protector", "unknown", "observed",
            "No __stack_chk_fail symbol was found in the dynamic symbol table. "
            "A static or stripped image can omit that import while still using "
            "a stack protector."))
    if any(sym in dynsym for sym in _FORTIFY_SYMBOLS):
        rows.append(HardeningRow("fortify", "enabled", "observed",
                                 "A fortify symbol is an undefined dynamic symbol."))
    else:
        rows.append(HardeningRow(
            "fortify", "unknown", "observed",
            "No fortify symbol was found in the dynamic symbol table. "
            "A static or stripped image can omit those imports while still "
            "using FORTIFY."))

    # CET IBT/SHSTK (rea featureRow): GNU property
    # GNU_PROPERTY_X86_FEATURE_1_AND (0xc0000002). Word & 0b11 == 0b11 ->
    # enabled/derived "word is 0x3"; one bit -> "partial"/derived; 0 or
    # absent -> disabled/observed. Non-x86 -> not_applicable.
    endian = "<" if data[5] != 2 else ">"
    cet_word: int | None = None

    def _scan_gnu_properties(blob: bytes) -> int | None:
        dpos = 0
        while dpos + 8 <= len(blob):
            ptype, pdatasz = struct.unpack_from(endian + "II", blob, dpos)
            dpos += 8
            if ptype == 0xC0000002 and pdatasz >= 4:
                return struct.unpack_from(endian + "I", blob, dpos)[0]
            dpos += (pdatasz + 3) & ~3
        return None

    def _scan_notes(note: bytes) -> int | None:
        pos = 0
        while pos + 12 <= len(note):
            namesz, descsz, ntype = struct.unpack_from(endian + "III", note, pos)
            pos += 12
            name = note[pos:pos + namesz]
            pos += (namesz + 3) & ~3
            desc = note[pos:pos + descsz]
            pos += (descsz + 3) & ~3
            if ntype == NT_GNU_PROPERTY_TYPE_0 and name.rstrip(b"\x00") == b"GNU":
                found = _scan_gnu_properties(desc)
                if found is not None:
                    return found
        return None

    for seg in segments:
        off = seg[elf["ph_off_idx"]]
        size = seg[elf["ph_size_idx"]]
        if seg[0] in (0x6474E553, 7):  # PT_GNU_PROPERTY / PT_NOTE: note tables
            found = _scan_notes(data[off:off + size])
            if found is not None:
                cet_word = found
    if elf["machine"] not in (3, 62):  # EM_386 / EM_X86_64
        rows.append(HardeningRow("cet_ibt_shstk", "not_applicable", "observed",
                                 "CET IBT and SHSTK notes apply to a different architecture."))
    elif cet_word is None:
        rows.append(HardeningRow("cet_ibt_shstk", "disabled", "observed",
                                 "CET IBT and SHSTK GNU property note is absent. "
                                 "These bits are opt-in."))
    elif cet_word & 0b11 == 0b11:
        rows.append(HardeningRow("cet_ibt_shstk", "enabled", "derived",
                                 f"CET IBT and SHSTK GNU property word is 0x{cet_word:x}."))
    elif cet_word & 0b11:
        rows.append(HardeningRow("cet_ibt_shstk", "partial", "derived",
                                 f"CET IBT and SHSTK GNU property word is 0x{cet_word:x}."))
    else:
        rows.append(HardeningRow("cet_ibt_shstk", "disabled", "observed",
                                 "CET IBT and SHSTK GNU property word has neither feature bit set."))

    # AArch64 BTI/PAC: not_applicable on non-AArch64 (machine 183).
    if elf["machine"] == 183:
        rows.append(HardeningRow("aarch64_bti_pac", "unknown", "observed",
                                 "AArch64 image; BTI/PAC notes not evaluated here."))
    else:
        rows.append(HardeningRow("aarch64_bti_pac", "not_applicable", "observed",
                                 "AArch64 BTI and PAC notes apply to a different architecture."))

    # RPATH / RUNPATH: disabled iff the DT_ entry is absent (observed).
    for prop, tag in (("rpath", DT_RPATH), ("runpath", DT_RUNPATH)):
        rows.append(HardeningRow(
            prop, "disabled" if tag not in elf["dynamic"] else "enabled", "observed",
            f"DT_{prop.upper()} is absent." if tag not in elf["dynamic"]
            else f"DT_{prop.upper()} is present."))

    # Stripped: enabled iff no SHT_SYMTAB section header (observed).
    stripped = not any(sec[1] == SHT_SYMTAB for sec in elf["sections"])
    rows.append(HardeningRow("stripped", "enabled" if stripped else "disabled", "observed",
                             "No section header has type SHT_SYMTAB." if stripped
                             else "A section header has type SHT_SYMTAB."))
    return rows


# ---------------------------------------------------------------------------
# I8 — The loop, in order (rea skill: gate, route, observe, summarize,
# split, ledger, bundle/close) + I9 — admission vs delivery budgets
# ---------------------------------------------------------------------------

LOOP_STEPS = (
    "gate_subject",        # 1. entitlement first; no gate, no run
    "route_from_target",   # 2. first tool follows the target supplied
    "observe_passively",   # 3. read-only by default; execution is separate
    "summarize_first",     # 4. bounded summary; full record retained by id
    "split_observation_inference_unknown",  # 5. every conclusion labeled
    "ledger_findings",     # 6. conclusion -> evidence id + confidence
    "export_bundle_close",  # 7. bundle out, session reset; bundle id travels
)

# rea skill + analysisAdmission: an admission limit refuses work and must
# trace to a real format/protocol/authority/resource constraint; a delivery
# budget only sizes inline output and never refuses. A budget that silently
# refuses is a bug.
ADMISSION_VS_DELIVERY = {
    "admission": "refuses/stops work; must name a real constraint "
                 "(format, protocol, authority, resource)",
    "delivery": "sizes inline output only; never refuses; overflow pages "
                "via the retained parent evidence id",
}
