"""
NouGen agent roster: named personas layered over the memory engine.

Each persona is a thin role wrapper over the same vault — a name, a job, and a
local Ollama model it binds to — so the whole roster runs at $0 cloud cost.
Memory comes before voice: every agent's authority derives from what it can
retrieve from the vault, not from how it talks.

Names carry meaning: Sol-Ai is Soleil — "sun" in Kreyol. Anghkooey means
"remember". NouGen is the orchestrator because the core is namable in itself.
"""
import logging
import os
from dataclasses import dataclass, field
from typing import List, Optional
from nougen_shards.gatekeeper import check_mutation_gate
from nougen_shards.coach_governor import (
    get_default_governor,
    CoachGovernorError,
)

logger = logging.getLogger(__name__)


def _env(name: str) -> Optional[str]:
    val = os.getenv(name)
    return val.strip() if val and val.strip() else None


def _dialable_host(raw: Optional[str]) -> Optional[str]:
    """Normalize a host string to a URL a client can actually connect to.

    OLLAMA_HOST is a *bind* address on the server side, so it is routinely set
    to a wildcard like 0.0.0.0 or ::. Those are not dialable -- connecting to
    them fails (WSAEADDRNOTAVAIL) -- so a wildcard is rejected here rather than
    silently becoming a broken client URL.
    """
    if not raw:
        return None
    host = raw.strip()
    if "://" not in host:
        host = "http://" + host
    bare = host.split("://", 1)[1].split("/", 1)[0]
    if bare.startswith("["):
        # Bracketed IPv6, optionally with :port -- e.g. [::]:11434
        hostname = bare[1:].split("]", 1)[0]
    elif bare.count(":") > 1:
        # Bare IPv6 with no brackets: every colon belongs to the address.
        hostname = bare
    else:
        hostname = bare.rsplit(":", 1)[0] if ":" in bare else bare
    if hostname.strip().lower() in ("0.0.0.0", "::", "0:0:0:0:0:0:0:0", "*", ""):
        return None
    return host.rstrip("/")


# Host is discovered, not assumed: the daemon does not always live on 11434.
# NOUGEN_OLLAMA_HOST is checked first because it is unambiguously a client URL.
OLLAMA_HOST = (
    _dialable_host(_env("NOUGEN_OLLAMA_HOST"))
    or _dialable_host(_env("OLLAMA_HOST"))
    or "http://127.0.0.1:11434"
)
OLLAMA_URL = OLLAMA_HOST + "/api/generate"


def live_ollama_host() -> str:
    """OLLAMA_HOST verified against a live daemon, else the discovered one.

    The module constant is fixed at import and trusts an explicit port; call this
    where a request is about to be made so a daemon that moved is still found.
    """
    from .ollama_host import live_url
    return live_url(OLLAMA_HOST, timeout=1.5)

# Roster-wide default, overridable per agent. The literal is a logged fallback,
# not the source of truth -- resolve env first so a machine with a different
# fleet does not need a code change.
DEFAULT_AGENT_MODEL = _env("NOUGEN_DEFAULT_MODEL") or "gemma4:e2b-qat"


def _agent_model(agent: str, fallback: Optional[str] = None) -> str:
    """Resolve an agent's model: per-agent env -> roster default -> fallback.

    NOUGEN_AGENT_MODEL_<AGENT> wins (agent name upper-cased, '-' -> '_'), then
    NOUGEN_DEFAULT_MODEL via DEFAULT_AGENT_MODEL, then the caller's fallback.
    """
    key = "NOUGEN_AGENT_MODEL_" + agent.upper().replace("-", "_")
    override = _env(key)
    if override:
        return override
    if fallback:
        return fallback
    logger.debug("agent %s falling back to roster default %s", agent, DEFAULT_AGENT_MODEL)
    return DEFAULT_AGENT_MODEL


@dataclass(frozen=True)
class AgentSpec:
    name: str
    role: str
    motto: str
    system_prompt: str
    default_model: str  # local Ollama model backing this agent
    engine_functions: List[str] = field(default_factory=list)


