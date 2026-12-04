---
description: "Re-check a stale council report against what changed since: re-mark its ledger from fresh filed figures (or triage it when it has none) and write a dated Update note the corpus index reads"
user-invocable: true
argument: "TICKER - the ticker as the vault names its Analysis note (e.g., DELL, BRK-B, GTT.PA)"
---

# Update Company — re-check a stale report

What changed since the report, why the price moved, and whether the verdict and zone still hold —
without a 40–60 minute council run. It **may change the verdict and zone**, so accuracy beats
cheapness. It re-marks the council's own ledger; it never re-judges.

## RULES

**Headless.** The dashboard runs this with `claude -p`; nobody can answer a question, and a turn
that ends exits the process. Never ask; when a step says stop, report and stop.

**Every Bash call is self-contained:** start it `cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && …`, with `{TICKER}` substituted by you. Never touch `/tmp/silicon_council/` — it belongs to full runs.

**Raw files never go to stdout.** Dossier, filings and the Analysis note stay in files; only byte
counts, short lists and one-line results come back. Read a file with targeted `grep`, not `cat`.

**Numbers come from Python or a filing, never from memory.** Only `[SEC]`/`[COMPANY]` facts may
move owner EPS; `[MEDIA]` can only become a flag. Every JUDGMENT input stays as the council set it.

**`scripts/update_ledger.py` decides. The session never overrides `decision.json`** — not its
outcome, zone, verdict or reasons.

## Step 1 — Find the report and its ledger

No ticker, or one with characters outside `A-Z 0-9 . -` once upper-cased → print `ERROR: bad ticker`
and stop. `{TICKER}` below is the upper-cased ticker.

```bash
cd /Users/tallempert/src-tal/investor && T=$(echo '{TICKER}' | tr a-z A-Z) && [[ "$T" =~ ^[A-Z0-9.-]+$ ]] && D=/tmp/council_update/$T && rm -rf $D && mkdir -p $D && ./venv/bin/python3 - $T $D <<'PY'
import json, os, re, sys
sys.path.insert(0, 'scripts')
from build_corpus_index import REPORTS_DIR, FILE_PATTERN, CUR, parse_verdict
from pregate_check import ledger_from
t, d = sys.argv[1], sys.argv[2]
notes = sorted(f for f in os.listdir(REPORTS_DIR) if (m := FILE_PATTERN.match(f)) and m['ticker'] == t)
if not notes:
    sys.exit(f'NO ANALYSIS NOTE for {t}')
note = notes[-1]
path = os.path.join(REPORTS_DIR, note)
ledger = ledger_from(open(path, encoding='utf-8').read())
v = parse_verdict(path)
meta = {'note': note, 'analysis_date': FILE_PATTERN.match(note)['date'], 'path': 'ledger' if ledger else 'triage',
        'prior_decision': None if v['decision'] == '—' else v['decision'],
        'prior_buy_zone': None if v['buy_zone'] == '—' else v['buy_zone']}
json.dump(meta, open(f'{d}/meta.json', 'w'), indent=2)
print(note, meta['analysis_date'], 'PATH', 'L' if ledger else 'T', meta['prior_decision'], meta['prior_buy_zone'])
if ledger:
    if not ledger.get('currency'):   # most ledgers carry none; the note's own zone/price symbol is the truth
        syms = re.findall(CUR, f"{v['buy_zone']} {v['price']}")
        ledger['currency'] = next((c for c in syms if c != '$'), '$')
    json.dump(ledger, open(f'{d}/old_ledger.json', 'w'), indent=2)
    print('CURRENCY', ledger['currency'], 'PRICE', ledger.get('price'), 'SHARES_M', ledger.get('shares_m'))
    print('OWNER_EPS', ledger.get('owner_eps'), '=', ledger.get('owner_eps_source'))
    print('INPUTS', [i.get('name', i) if isinstance(i, dict) else i for i in (ledger.get('inputs') or [])])
PY
```

`NO ANALYSIS NOTE` → report that the ticker needs `/analyze-company`, write nothing, stop.
`{DATE}` below is the analysis date printed here. Path L: `OWNER_EPS` names the line items
Step 3's `facts.md` must carry fresh figures for.

