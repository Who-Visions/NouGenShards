"""Where the fleet's local services listen.

Each machine can move a port (Windows reserves port blocks at boot, and other
apps collide with common numbers), so code asks here instead of writing the
number in. Environment first, then the documented fallback.
"""
from __future__ import annotations

import os
from typing import Optional

MSG_FALLBACK = 8766
MESH_FALLBACK = 8765


def _first(*keys: str) -> Optional[int]:
    for key in keys:
        raw = os.environ.get(key, "").strip()
        if raw.isascii() and raw.isdigit() and 0 < int(raw) < 65536:
            return int(raw)
    return None


def _node_key(node: str) -> str:
    return "NOUGEN_NODE_{}_PORT".format(node.upper().replace("-", "_"))


def _this_node() -> str:
    from .nougenmsg import get_current_node  # pylint: disable=import-outside-toplevel
    return get_current_node()


def configured_msg_port() -> Optional[int]:
    """This machine's set NouGenMsg port, or None.

    The listener and its local clients both ask here, so one setting moves both.
    """
    return (_first("NOUGEN_AGY_MSG_PORT")
            or _first(_node_key(_this_node()), "NOUGEN_MSG_PORT"))


def msg_port() -> int:
    """This machine's NouGenMsg listener."""
    return configured_msg_port() or MSG_FALLBACK


def peer_msg_port(node: str) -> int:
    """Another machine's listener.

    NOUGEN_MSG_PORT is the port every machine shares, so it counts here too. What only
    moves this machine (NOUGEN_AGY_MSG_PORT, its own NOUGEN_NODE_<NODE>_PORT) does not.
    """
    return _first(_node_key(node), "NOUGEN_MSG_PORT") or MSG_FALLBACK


def mesh_port() -> int:
    """This machine's mesh service."""
    return _first("NOUGEN_MESH_PORT") or MESH_FALLBACK
