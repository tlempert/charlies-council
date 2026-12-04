#!/usr/bin/env python3
"""Split a stock's price move since a date into market, sector and its own residual.

    price_move.py TICKER SINCE > move.json

All figures are signed fractions (0.12 = +12%). `sector` is null when there is
no sector ETF; `market` and `sector` are null when their fetch failed.
update_ledger.py decide reads `residual`.
"""
import json
import os
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))

MARKET_BY_SUFFIX = {
    ".L": "^FTSE", ".PA": "^FCHI", ".DE": "^GDAXI", ".AS": "^AEX", ".SW": "^SSMI",
    ".MI": "FTSEMIB.MI", ".MC": "^IBEX", ".WA": "WIG20.WA", ".T": "^N225",
    ".HK": "^HSI", ".TO": "^GSPTSE",
}
SECTOR_ETF = {
    "Technology": "XLK", "Financial Services": "XLF", "Healthcare": "XLV",
    "Consumer Cyclical": "XLY", "Consumer Defensive": "XLP", "Industrials": "XLI",
    "Energy": "XLE", "Utilities": "XLU", "Real Estate": "XLRE",
    "Basic Materials": "XLB", "Communication Services": "XLC",
}


def benchmarks(ticker, sector):
    """Market index by listing suffix; US tickers add their sector SPDR."""
    suffix = ticker[ticker.rfind("."):] if "." in ticker else ""
    if suffix in MARKET_BY_SUFFIX:
        return [MARKET_BY_SUFFIX[suffix]]
    out = ["^GSPC"]
    if not suffix and sector in SECTOR_ETF:
        out.append(SECTOR_ETF[sector])
    return out


def split(stock, market, sector):
    """Residual is the move beyond the sector, else beyond the market, else all of it."""
    base = sector if sector is not None else market
    return {"total": stock, "market": market, "sector": sector,
            "residual": stock - (base or 0.0)}


def _closes(ticker, since):
    import yfinance as yf
    hist = yf.Ticker(ticker).history(start=since, end=date.today().isoformat(), auto_adjust=True)
    return hist["Close"].dropna()


def _total(closes):
    return float(closes.iloc[-1] / closes.iloc[0] - 1)


def _benchmark_return(ticker, since):
    try:
        closes = _closes(ticker, since)
        return _total(closes) if len(closes) >= 2 else None
    except Exception:
        return None


def _earnings_moves(ticker, closes):
    import yfinance as yf
    try:
        dates = yf.Ticker(ticker).get_earnings_dates(limit=12)
    except Exception:
        return []
    moves = []
    prev = closes.shift(1)
    for ts in sorted(set(d.date() for d in dates.index)):
        key = str(ts)
        day = [i for i in closes.index if str(i.date()) == key]
        if not day or prev[day[0]] != prev[day[0]]:  # not a trading day in window, or no prior close
            continue
        moves.append({"date": key, "move": float(closes[day[0]] / prev[day[0]] - 1)})
    return moves


def decompose(ticker, since):
    import yfinance as yf
    closes = _closes(ticker, since)
    if len(closes) < 2:
        raise SystemExit(f"price_move: no prices for {ticker} since {since}")
    try:
        sector = yf.Ticker(ticker).info.get("sector")
    except Exception:
        sector = None
    used = benchmarks(ticker, sector)
    market = _benchmark_return(used[0], since)
    sector_ret = _benchmark_return(used[1], since) if len(used) > 1 else None
    out = split(_total(closes), market, sector_ret)
    out.update({"benchmarks": used, "since": since,
                "earnings_moves": _earnings_moves(ticker, closes)})
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: price_move.py TICKER SINCE")
    json.dump(decompose(sys.argv[1], sys.argv[2]), sys.stdout, indent=2)
    print()
