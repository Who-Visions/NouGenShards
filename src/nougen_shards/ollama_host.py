"""Canonical ollama client-URL resolution.

Rule 0.2 (Dynamic State Doctrine): ``OLLAMA_HOST`` is the *server's* bind address,
not a client target. On a box configured to listen on every interface it reads
``0.0.0.0`` -- schemeless, portless, and not connectable. Handing it straight to an
HTTP client raises ``URLError: <urlopen error [WinError 10049] The requested address
is not valid in its context>`` on Windows (``Cannot assign requested address`` on
Linux), which reads exactly like "ollama is down" and sends you debugging the daemon.

Confirmed twice on the Stadium: flagged 2026-08-05, reproduced by the dream lane
2026-08-06. Every caller in this package resolves through :func:`resolve_ollama_url`
so the fix lives in one place instead of being re-derived per script.

Resolution order (env -> sanitize -> logged fallback):

1. ``NOUGEN_OLLAMA_URL`` / ``NOUGEN_OLLAMA_HOST`` -- explicit client override, wins.
2. ``OLLAMA_HOST`` -- inherited from the daemon's config; sanitized, never trusted raw.
3. ``DEFAULT_CLIENT_URL`` -- logged fallback, never the source of truth.

Cloud lanes are the opposite case: ``OLLAMA_HOST=https://ollama.com`` is a genuine
client URL and passes through untouched (scheme preserved, no port forced).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

#: Wildcard/listen addresses that are valid to bind but not to dial.
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*", ""})

DEFAULT_CLIENT_HOST = "127.0.0.1"
DEFAULT_OLLAMA_PORT = 11434
#: Ports this box has actually served on. Fallback ranking only -- the live port
#: wins, discovered by probe. 11436 was the live port on 2026-08-07 while the
#: 11434 constant answered nothing; that is exactly why this is a list, not a value.
DEFAULT_CANDIDATE_PORTS = (11434, 11436)
#: Schemes that carry their own implicit port -- don't append one.
_IMPLICIT_PORT_SCHEMES = frozenset({"https"})

_ENV_KEYS = ("NOUGEN_OLLAMA_URL", "NOUGEN_OLLAMA_HOST", "OLLAMA_HOST")

#: Default window (seconds) during which a URL that failed a probe is not
#: re-dialed. Blade, Dec 5 2026: the recall path re-dialed a dead port on every
#: call (2.0s per dial, 498 warnings in the node log) because nothing
#: remembered the failure. Tens of seconds: long enough to stop the repeat
#: dials, short enough that a daemon that comes back is found promptly -- and
#: below the 45s default ``NOUGEN_OLLAMA_START_WAIT`` so a just-ignited daemon
#: is still detected inside the wait loop (see :func:`ensure_ollama_url`).
DEFAULT_FAILED_PROBE_TTL_S = 30.0

#: Monotonic timestamps of the last failed probe per URL. A failure is never
#: cached forever -- entries only suppress a re-dial while inside the TTL.
_FAILED_PROBES: dict[str, float] = {}
_FAILED_PROBES_LOCK = threading.Lock()


def failed_probe_ttl() -> float:
    """Seconds a failed probe suppresses re-dialing: env -> logged default."""
    raw = os.environ.get("NOUGEN_OLLAMA_FAILED_PROBE_TTL")
    if raw is None or not str(raw).strip():
        return DEFAULT_FAILED_PROBE_TTL_S
    try:
        ttl = float(str(raw).strip())
    except ValueError:
        logger.warning("ignoring non-numeric NOUGEN_OLLAMA_FAILED_PROBE_TTL %r; "
                       "using default %ss", raw, DEFAULT_FAILED_PROBE_TTL_S)
        return DEFAULT_FAILED_PROBE_TTL_S
    if ttl < 0:
        logger.warning("ignoring negative NOUGEN_OLLAMA_FAILED_PROBE_TTL %r; "
                       "using default %ss", raw, DEFAULT_FAILED_PROBE_TTL_S)
        return DEFAULT_FAILED_PROBE_TTL_S
    return ttl


def _recently_failed(url: str) -> bool:
    """True if ``url`` failed a probe inside the current failure window."""
    ttl = failed_probe_ttl()
    if ttl <= 0:
        return False
    with _FAILED_PROBES_LOCK:
        failed_at = _FAILED_PROBES.get(url)
    if failed_at is None:
        return False
    if time.monotonic() - failed_at < ttl:
        return True
    with _FAILED_PROBES_LOCK:
        _FAILED_PROBES.pop(url, None)
    return False


def _remember_failed_probe(url: str) -> None:
    with _FAILED_PROBES_LOCK:
        _FAILED_PROBES[url] = time.monotonic()


def _forget_failed_probe(url: str) -> None:
    with _FAILED_PROBES_LOCK:
        _FAILED_PROBES.pop(url, None)


def forget_failed_probes() -> None:
    """Clear all remembered probe failures (e.g. after igniting a cold daemon)."""
    with _FAILED_PROBES_LOCK:
        _FAILED_PROBES.clear()


def default_port() -> int:
    """Client port, env-resolvable with a logged constant fallback."""
    raw = os.environ.get("NOUGEN_OLLAMA_PORT") or os.environ.get("OLLAMA_PORT")
    if raw:
        try:
            return int(str(raw).strip())
        except ValueError:
            logger.warning("ignoring non-numeric ollama port %r", raw)
    return DEFAULT_OLLAMA_PORT


def candidate_ports() -> tuple[int, ...]:
    """Ports to probe when the env gives no usable one. ``NOUGEN_OLLAMA_PORTS=11434,11436``."""
    raw = os.environ.get("NOUGEN_OLLAMA_PORTS")
    if raw:
        ports = []
        for chunk in str(raw).replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                ports.append(int(chunk))
            except ValueError:
                logger.warning("ignoring non-numeric candidate ollama port %r", chunk)
        if ports:
            return tuple(dict.fromkeys(ports))
    # Env-declared port leads the probe order; constants are the logged tail.
    return tuple(dict.fromkeys((default_port(),) + DEFAULT_CANDIDATE_PORTS))


def default_client_url() -> str:
    return f"http://{DEFAULT_CLIENT_HOST}:{default_port()}"


def sanitize_ollama_url(raw: str | None, *, port: int | None = None) -> str:
    """Turn any ``OLLAMA_HOST``-shaped value into a dialable client URL.

    Handles the cases that actually occur: bare ``0.0.0.0``, ``:11434``,
    ``localhost``, ``http://host`` with no port, IPv6 wildcards, and full
    ``https://`` cloud URLs (returned unchanged apart from trailing-slash trim).
    """
    port = port or default_port()
    text = (raw or "").strip().rstrip("/")
    if not text:
        return f"http://{DEFAULT_CLIENT_HOST}:{port}"

    # ":11434" is a bind shorthand meaning "all interfaces, this port".
    if text.startswith(":") and text[1:].isdigit():
        return f"http://{DEFAULT_CLIENT_HOST}:{int(text[1:])}"

    if "://" not in text:
        text = "http://" + text

    # Bare wildcard tokens ("::", "[::]", "0.0.0.0", "*") are not parseable as
    # netlocs -- urlsplit raises on "http://::" -- so resolve them before parsing.
    scheme, _, remainder = text.partition("://")
    if remainder in WILDCARD_HOSTS:
        return f"{scheme}://{DEFAULT_CLIENT_HOST}:{port}"

    try:
        parts = urlsplit(text)
        hostname = parts.hostname  # lowercased, IPv6 brackets stripped
    except ValueError:
        logger.warning("unparseable ollama host %r; falling back to loopback", raw)
        return f"http://{DEFAULT_CLIENT_HOST}:{port}"
    if hostname is None or hostname in WILDCARD_HOSTS:
        hostname = DEFAULT_CLIENT_HOST

    # Re-bracket IPv6 literals so netloc stays parseable.
    if ":" in hostname:
        hostname = f"[{hostname}]"

    try:
        explicit_port = parts.port
    except ValueError:
        explicit_port = None
    if explicit_port is None and parts.scheme not in _IMPLICIT_PORT_SCHEMES:
        explicit_port = port

    netloc = hostname if explicit_port is None else f"{hostname}:{explicit_port}"
    if parts.username:
        credentials = parts.username
        if parts.password:
            credentials += f":{parts.password}"
        netloc = f"{credentials}@{netloc}"

    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", "")).rstrip("/")


def resolve_ollama_url(*, env: dict | None = None, log: bool = True) -> str:
    """Resolve the ollama client base URL: env -> sanitize -> logged fallback."""
    source_env = os.environ if env is None else env
    for key in _ENV_KEYS:
        raw = source_env.get(key)
        if raw and str(raw).strip():
            resolved = sanitize_ollama_url(str(raw))
            if log and resolved != str(raw).strip().rstrip("/"):
                logger.info("normalized %s %r -> %r (bind address is not dialable)",
                            key, raw, resolved)
            return resolved
    fallback = default_client_url()
    if log:
        logger.info("no ollama host in env; falling back to %s", fallback)
    return fallback


def api(path: str, *, base: str | None = None) -> str:
    """Join an API path onto the resolved base, e.g. ``api("/api/tags")``."""
    return f"{base or resolve_ollama_url()}/{path.lstrip('/')}"


def probe_url(url: str, *, timeout: float | None = None) -> bool:
    """True if an ollama daemon answers ``/api/tags`` at ``url``.

    A sanitized URL is still only a *claim* that something is listening (Rule 0.2).
    ``WinError 10061``/``ConnectionRefused`` means the daemon is cold -- a different
    failure from the ``10049`` bind-address trap this module was written for.
    """
    timeout = timeout if timeout is not None else float(
        os.environ.get("NOUGEN_OLLAMA_PROBE_TIMEOUT", "4"))
    if _recently_failed(url):
        # Blade Dec 5 2026: a dead URL was re-dialed on every recall (2.0s per
        # dial). A failure inside the window is still a failure -- skip the dial.
        logger.debug("ollama probe skipped at %s: failed recently", url)
        return False
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/tags", timeout=timeout) as r:
            ok = 200 <= getattr(r, "status", 200) < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.debug("ollama probe failed at %s: %s", url, exc)
        _remember_failed_probe(url)
        return False
    if ok:
        # A live answer clears the failure memory so the next failure is a
        # fresh observation, not a stale entry.
        _forget_failed_probe(url)
    else:
        _remember_failed_probe(url)
    return ok


def _published_url_path() -> str:
    """Where the launcher publishes the live URL: ``NOUGEN_OLLAMA_URL_FILE``, else ``~/.nougen/state/ollama_url``.

    The default matters: only the node launcher exports the variable, so every
    other process (CLI, hooks, scripts) otherwise never looks at the file and
    dials a stale port when Windows moves the daemon.
    """
    path = os.environ.get("NOUGEN_OLLAMA_URL_FILE", "").strip()
    return path or os.path.join(os.path.expanduser("~"), ".nougen", "state", "ollama_url")


def _published_url() -> str | None:
    """URL a launcher published to :func:`_published_url_path`, if any."""
    path = _published_url_path()
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    return sanitize_ollama_url(raw) if raw else None


def live_url(url: str, *, timeout: float | None = None) -> str:
    """``url`` if a daemon answers there, else the discovered live URL, else ``url``.

    An explicit port in ``OLLAMA_HOST`` is a claim, not proof: the Windows
    excluded-port ranges move on reboot and the daemon moves with them. Callers
    that trust the port keep dialing a dead socket, so verify first and fall back
    to discovery. When nothing answers, return ``url`` unchanged so the caller
    still produces its own honest connection error.
    """
    if probe_url(url, timeout=timeout):
        return url
    found = discover_ollama_url(timeout=timeout)
    if found:
        logger.warning("ollama did not answer at %s; using live daemon at %s", url, found)
        return found
    return url


def discover_ollama_url(*, timeout: float | None = None) -> str | None:
    """Return the first ollama base URL that actually answers, else ``None``.

    Order: the env-resolved URL, then each candidate port on the loopback host.
    Discovery beats the constant -- a portless env value must not pin a caller to
    a dead default port.
    """
    seen: list[str] = []
    resolved = resolve_ollama_url(log=False)
    published = _published_url()
    for url in [resolved] + ([published] if published else []) + [
            f"http://{DEFAULT_CLIENT_HOST}:{p}" for p in candidate_ports()]:
        if url in seen:
            continue
        seen.append(url)
        if probe_url(url, timeout=timeout):
            if url != resolved:
                logger.info("ollama answered at %s (env resolved to %s)", url, resolved)
            return url
    logger.info("no ollama daemon answered on any of %s", seen)
    return None


def autostart_enabled() -> bool:
    """Whether a cold daemon may be ignited. ``NOUGEN_OLLAMA_AUTOSTART=0`` disables."""
    raw = os.environ.get("NOUGEN_OLLAMA_AUTOSTART")
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def discrete_gpu_env(base: dict | None = None) -> dict:
    """Environment for ``ollama serve`` that prefers a discrete NVIDIA GPU.

    On hybrid machines (AMD integrated + NVIDIA discrete) Ollama can select the
    integrated GPU through ROCm. Its "VRAM" is carved from system RAM, so models
    land in RAM and the pagefile while the discrete card sits idle. When
    ``nvidia-smi`` is on PATH, hide AMD devices from ROCm. A machine with no
    NVIDIA card is left untouched, and an explicit HIP_VISIBLE_DEVICES wins.
    """
    env = dict(os.environ if base is None else base)
    if "HIP_VISIBLE_DEVICES" not in env and shutil.which("nvidia-smi", path=env.get("PATH")):
        env["HIP_VISIBLE_DEVICES"] = "-1"
    return env


def ensure_ollama_url(*, autostart: bool | None = None,
                      wait_s: float | None = None) -> str | None:
    """Discover a live ollama, igniting a cold daemon once if allowed.

    The daemon is started with :func:`discrete_gpu_env`, so on hybrid-graphics
    machines models load into the discrete card's VRAM, not shared system RAM.

    There is no ollama autostart on this box, so an unattended lane firing at 3 AM
    meets a cold daemon and loses its whole fleet step unless it starts one itself
    (dream lane, 2026-08-07). Returns the live base URL, or ``None`` if the lane is
    genuinely unavailable -- callers degrade, they do not pretend.
    """
    url = discover_ollama_url()
    if url:
        return url
    if not (autostart_enabled() if autostart is None else autostart):
        logger.info("ollama cold and autostart disabled; lane unavailable")
        return None

    binary = os.environ.get("NOUGEN_OLLAMA_BIN", "ollama")
    try:
        subprocess.Popen([binary, "serve"], env=discrete_gpu_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    except (OSError, ValueError) as exc:
        logger.warning("could not start %s serve: %s", binary, exc)
        return None

    deadline = time.monotonic() + (wait_s if wait_s is not None else float(
        os.environ.get("NOUGEN_OLLAMA_START_WAIT", "45")))
    while time.monotonic() < deadline:
        time.sleep(1.5)
        # Every poll in this loop is a deliberate re-dial of a daemon we just
        # spawned: a miss on one poll (still booting) must not mask it for a
        # whole TTL on the next, so drop the failure memory before each poll.
        forget_failed_probes()
        url = discover_ollama_url()
        if url:
            logger.info("ignited cold ollama daemon; live at %s", url)
            return url
    logger.warning("started %s serve but nothing answered before timeout", binary)
    return None


__all__ = [
    "WILDCARD_HOSTS",
    "DEFAULT_CANDIDATE_PORTS",
    "DEFAULT_CLIENT_HOST",
    "DEFAULT_OLLAMA_PORT",
    "api",
    "autostart_enabled",
    "candidate_ports",
    "default_client_url",
    "default_port",
    "discover_ollama_url",
    "ensure_ollama_url",
    "failed_probe_ttl",
    "forget_failed_probes",
    "probe_url",
    "resolve_ollama_url",
    "sanitize_ollama_url",
]
