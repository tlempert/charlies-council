#!/usr/bin/env python3
"""Re-mark a council ledger with fresh owner EPS and price, and decide in code
whether the old verdict holds, is revised, or needs a full council rerun.

    update_ledger.py decide DIR

Reads DIR/old_ledger.json, inputs.json (owner_eps_new, price_new, cost_of_equity, risk_free,
unexplained_share, flags, pregate_fails), move.json (total, residual) and
crosscheck.json (rung, outcome, owner_eps). Writes DIR/decision.json and prints
`OUTCOME: <outcome>`. The model gathers facts; every threshold lives here.
"""
import copy
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from build_corpus_index import _fmt_money  # noqa: E402

HOLDS_BAND = 0.05           # new ceiling within 5% of the old one
HURDLE_GAP = 0.005          # cost of equity moved 50 bp off the ledger's hurdle
EPS_MOVE = 0.30             # owner EPS moved more than 30%
RESIDUAL_MOVE = 0.15        # price move left unexplained by the model...
UNEXPLAINED_SHARE = 0.5     # ...when more than half of it is unexplained
CROSSCHECK_EPS_GAP = 0.05   # independent owner EPS differs by more than 5%
PRICE_CHECK = 0.10          # price_new more than 10% off the ledger price moved by move.json's total

ZONE_KEYS = ("floor", "ceiling", "central_value")


def remark(ledger, owner_eps_new, price_new):
    new = copy.deepcopy(ledger)
    old_eps = ledger.get("owner_eps")
    if old_eps and old_eps > 0 and owner_eps_new > 0:
        ratio = owner_eps_new / old_eps
        _scale(new, ratio)
        for zone in (new.get("zones") or {}).values():
            _scale(zone, ratio)
    new.pop("required_growth", None)   # reflects the old price
    new["owner_eps"] = owner_eps_new
    new["price"] = price_new
    return new


def _scale(d, ratio):
    for k in ZONE_KEYS:
        if isinstance(d.get(k), (int, float)):
            d[k] = round(d[k] * ratio, 2)


def geometry_verdict(old_verdict, price, ceiling, cap_pct, old_position=None):
    """(verdict, position_pct, escalation_reason) from where the price sits against the ceiling.

    Geometry only moves a verdict between BUY, WAIT and HOLD. PASS, SELL and TOO
    UNCERTAIN keep their word; STRONG BUY keeps it only while the price is in the zone."""
    if old_verdict in ("PASS", "SELL", "TOO UNCERTAIN"):
        return old_verdict, old_position, None
    if old_verdict == "STRONG BUY":
        reason = None if price <= ceiling else "price is above the ceiling of a STRONG BUY; only a full council re-rates it"
        return old_verdict, old_position, reason
    if old_verdict not in ("BUY", "WAIT", "HOLD"):
        return old_verdict, old_position, f"unrecognised verdict {old_verdict!r}"
    if price > ceiling:
        return ("HOLD", old_position, None) if old_verdict == "HOLD" else ("WAIT", 0, None)
    if old_verdict == "BUY":
        return "BUY", old_position, None
    if cap_pct is None:
        return old_verdict, old_position, "price is inside the zone but the ledger has no sizing cap to size a BUY"
    return "BUY", cap_pct, None


def _hurdle(ledger):
    return ledger.get("hurdle_high") or ledger.get("hurdle_low") or ledger.get("discount_rate")


def _rate_escalation(old, facts):
    """Rates moved past what scaling the ledger can absorb. The risk-free rate is the
    like-for-like comparison; a fresh base cost of equity is only a floor-check against
    the council's hurdle, which sits deliberately above base."""
    fresh_rf, old_rf = facts.get("risk_free"), old.get("risk_free")
    if fresh_rf is not None and old_rf is not None:
        if round(abs(fresh_rf - old_rf), 6) > HURDLE_GAP:
            return [f"risk-free rate moved from {old_rf:.2%} to {fresh_rf:.2%}"]
        return []
    coe, hurdle = facts.get("cost_of_equity"), _hurdle(old)
    if coe is not None and hurdle is not None and round(coe - hurdle, 6) > HURDLE_GAP:
        return [f"cost of equity {coe:.2%} is more than {HURDLE_GAP:.1%} above the ledger hurdle {hurdle:.2%}"]
    return []


def _price_escalation(old, new, facts):
    """price_new is typed by the model; the ledger price moved by the measured total
    return is an independent figure for the same thing. Far apart means a units,
    ticker or listing mistake that would re-mark the verdict against the wrong price."""
    total, old_price = facts.get("total_move"), old.get("price")
    if total is None or not old_price:
        return []
    expected = old_price * (1 + total)
    if expected > 0 and round(abs(new["price"] / expected - 1), 6) <= PRICE_CHECK:
        return []
    return [f"price {new['price']:.2f} is more than {PRICE_CHECK:.0%} off {expected:.2f}, "
            f"the ledger price {old_price} moved {total:+.1%}"]


