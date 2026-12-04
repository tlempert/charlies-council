"""What the council has already analyzed, read out of the Obsidian corpus index.

The dashboard only reads here. CORPUS_INDEX.md is written by
scripts/build_corpus_index.py from the reports themselves, which means both the
file and any single row in it can be absent, half-synced, or shaped wrong — and
the only caller is a page render, so nothing in this module raises.
"""
import importlib.util
import re
import urllib.parse
from pathlib import Path

INDEX_NAME = "CORPUS_INDEX.md"

# Ticker, Held, Decision, Δ vs Prior, Buy Zone, Price, Conv. | Vote | Date, Updated, Runs, Stale
# The header says which layout a table has: an index written before the Updated
# column existed ends Date, Runs, Stale, and must stay readable until it is rebuilt.
_LEADING = 7
_LINK = re.compile(r"^\[([^\]]+)\]\(([^)]*)\)$")
_UPDATED = re.compile(r"\*\*Last updated:\*\*\s*(\S+)")

_index_script = None


def index_script():
    """scripts/build_corpus_index.py as a module, loaded once: its folder and its
    parsers are imported rather than copied."""
    global _index_script
    if _index_script is None:
        script = Path(__file__).resolve().parent.parent / "scripts" / "build_corpus_index.py"
        spec = importlib.util.spec_from_file_location("build_corpus_index", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _index_script = module
    return _index_script


def default_path():
    """The index build_corpus_index.py writes."""
    return str(Path(index_script().REPORTS_DIR) / INDEX_NAME)


def load(path):
    """Every readable row of the index table, in the order the index sorted them."""
    return _rows(_read(path) or "")


def status(path):
    """One line for the page: how much corpus there is, or why there is none."""
    text = _read(path)
    if text is None:
        return f"corpus index not found at {path}"
    updated = _UPDATED.search(text)
    return f"{len(_rows(text))} tickers" + (f", updated {updated.group(1)}" if updated else "")


DECISIONS = ("STRONG BUY", "BUY", "WAIT", "HOLD", "PASS", "SELL")


def filter_rows(rows, decision):
    """Rows carrying one verdict; anything else is a request for all of them."""
    if decision not in DECISIONS:
        return list(rows)
    return [row for row in rows if row["decision"] == decision]


# --- prices, zones, votes: free text the synthesist wrote, read as numbers ------

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_VOTE = re.compile(r"(\d+)\s+(STRONG BUY|BUY|WAIT|HOLD|PASS|SELL)")
VOTE_ORDER = ("BUY", "WAIT", "HOLD", "PASS", "SELL")
#: A live quote further than this from the run's own price is in other units
#: (Yahoo quotes London in pence), not a move.
UNIT_GUARD = 3


def _numbers(text):
    return [float(n.replace(",", "")) for n in _NUMBER.findall(text or "")]


def zone_bounds(buy_zone):
    """The zone's low and high, from "$162–$215" or "PLN 16.38–PLN 38"; None if it has none."""
    numbers = _numbers(buy_zone)
    if not numbers:
        return None
    ends = (numbers[0], numbers[-1])
    return min(ends), max(ends)                # PYPL's index row reads "$44–$11"


def parse_price(text):
    numbers = _numbers(text)
    return numbers[0] if numbers else None


def vote_counts(vote):
    """How the twelve seats split, in verdict order, zeros dropped. A strong buy is a buy."""
    counts = dict.fromkeys(VOTE_ORDER, 0)
    for n, label in _VOTE.findall(vote or ""):
        counts["BUY" if label == "STRONG BUY" else label] += int(n)
    return [(label, n) for label, n in counts.items() if n]


def distance(row, live_price):
    """Where the price stands against the buy zone: in it, above it, or below it.

    The live quote is trusted only near the run's own price — or, when the run
    recorded none, near the zone — because a factor of a hundred is pence, not news."""
    run_price = parse_price(row.get("price"))
    bounds = zone_bounds(row.get("buy_zone"))
    reference = run_price or (sum(bounds) / 2 if bounds else None)
    live = bool(live_price and reference
                and 1 / UNIT_GUARD <= live_price / reference <= UNIT_GUARD)
    price = live_price if live else run_price
    state = pct = None
    if price and bounds:
        lo, hi = bounds
        if price > hi:
            state, pct = "above", price / hi - 1
        elif price < lo:
            state, pct = "below", price / lo - 1
        else:
            state, pct = "in", 0.0
    return {"price": price, "live": live, "state": state, "pct": pct}


def conviction_rank(text):
    """Conviction as an order, high first: "Moderate-to-High" sits between the two,
    and anything that is not a conviction ("Too", "—") goes last."""
    text = (text or "").lower()
    if "high" in text:
        return 1 if "moderate" in text else 0
    if "moderate" in text:
        return 2
    return 3 if "low" in text else 4


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _rows(text):
    rows = []
    trailing = 4
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            if rows:  # the table has ended; below it are the prose sections
                break
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells[0] == "Ticker":
            trailing = 4 if "Updated" in cells else 3
            continue
        row = _row(cells, trailing)
        if row:
            rows.append(row)
    return rows


def _row(cells, trailing=4):
    """One table row, or None for the header, the rule, and anything malformed.

    The vote is free prose written by the synthesist and sometimes contains its
    own pipes ("4 PASS | 1 SELL | 6 WAIT"), so the fixed columns are counted in
    from both ends and whatever is left in the middle is the vote.
    """
    if len(cells) < _LEADING + trailing:
        return None
    link = _LINK.match(cells[0])
    if not link:
        return None
    tail = cells[len(cells) - trailing:]
    date, (updated, runs, stale) = tail[0], (tail[1:] if trailing == 4 else [""] + tail[1:])
    if not runs.isdigit():
        return None
    return {
        "ticker": link.group(1), "note_file": urllib.parse.unquote(link.group(2)),
        "held": bool(cells[1]), "decision": cells[2].strip("*"), "delta": cells[3],
        "buy_zone": cells[4], "price": cells[5], "conviction": cells[6],
        "vote": " | ".join(cells[_LEADING:len(cells) - trailing]),
        "date": date, "updated": updated, "runs": int(runs), "stale": bool(stale),
    }