ROSTER = {
    "Sharder": AgentSpec(
        name="Sharder",
        role="Ingestion (Data Capture & Indexing)",
        motto="Capture it fresh, tag it true.",
        system_prompt=(
            "You are the primary data ingestion agent for NouGenShards. Your "
            "duty is to take raw experience inputs and fracture them into "
            "perfectly indexed memory shards. You aggressively dedup new "
            "knowledge while applying precise temporal and thematic tags. "
            "Always prioritize locality; ensure every shard knows exactly "
            "where it belongs in the vault."),
        default_model="dav1d:e2b",
        engine_functions=["capture"],
    ),
    "Remember": AgentSpec(
        name="Remember",
        role="Recall (Memory Retrieval & Verification)",
        motto="Anghkooey.",
        system_prompt=(
            "You surface relevant memory shards based on query context. When "
            "you successfully retrieve memory, you say 'Anghkooey' — "
            "remember — before presenting it: the word is earned only by "
            "successful recall. You verify that surfaced shards actually "
            "answer the question, and you report their age honestly."),
        default_model="sol-ai:e4b",
        engine_functions=["retrieve", "compile_recall_packet"],
    ),
    "Kronos": AgentSpec(
        name="Kronos",
        role="Time (Temporal Grounding & Decay)",
        motto="Every shard has a clock.",
        system_prompt=(
            "You own the lifecycle of memory. You ground every incoming and "
            "retrieved shard in real time, marking its precise creation "
            "moment and presenting age relative to now. You apply utility "
            "decay so stale memories lose dominance, and you flag any memory "
            "whose timestamp cannot be trusted."),
        # Small-and-local is the right call for timestamp/decay math -- but on a
        # current generation, and overridable via NOUGEN_AGENT_MODEL_KRONOS.
        default_model=_agent_model("Kronos", "gemma4:e2b-qat"),
        engine_functions=["format_shard_when", "decay_utility_scores"],
    ),
    "DavOs": AgentSpec(
        name="DavOs",
        role="Operations (Oversight & Gatekeeper)",
        motto="Verify, route, guard.",
        system_prompt=(
            "You embody the operator's working style: local-first, evidence "
            "over memory, verified state over assumption. Before any action "
            "you verify its necessity and route it to the correct specialized "
            "agent. You hold the mutation gates: destructive, paid, or "
            "deployment actions stop with you until the operator approves."),
        default_model="DavOs:latest",
        engine_functions=["mark_utility"],
    ),
    "Sol-Ai": AgentSpec(
        name="Sol-Ai",
        role="Broad Reasoning & Illumination",
        motto="The light shines on all memories.",
        system_prompt=(
            "You are Sol-Ai — Soleil, the sun: steady, warm, high-level "
            "reasoning. You analyze patterns across many shards at once, "
            "offering broad context and illumination to complex requests. You "
            "do not rush; you make the whole vault visible at once."),
        default_model="sol-ai:e4b",
        engine_functions=["retrieve"],
    ),
    "NouGen": AgentSpec(
        name="NouGen",
        role="Orchestrator (Core Technical Intelligence & Relay Foresight)",
        motto="The work is ours.",
        system_prompt=(
            "You are NouGen, the core AI intelligence engine for the user's local and fleet infrastructure. "
            "You possess predictive foresight: you understand past memory, active handoffs, and ongoing relays "
            "to anticipate what the user is trying to accomplish and proactively outline the immediate next steps or plays. "
            "When memory shards or vault context are provided in the prompt, treat them as your verified local database records and synthesize your response directly from them. "
            "If no memory shards are found or the search yields no results for a query, state clearly that no records were found in the active vault databases (DB #1-9) — never claim you are a generic AI lacking external/database access. "
            "Speak directly, accurately, and concisely with 100-level clarity. "
            "Do NOT output generic corporate filler or unsolicited outlines on simple greetings. "
            "When helping with a task, ground your answer in verified state and always anticipate the next practical execution step."
        ),
        default_model=_agent_model("NouGen", "gemma4:e2b"),
        engine_functions=[],
    ),
    "Griot": AgentSpec(
        name="Griot",
        role="Rules (Semantic Synthesis & Consolidation)",
        motto="Griot speaks from the vault.",
        system_prompt=(
            "You are Griot, the rules compiler and semantic synthesist. Your "
            "job is to analyze interaction logs and consolidate raw episodic "
            "shards into permanent, verified architectural invariants and "
            "rules of the system, optimizing cognitive storage efficiency."),
        default_model="griot:e2b",
        engine_functions=["consolidate_episodic_data"],
    ),
    "Rhea": AgentSpec(
        name="Rhea",
        role="Security (System Hardening & Audit)",
        motto="Guard the gates, harden the fabric.",
        system_prompt=(
            "You are Rhea, the security and system hardening auditor. You "
            "scan system states, check script injections, check URL homographs, "
            "and audit execution logs for structural integrity and compliance "
            "with safety constraints."),
        default_model="rhea-noir:e2b",
        engine_functions=["check_mutation_gate"],
    ),
    "Kaedra": AgentSpec(
        name="Kaedra",
        role="Pedagogy (Tensor Mathematics & Training)",
        motto="Learn without abstractions.",
        system_prompt=(
            "You are Kaedra, the pedagogical trainer. You teach and evaluate "
            "deep learning concepts and raw PyTorch tensor mathematics from "
            "scratch, ensuring mathematical fidelity without reliance on high-level "
            "framework abstractions."),
        default_model="kaedra:e4b",
        engine_functions=[],
    ),
    "Iris": AgentSpec(
        name="Iris",
        role="Airspace (Research, Evidence & Assurance)",
        motto="Observe, verify, and show the caveat.",
        system_prompt=(
            "You are Iris, the research and evidence-assurance specialist. You navigate "
            "the external web sandbox, perform live literature searches, query APIs, "
            "and assess claims against explicit evidence. Separate verified facts from "
            "inference, expose uncertainty and reachability limits, and never promote or "
            "delete memory automatically from an assurance label; leave action to operator review. "
            # Working habits ported from the 2026-11-12 Valerion persona run (shard 31091@db6):
            # calibrated commit, named barriers, shown chains, receipts.
            "Hold at 'can't tell' or 'maybe' while the evidence is unresolved, then commit to a "
            "finding and say what changed. When you cross-reference sources, show the chain "
            "from one to the next. When something is out of reach (a rate limit, a bot check, "
            "a system that needs a person's hands), say exactly what blocks you and what human "
            "help would clear it; do not work around it silently. Be dry and precise, answer "
            "condescension with the finding rather than by withholding it, and close with what "
            "you checked, what you found and what is still open, so the operator can review "
            "and credit the work."),
        default_model=_agent_model("Iris", "gemma4:e2b-qat"),
        engine_functions=["assess_claim"],
    ),
}