def escalations(old, new, facts):
    reasons = []
    old_eps, new_eps = old.get("owner_eps"), new.get("owner_eps")
    if not (old_eps and old_eps > 0 and new_eps and new_eps > 0):
        return [f"owner EPS must be positive to re-mark (old {old_eps}, new {new_eps})"]
    reasons += _rate_escalation(old, facts)
    reasons += _price_escalation(old, new, facts)
    move = new_eps / old_eps - 1
    if round(abs(move), 6) > EPS_MOVE:
        reasons.append(f"owner EPS moved {move:+.0%}")
    if abs(facts.get("residual_move", 0)) > RESIDUAL_MOVE and facts.get("unexplained_share", 0) > UNEXPLAINED_SHARE:
        reasons.append(f"residual move {facts['residual_move']:+.0%} is {facts['unexplained_share']:.0%} unexplained")
    reasons += list(facts.get("flags") or [])
    cc = facts.get("crosscheck") or {}
    if cc.get("rung") is not None:
        cc_eps = cc.get("owner_eps")
        if not (isinstance(cc_eps, (int, float)) and math.isfinite(cc_eps) and cc_eps > 0):
            reasons.append(f"crosscheck owner EPS {cc_eps} is not a positive number to compare with {new_eps}")
        elif round(abs(cc_eps / new_eps - 1), 6) > CROSSCHECK_EPS_GAP:
            reasons.append(f"crosscheck owner EPS {cc_eps} differs from {new_eps} by more than {CROSSCHECK_EPS_GAP:.0%}")
    reasons += list(facts.get("pregate_fails") or [])
    return reasons


def _zone_order(ledger):
    f, c, v = (ledger.get(k) for k in ZONE_KEYS)
    if None in (f, c, v) or f <= c <= v:
        return []
    return [f"re-marked zone is out of order: floor {f}, ceiling {c}, central value {v}"]


def _num(v):
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _zone(ledger):
    sym = ledger.get("currency")
    return f"{_fmt_money(sym, _num(ledger['floor']))}–{_fmt_money(sym, _num(ledger['ceiling']))}"


def decide(old_ledger, owner_eps_new, price_new, facts):
    new = remark(old_ledger, owner_eps_new, price_new)
    reasons = escalations(old_ledger, new, facts) + _zone_order(new)
    old_verdict = old_ledger.get("verdict")
    out = {"outcome": None, "decision": None, "buy_zone": None, "price": price_new, "prior_decision": old_verdict,
           "prior_buy_zone": _zone(old_ledger), "reasons": reasons, "ledger": new}
    if reasons:
        out["outcome"] = "rerun"
        return out
    cap = (old_ledger.get("sizing_basis") or {}).get("cap_pct")
    verdict, position, reason = geometry_verdict(old_verdict, price_new, new["ceiling"], cap, old_ledger.get("position_pct"))
    if reason:
        out.update(outcome="rerun", reasons=[reason])
        return out
    new["verdict"] = verdict
    if position is not None:
        new["position_pct"] = position
    old_ceiling = old_ledger["ceiling"]
    holds = verdict == old_verdict and old_ceiling and abs(new["ceiling"] / old_ceiling - 1) <= HOLDS_BAND
    outcome = "holds" if holds else "revised"
    cc = facts.get("crosscheck") or {}
    if cc.get("rung") is None:
        out["outcome"] = "unverified"
        return out
    if cc.get("outcome") != outcome:
        out.update(outcome="rerun", reasons=[f"crosscheck outcome {cc.get('outcome')!r} differs from {outcome!r}"])
        return out
    out.update(outcome=outcome, decision=verdict, buy_zone=out["prior_buy_zone"] if holds else _zone(new))
    return out


def _load(d, name, default=None):
    try:
        with open(os.path.join(d, name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        if default is None:
            raise
        return default


def main(argv):
    if len(argv) != 3 or argv[1] != "decide":
        print(__doc__)
        return 2
    d = argv[2]
    inputs, move = _load(d, "inputs.json"), _load(d, "move.json")
    facts = {"cost_of_equity": inputs.get("cost_of_equity"), "risk_free": inputs.get("risk_free"),
             "unexplained_share": inputs.get("unexplained_share", 0),
             "flags": inputs.get("flags") or [], "pregate_fails": inputs.get("pregate_fails") or [],
             "residual_move": move.get("residual", 0), "total_move": move.get("total"),
             "crosscheck": _load(d, "crosscheck.json", {"rung": None})}
    out = decide(_load(d, "old_ledger.json"), inputs["owner_eps_new"], inputs["price_new"], facts)
    with open(os.path.join(d, "decision.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    print(f"OUTCOME: {out['outcome']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
