"""update_ledger: re-mark a council ledger and decide an update's outcome in code."""
import copy
import importlib.util
import json
import os
import subprocess
import sys

import pytest

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "update_ledger.py")
_SPEC = importlib.util.spec_from_file_location("update_ledger", _SCRIPT)
ul = importlib.util.module_from_spec(_SPEC)
sys.path.insert(0, os.path.dirname(_SCRIPT))
_SPEC.loader.exec_module(ul)

# The shape of the DELL 2026-11-29 council ledger.
DELL = {
    "price": 316.96, "owner_eps": 15.19, "hurdle_low": 0.094, "hurdle_high": 0.10,
    "central_value": 241.0, "ceiling": 215.0, "floor": 162.0,
    "zones": {
        "hurdle": {"floor": 162.0, "ceiling": 215.0, "central_value": 241.0},
        "band": {"floor": 151.90, "ceiling": 273.42, "multiple_low": 10, "multiple_high": 18},
    },
    "verdict": "WAIT", "position_pct": 0,
    "sizing_basis": {"conviction": "Moderate", "cap_pct": 3},
}
CLEAN = {"cost_of_equity": 0.10, "residual_move": 0.0, "unexplained_share": 0.0, "flags": [],
         "crosscheck": {"rung": "R1", "outcome": "holds", "owner_eps": 15.19}, "pregate_fails": []}


def facts(**kw):
    return {**copy.deepcopy(CLEAN), **kw}


def test_remark_scales_every_zone_by_owner_eps_ratio():
    new = ul.remark(DELL, 16.71, 300.0)
    assert new["ceiling"] == pytest.approx(236.5, abs=0.05)
    assert new["floor"] == pytest.approx(178.2, abs=0.05)
    assert new["central_value"] == pytest.approx(265.1, abs=0.05)
    assert new["zones"]["band"]["ceiling"] == pytest.approx(273.42 * 16.71 / 15.19, abs=0.01)
    assert new["zones"]["band"]["multiple_low"] == 10
    assert (new["price"], new["owner_eps"]) == (300.0, 16.71)
    assert DELL["ceiling"] == 215.0 and DELL["price"] == 316.96   # input untouched


def test_ledger_without_zones_or_sizing_basis_remarks():
    bare = {"price": 10, "owner_eps": 1.0, "central_value": 12.0, "ceiling": 10.0, "floor": 8.0, "verdict": "WAIT"}
    assert ul.remark(bare, 2.0, 9)["ceiling"] == 20.0
    out = ul.decide(bare, 1.0, 9, facts(crosscheck={"rung": "R1", "outcome": "holds", "owner_eps": 1.0}))
    assert out["outcome"] == "rerun"
    assert "no sizing cap" in " ".join(out["reasons"])


def test_wait_turns_buy_only_with_council_cap():
    assert ul.geometry_verdict("WAIT", 200, 215, 3) == ("BUY", 3, None)
    verdict, _, reason = ul.geometry_verdict("WAIT", 200, 215, None)
    assert verdict == "WAIT" and "no sizing cap" in reason


def test_buy_above_ceiling_becomes_wait_with_no_position():
    assert ul.geometry_verdict("BUY", 230, 215, 3) == ("WAIT", 0, None)
    assert ul.geometry_verdict("HOLD", 230, 215, 3)[0] == "HOLD"


@pytest.mark.parametrize("old", ["PASS", "SELL", "TOO UNCERTAIN"])
def test_thesis_verdicts_keep_their_word_and_position_without_escalating(old):
    for price in (100, 300):
        assert ul.geometry_verdict(old, price, 215, 3, old_position=0) == (old, 0, None)
    out = ul.decide({**DELL, "verdict": old}, 15.19, 316.0, facts())
    assert out["outcome"] == "holds" and out["decision"] == old


def test_strong_buy_holds_inside_the_zone_and_escalates_above_the_ceiling():
    assert ul.geometry_verdict("STRONG BUY", 150, 215, 3, old_position=5) == ("STRONG BUY", 5, None)
    verdict, _, reason = ul.geometry_verdict("STRONG BUY", 230, 215, 3, old_position=5)
    assert verdict == "STRONG BUY" and reason


