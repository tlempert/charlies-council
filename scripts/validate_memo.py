#!/usr/bin/env python3
"""Accept or reject an investor memo before it is assembled.

    validate_memo.py MEMO.md VERDICT.md
    validate_memo.py --brief VERDICT.md

The memo is written by whichever model is available (Codex first, Claude
when it is not), so the format is checked mechanically rather than trusted:
the headings the reader navigates by, the ledger's price points, the verdict
word and position, and that numbers carry citations. Prints one line per
problem and exits 1 on any; exits 0 on a clean memo. `--brief` prints the
checklist a writer is graded on, by value, to go last in the writer's prompt.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_corpus_index import CUR, _fmt_money, parse_verdict  # noqa: E402

MIN_CHARS = 5000          # ~900 words; the skill aims for 1,200–1,350
MAX_WORDS = 1500          # of reading: citation tags and the source list are not counted
MIN_CITATIONS = 12
HEADINGS = [
    "## What you would own", "## Reading guide", "## The economic engine",
    "### Cash flow and shareholder economics", "### The latest quarter",
    "## The bull case and the counterargument", "## Valuation: the bet behind the price",
    "### The cross-check: what growth must occur?", "## How I would make the decision",
    "### Conditions that would support buying", "### Conditions that would support waiting",
    "### Conditions that would invalidate the thesis", "### Capital allocation deserves its own test",
    "### Price discipline without false precision", "## What the gate changed — and what remains open",
    "### Corrections that mattered to the conclusion", "### The next review should answer five questions",
    "### Final investment view", "## Sources and scope",
]
CITATION_RE = re.compile(r"\[\d+; (?:filing|calculation|media|search|judgment)\]")


def ledger_from(verdict_text):
    m = re.search(r"```json model_ledger\s*\n(.*?)```", verdict_text, re.S)
    try:
        return json.loads(m.group(1)) if m else None
    except json.JSONDecodeError:
        return None


def currency_of(verdict_path, L):
    """The ledger's currency, else the verdict's own price/zone symbol (non-$
    first), else $ — how update-company reads it: most ledgers carry none."""
    if L.get("currency"):
        return L["currency"]
    v = parse_verdict(verdict_path)
    syms = re.findall(CUR, f"{v['buy_zone']} {v['price']}")
    return next((c for c in syms if c != "$"), "$")


def _ledger_amounts(L):
    """(name, value) for every ledger price point the memo must print."""
    out = [(k, float(L[k])) for k in ("price", "central_value", "ceiling", "floor")
           if isinstance(L.get(k), (int, float))]
    for name, zone in _zones(L)[1].items():
        out += [(f"{name} zone {k}", float(zone[k])) for k in ("floor", "ceiling")
                if isinstance(zone.get(k), (int, float))]
    return out


def _in_dollars(value, text):
    """$36.63 or $37 as a per-share amount — not '$37 million' of USD debt."""
    for s in {f"{value:,.2f}", f"{value:.2f}", f"{value:,.0f}", f"{value:.0f}"}:
        if re.search(r"\$\s?" + re.escape(s) + r"(?![\d]|[.,]\d)(?!\s?(?:[mbk]n?|million|billion)\b)", text, re.I):
            return True
    return False


def _currency_problems(L, memo, sym):
    """DNP.WA, 2026-12-08: złoty printed as $36.63 passed every other check."""
    if sym == "$":
        return []
    wrong = {}
    for name, v in _ledger_amounts(L):
        if _in_dollars(v, memo):
            wrong.setdefault(v, name)       # a zone bound repeats the ceiling: say it once
    return [f"ledger {name} {v:g} is printed as ${v:.2f} but the company reports in {sym} — "
            f"write {_fmt_money(sym, f'{v:.2f}')}" for v, name in wrong.items()]


def _appears(value, text):
    """$267.72 may be written 267.72 or, in prose, 268 — but not 26 or 2677."""
    for s in {f"{value:,.2f}", f"{value:.2f}", f"{value:,.0f}", f"{value:.0f}"}:
        if re.search(r"(?<![\d.,])" + re.escape(s) + r"(?![\d]|[.,]\d)", text):
            return True
    return False


def reading_words(memo):
    """Words the reader reads: citation tags and the source list are bookkeeping."""
    body = re.split(r"^## Sources and scope\s*$", memo, maxsplit=1, flags=re.M)[0]
    return len(CITATION_RE.sub("", body).split())


def longest_sections(memo, n=3):
    """The `## ` sections carrying the most reading words, longest first."""
    body = re.split(r"^## Sources and scope\s*$", memo, maxsplit=1, flags=re.M)[0]
    parts = re.split(r"^(## .+?)\s*$", body, flags=re.M)[1:]
    sizes = [(head, reading_words(text)) for head, text in zip(parts[::2], parts[1::2])]
    return sorted(sizes, key=lambda s: -s[1])[:n]


def _zones(L):
    """(governing, {name: zone}) when the ledger carries two buy zones, else (None, {})."""
    zones = L.get("zones")
    if not isinstance(zones, dict) or L.get("governing") not in zones:
        return None, {}
    return L["governing"], {k: v for k, v in zones.items() if isinstance(v, dict)}


def _zone_problems(L, memo):
    """RACE, 2026-10-05: the hurdle and the band priced one business $170 apart
    at the ceiling. The reader sees both ceilings and which zone governs."""
    governing, zones = _zones(L)
    out = []
    for name, zone in zones.items():
        v = zone.get("ceiling")
        if isinstance(v, (int, float)) and not _appears(float(v), memo):
            out.append(f"ledger {name} zone ceiling {v} appears nowhere in the memo")
    if governing:
        m = re.search(r"^## Valuation: the bet behind the price\s*\n(.*?)(?=^## |\Z)", memo, re.S | re.M)
        if not re.search(r"\bgovern", m.group(1) if m else "", re.I):
            out.append(f"the Valuation section must say which zone governs (the ledger says {governing})")
    return out


def problems(memo_path, verdict_path):
    memo = open(memo_path, encoding="utf-8").read()
    L = ledger_from(open(verdict_path, encoding="utf-8").read())
    out = []
    if len(memo) < MIN_CHARS:
        out.append(f"too short: {len(memo)} chars, need {MIN_CHARS}")
    words = reading_words(memo)
    if words > MAX_WORDS:
        where = ", ".join(f"{head} ({size})" for head, size in longest_sections(memo))
        out.append(f"too long: {words} words of reading, the ceiling is {MAX_WORDS} — "
                   f"cut at least {words - MAX_WORDS}; longest sections: {where}")
    if not re.search(r"^# .+ as an investment\s*$", memo, re.M):
        out.append("missing title: '# {Company} as an investment'")
    for h in HEADINGS:
        if not re.search(r"^" + re.escape(h) + r"\s*$", memo, re.M):
            out.append(f"missing heading: {h}")
    n_cit = len(CITATION_RE.findall(memo))
    if n_cit < MIN_CITATIONS:
        out.append(f"{n_cit} citation tags like [3; filing]; need at least {MIN_CITATIONS}")
    if L is None:
        out.append("no parseable ```json model_ledger``` block in verdict.md — cannot check numbers")
        return out
    for key in ("price", "central_value", "ceiling", "floor"):
        v = L.get(key)
        if isinstance(v, (int, float)) and not _appears(float(v), memo):
            out.append(f"ledger {key} {v} appears nowhere in the memo")
    out += _zone_problems(L, memo)
    out += _currency_problems(L, memo, currency_of(verdict_path, L))
    verdict, pos = str(L.get("verdict", "")).upper(), L.get("position_pct")
    m = re.search(r"### Final investment view\s*\n(.*?)(?=^## |\Z)", memo, re.S | re.M)
    view = m.group(1) if m else ""
    if verdict and not re.search(r"Verdict:\s*" + re.escape(verdict) + r"\b", view):
        out.append(f"Final investment view must open with 'Verdict: {verdict}' as the ledger has it")
    if pos is not None and not re.search(r"\b" + re.escape(f"{pos:g}") + r"%\s*position", view):
        out.append(f"Final investment view must state the ledger's {pos:g}% position")
    return out


def brief(verdict_path):
    """What the validator will look for, stated as values rather than rules."""
    L = ledger_from(open(verdict_path, encoding="utf-8").read()) or {}
    sym = currency_of(verdict_path, L)

    def money(v, places=2):
        return _fmt_money(sym, f"{float(v):.{places}f}")
    lines = ["=== CHECKLIST: the validator rejects a memo that misses any line ==="]
    for key in ("price", "central_value", "ceiling", "floor"):
        v = L.get(key)
        if isinstance(v, (int, float)):
            lines.append(f"- print the ledger {key.replace('_', ' ')} as {money(v)} (prose may round to {money(v, 0)})")
    if sym != "$":
        lines.append(f"- every amount is in {sym}: never print a ledger figure with $")
    governing, zones = _zones(L)
    if governing:
        cells = "; ".join(f"{name} {money(z['floor'])}–{money(z['ceiling'])}" for name, z in zones.items()
                          if isinstance(z.get("floor"), (int, float)) and isinstance(z.get("ceiling"), (int, float)))
        lines.append(f"- in ## Valuation, a Zone | Floor | Ceiling table with both zones ({cells}); "
                     f"say the {governing} zone governs, and why")
    if L.get("verdict") and L.get("position_pct") is not None:
        lines.append(f"- open ### Final investment view with **Verdict: {str(L['verdict']).upper()} — "
                     f"{L['position_pct']:g}% position.**")
    lines.append(f"- at most {MAX_WORDS:,} words of reading (citation tags and the source list excluded); "
                 "write 1,200–1,350")
    lines.append(f"- every heading of the spec, and at least {MIN_CITATIONS} citation tags like [3; filing]")
    return "\n".join(lines)


def main(argv):
    if len(argv) == 3 and argv[1] == "--brief":
        print(brief(argv[2]))
        return 0
    if len(argv) != 3:
        print(__doc__)
        return 2
    out = problems(argv[1], argv[2])
    for p in out:
        print(f"  - {p}")
    print(f"MEMO: {'FAIL' if out else 'PASS'} ({len(out)} problem(s))")
    return 1 if out else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
