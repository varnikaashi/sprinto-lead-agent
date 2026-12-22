"""Decides fit / not fit / check yourself from verified evidence. Plain code, no AI."""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import EvidenceMap

FIT, NOT_FIT, CHECK, MORE = "fit", "not_fit", "check", "need_more"


@dataclass
class Decision:
    outcome: str
    reason_key: str = ""
    score: int = 0
    signals: list = field(default_factory=list)     # present signal keys, in Evidence Map order
    disqualifiers: list = field(default_factory=list)


def round_key(text: str | None) -> str | None:
    """'Series B' / 'series_b' / 'B' -> 'series_b'."""
    if not text:
        return None
    t = text.strip().lower().replace("-", " ").replace("_", " ")
    if t.startswith("series "):
        t = t[7:]
    t = t.strip()
    if t in ("seed", "pre seed", "angel"):
        return "seed"
    return f"series_{t[0]}" if t[:1].isalpha() and len(t) <= 2 else None


def qualify(em: EvidenceMap, found: dict, funding_round: str | None = None, can_fetch_more: bool = False,
            thin: bool = False) -> Decision:
    """Rubric 1 (stage + B2B gate), the disqualifiers, then Rubric 2 (six signals, 100 points):
    70+ fit, 40-69 flag for review, under 40 drop. Fields are checked in code, never by asking the model."""
    d = Decision(outcome=MORE)
    def has(k):
        return bool(found.get(k, {}).get("present"))
    allowed = em.stage1["funding_rounds_allowed"]
    rk = round_key(funding_round)
    fund_sig = em.decision.get("funding_signal")
    d.signals = [k for k in em.signals if has(k) or (k == fund_sig and rk in allowed)]
    # a disqualifier is ignored when one of its "unless" signals is present (e.g. consumer_only + b2b_software)
    d.disqualifiers = [k for k, r in em.disqualifiers.items() if has(k) and not any(has(u) for u in r.unless)]
    d.score = min(100, sum(em.signals[k].weight for k in d.signals))

    if d.disqualifiers:                       # short-circuit: one answer ends the assessment
        d.outcome, d.reason_key = NOT_FIT, d.disqualifiers[0]
        return d
    if rk and rk not in allowed:
        d.outcome, d.reason_key = NOT_FIT, ("too_large" if rk > "series_c" else "wrong_stage")
        return d
    gate_ok = all(k in d.signals for k, r in em.signals.items() if r.gate)
    if gate_ok and d.score >= int(em.decision["fit_score"]):
        d.outcome = FIT
        return d
    if can_fetch_more:                         # not enough yet: the loop fetches the next most useful page
        d.outcome = MORE
        return d
    if thin:
        d.outcome, d.reason_key = CHECK, "thin_site"
    elif not gate_ok:
        d.outcome, d.reason_key = CHECK, "not_enough_proof"
    elif d.score >= int(em.decision["review_score"]):
        d.outcome, d.reason_key = CHECK, "review_band"
    else:
        d.outcome, d.reason_key = NOT_FIT, "low_score"
    return d


def why(em: EvidenceMap, d: Decision) -> str:
    """One short plain-English sentence for the dashboard."""
    if d.outcome == FIT:
        parts = [em.signals[k].plain for k in d.signals]
        return ("It " + ", ".join(parts) + "." if parts else "Good fit.") + f" Score {d.score}/100."
    text = em.plain(d.reason_key) if d.reason_key else ""
    if d.reason_key in ("review_band", "low_score"):
        text += f" Score {d.score}/100."
    return text