def test_geometry_never_moves_a_verdict_into_a_thesis_verdict():
    for old in ("BUY", "WAIT", "HOLD"):
        for price in (100, 300):
            assert ul.geometry_verdict(old, price, 215, 3)[0] in ("BUY", "WAIT", "HOLD")


def test_buy_staying_buy_keeps_position_and_needs_no_cap():
    assert ul.geometry_verdict("BUY", 200, 215, None, old_position=2) == ("BUY", 2, None)
    assert ul.geometry_verdict("BUY", 200, 215, None) == ("BUY", None, None)
    old = {**DELL, "verdict": "BUY", "position_pct": 2, "sizing_basis": {}}
    out = ul.decide(old, 15.19, 200.0, facts())
    assert out["outcome"] == "holds" and out["ledger"]["position_pct"] == 2


def test_wait_flipping_to_buy_takes_the_cap_not_the_old_position():
    assert ul.geometry_verdict("WAIT", 200, 215, 3, old_position=0) == ("BUY", 3, None)


def test_hurdle_falls_back_to_discount_rate():
    led = {k: v for k, v in DELL.items() if not k.startswith("hurdle")}
    led["discount_rate"] = 0.10
    assert ul.decide(led, 15.19, 316.0, facts(cost_of_equity=0.11))["outcome"] == "rerun"
    assert ul.decide(led, 15.19, 316.0, facts(cost_of_equity=0.1049))["outcome"] != "rerun"


def test_fresh_base_cost_of_equity_below_the_councils_hurdle_never_escalates():
    zts = {**DELL, "hurdle_low": 0.1015, "hurdle_high": 0.1015}
    assert ul.decide(zts, 15.19, 316.0, facts(cost_of_equity=0.0946))["outcome"] != "rerun"


def test_cost_of_equity_above_the_hurdle_by_more_than_the_gap_escalates():
    out = ul.decide(DELL, 15.19, 316.0, facts(cost_of_equity=0.107))
    assert out["outcome"] == "rerun" and "cost of equity" in " ".join(out["reasons"])


@pytest.mark.parametrize("fresh,escalates", [(0.048, True), (0.045, False), (0.035, True)])
def test_risk_free_move_beyond_the_gap_escalates_in_either_direction(fresh, escalates):
    led = {**DELL, "risk_free": 0.042}
    out = ul.decide(led, 15.19, 316.0, facts(risk_free=fresh, cost_of_equity=0.0946))
    assert (out["outcome"] == "rerun") is escalates
    if escalates:
        assert "risk-free" in " ".join(out["reasons"])


def test_risk_free_rule_replaces_the_cost_of_equity_rule_when_both_are_known():
    led = {**DELL, "risk_free": 0.042}
    assert ul.decide(led, 15.19, 316.0, facts(risk_free=0.042, cost_of_equity=0.12))["outcome"] != "rerun"


def test_cli_reads_risk_free_from_inputs(tmp_path):
    (tmp_path / "old_ledger.json").write_text(json.dumps({**DELL, "risk_free": 0.042}))
    (tmp_path / "inputs.json").write_text(json.dumps({"owner_eps_new": 15.19, "price_new": 316.0, "risk_free": 0.05}))
    (tmp_path / "move.json").write_text(json.dumps({"residual": 0}))
    r = subprocess.run([sys.executable, _SCRIPT, "decide", str(tmp_path)], capture_output=True, text=True)
    assert r.stdout.strip() == "OUTCOME: rerun", r.stderr


def test_remark_drops_required_growth_block():
    assert "required_growth" not in ul.remark({**DELL, "required_growth": {"rows": []}}, 16.0, 300.0)


def test_negative_residual_move_escalates():
    out = ul.decide(DELL, 15.19, 316.0, facts(residual_move=-0.40, unexplained_share=0.9))
    assert out["outcome"] == "rerun" and "unexplained" in " ".join(out["reasons"])