## Step 2 — Build the dossier (both paths)

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 -c "
import sys
from modules.tools import build_initial_dossier, normalize_ticker
open(sys.argv[2], 'w').write(build_initial_dossier(normalize_ticker(sys.argv[1])))
" {TICKER} $D/dossier.txt > $D/dossier_build.log 2>&1; wc -c $D/dossier.txt; grep -c "DATA WARNING" $D/dossier.txt; grep -E "COST OF EQUITY \(beta 1\)|10-year:" $D/dossier.txt
```

Give this call `timeout` 600000. Build error or a non-zero DATA WARNING count → report it, write no note, stop. A dotted US class ticker (BRK.A) needs the dash form (BRK-A): rerun with it.

## Step 3 — What changed since {DATE} (both paths)

SEC filings on or after {DATE} for US filers, text saved under `$D/sec/`:

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 - {TICKER} $D {DATE} <<'PY'
import os, sys, requests
from bs4 import BeautifulSoup
from modules.config import SEC_HEADERS
from modules.tools import get_cik, normalize_ticker, _release_exhibit
t, d, since = sys.argv[1:4]
cik = get_cik(normalize_ticker(t))
if not cik:
    sys.exit('NOT AN SEC FILER')
recent = requests.get(f'https://data.sec.gov/submissions/CIK{cik}.json', headers=SEC_HEADERS, timeout=10).json()['filings']['recent']
os.makedirs(f'{d}/sec', exist_ok=True)
n = str(int(cik))
for i, form in enumerate(recent['form']):
    date, items = recent['filingDate'][i], recent.get('items', [''] * len(recent['form']))[i] or ''
    if date < since or form not in ('10-Q', '10-K', '10-Q/A', '10-K/A', '8-K', '8-K/A'):
        continue
    acc, doc = recent['accessionNumber'][i].replace('-', ''), recent['primaryDocument'][i]
    url = f'https://www.sec.gov/Archives/edgar/data/{n}/{acc}/{doc}'
    if form.startswith('8-K') and '2.02' in items:
        url = _release_exhibit(n, acc, doc) or url
    r = requests.get(url, headers=SEC_HEADERS, timeout=30)
    text = BeautifulSoup(r.content, 'html.parser').get_text('\n') if r.status_code == 200 else ''
    text = '\n'.join(l.strip() for l in text.splitlines() if l.strip())
    out = f"{d}/sec/{date}_{form.replace('/', '')}_{acc}.txt"
    open(out, 'w').write(f'{url}\n{text}')
    print(form, date, f'items={items}', len(text), url)
PY
```

8-K items worth reading: 2.02 results, 5.02 officer change, 1.01/2.01 deals, 4.02 restatement,
7.01/8.01 guidance. Pull figures with `grep -n -i -m5 "<line item>" $D/sec/<file>.txt`, never `cat`.
`NOT AN SEC FILER` → find the company's own results releases and filings with WebSearch/WebFetch
(tag them `[COMPANY]`). Then WebSearch `"{COMPANY} results guidance {month year}"` and
`"{COMPANY} news"` for earnings, guidance and material news since {DATE}.

Write `$D/facts.md` with the Write tool, one fact per line, each dated on or after {DATE}:
`- [SEC|COMPANY|MEDIA <form or source> <YYYY-MM-DD>] <fact> (<url>)`. Include every figure the
old `owner_eps_source` formula needs (Path L), and every event below that occurred. Facts only:
nothing undated, nothing from memory, no assessment, no mention of the council's risks or verdict —
judgments belong in `inputs.json` `flags`.

## Path T — the report has no ledger (triage, then maybe a full run)

**THE ONE RULE of `/triage-candidate` binds here: no price, no zone, no verdict.**

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 scripts/triage.py {TICKER} --dossier $D/dossier.txt --json $D/triage.json > $D/triage.md 2>&1; cat $D/triage.md
```

Then the two checks a script cannot do (WebSearch, cite the source): leverage against the
company's OWN stated target, and any pending transaction > ~25% of market cap. Say what you
could not find.

Decide: `rerun` when triage raised no flag, or every flag is answered by a stated reason, or
`facts.md` shows a thesis-level event (CEO/CFO change, big deal, guidance cut, restatement);
otherwise `triaged_no` — not worth a council run now. Write `$D/verdict_t.json`:
`{"outcome": "rerun"|"triaged_no", "reasons": ["<one sentence each, naming the check or fact>"]}`.
Go to Step 5.

## Path L — the report has a ledger (re-mark it)

**4a. Price and move.**

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 -c "
import json, sys, yfinance as yf
from modules.tools import normalize_ticker
fi = yf.Ticker(normalize_ticker(sys.argv[1])).fast_info
px, cur = float(fi['last_price']), fi['currency']
price = round(px / 100 if cur in ('GBp', 'GBX', 'ZAc', 'ILA') else px, 2)
json.dump({'price': price}, open(sys.argv[2], 'w'))
print('LIVE', round(px, 2), cur, '-> PRICE', price)
" {TICKER} $D/price.json; ./venv/bin/python3 scripts/price_move.py $(./venv/bin/python3 -c "from modules.tools import normalize_ticker;print(normalize_ticker('{TICKER}'))") {DATE} > $D/move.json 2> $D/move.err; cat $D/move.json; ./venv/bin/python3 -c "import json;l=json.load(open('$D/old_ledger.json'));print({k:l.get(k) for k in ('price','currency','shares_m','owner_eps','hurdle_low','hurdle_high','discount_rate','risk_free','floor','ceiling','central_value','verdict')})"
```

