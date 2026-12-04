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


def _closes():
    import pandas as pd
    idx = pd.to_datetime(["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]).tz_localize("America/New_York")
    return pd.Series([100.0, 100.0, 110.0, 121.0, 121.0], index=idx)


def test_earnings_move_spans_the_announcement_for_either_reporting_time():
    import pandas as pd
    pm = _load()
    # Timestamps with differing times of day all resolve to the announcement date.
    for ts in ("2026-11-04 16:05", "2026-11-04 06:00", "2026-11-04"):
        moves = pm.earnings_moves(_closes(), [pd.Timestamp(ts, tz="America/New_York")])
        assert [m["date"] for m in moves] == ["2026-11-04"]
        assert round(moves[0]["move"], 10) == round(121.0 / 100.0 - 1, 10)


def test_earnings_without_a_session_on_both_sides_is_skipped():
    import pandas as pd
    pm = _load()
    assert pm.earnings_moves(_closes(), [pd.Timestamp("2026-11-02"), pd.Timestamp("2026-11-06")]) == []


def test_missing_earnings_dates_give_no_moves():
    assert _load().earnings_moves(_closes(), None) == []


def test_frame_without_close_column_is_no_prices():
    import pandas as pd
    import pytest
    pm = _load()
    with pytest.raises(SystemExit):
        pm._closes_or_exit(pd.DataFrame({"Open": [1.0, 2.0]}), "X", "2026-11-01")