def test_zone_ordering_violation_escalates():
    out = ul.decide({**DELL, "central_value": 200.0}, 15.19, 316.0, facts())
    assert out["outcome"] == "rerun" and "floor" in " ".join(out["reasons"])


TRIGGERS = [
    ("hurdle", {"cost_of_equity": 0.11}, "cost of equity"),
    ("eps", {"owner_eps_new": 15.19 * 1.31}, "owner EPS"),
    ("residual", {"residual_move": 0.16, "unexplained_share": 0.6}, "unexplained"),
    ("flag", {"flags": ["CEO departed"]}, "CEO departed"),
    ("crosscheck_outcome", {"crosscheck": {"rung": "R1", "outcome": "rerun", "owner_eps": 15.19}}, "crosscheck"),
    ("crosscheck_eps", {"crosscheck": {"rung": "R1", "outcome": "holds", "owner_eps": 15.19 * 1.06}}, "crosscheck owner EPS"),
    ("pregate", {"pregate_fails": ["buying above central value"]}, "buying above central value"),
]
NEAR_MISSES = [
    {"cost_of_equity": 0.1049},
    {"owner_eps_new": 15.19 * 1.29, "crosscheck": {"rung": "R1", "outcome": "revised", "owner_eps": 15.19 * 1.29}},
    {"residual_move": 0.16, "unexplained_share": 0.5},
    {"residual_move": 0.15, "unexplained_share": 0.9},
    {"crosscheck": {"rung": "R1", "outcome": "holds", "owner_eps": 15.19 * 1.04}},
]


@pytest.mark.parametrize("name,change,needle", TRIGGERS, ids=[t[0] for t in TRIGGERS])
def test_each_trigger_escalates(name, change, needle):
    eps = change.pop("owner_eps_new", 15.19)
    out = ul.decide(DELL, eps, 200.0, facts(**change))
    assert out["outcome"] == "rerun"
    assert needle in " ".join(out["reasons"])


@pytest.mark.parametrize("change", NEAR_MISSES)
def test_just_under_each_threshold_does_not_escalate(change):
    eps = change.pop("owner_eps_new", 15.19)
    out = ul.decide(DELL, eps, 316.0, facts(**change))
    assert out["outcome"] != "rerun", out["reasons"]


def test_unavailable_crosscheck_is_unverified_not_rerun():
    out = ul.decide(DELL, 15.19, 316.0, facts(crosscheck={"rung": None}))
    assert out["outcome"] == "unverified" and out["decision"] is None and out["buy_zone"] is None


def test_real_trigger_beats_unavailable_crosscheck():
    out = ul.decide(DELL, 15.19, 316.0, facts(crosscheck={"rung": None}, flags=["going concern"]))
    assert out["outcome"] == "rerun"


def test_small_move_holds():
    out = ul.decide(DELL, 15.19 * 1.04, 316.0, facts(crosscheck={"rung": "R1", "outcome": "holds", "owner_eps": 15.19 * 1.04}))
    assert out["outcome"] == "holds"
    assert out["decision"] == "WAIT" and out["buy_zone"] == out["prior_buy_zone"] == "$162–$215"
    assert out["prior_decision"] == "WAIT"


def test_price_into_zone_revises_to_buy_with_new_zone():
    out = ul.decide(DELL, 15.19 * 1.04, 200.0, facts(crosscheck={"rung": "R1", "outcome": "revised", "owner_eps": 15.19 * 1.04}))
    assert out["outcome"] == "revised" and out["decision"] == "BUY"
    assert out["ledger"]["position_pct"] == 3 and out["ledger"]["verdict"] == "BUY"
    assert out["buy_zone"] == "$168.48–$223.6" and out["price"] == 200.0


def test_crosscheck_outcome_differing_from_ours_escalates():
    out = ul.decide(DELL, 15.19 * 1.04, 316.0, facts(crosscheck={"rung": "R1", "outcome": "revised", "owner_eps": 15.19 * 1.04}))
    assert out["outcome"] == "rerun"


