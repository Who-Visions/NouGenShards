"""Mirror and Vanity loops: a calibrated, persistent self model for NouGen agents.

    SHZRDS   what have I experienced?        (shards, experiential memory)
    Mirror   what am I actually capable of?  (mirror.py, truth and calibration)
    Vanity   what standard should I embody?  (vanity.py, identity and presentation)
    RSI      how can I become better?        (gap.py candidates, gate.py Morph Gate)
    Destiny  where am I supposed to go?      (destiny.py, long-term objectives)

D_t = S* - M_t: the gap between the identity's standard and the Mirror's
verified state is the improvement target. The Mirror has authority over
Vanity, and neither can rewrite its criteria, suppress evidence or falsify a
record (self_model.py is append-only and hash-chained; gate.py refuses
candidates that touch the evaluator or the identity).

These are architectural definitions for this fleet, not a claim of consciousness.
"""
from .identity import Identity, load as load_identity
from .self_model import SelfModel, TamperedLedger
from .gate import MorphGate, Verdict
from . import cadence, gap, mirror, vanity

__all__ = [
    "Identity", "load_identity", "SelfModel", "TamperedLedger", "MorphGate", "Verdict",
    "cadence", "gap", "mirror", "vanity",
]
