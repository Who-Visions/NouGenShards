# rea, rebuilt natively inside NouGenShards — invariants + design

**Donor:** morluto/rea, package `rea-agents` v7.0.0, HEAD `b00c9fc8`
(2026-12-11). Installed live at `~/workspace/tools/rea/node_modules/rea-agents`;
live tool count 274, MCP doctor healthy, catalog digest
`982808a2…6309fa75`. **The owner, 2026-12-11 16:10 EST:** "learn it's invariants
so we can rebuild it natively within nougenshards".

**Prior record:** `~/workspace/shang-tsung/rea-MORPH-v2.md` (4 adopted:
authorized-subject-boundary 0.7695, rea-first-loop 0.6426,
passive-observation-default 0.5998, evidence-bundle 0.5197) +
`~/workspace/custom-skills/rea-reverse-engineering/SKILL.md` (workflow
layer) + live proof bundle `~/workspace/shang-tsung/rea-proof/`.

**This document's job:** state the properties that must hold in ANY
faithful rebuild — the invariants — map them onto nougenshards' native
architecture, and phase the build so each phase lands behind tests that
fail before and pass after. Phase 0 is DONE (module + 26 tests, all
passing). Nothing here commits anything: work is uncommitted on branch
`resolve-uv-lock`; the branch/PR path is at the end.

**Scope boundary (adopted):** we rebuild rea's *engineering discipline*
— gate, loop, evidence, providers — not a pipeline for cracking
proprietary software. Authorized subjects only (open / owned /
behaviour-only). No Ghidra/JDK install in this pass (separate owner
approval). Nothing in the rebuild executes a target binary.

---

## 1. The invariant table

Structural = must hold in any faithful rebuild; breaking it means the
rebuild is not rea. Incidental = a TypeScript/Node detail; droppable
without changing what the system guarantees. Each invariant names its
falsifying test — the test that would catch a rebuild that dropped it.

### I1 — Canonical digest (structural)

**Statement.** Every digest in the system is SHA-256 hex over RFC 8785
canonical JSON: object keys sorted, compact separators, JSON string
escaping; NaN, Infinity, and circular values are refused, never hashed.
Two systems that canonicalize the same value produce the same digest.

**Where it lives in rea.** `dist/domain/canonicalDigest.js`
(`digestCanonicalValue`, `emitCanonical`); `dist/domain/digests.js`
(`SHA256_PATTERN`, `prefixedDigestSchema`: `<prefix>_<64 lowercase hex>`).

**Falsifying test.** `test_i1_canonical_digest_is_key_order_independent`
(same object, different key order → same digest);
`test_i1_canonical_digest_refuses_nan_and_infinity`. A rebuild that
hashes `json.dumps` with default separators or insertion order fails
the first; one that hashes `str(value)` fails both.

**Native home.** `rea_native.canonical_json` / `digest_canonical_value`
(Phase 0, done). Note: JS sorts keys by UTF-16 code units, Python by
code point — identical except for astral-plane keys, which never occur
in evidence records; recorded, not hidden.

### I2 — Evidence identity (structural)

**Statement.** An evidence record's id is `ev_` + SHA-256 of its
*semantic content* — subject identity, provider, analysis profile,
predicate, operation, parameters, raw + normalized results,
confidence, authority, environment, limitations, relationship
coverage, locations, links — and NOTHING else. Local/display metadata
(name, local path) is excluded, so the same finding re-discovered at
a different path has the same id. The id is verified on parse: a
syntactically valid record whose id does not match its content is
rejected as tampered.

**Where it lives in rea.** `dist/domain/evidence.js`
(`evidenceSemanticContent`, `computeEvidenceId`, `parseEvidence`,
`authenticatedEvidenceSchema`); predicate `rea.analysis`.

**Falsifying test.** `test_i2_native_ev_id_reproduces_rea_exactly` —
recomputing over rea's own three hardening records reproduces their
`ev_` ids byte-for-byte; `test_i2_ev_id_changes_when_semantic_content_changes`;
`test_i2_evidence_record_is_strict` (tampered id rejected).
**Live:** `test_i2_live_hardening_ev_id_is_deterministic` — /bin/true
hardening reproduces `ev_61305980…` across three independent runs.

**Native home.** `rea_native.evidence_id_for` / `EvidenceRecord`
(Phase 0, done). This is the strongest interop proof in the rebuild:
a native record and a rea record with the same semantic content are
the same record.

### I3 — Evidence bundle (structural)

