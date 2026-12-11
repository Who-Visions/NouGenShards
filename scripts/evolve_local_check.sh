#!/usr/bin/env bash
# Local check for the gated evolve loop. Run from the NouGenShards repo root on a fleet box.
# 1) unit tests, 2) rules backend on the newest 300 real bus legs in an isolated vault,
# 3) two cycles on the local free lane (Ollama) against the real vault.
set -euo pipefail
RELAY="${NOUGEN_RELAY_DIR:-$HOME/NouGenRelay}"
WORK="$(mktemp -d)"
export PYTHONPATH=src
python -m pytest -q tests/test_evolve_loop.py tests/test_evolution_security.py tests/test_dream_evolution_bridge.py
python - "$RELAY" "$WORK/tasks.jsonl" <<'PY'
import json, re, sys
from pathlib import Path
legs = sorted((Path(sys.argv[1]) / ".handoffs").glob("2026*.md"))[-300:]
with open(sys.argv[2], "w") as fh:
    for p in legs:
        body = "\n".join(l for l in p.read_text(errors="replace").splitlines()
                         if not l.startswith("# Relay Leg") and not re.match(r"^- \*\*[A-Za-z ]+\*\*:", l)).strip()
        if len(body) >= 80:
            fh.write(json.dumps({"input": body[:2000], "source": f"leg:{p.stem}"}) + "\n")
PY
# Isolated vault: proves promotion, rejection, budget and write-back without touching the real one.
NOUGEN_VAULT_DIR="$WORK/vault" NOUGEN_HOME="$WORK/vault" \
  python -m nougen_shards.cli evolve loop --skill fleet-message --tasks "$WORK/tasks.jsonl" --cycles 15
# Real vault, local free lane, capped: the ouroboros reading and writing Shards, Dream, Destiny.
python -m nougen_shards.cli evolve loop --skill fleet-message --tasks "$WORK/tasks.jsonl" \
  --backend ollama --cycles 2 --max-model-calls 1000   # NOUGEN_EVOLVE_MODEL / NOUGEN_EVOLVE_TIMEOUT override
python -m nougen_shards.cli evolve status --skill fleet-message --json
