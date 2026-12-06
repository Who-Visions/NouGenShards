"""Identity loading for the Mirror and Vanity loops.

An identity is the standard an agent is held to (S* in D_t = S* - M_t). It is
resolved hierarchically and at run time, never from a list in code:

    fleet default (_fleet.json) < roles named in "extends" < the agent's own file

Files are discovered in search order: the package's own ``identity/`` folder,
then every folder in ``NOUGEN_IDENTITY_DIR`` (os.pathsep separated), then
``~/.nougen/identity``. A later folder overrides an earlier one file by file,
so an operator can set a standard on a node without touching the repo.

Identities are read-only to the loops. The resolved identity carries a content
hash; the self model records it, and the gate refuses any candidate that was
proposed under one hash and evaluated under another.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

FLEET = "_fleet"
PACKAGE_DIR = Path(__file__).resolve().parent / "identity"


def search_dirs() -> list[Path]:
    dirs = [PACKAGE_DIR]
    raw = os.environ.get("NOUGEN_IDENTITY_DIR", "")
    dirs += [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    dirs.append(Path.home() / ".nougen" / "identity")
    seen: list[Path] = []
    for d in dirs:
        if d not in seen:
            seen.append(d)
    return seen


def _index() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for d in search_dirs():
        if d.is_dir():
            for f in sorted(d.glob("*.json")):
                found[f.stem] = f
    return found


def known_agents() -> list[str]:
    return sorted(name for name in _index() if name != FLEET)


def _merge(base: dict, over: Mapping) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def canonical_hash(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Identity:
    agent: str
    data: Mapping[str, Any]
    sources: tuple[str, ...] = field(default=())

    @property
    def hash(self) -> str:
        return canonical_hash(self.data)

    def standard(self, dim: str) -> float | None:
        v = self.data.get("standards", {}).get(dim)
        return float(v) if v is not None else None

    def weight(self, dim: str) -> float:
        return float(self.data.get("weights", {}).get(dim, 1.0))

    def tolerance(self, name: str) -> float:
        return float(self.data.get("tolerances", {}).get(name, 0.0))

    @property
    def presentation(self) -> Mapping[str, Any]:
        return self.data.get("presentation", {})

    @property
    def cadence(self) -> Mapping[str, Any]:
        return self.data.get("cadence", {})


def load(agent: str, *, overrides: Mapping[str, Any] | None = None) -> Identity:
    """Resolve an agent's identity. An agent with no file gets the fleet default."""
    index = _index()
    sources: list[str] = []
    visiting: list[str] = []

    def resolve(name: str) -> dict:
        if name in visiting:
            raise ValueError(f"identity extends cycle: {' -> '.join(visiting + [name])}")
        path = index.get(name)
        if path is None:
            return {}
        visiting.append(name)
        raw = json.loads(path.read_text(encoding="utf-8"))
        merged: dict = {}
        for parent in raw.get("extends", []):
            merged = _merge(merged, resolve(parent))
        visiting.pop()
        sources.append(str(path))
        return _merge(merged, {k: v for k, v in raw.items() if k not in ("extends", "about", "agent")})

    data = resolve(FLEET) if agent != FLEET else {}
    data = _merge(data, resolve(agent))
    if overrides:
        data = _merge(data, overrides)
    return Identity(agent=agent, data=data, sources=tuple(sources))