`move.json` empty → read `$D/move.err`, report, stop. `PRICE` is in major units: Yahoo quotes
London names in pence (`GBp`), ledgers in pounds. If `PRICE` and the ledger price still differ
~100×, the ledger is the odd one out — report it and stop; never mix pence and pounds.
`$D/price.json` holds `PRICE` for the cross-check (a market fact, so it stays blind); never edit it.

**4b. The council's named risks** (the note is 100–200 KB; never read it whole):

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 - $D <<'PY'
import json, os, re, sys
sys.path.insert(0, 'scripts')
from build_corpus_index import REPORTS_DIR
d = sys.argv[1]
text = open(os.path.join(REPORTS_DIR, json.load(open(f'{d}/meta.json'))['note']), encoding='utf-8').read()
text = text.split('📂 EVIDENCE')[0]   # the synthesis only, not the twelve expert reports
keep, out = re.compile(r'tripwire|final decision|risk|trigger|load-bearing|would resolve|executive summary', re.I), []
for sec in re.split(r'\n(?=#{2,3} )', text):
    if keep.search(sec.split('\n', 1)[0]):
        out.append(sec)
open(f'{d}/old_risks.md', 'w').write('\n\n'.join(out))
print(len(out), 'sections', sum(map(len, out)), 'bytes')
PY
```

Read `$D/old_risks.md` (Read tool). Zero sections → `grep -n -i "risk\|tripwire"` the note instead.

**4c. Write `$D/inputs.json`** (Write tool) before the cross-check, so your figure is fixed blind:

- `owner_eps_new`: the old `owner_eps_source` formula applied to the fresh `[SEC]`/`[COMPANY]`
  figures in `facts.md` (same line items, same share basis, TTM rolled forward). No new figures
  since {DATE} → the old `owner_eps`.
- `owner_eps_arithmetic`: the formula with every number and its `facts.md` tag, ending `= <value>`;
  or "no filed figures since {DATE}; old owner_eps stands".
- `price_new`: `PRICE` from 4a, the same number as `$D/price.json`. Decide answers `rerun`
  if it is more than 10% off the ledger price moved by `move.json`'s `total`.
- `cost_of_equity`: the dossier's `LOCAL (...) COST OF EQUITY (beta 1)` line, else its
  `USD COST OF EQUITY (beta 1)` line, as a decimal (9.1% → 0.091); null if neither exists.
- `risk_free`: the dossier's 10-year line for the same currency as that cost of equity (`{CUR} 10-year`
  when the LOCAL line was used, else `US 10-year`), as a decimal; null if absent.
- `flags`: one string per trigger that occurred, naming its fact and tag — a named top risk or
  tripwire from `old_risks.md` happened; CEO/CFO change; pending deal > 25% of market cap;
  guidance cut; restatement; a fact contradicting a JUDGMENT input (e.g. guidance outside the
  growth range the council varied). `[]` when none. A flag is a fact, not a mood.
- `unexplained_share`: of `move.json`'s `residual`, the share (0–1) no dated fact or
  `earnings_moves` entry accounts for. Residual near zero → 0.

**4d. Cross-check (blind).** Up to ~30 min across three rungs:

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 scripts/crosscheck.py $D > $D/crosscheck.log 2>&1; cat $D/crosscheck.json
```

**`facts.md` and `inputs.json` are final once this starts.** Never edit them, and never re-run
decide, after reading `crosscheck.json`: a disagreement is the answer, not something to fix.

Give this call `timeout` 600000. If it is moved to the background, wait in the foreground (also
`timeout` 600000, repeated while it runs) — **never end your turn while it runs, never start a second one**:

```bash
D=/tmp/council_update/{TICKER}; while pgrep -f "crosscheck.py $D" >/dev/null && [ ! -s $D/crosscheck.json ]; do sleep 20; done; [ -s $D/crosscheck.json ] || echo '{"rung": null}' > $D/crosscheck.json; cat $D/crosscheck.json
```