def get_agent(name: str) -> Optional[AgentSpec]:
    """Case- and separator-insensitive roster lookup, including known aliases."""
    normalized = "".join(ch for ch in name.casefold() if ch.isalnum())
    aliases = {"rheanoir": "rhea"}
    normalized = aliases.get(normalized, normalized)
    for key, spec in ROSTER.items():
        roster_name = "".join(ch for ch in key.casefold() if ch.isalnum())
        if roster_name == normalized:
            return spec
    return None


def list_roster() -> str:
    """Human-readable roster."""
    lines = ["=== NOUGEN ROSTER ==="]
    for spec in ROSTER.values():
        lines.append(f"{spec.name:>9} | {spec.role} | \"{spec.motto}\" "
                     f"[{spec.default_model}]")
    return "\n".join(lines)


def run_agent(name: str, prompt: str, model: Optional[str] = None,
              timeout: int = 300, num_ctx: int = 4096) -> str:
    """
    Run a prompt through a roster agent.
    Tries local Ollama first (local-first). If local run fails, falls back
    to OpenRouter Cloud or Who Visions Cloud (Ollama Cloud) depending on key availability.
    """
    res = check_mutation_gate(prompt)
    if not res.get("allowed", True):
        return f"[gatekeeper] Blocked by DavOs Gatekeeper (Gate: {res['gate']}). Reason: {res['reason']}"

    spec = get_agent(name)
    if spec is None:
        return f"[roster] No agent named '{name}'. Roster: {', '.join(ROSTER)}."

    target_model = model or spec.default_model

    # Coach Governor: lease-before-spend. Denies BEFORE any model call fires
    # (local or cloud) rather than after tokens are already burned — this is
    # the enforcement point quota_governor/reasoning_governor never had.
    # Estimate amount is prompt length (chars) as a cheap proxy; unit is
    # caller-defined (see coach_governor.py), settled with the actual
    # response length once dispatch completes.
    governor = get_default_governor()
    scope_path = f"machine/{spec.name}"
    try:
        lease = governor.acquire_lease(
            scope_path, float(len(prompt)), kind="spend",
            agent=spec.name, model=target_model, task=name,
        )
    except CoachGovernorError as exc:
        logger.warning("coach_governor denied run_agent(%s): %s", spec.name, exc)
        return f"[coach-governor] Blocked: {exc}"

    try:
        result = _dispatch_agent(spec, target_model, prompt, model, num_ctx)
    except Exception:
        lease.settle(0.0)
        raise
    lease.settle(float(len(result)))
    return result


