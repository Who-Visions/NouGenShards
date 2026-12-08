"""The `nougen config` store: one JSON file of user options.

Contract (the invariant this satisfies):
  - one JSON file holds every option;
  - a key that is absent means "use the documented default" (``get`` never invents a value);
  - writes are atomic (temp file + replace), so a crash never leaves half a file;
  - a corrupt file is reported, never overwritten.

Location, env first (Rule 0.2, nothing hardcoded):
  NOUGEN_CONFIG_FILE   explicit path, wins
  otherwise            <active home>/config.json  (NOUGEN_ROOT, falling back to ~/.nougen)

Secrets do not belong here. A key that looks like a credential is refused: put it in the
keymaker (`nougen auth`), where it is encrypted, instead of a plaintext JSON file.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SECRET_RE = re.compile(r"(secret|password|passwd|passphrase|bearer|credential|(api|private|access|auth|signing|encryption)[_.-]?key)", re.IGNORECASE)
# "token" is a credential only as a whole word (github_token, accessToken, token).
# max_tokens, token_budget and tokenizer are ordinary model options, not secrets.
_COUNT_WORDS = frozenset({"budget", "limit", "count", "max", "min", "num", "total", "window", "context"})
MISSING = object()


class ConfigError(Exception):
    """A user-facing problem with the config file or a key."""


def config_path() -> Path:
    explicit = os.environ.get("NOUGEN_CONFIG_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    from . import core  # imported late so the module stays cheap to import and easy to test
    return Path(core.active_home()) / "config.json"


def _looks_secret(key: str) -> bool:
    if _SECRET_RE.search(key):
        return True
    words = re.split(r"[_.\-]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower())
    return "token" in words and not _COUNT_WORDS.intersection(words)


def validate_key(key: str) -> str:
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ConfigError(f"invalid key {key!r}: use letters, digits, '_', '.', '-' (max 128, must start alphanumeric)")
    if _looks_secret(key):
        raise ConfigError(f"{key!r} looks like a credential; store it in the keymaker (`nougen auth`), not in a plaintext config file")
    return key


def parse_value(text: str) -> Any:
    """`true`, `3`, `1.5`, `null`, `["a"]` and `"x"` parse as JSON; anything else stays a plain string."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def load(path: Optional[Path] = None) -> Dict[str, Any]:
    """The whole file as a dict. A missing file is an empty config; a corrupt one raises ConfigError."""
    path = Path(path) if path else config_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON ({exc}); fix or remove it, nothing was changed") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a JSON object, found {type(data).__name__}; nothing was changed")
    return data


def _write(data: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get(key: str, default: Any = MISSING, path: Optional[Path] = None) -> Any:
    """The stored value, else `default`; with no default a missing key raises KeyError."""
    data = load(path)
    if key in data:
        return data[key]
    if default is MISSING:
        raise KeyError(key)
    return default


def set_value(key: str, value: Any, path: Optional[Path] = None) -> Path:
    validate_key(key)
    path = Path(path) if path else config_path()
    data = load(path)          # raises on a corrupt file before anything is written
    data[key] = value
    _write(data, path)
    return path


def unset(key: str, path: Optional[Path] = None) -> bool:
    """Remove a key; True if it was present. Removing an absent key is not an error."""
    path = Path(path) if path else config_path()
    data = load(path)
    if key not in data:
        return False
    del data[key]
    _write(data, path)
    return True


def items(path: Optional[Path] = None) -> Dict[str, Any]:
    return dict(sorted(load(path).items()))