A process that died without writing gets `{"rung": null}`, which decide turns into `unverified`.

**4e. Decide.**

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 scripts/update_ledger.py decide $D && ./venv/bin/python3 -c "import json;d=json.load(open('$D/decision.json'));d.pop('ledger');print(d)"
```

`pregate_fails` stays unset: decide's zone-order check and the cross-check's owner EPS recomputation stand in for it.

## Step 5 — Write the Update note

The machine block is built in code so it always parses:

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 - {TICKER} $D <<'PY'
import json, sys
from datetime import date
sys.path.insert(0, 'scripts')
from build_corpus_index import _fmt_money, parse_update
t, d = sys.argv[1], sys.argv[2]
meta, today = json.load(open(f'{d}/meta.json')), date.today().isoformat()
b = {'ticker': t, 'analysis_date': meta['analysis_date'], 'update_date': today, 'path': meta['path']}
if meta['path'] == 'ledger':
    dec, cc = json.load(open(f'{d}/decision.json')), json.load(open(f'{d}/crosscheck.json'))
    old = json.load(open(f'{d}/old_ledger.json'))
    stands = dec['outcome'] in ('holds', 'revised')
    reasons = list(dec['reasons'])
    if stands:
        o, n = old['owner_eps'], dec['ledger']['owner_eps']
        reasons.append(f'owner EPS {o} -> {n} ({n / o - 1:+.1%}); ceiling {old["ceiling"]} -> {dec["ledger"]["ceiling"]}')
    b.update(outcome=dec['outcome'], decision=dec['decision'] if stands else None,
             buy_zone=dec['buy_zone'] if stands else None,
             price=_fmt_money(old.get('currency'), f"{dec['price']:.2f}") if stands else None,
             prior_decision=dec['prior_decision'], prior_buy_zone=dec['prior_buy_zone'],
             reasons=reasons, cross_check=cc.get('rung'))
else:
    v = json.load(open(f'{d}/verdict_t.json'))
    assert v['outcome'] in ('rerun', 'triaged_no'), v['outcome']
    b.update(outcome=v['outcome'], decision=None, buy_zone=None, price=None,
             prior_decision=meta['prior_decision'], prior_buy_zone=meta['prior_buy_zone'],
             reasons=v['reasons'], cross_check=None)
block = '```json update_verdict\n' + json.dumps(b, ensure_ascii=False) + '\n```\n'
assert parse_update(block, today), 'block does not parse'
open(f'{d}/block.md', 'w').write(block)
print(f'{t}_Update_{today}.md', block)
PY
```

Then write `$D/body.md` (Write tool), about one page:

- `# {TICKER} — Update {today}` and a link `[[{note without .md}]]`.
- **Outcome:** the block's outcome, prior → new decision and zone, price. `rerun`: "a full council
  run is needed" and why; `unverified`: "no cross-checker answered — try again later; the report stands".
- **What changed:** the `facts.md` lines.
- Path L: **Price move** table (total, market, sector, residual, benchmarks, earnings-day moves);
  **Re-mark** old → new for owner EPS (with `owner_eps_arithmetic`), price, floor, ceiling,
  central value; **Cross-check**: the rung (Claude rung: "weakest independence — same model
  family"), its owner EPS and outcome, agree/disagree; **Escalation reasons** from `decision.json`.
- Path T: the triage table, the two manual checks, and the reason — no price, zone or verdict.

Assemble into the vault:

```bash
cd /Users/tallempert/src-tal/investor && D=/tmp/council_update/{TICKER} && ./venv/bin/python3 - {TICKER} $D <<'PY'
import json, os, re, sys
sys.path.insert(0, 'scripts')
from build_corpus_index import REPORTS_DIR
t, d = sys.argv[1], sys.argv[2]
block = open(f'{d}/block.md').read()
day = re.search(r'"update_date": "([\d-]+)"', block).group(1)
out = os.path.join(REPORTS_DIR, f'{t}_Update_{day}.md')
open(out, 'w', encoding='utf-8').write(block + '\n' + open(f'{d}/body.md').read())
print(out, os.path.getsize(out))
PY
./venv/bin/python3 scripts/build_corpus_index.py 2>&1 | tail -3
```

A `WARN: skipping update note {TICKER}_Update_…` line means the index rejected the note: fix the block and rerun this step.

## Step 6 — Report

Print: the outcome; prior → new decision and buy zone (or "the report stands" for
`rerun`/`triaged_no`/`unverified`); Path L only: the price and the cross-check rung; the note's
full path. Done.