@pytest.mark.parametrize("old_eps,new_eps", [(15.19, 0), (15.19, -2.0), (0, 5.0), (-1.0, 5.0)])
def test_nonpositive_owner_eps_escalates(old_eps, new_eps):
    ledger = {**DELL, "owner_eps": old_eps}
    out = ul.decide(ledger, new_eps, 100.0, facts())
    assert out["outcome"] == "rerun" and "owner EPS" in " ".join(out["reasons"])


def test_currency_symbol_in_zone_string():
    out = ul.decide({**DELL, "currency": "£"}, 15.19, 316.0, facts())
    assert out["prior_buy_zone"] == "£162–£215"
    out = ul.decide({**DELL, "currency": "PLN"}, 15.19, 316.0, facts())
    assert out["prior_buy_zone"] == "PLN 162–PLN 215"


def test_cli_decide_writes_decision_and_prints_outcome(tmp_path):
    (tmp_path / "old_ledger.json").write_text(json.dumps(DELL))
    (tmp_path / "inputs.json").write_text(json.dumps({"owner_eps_new": 15.5, "price_new": 316.0, "cost_of_equity": 0.10,
                                                      "flags": [], "unexplained_share": 0.0}))
    (tmp_path / "move.json").write_text(json.dumps({"residual": 0.02}))
    (tmp_path / "crosscheck.json").write_text(json.dumps({"rung": "R1", "outcome": "holds", "owner_eps": 15.5}))
    r = subprocess.run([sys.executable, _SCRIPT, "decide", str(tmp_path)], capture_output=True, text=True)
    assert r.stdout.strip() == "OUTCOME: holds", r.stderr
    assert json.loads((tmp_path / "decision.json").read_text())["outcome"] == "holds"


@pytest.mark.parametrize("cc_eps", [0, -1.0, float("nan"), float("inf"), None])
def test_a_crosscheck_that_answered_without_a_usable_owner_eps_is_disagreement(cc_eps):
    cc = {"rung": "R1", "outcome": "holds", "owner_eps": cc_eps}
    out = ul.decide(DELL, 15.19, 316.0, facts(crosscheck=cc))
    assert out["outcome"] == "rerun" and "crosscheck owner EPS" in " ".join(out["reasons"])


def test_a_price_far_from_the_ledger_price_moved_by_total_escalates():
    # ledger 316.96 moved -2% says ~310.6; a 7.8x figure is a units or ticker mistake
    out = ul.decide(DELL, 15.19, 2421.0, facts(total_move=-0.02))
    assert out["outcome"] == "rerun"
    reasons = " ".join(out["reasons"])
    assert "2421.00" in reasons and "310.62" in reasons


def test_a_price_consistent_with_the_move_passes_the_check():
    out = ul.decide(DELL, 15.19, 310.0, facts(total_move=-0.02))
    assert out["outcome"] == "holds", out["reasons"]


def test_the_price_check_allows_ten_percent_and_no_more():
    expected = 316.96 * 1.10
    assert ul.decide(DELL, 15.19, expected * 1.099, facts(total_move=0.10))["outcome"] != "rerun"
    assert ul.decide(DELL, 15.19, expected * 1.101, facts(total_move=0.10))["outcome"] == "rerun"


def test_cli_checks_price_new_against_move_total(tmp_path):
    (tmp_path / "old_ledger.json").write_text(json.dumps(DELL))
    (tmp_path / "inputs.json").write_text(json.dumps({"owner_eps_new": 15.19, "price_new": 2421.0, "cost_of_equity": 0.10}))
    (tmp_path / "move.json").write_text(json.dumps({"total": -0.02, "residual": 0}))
    (tmp_path / "crosscheck.json").write_text(json.dumps({"rung": "R1", "outcome": "holds", "owner_eps": 15.19}))
    r = subprocess.run([sys.executable, _SCRIPT, "decide", str(tmp_path)], capture_output=True, text=True)
    assert r.stdout.strip() == "OUTCOME: rerun", r.stderr
    assert "price" in " ".join(json.loads((tmp_path / "decision.json").read_text())["reasons"])


def test_pregate_vocabulary_is_not_imported():
    assert not hasattr(ul, "VERDICTS")
