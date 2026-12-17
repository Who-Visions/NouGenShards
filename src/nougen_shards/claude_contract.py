"""Deterministic managed instructions for installed agent hosts."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil

BEGIN = "<!-- BEGIN NOUGEN CONTRACT"
END = "<!-- END NOUGEN CONTRACT -->"
CONTRACT = """# NouGen operator contract

- Read open relay, latest handoff, and relevant recall before taking ownership.
- Execute scoped work and verify locally. Preserve unrelated work and never expose secrets.
- Every dispatched lane job runs through `nougen lane run --task <name> -- <command...>` so its dispatcher receives one completion wake.
- Use `nougen lane done --task <name> --status ok|fail --pr <url> --summary <one-line>` for jobs managed outside the wrapper.
- Explicit message targets route directly. Untargeted messages use local routing; broadcast requires `--broadcast`.
- Ask an independent lane to review code. Run the local gate before pushing. Never merge your own work.
- Claude coaches, coordinates, and answers briefly.
"""

def _home():
    return Path(os.environ.get("HOME", str(Path.home())))

def contract_path():
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR") or _home() / ".claude")
    return Path(os.environ.get("NOUGEN_CLAUDE_MD_PATH") or profile / "CLAUDE.md")

def host_paths():
    home = _home()
    candidates = {
        "claude": ("claude", contract_path()),
        "codex": ("codex", Path(os.environ.get("CODEX_HOME", home / ".codex")) / "AGENTS.md"),
        "gemini": ("gemini", home / ".gemini" / "GEMINI.md"),
    }
    return {name: path for name, (binary, path) in candidates.items()
            if shutil.which(binary) or path.parent.exists() or (name == "gemini" and shutil.which("agy"))}

def hook_contract_paths(settings_path: Path) -> dict[str, Path]:
    """Select the Claude contract even before the hook profile exists."""
    paths = host_paths()
    paths["claude"] = (contract_path() if os.environ.get("NOUGEN_CLAUDE_MD_PATH")
                       else settings_path.with_name("CLAUDE.md"))
    return paths


def machine_id():
    raw = os.environ.get("NOUGEN_NODE_ID") or os.environ.get("NOUGEN_MACHINE_ID")
    if not raw:
        for p in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
            if p.exists():
                raw = p.read_text().strip()
                break
    raw = raw or platform.node()
    return hashlib.sha256(raw.encode()).hexdigest()[:12]

def available_lanes():
    from . import keymaker
    keys = set(keymaker.list_providers())
    lanes = []
    for binary, name, command in (("codex", "Codex", "codex exec '<task>'"),
                                  ("agy", "Antigravity", "agy -p '<task>'"),
                                  ("ollama", "Ollama", "ollama run <installed-model> '<draft>'")):
        if shutil.which(binary):
            lanes.append(f"{name}: {command}")
    for key_names, name, command in ((("NVIDIA_API_KEY",), "NVIDIA NIM", "python3 -c \"from nougen_shards.nvidia_nim import NvidiaNimClient; print(NvidiaNimClient().chat(None, [{'role':'user','content':'<draft>'}]))\""),
                                     (("OPENROUTER_API_KEY",), "OpenRouter", "nougen router chat '<draft>'"),
                                     (("HF_TOKEN", "HUGGINGFACE_API_KEY", "HUGGINGFACE_TOKEN"), "Hugging Face", "nougen chat '<draft>' --provider huggingface")):
        if any(k in keys for k in key_names):
            lanes.append(f"{name}: {command}")
    return sorted(lanes)

def block(host="claude", portable=False):
    identity = "discover at runtime" if portable else f"{machine_id()} ({platform.system()}, {platform.machine()}, {Path(os.environ.get('SHELL', '/bin/sh')).name})"
    content = CONTRACT + f"\nHost: {host}\nMachine: {identity}\n"
    lanes = ["discover at runtime"] if portable else available_lanes()
    content += "Available lanes:\n" + "\n".join(f"- {lane}" for lane in lanes) + "\n"
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    return f"{BEGIN} sha256={digest} -->\n{content}{END}"

_BLOCK = re.compile(r"<!-- BEGIN NOUGEN CONTRACT(?: sha256=[0-9a-f]+)? -->\n.*?<!-- END NOUGEN CONTRACT -->\n?", re.S)


def _validated_blocks(content, path):
    matches = list(_BLOCK.finditer(content))
    # Each match consumes at least one of each marker. Extra markers mean
    # a nested or unmatched boundary, so no replacement is safe.
    if content.count(BEGIN) != len(matches) or content.count(END) != len(matches):
        raise ValueError(f"Malformed NouGen contract markers in {path}")
    return matches


def state(path=None, host="claude", portable=False):
    path = path or contract_path()
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing"
    except (OSError, UnicodeError):
        return "unreadable"
    try:
        if not _validated_blocks(content, path):
            return "missing"
    except ValueError:
        return "malformed"
    try:
        expected = block(host, portable)
    except Exception:  # Optional machine and provider discovery can fail.
        return "unavailable"
    return "present" if expected in content else "stale"

def update(uninstall=False, dry_run=False, path=None, host="claude", portable=False):
    path = path or contract_path()
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    matches = _validated_blocks(old, path)
    base = _BLOCK.sub("", old)
    if uninstall:
        new = base
    elif matches:
        match = matches[0]
        new = old[:match.start()] + block(host, portable) + "\n" + _BLOCK.sub("", old[match.end():])
    else:
        new = base + ("" if not base or base.endswith("\n") else "\n") + block(host, portable) + "\n"
    if new != old and not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new, encoding="utf-8")
    return {"path": str(path), "changed": new != old, "state": "missing" if uninstall else "present"}

def update_all(uninstall=False, dry_run=False):
    result = {name: update(uninstall, dry_run, path, name) for name, path in host_paths().items()}
    for name, filename in (("codex", "AGENTS.md"), ("gemini", "GEMINI.md"), ("claude", "CLAUDE.md")):
        path = Path.cwd() / filename
        if path.exists() or not uninstall:
            result[f"repo-{name}"] = update(uninstall, dry_run, path, name, portable=True)
    return result
