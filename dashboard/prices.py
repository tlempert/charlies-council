"""Today's price for every analyzed ticker, so the watchlist can say what is in its zone.

Yahoo is the only free source and it fails per ticker, intermittently: a batch
download loses whole runs to one bad symbol, so each ticker is asked on its own
and a failed quote keeps the one cached before it. The page only ever reads the
cache; the network is touched by one background thread and never by a render.
"""
import json
import os
import re
import threading
import time

from . import corpus, store as store_mod

INTERVAL = 4 * 3600
#: How often the thread looks at the cache's age; a refresh itself takes minutes.
POLL = 600

#: One-letter Yahoo exchange suffixes, which are not share classes: GRG.L, 7974.T.
_EXCHANGE_LETTERS = set("LTVF")
_CLASS = re.compile(r"^([A-Z0-9]+)\.([A-Z])$")


def path():
    return store_mod.home() / "prices.json"


def load():
    """The cache as it is on disk, or an empty one: nothing reading it can fail."""
    try:
        with open(path(), encoding="utf-8") as f:
            cached = json.load(f)
        if isinstance(cached, dict) and isinstance(cached.get("prices"), dict):
            return {"fetched_at": cached.get("fetched_at"), "prices": cached["prices"]}
    except (OSError, ValueError):
        pass
    return {"fetched_at": None, "prices": {}}


def yahoo_symbol(ticker):
    """BRK.B is BRK-B on Yahoo; DNP.WA and GRG.L are already Yahoo's own spelling."""
    match = _CLASS.match(ticker)
    if match and match.group(2) not in _EXCHANGE_LETTERS:
        return f"{match.group(1)}-{match.group(2)}"
    return ticker


def yahoo_last_price(ticker):
    import yfinance as yf                      # slow to import, and only this thread needs it
    return yf.Ticker(yahoo_symbol(ticker)).fast_info["last_price"]


def refresh(tickers, fetch=None):
    """Ask for every ticker; keep what answered, and the old price for what did not."""
    fetch = fetch or yahoo_last_price
    quotes = dict(load()["prices"])
    for ticker in tickers:
        try:
            value = float(fetch(ticker))
        except Exception:                      # yfinance raises anything, per ticker
            continue
        if value > 0:                          # NaN is not > 0 either
            quotes[ticker] = value
    _save({"fetched_at": time.time(), "prices": quotes})


def _save(cached):
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(cached), encoding="utf-8")
    os.replace(temporary, target)              # a page never reads half a file


class PriceRefresher(threading.Thread):
    """Refreshes the cache once it is older than the interval. A daemon that
    must never take the service down with it, so every failure is printed."""

    def __init__(self, corpus_path_fn, interval=INTERVAL, fetch=None, poll=POLL):
        super().__init__(daemon=True, name="council-prices")
        self.corpus_path_fn = corpus_path_fn
        self.interval = interval
        self.fetch = fetch
        self.poll = poll
        self._stopping = threading.Event()

    def run(self):
        while not self._stopping.is_set():
            self.tick()
            self._stopping.wait(self.poll)

    def stop(self):
        self._stopping.set()

    def tick(self):
        try:
            self.refresh_if_due()
        except Exception as exc:
            print(f"price refresh failed: {exc!r}", flush=True)

    def refresh_if_due(self, now=None):
        fetched_at = load()["fetched_at"]
        now = time.time() if now is None else now
        if fetched_at and now - fetched_at < self.interval:
            return False
        refresh([row["ticker"] for row in corpus.load(self.corpus_path_fn())], self.fetch)
        return True