**Statement.** A bundle is a strict object: `evidence_format` revision
(2), `artifacts`, `providers`, `environments`, `scenarios`, `captures`,
`unknowns`, `records`. Unknown fields fail. Records are sorted by
evidence id (order has no semantics); duplicate record ids are
rejected. A bundle is sealed: mutating a record after sealing breaks
its `ev_` id and the bundle fails re-validation. Bundles are the unit
of export/import — a handoff carries a bundle (or its id), never prose.

**Where it lives in rea.** `dist/domain/evidenceBundle.js`
(`evidenceBundleSchema` strict, `createImmutableEvidenceBundle`,
`createEvidenceBundle`, `evidenceBundleForTarget`); format revision in
`evidenceFormat.js` (`EVIDENCE_FORMAT_REVISION = 2`).

**Falsifying test.** `test_i3_bundle_rejects_duplicate_record_ids`;
`test_i3_bundle_sorts_records_and_reports_format_revision_2`;
`test_i3_bundle_artifact_manifest_is_keyed_by_subject_sha256`.
A rebuild that accepts an extra top-level field or keeps insertion
order fails.

**Native home.** `rea_native.EvidenceBundle` (Phase 0, done).
**Gap vs rea:** native `to_dict` derives artifacts/providers from
records; rea also projects `scenarios` (controlled-replay only) and
`captures` (`rea.process-capture` only) — both projected here too.
What native does NOT yet do: detached/sealed export with the
immutable WeakMap marker, and `inspect-evidence-bundle` CLI paging
(Phase 3).

### I4 — Residual unknowns (structural)

**Statement.** Every open question is a durable record with a stable
id: `unk_` + SHA-256 of canonical `{domain, question (whitespace
collapsed + trimmed), scope_digest, [comparison_conclusion_scope]}`.
Same question + domain + scope always yields the same id, across
processes and machines. Revision chain rules: revision 1 has no
predecessor and only revision 1 has none; `resolved` iff a resolution
is present; `contradicted` requires contradicting evidence; no
self-relationship; evidence-id lists are unique; every revision names
at least one mutation evidence id. Statuses: open / investigating /
blocked / contradicted / resolved. Severities: low / medium / high /
critical.

**Where it lives in rea.** `dist/domain/residualUnknown.js`
(`stableUnknownId`, `residualUnknownSchema`, `refineRevision`);
`list_unknowns` / `audit_residual_unknowns` tools.

**Falsifying test.** `test_i4_unknown_id_is_stable_and_whitespace_normalized`;
`test_i4_unknown_revision_chain_rules` (seven rule violations, each
rejected). **Open verification:** the `unk_` derivation is proven
self-consistent and shares the proven digest function (I1/I2), but no
live rea unknown record has been compared byte-for-byte yet — rea's
own unknowns only surface through a live MCP investigation
(`list_unknowns`). Phase 1 must run that comparison before claiming
byte-compatibility here.

**Native home.** `rea_native.unknown_id_for` / `ResidualUnknown`
(Phase 0, done). This supersedes the native skill's sequential
`unk-1/2/3` ids (MORPH v2 §"held patterns") — the ledger shape was
adopted, the stable-id scheme is now reproduced, not just noted.

### I5 — Authorized-subject gate (structural)

**Statement.** Entitlement is checked FIRST, before any inspection,
and recorded: open, owned, or behaviour-only. Possession is not
permission; inspection is not execution — an inspection grant never
authorizes running, attaching, intercepting, or changing the target,
and execution needs its own authorization. Refusal list is enumerated
(DRM / license-check / anti-cheat circumvention, game cheats, auth or
bot-protection bypass, proprietary copying, model-safety evasion,
malware deployment, unauthorized access). A run with no recorded gate
verdict did not happen.

**Where it lives in rea.** `DISCLAIMER.md`; skill §1; AGENTS.md
(repo) dependency direction.

**Falsifying test.** `test_i5_gate_requires_entitlement_and_lawful_purpose`;
`test_i5_inspection_never_authorizes_execution`. A rebuild that
inspects first and asks later, or that treats "file on disk" as
permission, fails.

**Native home.** `rea_native.gate_subject` / `Entitlement` / `Refusal`
(Phase 0, done). This is also the nougenshards-side enforcement
point: Phase 3 MCP tools must call the gate before any provider, and
tenant policy must keep execution tools owner-only
(`tenant_policy.py`).

### I6 — Provider abstraction (structural)

