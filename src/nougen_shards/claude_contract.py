"""Managed Claude Code operator contract and runtime lane inventory."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

BEGIN = "<!-- BEGIN NOUGEN CONTRACT -->"
END = "<!-- END NOUGEN CONTRACT -->"
CONTRACT = """# NouGen operator contract

- Read the open relay and latest handoff before taking ownership. Recall relevant shards before acting; distinguish recorded facts from inference.
- Execute scoped work, verify it locally, and capture durable decisions and results in Shards afterward. Create a relay handoff only when ownership transfers.
- Fan out by default: give whole independent tasks to Codex or Antigravity when installed; route drafts to available free NVIDIA NIM, OpenRouter, Ollama, or Hugging Face lanes through repository tools. Keep the task owner and verify worker results.
- Ask a lane that did not write the code to review it. Run local tests and gates before a PR. Never merge your own work or bypass review.
- Claude coaches, coordinates, and answers briefly. Discover tools, credentials, paths, and machines at runtime. Never expose secret values or silently use a paid lane.
"""


def contract_path() -> Path:
    return Path(os.environ.get("NOUGEN_CLAUDE_MD_PATH") or Path.home() / ".claude" / "CLAUDE.md")


def block() -> str:
    return f"{BEGIN}\n{CONTRACT.rstrip()}\n{END}"


def state(path: Path | None = None) -> str:
    path = path or contract_path()
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing"
    except (OSError, UnicodeError):
        return "unreadable"
    if BEGIN not in content or END not in content:
        return "missing"
    return "present" if block() in content else "stale"


def update(uninstall: bool = False, dry_run: bool = False, path: Path | None = None) -> dict:
    path = path or contract_path()
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    start, end = old.find(BEGIN), old.find(END)
    if (start < 0) != (end < 0) or (start >= 0 and end < start):
        raise ValueError(f"Malformed NouGen contract markers in {path}")
    if start >= 0:
        after = end + len(END)
        # Consume only the newline belonging to the managed block.
        if old[after:after + 1] == "\n":
            after += 1
        base = old[:start] + old[after:]
        new = base if uninstall else old[:start] + block() + old[end + len(END):]
    else:
        base = old
        new = base if uninstall else base + ("" if not base or base.endswith("\n") else "\n") + block() + "\n"
    changed = new != old
    if changed and not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new, encoding="utf-8")
    return {"path": str(path), "changed": changed, "state": "missing" if uninstall else "present"}


def available_lanes() -> list[str]:
    from . import keymaker
    keys = set(keymaker.list_providers())
    lanes = []
    for binary, name, command in (("codex", "Codex", "codex exec '<task>'"),
                                  ("agy", "Antigravity", "agy -p '<task>'"),
                                  ("ollama", "Ollama", "ollama run <installed-model> '<draft>'")):
        if shutil.which(binary):
            lanes.append(f"{name}: {command}")
    for key, name, command in (("NVIDIA_API_KEY", "NVIDIA NIM", "python3 -c \"from nougen_shards.nvidia_nim import NvidiaNimClient; print(NvidiaNimClient().chat(None, [{'role':'user','content':'<draft>'}]))\""),
                               ("OPENROUTER_API_KEY", "OpenRouter", "nougen router chat '<draft>'"),
                               ("HF_TOKEN", "Hugging Face", "nougen chat '<draft>' --provider huggingface")):
        if key in keys:
            lanes.append(f"{name}: {command}")
    return lanes
