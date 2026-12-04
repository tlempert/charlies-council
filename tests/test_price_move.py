"""price_move: split a stock's move into market, sector and its own residual."""
import importlib.util
import os

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "price_move.py")


def _load():
    spec = importlib.util.spec_from_file_location("price_move", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_us_ticker_gets_index_and_sector_etf():
    assert _load().benchmarks("DELL", "Technology") == ["^GSPC", "XLK"]


def test_suffix_picks_local_index():
    assert _load().benchmarks("DNP.WA", "Consumer Defensive") == ["WIG20.WA"]


def test_unknown_suffix_falls_back_to_sp500():
    assert _load().benchmarks("ABC.XX", None) == ["^GSPC"]


def test_residual_is_move_beyond_sector():
    assert round(_load().split(0.20, 0.05, 0.08)["residual"], 10) == 0.12


def test_residual_uses_market_without_sector():
    r = _load().split(0.20, 0.05, None)
    assert round(r["residual"], 10) == 0.15 and r["sector"] is None


def test_residual_is_total_without_any_benchmark():
    assert _load().split(0.20, None, None)["residual"] == 0.20