**Statement.** A capability is a stable verb surface; concrete engines
are interchangeable providers behind it. Provider ids are lowercase
kebab; `auto` is reserved for the selection policy. A provider that
cannot participate reports ONE stable rejection code
(`not_configured`, `executable_missing`, `runtime_missing`,
`runtime_unavailable`, `unsupported_host`, `unsupported_version`,
`target_kind_unsupported`, `target_format_unsupported`,
`architecture_unsupported`, `target_role_unsupported`,
`managed_target_unsupported`, `open_options_invalid`,
`version_unresolved`) and the caller sees `provider_unavailable` —
never a crash, never a silent fallback to a different engine.

**Where it lives in rea.** `dist/domain/providerSelection.js`
(`analysisProviderIdSchema`, `PROVIDER_REJECTION_CODES`);
`dist/domain/providerOperationHealth.js`; `rea doctor` /
`rea providers`.

**Falsifying test.** `test_i6_provider_ids_and_auto_selection`
(`auto` reserved, deterministic first-ready selection, unready →
named code, unknown → `not_configured`);
`test_i6_provider_unavailable_is_first_class_not_a_crash`.
**Live:** `test_i6_live_deep_analyze_reports_provider_unavailable` —
`rea analyze` on the owned ELF exits 1 with `provider_unavailable`
(Ghidra/Hopper/IDA/Kuna all `not_configured`, no Java on the box).

**Native home.** `rea_native.ProviderRegistry` / `ProviderUnavailable`
(Phase 0, done). Phase 2 fills the registry: `objdump` provider
(present today), Ghidra provider (needs JDK — owner approval),
Hopper/IDA/Kuna as `not_configured` until a lane provisions them.

### I7 — Hardening semantics (structural for ELF; the *method* is structural)

**Statement.** Hardening rows are per-property `{property, state,
confidence, basis, location}`, with states `enabled / disabled /
unknown / not_applicable / partial` and confidence `observed`
(read directly) vs `derived` (computed from flags). The load-bearing
semantics, read from rea's `ElfHardening.js` and verified live:
- PIE: ET_EXEC → disabled/observed; ET_DYN + (PT_INTERP or
  DF_1_PIE) → enabled/derived; ET_DYN without either →
  not_applicable (shared object).
- NX: enabled iff PT_GNU_STACK lacks PF_X; absent segment → unknown.
- RELRO: enabled iff PT_GNU_RELRO present AND BIND_NOW set, where
  BIND_NOW = DT_BIND_NOW present OR DT_FLAGS & DF_BIND_NOW (0x8) OR
  DT_FLAGS_1 & DF_1_NOW (0x1). (DT_FLAGS_1 is tag 0x6FFFFFFB, not 30.)
- stack_protector / fortify: `unknown` when the symbol is absent from
  the dynamic symbol table — absence of the symbol NEVER proves
  absence of the protection. This is the single most important
  semantic: a rebuild that reports `disabled` here is wrong, not
  merely incomplete.
- stripped: enabled iff no SHT_SYMTAB section header.
- CET IBT/SHSTK: GNU property `0xc0000002` word & 0b11 == 0b11 →
  enabled/derived; one bit → `partial`; 0/absent → disabled;
  non-x86 → not_applicable.
- RPATH/RUNPATH: disabled iff the DT_ entry is absent; non-linked
  e_types → not_applicable.
- Every row carries its basis string and a file offset, so any claim
  can be re-checked by hand.

**Where it lives in rea.** `dist/native/hardening/ElfHardening.js`
(`pieRow`, `nxRow`, `relroRow`, `symbolRow`, `featureRow`, `pathRow`,
`strippedRow`); `inspect_binary_hardening` tool; limitations list in
every record ("does not execute the image or assess exploitability").

**Falsifying test.** `test_i7_native_hardening_matches_rea_row_for_row`
(native parser agrees with rea on state AND confidence for every row,
on three subjects); `test_i7_stripped_flag_flips_on_the_same_source`;
`test_i7_missing_symbol_is_unknown_never_disabled`;
**live:** `test_i7_live_rea_hardening_agrees_with_native`.
Two bugs this test caught during the build and fixed: DF_1_PIE lives
in DT_FLAGS_1 (tag 0x6FFFFFFB), and CET's property type is
`0xc0000002` (FEATURE_1_AND), not `0xc0000000`.

**Native home.** `rea_native.inspect_elf_hardening` (Phase 0, done —
pure `struct`, read-only, no execution). Phase 1 extends to PE
(`GuardFlags` is a linker claim, not a check) and Mach-O
(CodeDirectory presence, not validity) with the same row shape.