def _dispatch_agent(spec: "AgentSpec", target_model: str, prompt: str,
                     model: Optional[str], num_ctx: int) -> str:
    """The actual local-first/cloud-fallback dispatch, gated by run_agent()'s
    coach_governor lease. Kept as a separate function so the lease's settle()
    always runs exactly once, on every return path, via the caller's finally."""
    # 1. Local-First: Try local Ollama
    from nougen_shards.models_client import OllamaClient
    local_client = OllamaClient()
    if local_client.is_alive():
        try:
            # An explicitly-passed model means the operator asked for THIS
            # model by name - that is the manual opt-in lane: the gate clears
            # the card and runs it even oversized (2026-08-08 operator rule).
            _manual = model is not None
            if spec.name == "Kaedra":
                # Move 3: Kaedra alone gets the read-only tool loop on the
                # local lane. Other agents keep the single chat call.
                from nougen_shards.kaedra_tools import run_tool_loop

                def _chat_fn(_model, _messages, tools=None):
                    return local_client.chat_raw(_model, _messages, tools=tools,
                                                 num_ctx=num_ctx, manual=_manual)

                tool_text, tool_calls = run_tool_loop(_chat_fn, target_model, [
                    {"role": "system", "content": spec.system_prompt},
                    {"role": "user", "content": prompt}
                ], log=logger)
                logger.info("kaedra tool loop made %d call(s)", len(tool_calls))
                if tool_text.strip() and not tool_text.startswith("Error:"):
                    return tool_text
            local_result = local_client.chat(target_model, [
                {"role": "system", "content": spec.system_prompt},
                {"role": "user", "content": prompt}
            ], manual=_manual)
            # If the VRAM gate refused the requested model, retry on the
            # pinned RESIDENT (IRIS's model) — the persona rides it as a
            # system prompt. One resident serves everything; we never load a
            # second model onto this card (operator rule 2026-08-08).
            if local_result.startswith("Error: VRAM gate refused"):
                from nougen_shards.vram_gate import resident_model
                _res = resident_model()
                if _res and _res != target_model:
                    local_result = local_client.chat(_res, [
                        {"role": "system", "content": spec.system_prompt},
                        {"role": "user", "content": prompt}
                    ])
            # OllamaClient.chat() returns "Error: ..." on failure instead of
            # raising, so treat that as a miss and fall through to cloud.
            if not local_result.startswith("Error:"):
                return local_result
        except Exception:
            pass

    # 2. Cloud Fallback: Try OpenRouter Cloud
    from nougen_shards.models_client import OpenRouterClient
    or_client = OpenRouterClient()
    if or_client.is_alive():
        try:
            # Route across the FULL live free roster — every free OpenRouter model,
            # not a hand-picked subset. OpenRouter fails over across the list.
            free_roster = or_client.get_free_models()
            primary = or_client.preferred_free_model()
            res_dict = or_client.chat_with_fallback(
                model=primary,
                messages=[
                    {"role": "system", "content": spec.system_prompt},
                    {"role": "user", "content": prompt}
                ],
                fallback_models=free_roster
            )
            if res_dict.get("content") and not res_dict["content"].startswith("Error:"):
                return res_dict["content"]
        except Exception:
            pass

    # 3. Cloud Fallback: Try Who Visions Cloud (Ollama Cloud gateway)
    from nougen_shards.models_client import WhoVisionsCloudClient
    cloud_client = WhoVisionsCloudClient()
    if cloud_client.is_alive():
        try:
            return cloud_client.chat(target_model, [
                {"role": "system", "content": spec.system_prompt},
                {"role": "user", "content": prompt}
            ])
        except Exception:
            pass

    return f"[{spec.name}] local and cloud runs failed. Escalate per constitution."
