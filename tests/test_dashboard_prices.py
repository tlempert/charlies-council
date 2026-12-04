"""Live prices for the watchlist, cached on disk and refreshed in the background.

Yahoo is the only source and it is flaky per ticker, so a failed quote must
never wipe a good one, and nothing here may ever reach the network in a test.
"""
import json
import math

from dashboard import prices
from dashboard import store as store_mod


def fake_fetch(quotes):
    def fetch(ticker):
        value = quotes[ticker]
        if isinstance(value, Exception):
            raise value
        return value
    return fetch


class TestTheCache:
    def test_no_cache_yet_is_an_empty_one(self):
        assert prices.load() == {"fetched_at": None, "prices": {}}

    def test_a_corrupt_cache_is_an_empty_one_rather_than_an_error(self):
        store_mod.home().mkdir(parents=True, exist_ok=True)
        (store_mod.home() / "prices.json").write_text("{not json", encoding="utf-8")
        assert prices.load() == {"fetched_at": None, "prices": {}}

    def test_a_cache_of_the_wrong_shape_is_an_empty_one(self):
        store_mod.home().mkdir(parents=True, exist_ok=True)
        (store_mod.home() / "prices.json").write_text("[1, 2]", encoding="utf-8")
        assert prices.load() == {"fetched_at": None, "prices": {}}


class TestRefreshing:
    def test_every_quote_fetched_is_saved_with_the_time_it_was_fetched(self):
        prices.refresh(["DELL", "ACN"], fetch=fake_fetch({"DELL": 349.57, "ACN": 181.0}))
        cached = prices.load()
        assert cached["prices"] == {"DELL": 349.57, "ACN": 181.0}
        assert cached["fetched_at"] > 0
        on_disk = json.loads((store_mod.home() / "prices.json").read_text(encoding="utf-8"))
        assert on_disk["prices"]["DELL"] == 349.57

    def test_a_quote_that_fails_keeps_the_price_cached_before_it(self):
        prices.refresh(["DELL", "ACN"], fetch=fake_fetch({"DELL": 300.0, "ACN": 180.0}))
        prices.refresh(["DELL", "ACN"], fetch=fake_fetch({"DELL": RuntimeError("yahoo"), "ACN": 181.0}))
        assert prices.load()["prices"] == {"DELL": 300.0, "ACN": 181.0}

    def test_a_zero_or_missing_number_is_not_a_price(self):
        prices.refresh(["A", "B", "C"], fetch=fake_fetch({"A": 0, "B": math.nan, "C": None}))
        assert prices.load()["prices"] == {}

    def test_no_temporary_file_is_left_behind(self):
        prices.refresh(["DELL"], fetch=fake_fetch({"DELL": 1.0}))
        assert [p.name for p in store_mod.home().iterdir()] == ["prices.json"]


class TestTheYahooSymbol:
    def test_a_share_class_after_a_dot_takes_a_dash(self):
        assert prices.yahoo_symbol("BRK.A") == "BRK-A"
        assert prices.yahoo_symbol("BRK.B") == "BRK-B"

    def test_an_exchange_suffix_stays_as_it_is(self):
        for ticker in ("DNP.WA", "SIKA.SW", "LIFCO-B.ST", "DSY.PA", "BRK-B", "DELL"):
            assert prices.yahoo_symbol(ticker) == ticker

    def test_a_one_letter_exchange_suffix_is_not_a_share_class(self):
        assert prices.yahoo_symbol("GRG.L") == "GRG.L"
        assert prices.yahoo_symbol("7974.T") == "7974.T"


class TestTheBackgroundRefresher:
    def corpus_with(self, tmp_path, *tickers):
        path = tmp_path / "CORPUS_INDEX.md"
        path.write_text("".join(
            f"| [{t}]({t}.md) |  | **BUY** | NEW | — | — | — | — | 2026-01-11 |  | 1 |  |\n"
            for t in tickers), encoding="utf-8")
        return str(path)

    def test_an_empty_cache_is_refreshed_at_once_for_every_corpus_ticker(self, tmp_path):
        path = self.corpus_with(tmp_path, "DELL", "ACN")
        refresher = prices.PriceRefresher(lambda: path, fetch=fake_fetch({"DELL": 1.0, "ACN": 2.0}))
        assert refresher.refresh_if_due() is True
        assert prices.load()["prices"] == {"DELL": 1.0, "ACN": 2.0}

    def test_a_fresh_cache_is_left_alone(self, tmp_path):
        path = self.corpus_with(tmp_path, "DELL")
        prices.refresh(["DELL"], fetch=fake_fetch({"DELL": 1.0}))
        refresher = prices.PriceRefresher(lambda: path, fetch=fake_fetch({"DELL": 9.0}))
        assert refresher.refresh_if_due() is False
        assert prices.load()["prices"] == {"DELL": 1.0}

    def test_a_cache_older_than_the_interval_is_refreshed(self, tmp_path):
        path = self.corpus_with(tmp_path, "DELL")
        prices.refresh(["DELL"], fetch=fake_fetch({"DELL": 1.0}))
        refresher = prices.PriceRefresher(lambda: path, interval=60, fetch=fake_fetch({"DELL": 9.0}))
        assert refresher.refresh_if_due(now=prices.load()["fetched_at"] + 61) is True
        assert prices.load()["prices"] == {"DELL": 9.0}

    def test_a_failure_inside_the_loop_is_printed_not_raised(self, capsys):
        def broken():
            raise OSError("vault offline")
        refresher = prices.PriceRefresher(broken, fetch=fake_fetch({}))
        refresher.tick()
        assert "vault offline" in capsys.readouterr().out