### I8 — The loop, in order (structural)

**Statement.** Every investigation walks seven steps in order:
1. `gate_subject` — entitlement first; no gate, no run.
2. `route_from_target` — the first tool follows the target supplied
   (binary → open_binary; ASAR → analyze_javascript_application;
   managed assembly → inspect_managed_artifact; live browser →
   passive CDP). Ordinary source-repo analysis skips REA entirely.
3. `observe_passively` — read-only by default; execution, attach,
   mutation, deserialization, network capture are separate,
   explicitly authorized steps, never the default.
4. `summarize_first` — bounded summary; the complete record is
   retained under a stable id and paged in.
5. `split_observation_inference_unknown` — every conclusion is
   labeled observation / inference / unknown, cited to evidence ids.
6. `ledger_findings` — conclusion → evidence id + confidence +
   search boundary + remaining unknowns.
7. `export_bundle_close` — bundle out, session reset; a handoff
   carries the bundle id, not a chat summary. Never repeat an
   identical analysis or rejected call without a changed input or a
   resolved blocker.

**Where it lives in rea.** Skill `reverse-engineer-anything`
(v63, 540 lines) §§ Route the target first / Work summary-first /
Plan broader investigations / Finish the task;
`dist/domain/investigationLifecycle.js` (export receipt, statistics,
reset receipt — `persistence: "memory"`, retention bounded, not
automatic).

**Falsifying test.** `test_i8_loop_steps_are_ordered_and_complete`.
A rebuild that inspects before gating, or that closes without a
bundle, fails. (Loop-order is a workflow invariant; Phase 4 enforces
it in the MCP server by refusing analysis tools before a gate record
exists in the session.)

**Native home.** `rea_native.LOOP_STEPS` (Phase 0, done as the
constant); enforcement in Phase 3/4.

### I9 — Admission vs delivery budgets (structural)

**Statement.** An admission limit refuses or stops work and MUST trace
to a real format / protocol / authority / resource constraint; a
delivery budget only sizes inline output and NEVER refuses — overflow
pages via the retained parent evidence id. A budget that silently
refuses work is a bug. Session admission and runtime admission are
owned by the session/provider, not the caller; the refusal happens
before any dependency resolves.

**Where it lives in rea.** Skill §§ Admission; `scripts/lib/
runtime-admission.mjs` (deliberately zero imports); `dist/server/
analysisAdmission.js`, `externalMutationAdmission.js`;
`dist/domain/*Budget.js` (agent/result/artifact-read budgets).

**Falsifying test.** `test_i9_admission_refuses_with_a_named_constraint_delivery_never_does`.
A rebuild whose output cap silently drops work fails; one whose
admission refusal cannot name its constraint fails.

**Native home.** `rea_native.ADMISSION_VS_DELIVERY` (Phase 0, done as
the rule); enforced in Phase 3 tool wrappers (every refusal carries
`constraint:`).

### I10 — Summary-first paging (structural)

**Statement.** Default replies are summaries; the complete record
stays retained under `parent_evidence_id` for facet paging.
`detail: "summary"` is the default, `detail: "complete"` only when
the dossier must travel inline. A summary or inspection page has its
own evidence id; use `normalized_result.parent_evidence_id` to page.
A truncated preview is never canonical JSON and is never parsed as
such. Retained references (`retained-evidence`) may be passed inline
or by id, independently per source, preserving source identity,
coverage, partial facts, and unknowns. On `resource_constraint`
(`transport`), page the reported same-session reference instead of
repeating the producer.

**Where it lives in rea.** Skill § Work summary-first;
`dist/domain/evidenceCompletionLedger.js`; `inspect_analysis_view`,
`get_evidence_bundle` (filters: operation, target SHA-256,
analysis-profile digest, canonical procedure address).

**Falsifying test (Phase 3, not yet written).** A native
`analyze_function` returns a summary + `parent_evidence_id`; paging
that id returns the complete dossier; the summary alone does not
parse as the complete record; repeating the same call returns the
retained id instead of re-running the provider. **Status: HELD**
(MORPH v2 scored 0.2740) — the shape is adopted here, the proof is
Phase 3's test.

**Native home.** Phase 3: retained-reference store in the MCP
server session (memory, bounded — rea's `investigationStatisticsSchema`
says `persistence: "memory"`); shard recall already pages by token
budget (`recall_layered`, `token_budget=1200` in `mcp.py`) — the
native paging reuses that discipline, it does not reinvent it.

### I11 — Tool taxonomy + MCP contract (structural shape, incidental count)

**Statement.** Tools are named `<verb>_<object>` in snake_case, grouped
into families, and advertised progressively via `tools/list` — the
catalog IS the contract; no static count is published. The MCP server
speaks protocol `2025-11-25` over stdio; `mcp doctor` validates
inventory (expected == observed, no missing/unexpected/duplicates),
prompts (6), server identity (package version + catalog digest), and
request flow (`binary_session`). A catalog digest pins the exact tool
set: changing the set changes the digest. Prompts: `investigate_feature`,
`compare_application_versions`, `verify_reconstruction`, `trace_crash`,
`audit_residual_unknowns`, `prepare_bounded_process_capture`.

**Where it lives in rea.** `dist/mcp-catalog.json` (version 1:
`tools` 274, `toolFamilies` 274, `prompts`, `compactOutputSchemas`);
`dist/mcpDoctor.js`; `dist/server/*ToolBindings.ts` (source).

**Measured (live 2026-12-11).** 274 tools in 19 families:
native 45, direct 42, application 35, artifact 32, adb 24,
session 24, enhanced 15, browser 12, frida 9, managed 7, android 6,
electron 6, jeb 4, uefi 3, firmware 2, pcap 2, flutter 2, apktool 2,
javascript-runtime 2. Verbs are dominated by `inspect_*` (91) and
`list_*` (21); the rest span analyze/compare/trace/capture/decode/
decompile/build/audit. The v4 figure (118 tools / 10 families) is
stale and must not be repeated.

**Falsifying test.** `test_i9_live_mcp_doctor_inventory_is_274`
(doctor healthy, 274/274, digest `982808a2…`, version 7.0.0).
**Structural vs incidental:** the naming grammar, family grouping,
progressive `tools/list`, and the doctor's expected==observed check
are structural. The count 274 and the 19 family sizes are incidental
— a native rebuild starts from a smaller tool set and its own catalog
digest; what must hold is that the digest pins the set and the doctor
validates it.

**Native home.** Phase 3: native MCP tools in `mcp.py` following the
existing ~84-tool server; a native `mcp-catalog.json` + doctor that
validates the native set the same way.

### I12 — Reconstruction vs oracle (structural as a discipline, held as a claim)

**Statement.** A rebuild is not done when it looks right. State the
oracle and the case set it was checked against, and keep an
obligation ledger of what is still unproven. (Rea's own bar: DX-Ball
rebuilt C checked against 3,205 original cases; DownUnderCTF flag
checker turned into equations and confirmed with the original
program.) Until such a check runs, present any reconstruction as
unproven, not verified.

**Where it lives in rea.** `dist/domain/reconstructionVerification.js`,
`reconstructionObligationLedger*.js`, `reconstructionCoverage*.js`;
skill §8; prompt `verify_reconstruction`.

**Falsifying test (Phase 4).** A native reconstruction ships with an
oracle + case set + obligation ledger; the ledger's open items are
counted in the report, not silently dropped. **Status: HELD** (MORPH
v2 scored 0.3702) — adopted as discipline, unproven as a native
capability until a real subject is rebuilt and checked.

**Native home.** Phase 4: `rea_verify.py` harness — oracle + cases +
obligation ledger, reusing `nougen_morph` scoring (MorphScore
threshold 0.50) as the acceptance bar.

---

## 2. What nougenshards already has vs what is missing

### Already native (reuse, do not rebuild)

| Capability | Where | Rea invariant it serves |
|---|---|---|
| Evidence classes (measured / verified / reported / inferred / assumed) with a refusing `require()` — no silent default | `src/nougen_shards/evidence.py` | I2 (confidence), I8 step 5 |
| Append-oriented evidence ledger over explicit SQLite, SHA-256 sources, provenance enum | `src/nougen_shards/evidence_ledger.py` | I3 (sealed history) |
| Hash-chained append-only JSONL ledger (prev_hash → entry_hash, verify) | `src/nougen_shards/loop_contract.py` | I3 (sealing), I4 (revision chain) |
| Append-only history discipline (corrections are new rows, never edits) | `claim_state.py`, `consolidate.py`, `canonical_facts.py` | I3, I4 |
| MCP server, ~84 tools, MockFastMCP fallback, tool gates, token budgets (`recall_layered`, `token_budget=1200`) | `src/nougen_shards/mcp.py` | I10 (paging), I11 (surface) |
| Read-only inspection pattern (`analyze_file_sandboxed`, `execute_sandboxed_code`, `brain_scan`) | `src/nougen_shards/mcp.py` | I8 step 3 (passive default) |
| Morph engine: MorphScore = (U×G×V×C×R) − I, threshold 0.50, evidence ceilings, arbitration | `src/nougen_morph/engine.py` | I12 (acceptance bar) |
| Ghidra workflow layer (setup checks, P0 limits, evidence capture, safe boundaries) | `skills/ghidra/SKILL.md` | I6 (provider), I8 |
| Tenant scoping + owner-only labels; tenancy regression tests | `tenant_policy.py`, `tests/test_multitenancy.py`, `tests/test_mcp_oauth.py` | I5 (gate), I8 step 3 |
| Keymaker-first credential rule; ask-first tools (`shards_forget`, `vault_put`, `dav1d_exec`, `cf_deploy_worker`) | `AGENTS.md`, `LLM_README.md` §5 | I5, I9 |

### Missing (this rebuild fills it)

| Gap | Phase |
|---|---|
| Canonical digest + `ev_` / `unk_` stable ids (proven byte-identical for `ev_`) | 0 — DONE (`rea_native.py`) |
| Strict evidence-record / bundle validation | 0 — DONE |
| Residual-unknown revision-chain enforcement | 0 — DONE |
| Authorized-subject gate as code (not just skill prose) | 0 — DONE |
| Provider registry with stable rejection codes + `provider_unavailable` | 0 — DONE |
| ELF hardening parser matching rea row-for-row | 0 — DONE |
| PE / Mach-O hardening rows (same row shape) | 1 |
| Artifact inventory parsers (ZIP/APK/ASAR/PyInstaller) | 1 |
| Disassembly provider interface + objdump fallback + Ghidra bridge | 2 |
| Native MCP rea tools + catalog + doctor | 3 |
| Summary-first retained-reference paging in the native server | 3 |
| Native REA skill in-repo (`skills/rea/SKILL.md`) + loop enforcement | 4 |
| Reconstruction-vs-oracle harness + obligation ledger | 4 |
| `unk_` byte-compatibility vs live rea (needs a live MCP investigation) | 1 (verification) |

### Deliberately NOT rebuilt

- The ngs C engine (`nougenai/nougenshards-ngs`, no local clone): it is
  a hash-chained fact store, not a disassembler. A C port of rea's
  parsers is a performance decision for later, not a Phase 0–4
  requirement. Python first; measure before porting.
- Browser/Electron/CDP observation, .NET, firmware, Android/Jadx:
  mapped in Phase 2 as providers with `not_configured` until a lane
  provisions them — the registry makes their absence explicit instead
  of pretending they exist.
- The 274-tool surface: native starts from the ~15 verbs that matter
  (open/close_binary, inspect_artifact, inspect_binary_hardening,
  analyze_function, get/export/import_evidence_bundle, list_unknowns,
  reset_investigation, binary_session, doctor) and grows by demand,
  not by copying the catalog.

---

## 3. Native module map

```
src/nougen_shards/
  rea_native.py            # Phase 0 DONE: I1-I9 as code (digest, evidence,
                           #   bundle, unknowns, gate, providers, ELF
                           #   hardening, loop constants, budgets)
  rea_elf.py               # Phase 1: ELF parsing extracted from rea_native
                           #   (headers, sections, dynamic, notes, DWARF)
  rea_pe.py                # Phase 1: PE hardening rows (GuardFlags is a
                           #   linker claim, not a check — rea limitation)
  rea_macho.py             # Phase 1: Mach-O rows (CodeDirectory presence,
                           #   not validity; hardened runtime NOT read here)
  rea_inventory.py         # Phase 1: archive/package inventory (ZIP/APK/
                           #   ASAR/PyInstaller) with member digests
  rea_providers.py         # Phase 2: provider interface + registry wiring;
                           #   objdump provider, Ghidra bridge (JDK-gated),
                           #   rizin/cutter optional
  rea_mcp_tools.py         # Phase 3: MCP tool functions registered on
                           #   mcp.py; gate-first, session-scoped retained
                           #   references, catalog + doctor
  rea_verify.py            # Phase 4: oracle + case set + obligation ledger
skills/
  rea/SKILL.md             # Phase 4: in-repo canonical skill (replaces the
                           #   custom-skills copy as the source of truth);
                           #   references skills/ghidra/SKILL.md, does not
                           #   duplicate it
tests/
  test_rea_invariants.py  # Phase 0 DONE: 26 tests, all passing
  test_rea_pe_macho.py    # Phase 1: PE/Mach-O rows vs rea fixtures
  test_rea_providers.py   # Phase 2: provider selection + objdump fallback
  test_rea_mcp.py         # Phase 3: MCP tools, catalog digest, doctor
  test_rea_verify.py      # Phase 4: oracle harness + obligation ledger
```

**Design rules for the map.** One owner per invariant (I1/I2 live in
`rea_native`, not re-implemented per format). Providers never leak
into verb surfaces: a tool contract names the verb (`analyze_function`),
never the backend (`ghidra`). Execution tools are owner-only under
tenant policy; inspection tools are tenant-safe. Every new module
imports `rea_native` for digests/ids/gate — no second canonicalizer.

---

## 4. Phased build (each phase fails before, passes after)

### Phase 0 — Invariants as tests (DONE 2026-12-11)

**Built:** `src/nougen_shards/rea_native.py` + `tests/test_rea_invariants.py`.
**Acceptance (all passing, 26/26):**
- native `ev_` reproduces rea's ids byte-for-byte on 3 records;
  /bin/true hardening id reproduces across runs (`ev_61305980…`);
- native ELF hardening matches rea row-for-row (state + confidence)
  on owned ELF, stripped rebuild, /bin/true; stripped flag flips;
  missing stack-protector symbol is `unknown`, never `disabled`;
- live `mcp doctor` inventory is 274/274 with the catalog digest;
  live `analyze` reports `provider_unavailable`;
- gate, provider, unknown-chain, bundle, loop-order, budget tests.
**How it ran:** repo `.venv` has no pytest; tests ran under a
throwaway py3.11 venv (`/tmp/rea-test-venv311`) with
`PYTHONPATH=src:<repo .venv site-packages>`. Recommend adding pytest
to the repo's dev dependencies so `PYTHONPATH=src pytest` works
directly. **Caught during the build:** DT_FLAGS_1 is tag 0x6FFFFFFB
(not 30); CET property type is 0xc0000002; `caller_input_path` is a
required record field (excluded from the id). All three are now
covered by tests, not just notes.

### Phase 1 — Static + hardening, native (next)

**Build:** extract `rea_elf.py` from `rea_native`; add `rea_pe.py`,
`rea_macho.py`, `rea_inventory.py`. Verify `unk_` byte-compatibility
against a live rea MCP investigation (`list_unknowns` on a known
question) — the one open cross-check from Phase 0.
**Acceptance tests (`test_rea_pe_macho.py`, fail before):**
- PE hardening rows match rea's PE fixture row-for-row (states +
  confidences), including GuardFlags-as-claim;
- Mach-O rows match rea's fixture; CodeDirectory presence reported,
  validity NOT claimed;
- archive inventory lists members with digests and matches rea's
  `inspect_artifact` inventory on the same ZIP/APK;
- `unk_` id from the native module equals the id rea assigns to the
  same question/domain/scope in a live investigation.
**Needs:** rea fixtures for PE/Mach-O/archive (generate by running
the installed rea on owned subjects; no new installs).

### Phase 2 — Provider interface (after Phase 1)

**Build:** `rea_providers.py` — the registry from Phase 0 wired to
real backends: `objdump` provider (present on the box, read-only
disassembly), Ghidra bridge (headless; **needs owner approval for the
JDK install** — the Ghidra path is blocked at the JDK, not just the
install dir), rizin/cutter as optional. Unprovisioned providers stay
`not_configured` with the stable code, never a silent fallback.
**Acceptance tests (`test_rea_providers.py`, fail before):**
- `auto` selects objdump when Ghidra is `not_configured`, and Ghidra
  when provisioned — selection is deterministic and recorded in the
  evidence record's `provider` field;
- a disassembly from the native objdump provider and from rea's
  `inspect_with_objdump` agree on the same function bytes;
- an unprovisioned provider returns `provider_unavailable` with the
  stable code and the investigation continues on supported work.
**Needs:** The owner's call on JDK/Ghidra. Without it, Phase 2 ships with
objdump only and the Ghidra provider as a tested `not_configured` stub.

### Phase 3 — MCP surface (after Phase 2)

**Build:** `rea_mcp_tools.py` on `mcp.py`: `open_binary`,
`close_binary`, `inspect_artifact`, `inspect_binary_hardening`,
`analyze_function`, `get_evidence_bundle`, `export_evidence_bundle`,
`import_evidence_bundle`, `list_unknowns`, `reset_investigation`,
`binary_session`, `rea_doctor`. Gate-first: no analysis tool runs
before a gate record exists in the session. Session-scoped retained
references with bounded memory; native `mcp-catalog.json` + doctor
validating expected == observed. Tenant policy: inspection tools
tenant-safe, execution/capture tools owner-only.
**Acceptance tests (`test_rea_mcp.py`, fail before):**
- `tools/list` returns the native catalog; doctor is healthy and the
  catalog digest changes when a tool is added;
- summary-first: `analyze_function` returns a summary +
  `parent_evidence_id`; paging the id returns the complete dossier;
  the summary alone does not parse as the complete record;
- gate-first: an analysis call with no gate record is refused with a
  named constraint; a refused call is not retried silently;
- an exported native bundle imports into rea's
  `inspect-evidence-bundle` and validates (interoperability proof).
**Needs:** nothing new installed; MCP server conventions from `mcp.py`.

### Phase 4 — Skill + reconstruction proof (after Phase 3)

**Build:** `skills/rea/SKILL.md` in-repo (canonical; the
custom-skills copy becomes a pointer), loop enforcement in the
server, and `rea_verify.py` — oracle + case set + obligation
ledger, scored by `nougen_morph` (threshold 0.50).
**Acceptance tests (`test_rea_verify.py`, fail before):**
- a native reconstruction of the owned ELF subject reproduces the
  oracle's outputs on the stated case set (the §8 subject: constants
  6/12/1, output 7) and the obligation ledger lists the open items
  with counts;
- the skill's loop is enforced end-to-end on a fresh investigation:
  gate → route → passive → summary → split → ledger → bundle, with
  the bundle as the close-out artifact.
**Needs:** a real (still owned) subject larger than the toy ELF for
the reconstruction proof — the toy proves the harness, not scale.

---

## 5. Branch / PR path (uncommitted work — do not push from here)

- Branch: `resolve-uv-lock` (current checkout).
- New files, uncommitted: `src/nougen_shards/rea_native.py`,
  `tests/test_rea_invariants.py`. This design doc:
  `designs/rea-native-rebuild.md` (also uncommitted).
- Per repo rules (AGENTS.md Rule 0.10 + tenancy): changes go through
  a branch + PR, never the default branch, never `git add -A`, and
  merge only after the tenancy tests pass:
  `PYTHONPATH=src pytest tests/test_multitenancy.py tests/test_mcp_oauth.py`.
- Suggested next step for the parent: open a branch
  `nou/rea-native-rebuild` from here, commit Phase 0 (module + tests
  + this doc), run the tenancy gate, and open the PR. Phases 1–4 land
  as separate PRs behind their acceptance tests.
- **Do not** present the Drive digestion doc's surfaces
  (`custom-skills/rea/SKILL.md`, `rea_gates.py` 17/17, rea 7.1.0 pin)
  as live: none exist on this VM; the live skill is
  `custom-skills/rea-reverse-engineering/SKILL.md`, the live version
  is 7.0.0, and there is no gates file. That contradiction is
  recorded in `rea-MORPH-v2.md` §8b and in the run bundle
  `rea-proof/rea-run-evidence-bundle.json` (unk-1/unk-2).

---

## Appendix — evidence for the table

- rea source read: `dist/domain/{canonicalDigest,evidence,evidenceBundle,
  residualUnknown,evidenceFormat,digests,investigationLifecycle,
  providerSelection,providerOperationHealth}.js`;
  `dist/native/hardening/ElfHardening.js` (row semantics);
  `dist/mcp-catalog.json` (274 tools, 19 families, 6 prompts);
  `skills/reverse-engineer-anything/SKILL.md` v63 (loop, routing,
  summary-first, budgets); `DISCLAIMER.md` (gate).
- Live runs: `rea mcp doctor --json` (healthy, 274/274, digest
  `982808a2…`); `rea inspect-binary-hardening` on /bin/true, owned
  ELF, stripped rebuild; `rea analyze` → exit 1 `provider_unavailable`.
- Native proof: `tests/test_rea_invariants.py` — 26 passed
  (2026-12-11, py3.11 throwaway venv; repo `.venv` lacks pytest).
- Nougenshards seams read: `src/nougen_shards/{evidence,
  evidence_ledger,loop_contract,claim_state,mcp}.py`;
  `src/nougen_morph/engine.py`; `skills/ghidra/SKILL.md`;
  `tenant_policy.py`; `AGENTS.md` Rules 0.10/0.12; `LLM_README.md`.
