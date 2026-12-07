import requests
import sys
import pandas as pd
import yfinance as yf
from bs4 import BeautifulSoup
from colorama import Fore, Style
from .config import tavily, SEC_HEADERS, CURRENT_YEAR, LAST_YEAR
from pypdf import PdfReader # <--- Ensure this is imported
import io
import itertools
import json
import math
import os
import re
import statistics
from datetime import datetime
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

def normalize_ticker(ticker):
    # Mapping Google prefixes to Yahoo suffixes
    corrections = {
        "LON:": ".L",
        "EPA:": ".PA",
        "FRA:": ".DE",
        "AMS:": ".AS",
        "SWX:": ".SW"
    }
    ticker = ticker.upper()
    for prefix, suffix in corrections.items():
        if ticker.startswith(prefix):
            return ticker.replace(prefix, "") + suffix
    return ticker

def get_currency_symbol(info):
    currency = info.get('currency', 'USD')
    symbols = {'USD': '$', 'EUR': '€', 'GBP': '£', 'CHF': 'Fr', 'JPY': '¥', 'CNY': '¥'}
    # If not in dict, return the code itself (e.g. "AUD ")
    return symbols.get(currency, currency + " ")

# --- 1. THE MATHEMATICIAN (Valuation Engine) - WITH CURRENCY & TTM FIX ---
def _parse_owner_yield(val_report):
    """Read owner yield back off the report the dossier actually prints.

    The dossier computes it as owner earnings / market cap. key_metrics used to
    recompute it from free cash flow instead, so the report said 10.6% and the
    dashboard said 9.80% for the same company (ACN, FY2026) — and because the
    FCF figure was FX-adjusted while marketCap was not, foreign issuers had a
    currency mismatch on top. Parsing the printed line keeps one source of truth.
    """
    match = re.search(r'OWNER YIELD:\s*(-?[\d.]+)\s*%', val_report or '')
    if not match:
        return None
    try:
        return float(match.group(1)) / 100.0
    except ValueError:
        return None


def _revenue_label(df):
    """The row yfinance files revenue under: 'Total Revenue' when it carries
    figures, else 'Operating Revenue'. On 2026-12-08 Yahoo dropped 'Total
    Revenue' for every ticker; every read of it came back empty and the dossier
    printed REVENUE TREND N/A, 0.0% margins and no stress test, silently.
    None when neither row is there."""
    if not isinstance(df, pd.DataFrame):
        return None
    for label in ('Total Revenue', 'Operating Revenue'):
        if label in df.index and df.loc[label].notna().any():
            return label
    return None


def _drop_empty_quarters(df):
    """Drop all-NaN quarter columns yfinance emits as placeholders for a quarter
    that was reported but not yet populated (ADBE 2026-08-31, three days after
    the 8-K). Left in, iloc[:4] covers three real quarters and the NaN-skipping
    sum reports a three-quarter "TTM" as if it were four."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    # The placeholder is not all-NaN: it carries EPS and share counts from the
    # release while revenue, net income and cash flow are still empty. Judge a
    # quarter by its flow rows, not by whether any cell is filled.
    keys = [k for k in (_revenue_label(df), 'Net Income', 'Operating Cash Flow') if k and k in df.index]
    if not keys:
        return df.dropna(axis=1, how='all')
    return df.loc[:, df.loc[keys].notna().any(axis=0)]


def _choose_share_count(market_cap, price, reported_shares):
    """Pick the share count a valuation divides by, and say why.

    ADBE 2026-09-01: shares = market_cap / price was forced for EVERY ticker
    and printed under an 'ADR Adjustment' label for a company with no ADR,
    with no statement of what it was compared against. The synthesist cited
    the label as corroboration of a 397.5M count (vs 413M in the 10-K block)
    and the Reality Check struck it as FATAL for provenance. The implied count
    is right for a BIDU-style ADR whose reported count is the foreign share
    class; for a domestic filer the reported count is the source of record
    and the note must say which was used and how far apart they are.

    Returns (shares, note). shares is None when neither source has a value.
    """
    implied = (market_cap / price) if (market_cap and price and price > 0) else None
    reported = reported_shares if reported_shares and reported_shares > 0 else None
    if implied and reported:
        gap = abs(implied / reported - 1.0)
        if gap <= 0.15:
            return reported, (f"Shares: using reported {reported/1e6:.2f}M "
                              f"(market cap / price implies {implied/1e6:.2f}M, "
                              f"within {gap:.1%} — same share class)")
        return implied, (f"Shares: ADR/share-class mismatch — reported {reported/1e6:.2f}M "
                         f"disagrees with market cap / price {implied/1e6:.2f}M by {gap:.0%}; "
                         f"using the implied count")
    if implied:
        return implied, f"Shares: {implied/1e6:.2f}M implied from market cap / price (nothing reported)"
    if reported:
        return reported, f"Shares: {reported/1e6:.2f}M reported (no market cap to cross-check)"
    return None, "Shares: unknown"


def _resolve_shares_outstanding(balance_sheet_value, info_value):
    """Share count from the balance sheet, falling back to the info payload.

    yfinance exposes the count under names that vary by issuer; ACN returned
    nothing for either balance-sheet field and the forensic block printed
    SHARES 0M, which an expert then had to guess around. Returns None rather
    than 0 so callers can flag a missing count instead of publishing a zero.
    """
    for candidate in (balance_sheet_value, info_value):
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return type(candidate)(candidate) if isinstance(candidate, int) else value
    return None


def _valuation_verdict(price, dcf_standard, dcf_opt):
    """Verdict keyed to the anchors BY VALUE, matching the printed labels.

    _dcf_scenario_lines labels whichever anchor is lower as CONSERVATIVE. The
    verdict used to compare against dcf_standard regardless, so once the labels
    started following value the two disagreed: PTON printed "STRONG BUY (Below
    Conservative DCF)" at $5.38 while the table called its $2.75 anchor the
    conservative one. Compare against the same low/high the reader sees.

    The labels describe where the price sits, never what to do: STRONG BUY is
    the council's verdict, earned in pregate_check, not a DCF comparison.
    """
    low, high = sorted((dcf_standard, dcf_opt))
    if price < low:
        return "✅ Below conservative DCF"
    if price < high:
        return "⚠️ Between DCF anchors (needs a growth/owner-earnings thesis)"
    return "❌ Above optimistic DCF"


def _owner_earnings(operating_cash_flow, maintenance_capex, sbc):
    """Owner earnings: operating cash flow less maintenance capex AND stock comp.

    Operating cash flow adds stock-based compensation back because it is
    non-cash. It is not, however, free: it is paid in shares, and the bill
    arrives as dilution. Striking owner earnings as OCF minus depreciation
    therefore credits the company for issuing stock.

    PTON FY2026 shows the size of it. SBC of $198.6M against EBITDA of $227.4M
    made the printed owner yield 14.0% when the figure a shareholder actually
    keeps is nearer 5.6% — and the pipeline stamped STRONG BUY on a business
    trading at 37x GAAP earnings with a subscriber base shrinking 7.6% a year.
    Five of twelve experts caught it independently; the tool should not have
    required them to.

    Deducting SBC lowers owner yield for every share-paying company by roughly
    SBC / market cap — about 8.4 percentage points for PTON, 1.9 for ACN.
    """
    return operating_cash_flow - maintenance_capex - (sbc or 0)


def _maintenance_capex_proxy(depreciation, d_and_a, capex):
    """Maintenance-capex proxy for owner earnings, with the basis it used.

    Owner earnings deduct maintenance capex. PP&E depreciation approximates it;
    total D&A does not, because for an acquisitive company D&A carries
    amortisation of acquired intangibles — a purchase-accounting charge, not
    spending needed to keep the business running.

    NXPI FY2026: D&A $832M against PP&E depreciation $560M and actual capex
    $542M. Deducting the full $832M understated owner earnings by $272M
    (~$1.07/share, ~$16 of ceiling at 15x), and every downstream anchor —
    Graham Floor, conservative DCF, and the owner yield the council uses as its
    default referee — inherited it.

    Returns (value, basis) so the dossier can print which one was used.
    """
    if depreciation:
        return depreciation, "PP&E depreciation"
    if d_and_a:
        return d_and_a, "D&A (includes amortisation — may understate owner earnings)"
    return capex * 0.7, "estimated at 70% of capex (no depreciation line available)"


def _dcf_scenario_lines(dcf_standard, dcf_opt, c_sym):
    """Label the two DCF anchors by VALUE, not by which basis produced them.

    The anchors come from different bases — standard FCF and owner earnings —
    and which one lands lower varies by company. Owner earnings usually exceed
    FCF, but not always: ACN FY2026 had FCF $12.58B against owner earnings
    $11.77B, which printed the HIGHER number under the "CONSERVATIVE" label and
    fed that higher value into key_metrics['dcf_conservative'].
    """
    labelled = [(dcf_standard, "Standard FCF"), (dcf_opt, "Owner Earnings")]
    labelled.sort(key=lambda pair: pair[0])
    (low, low_basis), (high, high_basis) = labelled
    return [
        f"\U0001F6E1\uFE0F  CONSERVATIVE ({low_basis}): {c_sym}{low:.2f}",
        f"\U0001F680  OPTIMISTIC   ({high_basis}): {c_sym}{high:.2f}",
    ]


def get_advanced_valuations(ticker, info, stock):
    print(f"{Fore.CYAN}🧮 Generating Financial Matrix ({ticker})...{Style.RESET_ALL}")
    try:
        # 1. CURRENCY NORMALIZATION (The "ADR Trap" Fix)
        # ---------------------------------------------------------
        price_curr = info.get('currency', 'USD')
        fin_curr = info.get('financialCurrency', price_curr) # Default to price_curr if missing
        
        # Detect British Pence (GBp)
        price = info.get('currentPrice')
        if price is None:
            try: price = stock.history(period='1d')['Close'].iloc[-1]
            except Exception: price = 0

        if price_curr == 'GBp':
            print(f"{Fore.YELLOW}🇬🇧 Detected British Pence. Converting Price to Pounds...{Style.RESET_ALL}")
            price = price / 100
            price_curr = 'GBP'

        # Detect Mismatch (e.g., BIDU: Price=USD, Fin=CNY)
        fx_rate = 1.0
        if fin_curr != price_curr:
            print(f"{Fore.YELLOW}💱 Currency Mismatch Detected! Financials in {fin_curr}, Price in {price_curr}.{Style.RESET_ALL}")
            try:
                # Fetch FX Rate (e.g., CNYUSD=X)
                fx_ticker = f"{fin_curr}{price_curr}=X"
                fx_data = yf.Ticker(fx_ticker).history(period="1d")
                if not fx_data.empty:
                    fx_rate = fx_data['Close'].iloc[-1]
                    print(f"   -> Applying FX Rate: 1 {fin_curr} = {fx_rate:.4f} {price_curr}")
                else:
                    print(f"   ⚠️ Could not fetch FX rate for {fx_ticker}. Valuation might be skewed.")
            except Exception as e:
                print(f"   ⚠️ FX Error: {e}")

            # SANITY CHECK: yfinance sometimes mislabels financialCurrency for 20-F filers
            # (e.g. PBR: labeled BRL, values actually USD). Cross-check raw Net Income against
            # trailingEps × implied_shares (which is always in price currency). If raw matches
            # the price-currency expectation, financials are NOT in fin_curr — skip conversion.
            try:
                raw_fin = stock.financials
                trailing_eps = info.get('trailingEps')
                mc_for_check = info.get('marketCap')
                if (price > 0 and mc_for_check and trailing_eps
                        and not raw_fin.empty and 'Net Income' in raw_fin.index):
                    impl_shares = mc_for_check / price
                    expected_ni = trailing_eps * impl_shares
                    raw_ni = raw_fin.loc['Net Income'].iloc[0]
                    if raw_ni and expected_ni and raw_ni == raw_ni:  # last clause is NaN guard
                        ratio_no_convert = abs(raw_ni) / abs(expected_ni)
                        ratio_with_convert = abs(raw_ni * fx_rate) / abs(expected_ni)
                        # If un-converted ratio is near 1.0 AND converted is not, yfinance metadata is wrong.
                        if 0.7 < ratio_no_convert < 1.4 and not (0.7 < ratio_with_convert < 1.4):
                            print(f"   ⚠️ yfinance financialCurrency='{fin_curr}' appears wrong; raw values match price currency '{price_curr}'. Skipping FX conversion.")
                            fx_rate = 1.0
            except Exception:
                pass

        c_sym = get_currency_symbol({'currency': price_curr})
        
        # 2. DATA PREPARATION (Apply FX Rate)
        # ---------------------------------------------------------
        # We multiply ALL financial dataframes by fx_rate to convert them to Price Currency (USD/GBP)
        def convert_df(df):
            return df * fx_rate if not df.empty else df

        income = convert_df(stock.financials)
        balance = convert_df(stock.balance_sheet)
        cashflow = convert_df(stock.cashflow)
        q_income = _drop_empty_quarters(convert_df(stock.quarterly_financials))
        q_cashflow = _drop_empty_quarters(convert_df(stock.quarterly_cashflow))
        
        
        # =========================================================
        # SHARES & CAP (THE ADR FIX)
        # =========================================================
        market_cap = info.get('marketCap') 
        
        # For an ADR (BIDU) 'sharesOutstanding' is the foreign share class and
        # market_cap / price is the true count; for a domestic filer the reported
        # count is right and the implied one is just stale. Choose, and say why.
        current_shares, shares_note = _choose_share_count(
            market_cap, price, info.get('sharesOutstanding'))
        print(f"   ⚖️  {shares_note}")

        # Safety Defaults
        if not current_shares or current_shares == 0: current_shares = 1 
        if not market_cap: market_cap = 1

        if income.empty or balance.empty or cashflow.empty:
            return f"{Fore.RED}⚠️ DATA WARNING: Insufficient Financial Data.{Style.RESET_ALL}"

        history_table = []
        ttm_vals = {} 
        ttm_row_str = ""
        use_ttm = False
        
        # Helper: Safe Extract
        def get_val(df, key, date_col=None):
            try:
                if date_col is not None: return df.loc[key][date_col]
                return df.loc[key].iloc[0]
            except Exception: return 0

        # 3. TTM LOGIC (With "Bad Data" Guard)
        # ---------------------------------------------------------
        try:
            has_quarters = not q_income.empty and not q_cashflow.empty
            if has_quarters:
                q_rev_label = _revenue_label(q_income)
                ttm_rev = q_income.loc[q_rev_label].iloc[:4].sum() if q_rev_label else 0
                ttm_net = q_income.loc['Net Income'].iloc[:4].sum() if 'Net Income' in q_income.index else 0
                ttm_ocf = q_cashflow.loc['Operating Cash Flow'].iloc[:4].sum() if 'Operating Cash Flow' in q_cashflow.index else 0
                ttm_capex = abs(q_cashflow.loc['Capital Expenditure'].iloc[:4].sum()) if 'Capital Expenditure' in q_cashflow.index else 0
                
                ttm_dep, _ = _maintenance_capex_proxy(
                    q_cashflow.loc['Depreciation'].iloc[:4].sum() if 'Depreciation' in q_cashflow.index else None,
                    q_cashflow.loc['Depreciation And Amortization'].iloc[:4].sum() if 'Depreciation And Amortization' in q_cashflow.index else None,
                    ttm_capex)
                ttm_sbc = (q_cashflow.loc['Stock Based Compensation'].iloc[:4].sum()
                           if 'Stock Based Compensation' in q_cashflow.index else 0)
                ttm_owner_earn = _owner_earnings(ttm_ocf, ttm_dep, ttm_sbc)
                ttm_fcf = ttm_ocf - ttm_capex
                
                # SANITY CHECK: If TTM FCF is negative but Net Income is huge positive, 
                # it's likely a Data Error in Yahoo's quarterly summation for ADRs. Skip TTM.
                if ttm_fcf < 0 and ttm_net > 0 and (abs(ttm_fcf) > ttm_net):
                    print(f"{Fore.RED}⚠️ TTM Data Anomaly Detected (Negative FCF vs Positive Net). Reverting to Annual.{Style.RESET_ALL}")
                    use_ttm = False
                else:
                    # Proceed with TTM
                    latest_equity = get_val(stock.quarterly_balance_sheet, 'Stockholders Equity') * fx_rate
                    latest_debt = get_val(stock.quarterly_balance_sheet, 'Total Debt') * fx_rate
                    latest_cash = get_val(stock.quarterly_balance_sheet, 'Cash And Cash Equivalents') * fx_rate
                    invested_capital = latest_equity + latest_debt - latest_cash

                    if 'EBIT' in q_income.index: ttm_ebit = q_income.loc['EBIT'].iloc[:4].sum()
                    elif 'Pretax Income' in q_income.index: ttm_ebit = q_income.loc['Pretax Income'].iloc[:4].sum()
                    else: ttm_ebit = 0
                    
                    ttm_nopat = ttm_ebit * (1 - 0.21)
                    ttm_roic = (ttm_nopat / invested_capital * 100) if invested_capital > 0 else 0
                    ttm_margin = (ttm_net / ttm_rev * 100) if ttm_rev > 0 else 0
                    
                    ttm_row_str = f"| TTM  | {ttm_roic:6.1f}% | {ttm_margin:6.1f}% | {c_sym}{ttm_net/1e9:6.2f}B | {c_sym}{ttm_fcf/1e9:6.2f}B | {c_sym}{ttm_owner_earn/1e9:6.2f}B |"
                    
                    ttm_vals = {
                        'ebit': ttm_ebit, 'ocf': ttm_ocf, 'capex': ttm_capex,
                        'net_debt': _net_debt(stock.quarterly_balance_sheet, fx_rate, balance),
                        'fcf': ttm_fcf, 'owner': ttm_owner_earn
                    }
                    use_ttm = True
        except Exception as e: print(f"Warning: TTM Skipped ({e})")

        # 4. ANNUAL HISTORY
        rev_label = _revenue_label(income)
        years = income.columns 
        for date in years[:5]: 
            try:
                year_str = date.strftime('%Y')
                
                rev = get_val(income, rev_label, date)
                net_income = get_val(income, 'Net Income', date)
                ocf = get_val(cashflow, 'Operating Cash Flow', date)
                capex = abs(get_val(cashflow, 'Capital Expenditure', date))
                fcf = ocf - capex
                
                dep, _ = _maintenance_capex_proxy(
                    get_val(cashflow, 'Depreciation', date),
                    get_val(cashflow, 'Depreciation And Amortization', date),
                    0)
                if dep == 0: dep = capex * 0.7 
                sbc_y = get_val(cashflow, 'Stock Based Compensation', date)
                owner_earn = _owner_earnings(ocf, dep, sbc_y)
                
                ebit = get_val(income, 'EBIT', date) or get_val(income, 'Pretax Income', date)
                nopat = ebit * (1 - 0.21)
                equity = get_val(balance, 'Stockholders Equity', date)
                debt = get_val(balance, 'Total Debt', date)
                cash = get_val(balance, 'Cash And Cash Equivalents', date)
                invested_capital = equity + debt - cash
                
                roic = (nopat / invested_capital * 100) if invested_capital > 0 else 0
                net_margin = (net_income / rev * 100) if rev > 0 else 0
                
                # Fix 3: Skip NaN rows
                import math
                if any(math.isnan(v) for v in [rev, net_income, fcf, owner_earn] if isinstance(v, float)):
                    continue

                history_table.append(f"| {year_str} | {roic:6.1f}% | {net_margin:6.1f}% | {c_sym}{net_income/1e9:6.2f}B | {c_sym}{fcf/1e9:6.2f}B | {c_sym}{owner_earn/1e9:6.2f}B |")
            except Exception: continue

        if ttm_row_str and use_ttm: history_table.insert(0, ttm_row_str)
        history_str = "\n".join(history_table)

        # Fix 1: Add EBITDA row when net income is negative but EBITDA is positive
        ebitda_note = ""
        try:
            latest_ebitda = get_val(income, 'EBITDA') or get_val(income, 'Normalized EBITDA')
            latest_net = get_val(income, 'Net Income')
            if latest_ebitda > 0 and latest_net < 0:
                latest_rev = get_val(income, rev_label)
                ebitda_margin = (latest_ebitda / latest_rev * 100) if latest_rev > 0 else 0
                ebitda_note = f"\n        ⚠️ EBITDA: {c_sym}{latest_ebitda/1e9:.2f}B ({ebitda_margin:.0f}% margin) — Net Income is negative but operating cash generation is positive"
        except Exception:
            pass

        # Fix 2: Tax distortion flag (280E / high-tax situations)
        tax_warning = ""
        try:
            tax_provision = get_val(income, 'Tax Provision')
            pretax = get_val(income, 'Pretax Income')
            if tax_provision > 0 and pretax < 0:
                tax_warning = f"\n        🚨 TAX DISTORTION: Tax provision {c_sym}{tax_provision/1e9:.2f}B on PRE-TAX LOSS of {c_sym}{pretax/1e9:.2f}B. GAAP net income is NOT reflective of operating performance. (Possible 280E / regulatory tax burden)"
            elif pretax > 0 and tax_provision > 0:
                eff_rate = (tax_provision / pretax * 100)
                if eff_rate > 50:
                    tax_warning = f"\n        🚨 HIGH TAX RATE: Effective rate {eff_rate:.0f}% (provision {c_sym}{tax_provision/1e9:.2f}B on {c_sym}{pretax/1e9:.2f}B pretax). Check for 280E or non-deductible items."
        except Exception:
            pass

        # --- PART 2: VALUATION ANCHORS ---
        wacc = 0.10
        
        if use_ttm:
            curr_ebit, curr_ocf, curr_capex = ttm_vals['ebit'], ttm_vals['ocf'], ttm_vals['capex']
            net_debt_curr, curr_fcf, curr_owner = ttm_vals['net_debt'], ttm_vals['fcf'], ttm_vals['owner']
            source_label = "(TTM)"
        else:
            curr_ebit = get_val(income, 'EBIT') or get_val(income, 'Pretax Income')
            curr_ocf = get_val(cashflow, 'Operating Cash Flow')
            curr_capex = abs(get_val(cashflow, 'Capital Expenditure'))
            curr_fcf = curr_ocf - curr_capex
            
            curr_dep, _dep_basis = _maintenance_capex_proxy(
                get_val(cashflow, 'Depreciation'),
                get_val(cashflow, 'Depreciation And Amortization'),
                curr_capex)
            curr_sbc = get_val(cashflow, 'Stock Based Compensation')
            curr_owner = _owner_earnings(curr_ocf, curr_dep, curr_sbc)

            net_debt_curr = _net_debt(balance, 1.0)
            source_label = "(Last Fiscal Year)"

        # 1. Graham Buy Floor
        nopat = curr_ebit * (1 - 0.21) 
        firm_value = nopat / wacc
        epv_equity = firm_value - net_debt_curr
        epv_price = epv_equity / current_shares
        
        # 2. Owner Yield
        owner_yield = (curr_owner / market_cap) * 100

        # 3. DUAL DCF
        hist_growth = info.get('revenueGrowth')
        if hist_growth is None: hist_growth = 0.02 
        growth_rate = min(hist_growth, 0.15)
        if growth_rate < 0: growth_rate = 0.02
        
        def calculate_dcf(base_val):
            flows = [base_val * ((1 + growth_rate) ** i) / ((1 + wacc) ** i) for i in range(1, 6)]
            term = (base_val * ((1 + growth_rate) ** 5) * 1.03) / (wacc - 0.03)
            term_disc = term / ((1 + wacc) ** 5)
            return (sum(flows) + term_disc - net_debt_curr) / current_shares

        dcf_standard = calculate_dcf(curr_fcf)
        dcf_opt = calculate_dcf(curr_owner)

        # Fix 5: Adjust verdict for tax-distorted companies
        verdict = _valuation_verdict(price, dcf_standard, dcf_opt)

        # If tax-distorted AND GAAP-negative, add caveat to verdict
        if tax_warning and get_val(income, 'Net Income') < 0:
            verdict += f"\n        ⚠️ CAUTION: GAAP-negative due to tax distortion. Valuation based on FCF/Owner Earnings, not net income."

        dcf_line_low, dcf_line_high = _dcf_scenario_lines(dcf_standard, dcf_opt, c_sym)

        output = f"""
        --- 📊 FINANCIAL PHYSICS ({ticker}) ---
        | YEAR |  ROIC   | MARGIN  | NET INCOME | FREE CASH FLOW | OWNER EARN* |
        |------|---------|---------|------------|----------------|-------------|
        {history_str}
        *Owner Earn: Operating Cash Flow - PP&E Depreciation (maintenance capex proxy) - Stock-Based Compensation.
        SBC is deducted because OCF adds it back as non-cash, but it is paid in shares and the bill arrives as dilution.
        Acquired-intangible amortisation is NOT deducted: it is purchase accounting, not maintenance spend.
        {ebitda_note}
        {tax_warning}

        --- 🧮 VALUATION ANCHORS {source_label} ---
        CURRENT PRICE: {c_sym}{price:.2f}

        1. GRAHAM FLOOR (No Growth): {c_sym}{epv_price:.2f}

        2. DCF SCENARIOS (Growth @ {growth_rate*100:.1f}%):
           {dcf_line_low}
           {dcf_line_high}

        3. OWNER YIELD: {owner_yield:.1f}%

        📝 VERDICT: {verdict}
        """
        print("DEBUG: Valuation Complete.")
        return output
    except Exception as e:
        print(f"{Fore.RED}❌ MATH CRASHED: {e}{Style.RESET_ALL}")
        return f"Math Error: {e}"

# --- 2. THE SEC HUNTER ---
def get_cik(ticker):
    """Resolve a ticker to its SEC CIK number (zero-padded to 10 digits).

    Returns None for non-US listings, identified by an exchange suffix
    (e.g. ADM.L, AKRBP.OL, CHG.DE). Such companies file with their local
    regulator, not the SEC — querying EDGAR for the bare root would silently
    match an unrelated US ticker (ADM.L → Admiral Group, but bare "ADM" →
    Archer-Daniels-Midland) and contaminate the dossier with the wrong
    company's 10-K. yfinance uses a hyphen for US share classes (BRK-B), so
    a "." reliably denotes a foreign exchange that does not file with the SEC.
    """
    if "." in ticker:
        return None
    lookup = ticker.upper()
    try:
        url = "https://www.sec.gov/files/company_tickers.json"
        r = requests.get(url, headers=SEC_HEADERS)
        data = r.json()
        for entry in data.values():
            if entry['ticker'] == lookup:
                return str(entry['cik_str']).zfill(10)
    except Exception as e:
        print(f"   ⚠️ CIK lookup failed: {e}")
    return None


def _unit_currency(unit_key):
    """Return the ISO currency code of an XBRL unit, or None if not monetary.

    Monetary units are 'USD' or 'KZT'; per-share amounts are 'USD/shares'.
    Everything else ('shares', 'pure') is a count or ratio and must not be
    multiplied by an exchange rate.
    """
    code = unit_key.split('/')[0]
    return code if len(code) == 3 and code.isalpha() and code.isupper() else None


def _fetch_fx_rate(currency):
    """Spot rate converting one unit of `currency` into USD. None if unavailable."""
    try:
        rate = yf.Ticker(f"{currency}USD=X").info.get('regularMarketPrice')
        return rate if rate else None
    except Exception:
        return None


def get_xbrl_facts(cik):
    """Fetch structured financial facts from SEC XBRL CompanyFacts API.

    Returns a dict with yearly snapshots keyed by fiscal-year-end date.
    Each snapshot contains SBC, AR, shares, debt, R&D, goodwill, etc.
    Also returns a 'latest' key with the most recent values.
    """
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    r = requests.get(url, headers=SEC_HEADERS)
    if r.status_code != 200:
        print(f"   ⚠️ XBRL fetch failed: HTTP {r.status_code}")
        return None

    facts = r.json()

    # Cover-page share count (dei:EntityCommonStockSharesOutstanding). Unlike
    # the us-gaap/ifrs-full concepts below, this is scanned across ALL forms
    # (10-K, 10-Q, 20-F, 40-F, 6-K) because the freshest count usually sits on
    # the latest 10-Q cover page, not the annual filing — ADBE's dossier
    # carried the FY-end 413M count while the true current count was ~397-402M.
    latest_shares = None
    dei_shares = facts.get('facts', {}).get('dei', {}) \
        .get('EntityCommonStockSharesOutstanding', {}).get('units', {}).get('shares', [])
    for entry in dei_shares:
        end = entry.get('end', '')
        val = entry.get('val')
        if not end or val is None:
            continue
        filed = entry.get('filed', '')
        if latest_shares is None or end > latest_shares['end'] or \
                (end == latest_shares['end'] and filed > latest_shares['filed']):
            latest_shares = {
                'value': val, 'end': end,
                'form': entry.get('form', ''), 'filed': filed,
            }

    gaap = facts.get('facts', {}).get('us-gaap', {})
    ifrs = facts.get('facts', {}).get('ifrs-full', {})
    if not gaap and not ifrs:
        return None

    # Concepts we care about, mapped to friendly names
    concept_map = {
        'ShareBasedCompensation': 'sbc',
        'AllocatedShareBasedCompensationExpense': 'sbc',  # alternate tag
        'AccountsReceivableNetCurrent': 'accounts_receivable',
        'CommonStockSharesOutstanding': 'shares_outstanding',
        # Many issuers (NXPI, ACN) file the count only on the cover page or as a
        # weighted average rather than under CommonStockSharesOutstanding.
        # CommonStockSharesIssued is deliberately NOT mapped here: issued
        # includes treasury stock, so for any company repurchasing into treasury
        # it reports a rising count while the float shrinks (OTIS: issued 435M ->
        # 439M across ~$3.45B of buybacks, against ~380.7M actually outstanding).
        'EntityCommonStockSharesOutstanding': 'shares_outstanding',
        'WeightedAverageNumberOfSharesOutstandingBasic': 'shares_outstanding',
        'LongTermDebt': 'long_term_debt',
        'DebtInstrumentCarryingAmount': 'total_debt_par',
        'Revenues': 'revenue',
        'NetIncomeLoss': 'net_income',
        'OperatingIncomeLoss': 'operating_income',
        'GrossProfit': 'gross_profit',
        'Goodwill': 'goodwill',
        'AmortizationOfIntangibleAssets': 'amortization_intangibles',
        'DepreciationDepletionAndAmortization': 'depreciation_amortization',
        'ResearchAndDevelopmentExpenseSoftwareExcludingAcquiredInProcessCost': 'rd_expense',
        'ResearchAndDevelopmentExpense': 'rd_expense',  # broader alternate
        'SellingGeneralAndAdministrativeExpense': 'sga_expense',
        'SellingAndMarketingExpense': 'sales_marketing_expense',
        'EarningsPerShareDiluted': 'eps_diluted',
        'StockRepurchasedDuringPeriodValue': 'buyback_value',
        'StockRepurchasedDuringPeriodShares': 'buyback_shares',
        'PaymentsForRepurchaseOfCommonStock': 'buyback_cashflow',
        'InventoryNet': 'inventory',
        'AccountsPayableCurrent': 'accounts_payable',
        'CostOfGoodsAndServicesSold': 'cost_of_goods_sold',
        'CostOfRevenue': 'cost_of_goods_sold',  # alternate tag
    }

    # IFRS spells the same economics differently. Map them onto the identical
    # friendly names so downstream forensics reads one vocabulary.
    ifrs_concept_map = {
        'Revenue': 'revenue',
        'ProfitLoss': 'net_income',
        'Goodwill': 'goodwill',
        'ExpenseFromSharebasedPaymentTransactionsWithEmployees': 'sbc',
        'DepreciationAndAmortisationExpense': 'depreciation_amortization',
        'CostOfSales': 'cost_of_goods_sold',
        'Inventories': 'inventory',
        'TradeAndOtherPayables': 'accounts_payable',
        # FEMSA's 20-F (FMX) files these instead; unmapped, its forensic block
        # showed debt, payables and receivables as zero.
        'TradeAndOtherCurrentPayables': 'accounts_payable',
        'TradeAndOtherCurrentReceivables': 'accounts_receivable',
        'LongtermBorrowings': 'long_term_debt',
        'RevenueFromContractsWithCustomers': 'revenue',
        'DilutedEarningsLossPerShare': 'eps_diluted',
        # Loan-book facts — these are what _is_lender keys off when yfinance
        # mislabels a bank's sector (Kaspi.kz: 'Software - Infrastructure').
        'InterestRevenueCalculatedUsingEffectiveInterestMethod': 'interest_revenue',
        'LoansAndAdvancesAtAmortisedCostAllowanceForExpectedCreditLosses': 'allowance_for_credit_losses',
    }

    # Foreign private issuers file 20-F (40-F for Canada) instead of 10-K.
    ANNUAL_FORMS = {'10-K', '20-F', '40-F'}

    # Collect annual entries first, tagged with the currency they were filed in.
    # A 20-F filer reports in its home currency (Kaspi.kz: KZT), so values are
    # NOT dollars and must never reach the dossier as if they were.
    raw = {}  # {end_date: {friendly_name: (value, currency_or_None)}}
    for taxonomy, cmap in ((gaap, concept_map), (ifrs, ifrs_concept_map)):
        for xbrl_concept, friendly in cmap.items():
            if xbrl_concept not in taxonomy:
                continue
            for unit_key, entries in taxonomy[xbrl_concept].get('units', {}).items():
                currency = _unit_currency(unit_key)
                for entry in entries:
                    if entry.get('form') not in ANNUAL_FORMS:
                        continue
                    end = entry.get('end', '')
                    val = entry.get('val')
                    if not end or val is None:
                        continue
                    # Only overwrite if not already set (first match wins for alternates)
                    raw.setdefault(end, {}).setdefault(friendly, (val, currency))

    if not raw:
        return None

    # Convert every foreign-currency fact to USD. Bail out rather than emit
    # unconverted figures — a silently 462x-overstated balance sheet is worse
    # than a missing one.
    foreign = {c for row in raw.values() for _, c in row.values() if c and c != 'USD'}
    rates = {}
    for code in foreign:
        rate = _fetch_fx_rate(code)
        if not rate:
            print(f"   ⚠️ No {code}USD FX rate; skipping XBRL facts rather than report {code} as USD.")
            return None
        rates[code] = rate

    yearly = {}
    for end, row in raw.items():
        yearly[end] = {
            friendly: (val * rates[currency] if currency in rates else val)
            for friendly, (val, currency) in row.items()
        }

    # A filing can carry an incidental second currency (Kaspi.kz reports a few
    # TJS facts). The filing currency is the one denominating most of them.
    counts = Counter(c for row in raw.values() for _, c in row.values() if c in rates)
    source_currency = counts.most_common(1)[0][0] if counts else 'USD'
    fx_rate = rates.get(source_currency, 1.0)

    # Extract iXBRL tagged text blocks (tables)
    textblock_map = {
        'ScheduleOfSegmentReportingInformationBySegmentTextBlock': 'segment_table',
        'ScheduleOfDebtTableTextBlock': 'debt_schedule',
        'ScheduleOfEmployeeServiceShareBasedCompensationAllocationOfRecognizedPeriodCostsTextBlock': 'sbc_allocation',
        'DisaggregationOfRevenueTableTextBlock': 'revenue_disaggregation',
        'ScheduleOfEarningsPerShareBasicAndDilutedTableTextBlock': 'eps_table',
    }

    # Sort by date descending, pick most recent as 'latest'
    sorted_dates = sorted(yearly.keys(), reverse=True)
    result = {
        'yearly': yearly,
        'sorted_dates': sorted_dates,
        'latest': yearly[sorted_dates[0]] if sorted_dates else {},
        'textblock_tags': list(textblock_map.keys()),  # for get_sec_sections to extract
        'source_currency': source_currency,
        'fx_rate': fx_rate,
        # In the filing currency: margins are ratios and need no conversion.
        'margin_history': margin_history(facts),
    }
    if latest_shares:
        result['latest_shares'] = latest_shares

    return result


def _find_filing(cik, form_type="10-K"):
    """Find the latest filing accession and primary document for a given form type."""
    priorities = [form_type]
    if form_type == "10-K":
        priorities = ["10-K", "20-F", "40-F"]

    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    r = requests.get(url, headers=SEC_HEADERS)
    filings = r.json()['filings']['recent']

    for target in priorities:
        for i, form in enumerate(filings['form']):
            if form == target:
                accession = filings['accessionNumber'][i].replace("-", "")
                primary_doc = filings['primaryDocument'][i]
                cik_num = cik.lstrip("0") or "0"
                return accession, primary_doc, cik_num
    return None, None, None


def _extract_textblocks(soup, textblock_names):
    """Extract iXBRL tagged TextBlock sections from parsed HTML.

    Returns a dict mapping friendly names to extracted text content.
    """
    textblock_map = {
        'ScheduleOfSegmentReportingInformationBySegmentTextBlock': 'segment_table',
        'ScheduleOfDebtTableTextBlock': 'debt_schedule',
        'ScheduleOfEmployeeServiceShareBasedCompensationAllocationOfRecognizedPeriodCostsTextBlock': 'sbc_allocation',
        'DisaggregationOfRevenueTableTextBlock': 'revenue_disaggregation',
        'ScheduleOfEarningsPerShareBasicAndDilutedTableTextBlock': 'eps_table',
        'TreasuryStockTextBlock': 'treasury_stock',
        'ScheduleOfGoodwillTextBlock': 'goodwill_table',
        'BusinessCombinationDisclosureTextBlock': 'acquisitions',
        'ScheduleOfBusinessAcquisitionsByAcquisitionTextBlock': 'acquisition_schedule',
        'ScheduleOfRecognizedIdentifiedAssetsAcquiredAndLiabilitiesAssumedTextBlock': 'acquisition_assets',
    }
    results = {}
    for xbrl_name, friendly in textblock_map.items():
        if textblock_names and xbrl_name not in textblock_names:
            continue
        full_name = f"us-gaap:{xbrl_name}"
        elements = soup.find_all(attrs={'name': full_name})
        if elements:
            text = elements[0].get_text(separator=' ', strip=True)
            if len(text) > 10:  # Skip near-empty blocks (just headers)
                results[friendly] = text
    return results


def _dedup_paragraphs(text):
    """Remove consecutive duplicate paragraphs from text.

    iXBRL HTML often produces duplicated content when BeautifulSoup
    extracts text from nested elements. This function splits on blank
    lines and removes consecutive duplicates.
    """
    if not text:
        return text
    paragraphs = re.split(r'\n\s*\n', text)
    deduped = []
    for p in paragraphs:
        cleaned = p.strip()
        if not cleaned:
            continue
        if not deduped or cleaned != deduped[-1]:
            deduped.append(cleaned)
    return "\n\n".join(deduped)


def _extract_sections_by_toc(soup, raw_text):
    """Extract narrative sections (Item 1, 1A, 7) using TOC anchor links.

    Strategy: Parse the TOC's internal <a href="#id"> links to find
    section boundaries, then extract text between anchors.
    Falls back to improved regex if no TOC anchors found.
    """
    # Step 1: Build ordered list of TOC entries with their anchor IDs
    toc_entries = []
    seen_hrefs = set()
    for link in soup.find_all('a', href=re.compile(r'^#')):
        href = link.get('href', '').lstrip('#')
        text = link.get_text(strip=True)
        if not href or not text or len(text) < 2 or href in seen_hrefs:
            continue
        seen_hrefs.add(href)
        toc_entries.append({'id': href, 'text': text})

    # Step 2: Map known sections to their anchor IDs
    section_map = {}  # section_key -> anchor_id
    next_anchor = {}  # section_key -> next section's anchor_id

    section_patterns = [
        ('item1', re.compile(r'(Item\s*1[\.\s]|^Business$)', re.IGNORECASE)),
        ('item1a', re.compile(r'(Item\s*1A|^Risk\s*Factors$)', re.IGNORECASE)),
        ('item7', re.compile(r'(Item\s*7[\.\s]|Management.s Discussion)', re.IGNORECASE)),
    ]

    for i, entry in enumerate(toc_entries):
        for key, pattern in section_patterns:
            if key not in section_map and pattern.search(entry['text']):
                section_map[key] = entry['id']
                # Find next TOC entry as boundary
                if i + 1 < len(toc_entries):
                    next_anchor[key] = toc_entries[i + 1]['id']
                break

    # Step 3: Extract content between anchors using raw text positions
    # We use the raw_text (flat string) with position markers to avoid
    # duplicate text from nested HTML elements.
    sections = {}
    if section_map:
        # Build a position map: find where each anchor's text starts in raw_text
        # Use a short marker (first 80 chars) to locate the element, not full text
        def find_anchor_pos(anchor_id):
            elem = soup.find(id=anchor_id) or soup.find(attrs={'name': anchor_id})
            if not elem:
                return -1
            # Use first text node or first 80 chars as marker
            marker = elem.get_text(strip=True)[:80]
            if not marker:
                return -1
            return raw_text.find(marker)

        for key, anchor_id in section_map.items():
            pos = find_anchor_pos(anchor_id)
            if pos == -1:
                continue
            # Start after the marker
            start = pos

            # Find the end boundary
            end_pos = len(raw_text)
            end_id = next_anchor.get(key)
            if end_id:
                end_found = find_anchor_pos(end_id)
                if end_found != -1 and end_found > start:
                    end_pos = end_found

            # Extract and cap at limit
            limit = {'item1': 10000, 'item1a': 15000, 'item7': 30000}.get(key, 15000)
            content = raw_text[start:min(start + limit, end_pos)].strip()
            if len(content) > 200:
                sections[key] = _dedup_paragraphs(content)

    # Step 4: Fallback to improved regex if TOC approach yielded nothing
    if not sections:
        sections = _extract_sections_by_regex(raw_text)

    return sections


def _drop_duplicate_sections(item1, item1a, item7, probe=400):
    """Replace any later section that opens with the same text as an earlier one.

    ADBE (PDF 10-K): Sections C, D and E were three copies of the same TOC tail
    plus Item 1. Twelve experts read 30KB of it three times.
    """
    kept, out = [], []
    for name, text in (("Item 1", item1), ("Item 1A", item1a), ("Item 7", item7)):
        head = (text or "")[:probe].strip()
        dup = next((k for k, h in kept if head and h == head), None)
        if dup:
            out.append(f"(duplicate of {dup} extraction — dropped)")
        else:
            out.append(text)
            kept.append((name, head))
    return tuple(out)


def _extract_sections_by_regex(raw_text):
    """Fallback: extract narrative sections via regex.

    Improvement over old approach: skip TOC entries by requiring the match
    to be followed by substantial text (>500 chars before next Item header).
    """
    sections = {}
    # Find ALL occurrences, skip short ones (TOC entries)
    patterns = {
        'item1': r'ITEM\s+1\.?\s+BUSINESS',
        'item1a': r'ITEM\s+1A\.?\s+RISK\s+FACTORS',
        'item7': r'ITEM\s+7\.?\s+MANAGEMENT',
    }
    limits = {'item1': 10000, 'item1a': 15000, 'item7': 30000}

    for key, pattern in patterns.items():
        matches = list(re.finditer(pattern, raw_text, re.IGNORECASE))
        for match in matches:
            start = match.end()
            # Begin after the header line so "ITEM 7. MANAGEMENT'S DISCUSSION..."
            # does not leave "'S DISCUSSION AND ANALYSIS" as the section's first words.
            nl = raw_text.find('\n', start)
            if 0 <= nl - start <= 120:
                start = nl + 1
            candidate = raw_text[start:start + limits[key]]
            # Skip TOC entries: they have dot leaders or are very short before next Item
            if re.search(r'\.{5,}', candidate[:500]):
                continue
            # TOCs from HTML/PDF text have no dot leaders (ADBE): a TOC entry is
            # followed within a few lines by the next "Item N." ALONE on a line,
            # while a real section opens with prose (which may itself cite
            # "Item 7 of our Annual Report" inline — that must not disqualify it).
            if re.search(r'^\s*Item\s+\d{1,2}[A-C]?\.?\s*$', candidate[:300], re.IGNORECASE | re.MULTILINE):
                continue
            # Check it's substantive (not just a header followed by another Item)
            if len(candidate.strip()) > 500:
                sections[key] = candidate
                break

    return sections


def get_sec_sections(ticker, form_type="10-K", cik=None):
    """Fetch and parse SEC filing into structured sections.

    Returns a dict with:
    - 'textblocks': iXBRL tagged tables (segments, debt, SBC allocation, etc.)
    - 'sections': narrative sections (item1, item1a, item7)
    - 'raw_text': full text (for fallback)
    """
    if cik is None:
        cik = get_cik(ticker)
    if not cik:
        return None

    print(f"{Fore.YELLOW}🏛️  Fetching {form_type} (iXBRL Smart Extract) from SEC...{Style.RESET_ALL}")

    try:
        accession, primary_doc, cik_num = _find_filing(cik, form_type)
        if not accession:
            return None

        doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession}/{primary_doc}"
        r_doc = requests.get(doc_url, headers=SEC_HEADERS)

        is_pdf = (r_doc.headers.get('Content-Type', '').lower() == 'application/pdf'
                  or primary_doc.lower().endswith('.pdf'))

        if is_pdf:
            # PDF: can't use iXBRL, fall back to regex
            print(f"{Fore.CYAN}   📄 PDF Detected. Using regex extraction...{Style.RESET_ALL}")
            raw_text = ""
            with io.BytesIO(r_doc.content) as f:
                reader = PdfReader(f)
                for page in reader.pages:
                    raw_text += page.extract_text() + "\n"
                    if len(raw_text) > 300000:
                        break
            return {
                'textblocks': {},
                'sections': _extract_sections_by_regex(raw_text),
                'raw_text': raw_text[:50000],
            }

        # HTML/iXBRL path
        try:
            html = r_doc.content.decode('utf-8')
        except UnicodeDecodeError:
            html = r_doc.content.decode('latin-1')

        soup = BeautifulSoup(html, 'html.parser')
        raw_text = soup.get_text(separator="\n")

        # Layer 2: Extract iXBRL tagged TextBlocks
        textblocks = _extract_textblocks(soup, None)

        # Layer 3: Extract narrative sections via TOC anchors (fallback: regex)
        sections = _extract_sections_by_toc(soup, raw_text)

        return {
            'textblocks': textblocks,
            'sections': sections,
            'raw_text': raw_text[:50000],
        }

    except Exception as e:
        print(f"   ⚠️ SEC extraction failed: {e}")
        return None


# Keep old get_sec_text as a thin wrapper for backward compatibility
def get_sec_text(ticker, form_type="10-K", cik=None):
    """Legacy wrapper: returns flat text from SEC filing."""
    result = get_sec_sections(ticker, form_type, cik=cik)
    if not result:
        return None

    output = ""
    for key in ['item1', 'item1a', 'item7']:
        label = {'item1': 'BUSINESS OVERVIEW', 'item1a': 'RISK FACTORS', 'item7': 'MANAGEMENT DISCUSSION'}
        if key in result.get('sections', {}):
            output += f"\n--- ITEM {key.upper().replace('ITEM', '')}: {label[key]} ---\n"
            output += result['sections'][key][:{'item1': 10000, 'item1a': 15000, 'item7': 30000}[key]]
            output += "\n"

    if len(output) < 1000:
        return result.get('raw_text', '')[:50000]
    return output
    
# --- 3. THE TAVILY LIBRARIAN ---
def _tavily_query(q, max_results=2, content_limit=800, label="SOURCE",
                  topic=None, search_depth="basic", relevance_filter=None):
    """Run a single Tavily search query. Thread-safe.

    Args:
        relevance_filter: optional string. If set, only include results whose title
            or content contains this string (case-insensitive). Useful for filtering
            out wrong-company results from Tavily.
    """
    try:
        # Fetch more results than needed if filtering, so we have enough after filter
        fetch_count = max_results * 3 if relevance_filter else max_results
        kwargs = {"query": q, "search_depth": search_depth, "max_results": fetch_count}
        if topic:
            kwargs["topic"] = topic
        response = tavily.search(**kwargs)
        parts = []
        for r in response.get('results', []):
            # Apply relevance filter if set
            if relevance_filter:
                combined = (r.get('title', '') + ' ' + r.get('content', '')).lower()
                if relevance_filter.lower() not in combined:
                    continue
            parts.append(f"{label}: {r['title']}\n{r['content'][:content_limit]}\n")
            if len(parts) >= max_results:
                break
        return "\n".join(parts)
    except Exception:
        return ""


def get_earnings_transcript_intel(ticker, company_name=None, ceo_name=None, controversy_topic=None):
    """Fetch earnings call transcript highlights, CEO quotes, and controversy responses."""
    print(f"{Fore.CYAN}🎙️  Hunting for Earnings Call Transcript...{Style.RESET_ALL}")
    name = company_name or ticker
    queries = [
        (f"{name} earnings call transcript Q1 {CURRENT_YEAR} full text CEO quotes", "advanced"),
        (f"{name} earnings call Q&A analyst questions {CURRENT_YEAR}", "advanced"),
        (f"{name} earnings call transcript {CURRENT_YEAR} key takeaways", "basic"),
        (f"{name} earnings call management guidance quotes {CURRENT_YEAR}", "basic"),
        (f"{name} earnings call transcript Q4 {LAST_YEAR} CEO quotes results", "basic"),
    ]
    # Controversy-anchored query replaces generic CEO quote search
    if ceo_name and controversy_topic:
        queries.append(
            (f'{name} {ceo_name} responds {controversy_topic} earnings call {CURRENT_YEAR}', "basic"),
        )
    elif ceo_name:
        queries.append(
            (f'{ceo_name} said {name} earnings call {CURRENT_YEAR}', "basic"),
        )
    filter_term = name.split()[0] if company_name else None
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        results = list(pool.map(
            lambda qd: _tavily_query(qd[0], max_results=2, content_limit=2000,
                                     label="TRANSCRIPT", topic="finance",
                                     search_depth=qd[1], relevance_filter=filter_term),
            queries
        ))

    # Deduplicate by content similarity (first 200 chars)
    seen = set()
    unique_results = []
    for r in results:
        if not r:
            continue
        for block in r.split('\nTRANSCRIPT: '):
            key = block[:200].strip()
            if key not in seen:
                seen.add(key)
                unique_results.append(block)
    combined = "\nTRANSCRIPT: ".join(unique_results) if unique_results else ""

    # Append transcript quality marker when controversy query was used
    if controversy_topic and ceo_name:
        # Last query was the controversy one — check if it returned content
        controversy_result = results[-1] if results else ""
        if controversy_result:
            combined += "\n[TRANSCRIPT_QUALITY: CONTROVERSY_DIALOGUE]"
        else:
            combined += "\n[TRANSCRIPT_QUALITY: SUMMARY_ONLY]"

    return combined[:5000]


def get_tavily_strategy(ticker, company_name=None):
    print(f"{Fore.CYAN}🔎 Searching Tavily for Strategy...{Style.RESET_ALL}")
    name = company_name or ticker
    if "." in ticker:
        queries = [
            f"{name} annual report {LAST_YEAR} key risks",
            f"{name} annual report {LAST_YEAR} chairman statement",
            f"{name} competitive moat analysis {CURRENT_YEAR}"
        ]
    else:
        queries = [
            f"{name} competitive moat analysis",
            f"{name} operating income by segment breakdown {CURRENT_YEAR}",
            f"{name} bear case short seller thesis"
        ]

    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        results = pool.map(
            lambda q: _tavily_query(q, max_results=1, content_limit=600, label="SOURCE"),
            queries
        )
    return "\n".join(r for r in results if r)

NON_MONETARY_FACTS = {'shares_outstanding', 'buyback_shares'}


def _to_price_currency(forensic_data, fx_rate):
    """Scale monetary facts by fx_rate, leaving share counts alone."""
    if not forensic_data or fx_rate == 1.0:
        return forensic_data
    forensic_data['yearly'] = {
        end: {k: (v if k in NON_MONETARY_FACTS else v * fx_rate) for k, v in row.items()}
        for end, row in forensic_data.get('yearly', {}).items()
    }
    dates = forensic_data.get('sorted_dates') or []
    forensic_data['latest'] = forensic_data['yearly'].get(dates[0], {}) if dates else {}
    return forensic_data


def extract_yf_forensic(stock, info):
    """Extract forensic data from yfinance when XBRL is unavailable.

    Returns data in the same format as get_xbrl_facts() so format_forensic_block
    can consume it identically.
    """
    # yfinance names the share count inconsistently across issuers; keep the
    # info payload as a fallback so the forensic block never prints SHARES 0M.
    _shares_from_info = (info or {}).get('sharesOutstanding')
    fin = stock.financials
    bs = stock.balance_sheet
    cf = stock.cashflow

    if fin.empty or bs.empty or cf.empty:
        return None

    def safe_get(df, key, date=None):
        try:
            if date is not None:
                return df.loc[key][date]
            return df.loc[key].iloc[0]
        except Exception:
            return 0

    yearly = {}
    for date in fin.columns[:5]:  # Up to 5 years
        year_key = date.strftime('%Y-%m-%d')
        d = {}
        d['revenue'] = safe_get(fin, _revenue_label(fin), date)
        d['net_income'] = safe_get(fin, 'Net Income', date)
        d['operating_income'] = safe_get(fin, 'Operating Income', date) or safe_get(fin, 'EBIT', date)
        d['sga_expense'] = safe_get(fin, 'Selling General And Administration', date)
        d['rd_expense'] = safe_get(fin, 'Research And Development', date)
        d['operating_expense'] = safe_get(fin, 'Operating Expense', date)
        d['gross_profit'] = safe_get(fin, 'Gross Profit', date)

        # Balance sheet
        d['accounts_receivable'] = safe_get(bs, 'Accounts Receivable', date)
        d['total_debt_par'] = safe_get(bs, 'Total Debt', date)
        d['shares_outstanding'] = _resolve_shares_outstanding(
            safe_get(bs, 'Ordinary Shares Number', date) or safe_get(bs, 'Share Issued', date),
            _shares_from_info)
        d['goodwill'] = safe_get(bs, 'Goodwill', date)
        d['inventory'] = safe_get(bs, 'Inventory', date)
        d['accounts_payable'] = safe_get(bs, 'Accounts Payable', date)
        d['cost_of_goods_sold'] = safe_get(fin, 'Cost Of Revenue', date)
        d['long_term_debt'] = safe_get(bs, 'Long Term Debt', date) or safe_get(bs, 'Long Term Debt And Capital Lease Obligation', date)

        # Cash flow
        d['sbc'] = safe_get(cf, 'Stock Based Compensation', date)
        d['depreciation_amortization'] = safe_get(cf, 'Depreciation And Amortization', date)
        d['buyback_cashflow'] = safe_get(cf, 'Repurchase Of Capital Stock', date)

        yearly[year_key] = d

    sorted_dates = sorted(yearly.keys(), reverse=True)
    return {
        'yearly': yearly,
        'sorted_dates': sorted_dates,
        'latest': yearly[sorted_dates[0]] if sorted_dates else {},
        'source': 'yfinance',
    }


def format_forensic_block(xbrl_data, c_sym='$'):
    """Format XBRL or yfinance forensic data into the dossier forensic block.

    Produces structured tables for: SBC trends, AR trends, share count history,
    debt summary, and R&D expense.
    """
    if not xbrl_data:
        return "(Forensic Data Not Available)"

    yearly = xbrl_data.get('yearly', {})
    dates = xbrl_data.get('sorted_dates', [])[:5]
    source = xbrl_data.get('source', 'SEC XBRL')

    if not dates:
        return "(No Annual Forensic Data)"

    lines = []

    # Goodwill alert: detect >50% YoY change
    if len(dates) >= 2:
        gw_latest = yearly[dates[0]].get('goodwill', 0)
        gw_prior = yearly[dates[1]].get('goodwill', 0)
        if gw_prior > 0 and gw_latest > 0:
            gw_change = gw_latest - gw_prior
            gw_pct = (gw_change / gw_prior) * 100
            if abs(gw_pct) > 50:
                lines.append(
                    f"⚠️ GOODWILL ALERT: {c_sym}{gw_change/1e9:+.1f}B YoY "
                    f"({gw_pct:+.0f}%) — see Acquisition Notes below\n"
                )

    lines.append(f"--- 🔬 FORENSIC BLOCK ({source.upper()}) ---")

    # XBRL issuers file the share count under several concepts that mean
    # different things (issued includes treasury, outstanding does not). When a
    # series switches basis mid-stream the jump looks like a huge buyback that
    # never happened — OTIS resolved 435-439M for 2021-24 and 393M for 2025.
    _share_series = [yearly[d].get('shares_outstanding') or 0 for d in dates]
    _jumps = [abs(a - b) / b for a, b in zip(_share_series, _share_series[1:])
              if a and b]
    if _jumps and max(_jumps) > 0.08:
        lines.append(
            "⚠️ SHARE COUNT BASIS INCONSISTENT — the series below jumps "
            f"{max(_jumps)*100:.0f}% year-over-year, which usually means it "
            "switches between shares ISSUED and shares OUTSTANDING rather than "
            "reflecting a real change in float. Do NOT derive buybacks or "
            "dilution from these deltas; source the count from the filings.\n")

    lines.append("| YEAR | SBC | SBC/Rev% | ACCTS REC | SHARES (M) | DEBT | R&D | GOODWILL |")
    lines.append("|------|-----|----------|-----------|------------|------|-----|----------|")
    for date in dates:
        d = yearly[date]
        year = date[:4]
        sbc = d.get('sbc', 0)
        rev = d.get('revenue', 0)
        ar = d.get('accounts_receivable', 0)
        shares = d.get('shares_outstanding', 0)
        # A count we could not source must read as missing. Rendering it as
        # "0M" reads as a real zero: on ACN an expert took it at face value
        # and triangulated ~668M from ownership percentages against a true 632.4M.
        shares_cell = f"{shares/1e6:.0f}M" if shares else "n/a"
        debt = d.get('total_debt_par', d.get('long_term_debt', 0))
        rd = d.get('rd_expense', 0)
        gw = d.get('goodwill', 0)

        # Same rule as the share count: a ratio we cannot compute must read as
        # missing. NXPI's XBRL dict carried no revenue and this rendered 0.0%,
        # which says 'stock comp is immaterial' about a ~3.6%-of-revenue charge.
        sbc_cell = f"{sbc / rev * 100:.1f}%" if rev and rev > 0 else "n/a"
        # Receivables, debt and goodwill too: FMX's unmapped IFRS concepts
        # rendered "$0.00B" and every expert had to discover it meant unsourced.
        def money(v, places=2):
            return f"{c_sym}{v/1e9:.{places}f}B" if v else "n/a"
        lines.append(
            f"| {year} | {c_sym}{sbc/1e9:.2f}B | {sbc_cell} "
            f"| {money(ar)} | {shares_cell} "
            f"| {money(debt)} | {c_sym}{rd/1e9:.2f}B | {money(gw, 1)} |"
        )

    latest_shares = xbrl_data.get('latest_shares')
    if latest_shares and latest_shares.get('value') is not None:
        share_line = (
            f"\nLATEST FILED SHARE COUNT: {latest_shares['value']/1e6:.1f}M "
            f"as of {latest_shares.get('end', '')} "
            f"({latest_shares.get('form', '')} cover, filed {latest_shares.get('filed', '')})"
        )
        fy_end_shares = yearly[dates[0]].get('shares_outstanding') if dates else 0
        if fy_end_shares:
            pct = (latest_shares['value'] - fy_end_shares) / fy_end_shares * 100
            share_line += f" — vs FY-end {fy_end_shares/1e6:.0f}M: {pct:+.1f}%"
        lines.append(share_line)

    latest = xbrl_data.get('latest', {})
    amort = latest.get('amortization_intangibles', 0)
    if amort:
        lines.append(f"\nAmortization of Intangibles (Latest): {c_sym}{amort/1e6:.0f}M")

    dep = latest.get('depreciation_amortization', 0)
    if dep:
        lines.append(f"Total D&A (Latest): {c_sym}{dep/1e6:.0f}M")

    # Working Capital block
    has_inventory = any(yearly[d].get('inventory', 0) > 0 for d in dates)
    if has_inventory:
        lines.append(f"\n--- 🏭 WORKING CAPITAL ---")
        lines.append("| YEAR | INVENTORY | ACCTS PAY | COGS | DIO | DPO |")
        lines.append("|------|-----------|-----------|------|-----|-----|")
        for date in dates:
            d = yearly[date]
            inv = d.get('inventory', 0)
            ap = d.get('accounts_payable', 0)
            cogs = d.get('cost_of_goods_sold', 0)
            dio = (inv / cogs * 365) if cogs > 0 else 0
            year = date[:4]
            ap_cell = f"{c_sym}{ap/1e9:.2f}B" if ap else "n/a"
            dpo_cell = f"{ap / cogs * 365:.0f}" if ap and cogs > 0 else "n/a"
            lines.append(
                f"| {year} | {c_sym}{inv/1e9:.2f}B | {ap_cell} "
                f"| {c_sym}{cogs/1e9:.2f}B | {dio:.0f} | {dpo_cell} |"
            )
    else:
        lines.append(f"\n--- 🏭 WORKING CAPITAL ---")
        lines.append("INVENTORY: N/A (fabless model — no physical inventory)")

    return "\n".join(lines)


def format_textblocks(textblocks):
    """Format iXBRL textblock data into dossier sections."""
    if not textblocks:
        return ""

    output = ""
    labels = {
        'segment_table': '📊 SEGMENT PROFITABILITY (from 10-K)',
        'debt_schedule': '💳 DEBT MATURITY SCHEDULE (from 10-K)',
        'sbc_allocation': '💰 SBC BY DEPARTMENT (from 10-K)',
        'revenue_disaggregation': '📈 REVENUE DISAGGREGATION (from 10-K)',
        'eps_table': '📉 EPS BREAKDOWN (from 10-K)',
        'treasury_stock': '🔄 TREASURY STOCK / BUYBACKS (from 10-K)',
        'goodwill_table': '🏦 GOODWILL (from 10-K)',
        'acquisitions': '🏦 ACQUISITIONS / BUSINESS COMBINATIONS (from 10-K)',
        'acquisition_schedule': '🏦 ACQUISITION DETAILS (from 10-K)',
        'acquisition_assets': '🏦 ACQUIRED ASSETS & LIABILITIES (from 10-K)',
    }

    for key, label in labels.items():
        if key in textblocks:
            output += f"\n--- {label} ---\n{textblocks[key]}\n"

    return output


def format_buyback_analysis(xbrl_data):
    """Format share buyback analysis from XBRL data.

    Uses buyback_value/buyback_shares if available (XBRL tagged).
    Falls back to computing avg price from share count deltas + cashflow.
    """
    if not xbrl_data:
        return ""

    yearly = xbrl_data.get('yearly', {})
    dates = xbrl_data.get('sorted_dates', [])[:5]

    if len(dates) < 2:
        return ""

    lines = []
    has_data = False

    # Try XBRL direct data first, then fall back to share count delta method
    rows = []
    for i, date in enumerate(dates[:-1]):  # Skip last year (need next year for delta)
        d = yearly[date]
        year = date[:4]
        value = d.get('buyback_value') or d.get('buyback_cashflow', 0)
        shares_bought = d.get('buyback_shares', 0)

        if value and shares_bought:
            # Direct XBRL data available
            avg_price = abs(value) / shares_bought
            rows.append(f"| {year} | ${abs(value)/1e9:.2f}B | {shares_bought/1e6:.1f}M | ${avg_price:.2f} |")
            has_data = True
        elif value:
            # Have cashflow but not shares — compute from share count delta
            next_date = dates[i + 1]
            shares_now = d.get('shares_outstanding', 0)
            shares_prev = yearly.get(next_date, {}).get('shares_outstanding', 0)
            if shares_prev > shares_now and shares_now > 0:
                shares_delta = shares_prev - shares_now
                avg_price = abs(value) / shares_delta
                rows.append(f"| {year} | ${abs(value)/1e9:.2f}B | ~{shares_delta/1e6:.1f}M* | ~${avg_price:.0f}* |")
                has_data = True
            else:
                rows.append(f"| {year} | ${abs(value)/1e9:.2f}B | N/A | N/A |")
                has_data = True

    if not has_data:
        # Fix 4: Check for dilution instead of buybacks
        first = yearly.get(dates[0], {}).get('shares_outstanding', 0)
        last = yearly.get(dates[-1], {}).get('shares_outstanding', 0)
        if first > 0 and last > 0 and first > last:
            dilution_pct = ((first - last) / last) * 100
            years_span = len(dates) - 1
            annual_dilution = dilution_pct / years_span if years_span > 0 else dilution_pct
            lines = ["--- 📈 DILUTION ANALYSIS ---"]
            lines.append(f"Shares: {last/1e6:.0f}M ({dates[-1][:4]}) → {first/1e6:.0f}M ({dates[0][:4]})")
            lines.append(f"Total dilution: {dilution_pct:.1f}% over {years_span} years ({annual_dilution:.1f}%/yr)")
            lines.append("⚠️ NOT a cannibal — share count INCREASING (SBC dilution or equity issuance)")
            return "\n".join(lines)
        return ""

    lines.append("--- 🔄 BUYBACK ANALYSIS ---")
    lines.append("| YEAR | $ Repurchased | Shares Bought | Avg Price Paid |")
    lines.append("|------|--------------|---------------|----------------|")
    lines.extend(rows)
    lines.append("*Estimated from share count change (includes SBC issuance offset)")
    lines.append("⚠️ BUYBACK AVG PRICE IS ESTIMATED — derived from share count delta, NOT actual repurchase data. Do not treat as precise evidence of capital allocation quality.")

    return "\n".join(lines)


def _parse_sbc_by_dept(sbc_text):
    """Parse SBC allocation text into per-department amounts (in millions)."""
    if not sbc_text:
        return {}
    result = {}
    patterns = {
        'rd': r'(?:Research and development|R&D)\D*([\d,]+)',
        'sm': r'(?:Sales and marketing|S&M)\D*([\d,]+)',
        'ga': r'(?:General and administrative|G&A)\D*([\d,]+)',
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, sbc_text, re.IGNORECASE)
        if match:
            result[key] = float(match.group(1).replace(',', ''))
    return result


def format_opex_breakdown(xbrl_data, sbc_allocation_text=None, c_sym='$'):
    """Format operating expense breakdown, with SBC subtracted to show cash OpEx."""
    if not xbrl_data:
        return ""

    yearly = xbrl_data.get('yearly', {})
    dates = xbrl_data.get('sorted_dates', [])[:5]

    # Check if we have any OpEx data
    has_opex = any(
        'rd_expense' in yearly.get(d, {}) or 'sga_expense' in yearly.get(d, {})
        for d in dates
    )
    if not has_opex:
        return ""

    sbc_dept = _parse_sbc_by_dept(sbc_allocation_text) if sbc_allocation_text else {}

    lines = []
    lines.append(f"--- 💼 OPEX BREAKDOWN ({xbrl_data.get('source', 'SEC XBRL').upper()}) ---")
    lines.append("| YEAR | R&D | SGA | R&D ex-SBC* | SGA ex-SBC* |")
    lines.append("|------|-----|-----|-------------|-------------|")
    for date in dates:
        d = yearly[date]
        year = date[:4]
        rd = d.get('rd_expense', 0)
        sga = d.get('sga_expense', 0)
        # Only apply SBC subtraction for the latest year (textblock data is typically latest only)
        rd_str = f"{c_sym}{rd/1e9:.2f}B" if rd else "N/A"
        sga_str = f"{c_sym}{sga/1e9:.2f}B" if sga else "N/A"

        if date == dates[0] and sbc_dept:
            rd_ex = rd - sbc_dept.get('rd', 0) * 1e6 if rd else 0
            sga_ex = sga - (sbc_dept.get('sm', 0) + sbc_dept.get('ga', 0)) * 1e6 if sga else 0
            rd_ex_str = f"{c_sym}{rd_ex/1e9:.2f}B" if rd_ex else "N/A"
            sga_ex_str = f"{c_sym}{sga_ex/1e9:.2f}B" if sga_ex else "N/A"
        else:
            rd_ex_str = "-"
            sga_ex_str = "-"

        lines.append(f"| {year} | {rd_str} | {sga_str} | {rd_ex_str} | {sga_ex_str} |")

    if sbc_dept:
        lines.append(f"*SBC subtracted (latest year): R&D ${sbc_dept.get('rd', 0):.0f}M, "
                     f"S&M ${sbc_dept.get('sm', 0):.0f}M, G&A ${sbc_dept.get('ga', 0):.0f}M")
    return "\n".join(lines)


def get_nrr_intel(ticker, company_name=None):
    """Search for Net Revenue Retention / NRR metrics. Best-effort."""
    print(f"{Fore.CYAN}📊 Searching for NRR/Retention data...{Style.RESET_ALL}")
    name = company_name or ticker
    filter_term = name.split()[0] if company_name else None
    queries = [
        f"{name} net revenue retention NRR {CURRENT_YEAR}",
        f"{name} net dollar retention customer expansion churn rate {CURRENT_YEAR}",
    ]
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        results = pool.map(
            lambda q: _tavily_query(q, max_results=2, content_limit=1000,
                                    label="NRR", topic="finance",
                                    relevance_filter=filter_term),
            queries
        )
    return "\n".join(r for r in results if r)


def get_competitive_intel(ticker, item1_text=None, item1a_text=None, company_name=None):
    """Search for competitive intelligence. Extracts competitor names from SEC text if available."""
    print(f"{Fore.CYAN}🏟️  Searching for Competitive Intelligence...{Style.RESET_ALL}")
    name = company_name or ticker
    queries = [
        f"{name} competitors market share revenue {CURRENT_YEAR}",
        f"{name} competitive landscape total addressable market {CURRENT_YEAR}",
    ]
    # Extract competitor names from 10-K text — broader patterns
    if item1_text or item1a_text:
        combined = (item1_text or '') + ' ' + (item1a_text or '')
        # Multiple patterns to catch different phrasings
        patterns = [
            r'(?:compete|competing|competitor|competition)\w*\s+(?:with\s+|include[sd]?\s+|from\s+|such as\s+)([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)',
            r'(?:companies such as|including)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)',
            r'([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)\s+(?:is a|are)\s+(?:major\s+)?competitor',
        ]
        competitors = []
        for pattern in patterns:
            matches = re.findall(pattern, combined, re.IGNORECASE)
            competitors.extend(matches)
        # Deduplicate, filter noise words, limit to 3
        noise = {'The', 'Our', 'We', 'These', 'This', 'Such', 'Other', 'Any', 'Each', 'For', 'If', 'In', 'As', 'New'}
        competitors = [c for c in dict.fromkeys(competitors) if c not in noise][:3]
        for comp in competitors:
            queries.append(f"{comp} revenue {CURRENT_YEAR} market share")

    # No relevance_filter here — we're searching for COMPETITOR data, not our own company
    with ThreadPoolExecutor(max_workers=max(len(queries), 1)) as pool:
        results = pool.map(
            lambda q: _tavily_query(q, max_results=2, content_limit=1000,
                                    label="COMPETITOR", topic="finance"),
            queries
        )
    return "\n".join(r for r in results if r)


def get_product_economics(ticker, company_name=None):
    """Search for product-level unit economics. Best-effort."""
    print(f"{Fore.CYAN}🔬 Searching for Product Unit Economics...{Style.RESET_ALL}")
    name = company_name or ticker
    filter_term = name.split()[0] if company_name else None
    queries = [
        f"{name} product margins unit economics gross margin by product {CURRENT_YEAR}",
        f"{name} segment profitability product line contribution {CURRENT_YEAR}",
    ]
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        results = pool.map(
            lambda q: _tavily_query(q, max_results=2, content_limit=1500,
                                    label="UNIT_ECON", topic="finance",
                                    relevance_filter=filter_term),
            queries
        )
    return "\n".join(r for r in results if r)


def _scan_for_nrr(item7_text):
    """Scan MD&A text for Net Revenue Retention mentions. Returns matched context or empty string."""
    if not item7_text:
        return ""
    pattern = re.compile(
        r'(net\s+(?:revenue|dollar)\s+retention|NRR|gross\s+retention|customer\s+expansion)',
        re.IGNORECASE
    )
    matches = list(pattern.finditer(item7_text))
    if not matches:
        return ""
    parts = []
    for match in matches[:3]:
        start = max(0, match.start() - 200)
        end = min(len(item7_text), match.end() + 300)
        parts.append(item7_text[start:end].strip())
    return "NRR FROM 10-K MD&A:\n" + "\n---\n".join(parts)


def _fetch_yf(ticker):
    """Fetch yfinance Ticker and info. Thread-safe helper for parallel execution."""
    stock = yf.Ticker(ticker)
    info = stock.info
    return stock, info


# --- 4. THE DOSSIER BUILDER ---
def _get_narrative_fallbacks(company_name, pool):
    """Fetch narrative data from Tavily when SEC filings are unavailable (non-US companies)."""
    print(f"{Fore.CYAN}📄 Fetching narrative data from web (non-US fallback)...{Style.RESET_ALL}")
    filter_term = company_name.split()[0]
    queries = {
        'item1': (f"{company_name} annual report business overview strategy {CURRENT_YEAR}", 10000),
        'item1a': (f"{company_name} annual report risk factors principal risks {CURRENT_YEAR}", 10000),
        'item7': (f"{company_name} annual results financial review revenue profit {CURRENT_YEAR}", 15000),
    }
    futures = {}
    for key, (query, limit) in queries.items():
        futures[key] = pool.submit(
            _tavily_query, query, 3, limit, "NARRATIVE",
            "finance", "advanced", filter_term
        )
    return {k: f.result() for k, f in futures.items()}


LENDER_INDUSTRY_MARKERS = ('bank', 'credit', 'lending', 'consumer financ',
                           'mortgage', 'insurance', 'capital markets')
LENDER_FACT_MARKERS = ('net_interest_income', 'loans_and_advances',
                       'interest_revenue', 'allowance_for_credit_losses')


def _is_lender(info, forensic_data):
    """True when the balance sheet, not the income statement, drives economics.

    Sector metadata alone is not enough: yfinance classifies Kaspi.kz as
    'Technology / Software - Infrastructure' despite a multi-billion loan book,
    which is how a Kazakh bank drew Snowflake and MongoDB as peers. A loan-book
    fact in the filings outranks the label.
    """
    sector = (info.get('sector') or '').lower()
    industry = (info.get('industry') or '').lower()
    if 'financial' in sector:
        return True
    if any(m in industry for m in LENDER_INDUSTRY_MARKERS):
        return True
    latest = (forensic_data or {}).get('latest', {}) or {}
    return any(latest.get(m) for m in LENDER_FACT_MARKERS)


def _derive_cost_stickiness(forensic_data):
    """Derive fixed/variable cost ratios from historical revenue decline years.

    Scans the company's financial history for a year where revenue declined.
    Uses actual cost behavior during that decline to estimate stickiness.
    Returns (dict of {cost_category: fixed_pct}, source_year or None).
    """
    defaults = {
        'rd_expense': 0.70,
        'sga_expense': 0.80,
        'cost_of_goods_sold': 0.10,
        'sbc': 0.90,
    }

    yearly = forensic_data.get('yearly', {})
    dates = forensic_data.get('sorted_dates', [])
    if len(dates) < 2:
        return defaults, None

    # Find a year where revenue declined or operating income crashed vs prior year
    for i in range(len(dates) - 1):
        curr_rev = yearly[dates[i]].get('revenue', 0)
        prev_rev = yearly[dates[i + 1]].get('revenue', 0)

        OI_CRASH_THRESHOLD = 0.70  # 30%+ operating income decline = crash year

        curr_oi = yearly[dates[i]].get('operating_income', 0)
        prev_oi = yearly[dates[i + 1]].get('operating_income', 0)

        revenue_declined = prev_rev > 0 and curr_rev < prev_rev
        oi_crashed = prev_oi > 0 and curr_oi < prev_oi * OI_CRASH_THRESHOLD

        if (revenue_declined or oi_crashed) and prev_rev > 0:
            rev_change_pct = (curr_rev - prev_rev) / prev_rev  # negative
            ratios = {}
            for cost_key in defaults:
                curr_cost = yearly[dates[i]].get(cost_key, 0)
                prev_cost = yearly[dates[i + 1]].get(cost_key, 0)
                if prev_cost > 0 and rev_change_pct != 0:
                    cost_change_pct = (curr_cost - prev_cost) / prev_cost
                    fixed_pct = 1.0 - max(0, (cost_change_pct / rev_change_pct))
                    ratios[cost_key] = max(0.3, min(1.0, fixed_pct))
                else:
                    ratios[cost_key] = defaults[cost_key]
            return ratios, dates[i][:4]

    return defaults, None


_COUNTRY_RISK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "country_risk_premiums.json")
# Yahoo's `country` spelling → the row name in Damodaran's table
_COUNTRY_ALIASES = {"South Korea": "Korea", "Czechia": "Czech Republic", "Türkiye": "Turkey",
                    "North Macedonia": "Macedonia", "Eswatini": "Swaziland", "Macau": "Macao"}


def build_cost_of_equity_block(country, risk_free, currency=None, local_risk_free=None, geography=None):
    """A sourced hurdle: the US 10-year plus the country's total equity risk
    premium from Damodaran's January table, in USD terms at a beta of one.

    YUMC (2026-09-26) is why: the refine step wrote the China hurdle from
    judgment, and it moved from 10.2% to 14% across review passes — ~$14 of
    value on one unsourced number. Anything added on top is the council's
    JUDGMENT and must be named as such.

    MC.PA (2026-10-04) is why a non-USD price also gets a LOCAL line: the
    dossier valued LVMH in EUR against a 10.3% hurdle built on the US 10-year,
    and its own memo said the USD leg overstated a EUR hurdle it could not size.
    `local_risk_free` is local_ten_year(currency): (rate, source) or None.

    RACE (2026-10-05) is why `geography` (get_revenue_geography) adds a
    revenue-weighted CRP: Italy's 2.46% on HQ alone moved Ferrari's value from
    $278 to $186, and without the split the council could only bracket it.
    """
    with open(_COUNTRY_RISK, encoding="utf-8") as f:
        table = json.load(f)
    tag = f"[DATA: Damodaran, {table['edition']}]"
    mature = table["mature_market_erp"]
    local = currency if currency and currency != "USD" else None
    lines = ["    --- 🌍 COST OF EQUITY INPUTS ---",
             f"    COUNTRY: {country or 'not reported'} (headquarters, per Yahoo — check where the revenue is)",
             f"    US 10-year: {f'{risk_free:.2%}' if risk_free is not None else 'unavailable'} [LIVE: ^TNX]"]
    if local:
        lines.append(f"    {local} 10-year: {local_risk_free[0]:.2%} [LIVE: {local_risk_free[1]}]" if local_risk_free
                     else f"    {local} 10-year: unavailable — state one; do not substitute the US rate.")
    lines.append(f"    Mature-market equity risk premium: {mature:.2%} {tag}")
    crp = table["country_risk_premium"].get(_COUNTRY_ALIASES.get(country, country)) if country else None
    if crp is None:
        lines.append(f"    Country risk premium: not in the Damodaran table for '{country}' — state and justify one.")
    else:
        lines += [f"    Country risk premium: {crp:.2%} {tag}",
                  f"    Total equity risk premium: {mature + crp:.2%}"]
        if risk_free is not None:
            lines.append(f"    USD COST OF EQUITY (beta 1): {risk_free + mature + crp:.2%}")
        if local and local_risk_free:
            lines.append(f"    LOCAL ({local}) COST OF EQUITY (beta 1): {local_risk_free[0] + mature + crp:.2%} "
                         f"— the hurdle for a valuation in {local}, the currency this dossier's figures are in.")
    if geography and geography.get("rows"):
        lines += _revenue_weighted_crp_lines(geography, table["country_risk_premium"], table["edition"], country,
                                             crp, mature, risk_free, local, local_risk_free)
    elif crp is not None:
        lines.append(f"    Revenue geography unavailable — bracket the CRP between 0% and the HQ premium ({crp:.2%}) "
                     "and state which end you use and why.")
    # NESN.SW, 2026-10-05: a 4.70% CHF hurdle less a USD-ish 3% growth is a
    # 1.7-point spread, ~59x cash. In stable growth a business cannot outgrow
    # its own currency's economy; the risk-free rate is the proxy (Damodaran).
    cap = local_risk_free[0] if local and local_risk_free else (risk_free if currency == "USD" else None)
    if cap is not None:
        lines.append(f"    PERPETUAL GROWTH CAP ({currency}): g ≤ {cap:.2%} — perpetual growth is stated in "
                     f"{currency}, like the hurdle, and cannot outgrow the {currency} risk-free rate; "
                     "any g above it is JUDGMENT: name it and size it.")
    if local and local_risk_free:
        lines.append("    Any premium above this (capital controls, VIE, governance) is JUDGMENT: name it and size it. "
                     f"The {local} 10-year already carries the {local} inflation gap; do not add one.")
    else:
        lines.append("    Any premium above this (capital controls, VIE, governance, a non-USD price's inflation gap) "
                     "is JUDGMENT: name it and size it.")
    return "\n".join(lines)


# --- Revenue by geography: the filing's own XBRL instance -------------------
# RACE, 2026-10-05: Italy's 2.46% CRP, keyed on headquarters, moved Ferrari's
# hurdle from 9.5% to 12% and its value from $278 to $186; the memo had "no
# revenue-by-region table". companyfacts has no dimensions and yfinance has no
# geography, but the filing's XBRL instance (`*_htm.xml`) tags revenue on a
# geographic axis (srt:StatementGeographicalAxis, ifrs-full:GeographicalAreasAxis)
# or on segment axes whose members are regions (MCD, NKE).
_REVENUE_CONCEPTS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                     "RevenueFromContractWithCustomerIncludingAssessedTax", "Revenue",
                     "RevenueFromContractsWithCustomers")
_GEO_AXES = ("StatementGeographicalAxis", "GeographicalAreasAxis")
_SEGMENT_AXES = ("StatementBusinessSegmentsAxis", "SubsegmentsAxis", "SegmentsAxis")
_GEO_WORDS = re.compile(r"america|europe|emea|asia|apac|apla|pacific|china|japan|africa|middle east|"
                        r"international|region|countr|domestic|foreign|rest of|world|latin|\bus\b|united states",
                        re.I)
# XBRL `country:` members (ISO 3166 alpha-2) → the row name in Damodaran's table
_ISO_COUNTRY = {"US": "United States", "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "AR": "Argentina",
                "CL": "Chile", "CO": "Colombia", "PE": "Peru", "GB": "United Kingdom", "IE": "Ireland",
                "FR": "France", "DE": "Germany", "IT": "Italy", "ES": "Spain", "PT": "Portugal",
                "NL": "Netherlands", "BE": "Belgium", "LU": "Luxembourg", "CH": "Switzerland", "AT": "Austria",
                "SE": "Sweden", "NO": "Norway", "DK": "Denmark", "FI": "Finland", "PL": "Poland",
                "CZ": "Czech Republic", "GR": "Greece", "TR": "Turkey", "RU": "Russia", "IL": "Israel",
                "AE": "United Arab Emirates", "SA": "Saudi Arabia", "ZA": "South Africa", "EG": "Egypt",
                "CN": "China", "HK": "Hong Kong", "TW": "Taiwan", "MO": "Macao", "JP": "Japan", "KR": "Korea",
                "IN": "India", "SG": "Singapore", "AU": "Australia", "NZ": "New Zealand", "ID": "Indonesia",
                "TH": "Thailand", "MY": "Malaysia", "PH": "Philippines", "VN": "Vietnam"}
# Filing regions → the countries in Damodaran's table whose simple average
# stands in for them. First match wins, on the label with any "excluding …"
# clause removed; the excluded countries leave the basket. A region dominated by
# one economy is that country (Americas/North America → United States: the US is
# most of it for the SEC filers this reads). Baskets are the region's largest
# economies, unweighted — an audit-friendly proxy, not a GDP model. Anything not
# matched here or by a country name is UNMAPPED and charged the HQ premium.
_EUROPE = ("France", "Germany", "Italy", "Netherlands", "Spain", "Switzerland", "United Kingdom")
_APAC = ("Japan", "Korea", "Australia", "Singapore", "India")
_LATAM = ("Brazil", "Mexico", "Argentina", "Chile", "Colombia", "Peru")
_REGION_PROXIES = [
    (r"greater china|mainland china|china.*hong kong", "Greater China", ("China", "Hong Kong", "Taiwan")),
    (r"\bapla\b|asia pacific and latin america", "APAC and Latin America", _APAC + _LATAM),
    (r"latin america|south america", "Latin America", _LATAM),
    (r"\bapac\b|asia|pacific", "APAC", _APAC),
    (r"\bemea\b|europe", "Europe", _EUROPE),
    (r"america", "United States", ("United States",)),
    (r"^us\b|united states", "United States", ("United States",)),
]
_UNALLOCATED = "Not allocated to a region in the filing"


def _member_label(member):
    """`race:EMEAExcludingItalyMember` → 'EMEA excluding Italy'; `country:IT` → 'Italy'."""
    prefix, _, name = member.partition(":")
    if prefix == "country":
        return _ISO_COUNTRY.get(name, name)
    name = re.sub(r"(Segment)?Member$", "", name)
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name).split()
    return " ".join(w.lower() if w in ("And", "Excluding", "Of", "The") else w for w in words)


def _is_geographic(axis, label, table):
    return (axis in _GEO_AXES or bool(_GEO_WORDS.search(label))
            or any(re.search(rf"\b{re.escape(c)}\b", label, re.I) for c in table))


def _nested(pick, baskets):
    """True when two members' CRP baskets share a country — Ferrari's US
    inside its Americas, Germany inside EMEA: one is part of the other."""
    seen = set()
    for label, _ in pick:
        basket = baskets[label]
        if basket & seen:
            return True
        seen |= basket
    return False


def _best_partition(members, total, table):
    """The subset of one axis's members that best adds up to total revenue:
    the closest sum (exact = within 0.1%), then the most members; else the
    largest sum covering at least 90%. Subsets with nested members are skipped
    (RACE: US + Americas + … came within 0.02% of revenue by coincidence).
    None when nothing covers 90%."""
    members = sorted(members, key=lambda m: -m[1])[:16]
    baskets = {label: set((_proxy_basket(label, table) or (None, ()))[1]) for label, _ in members}
    best, best_key = None, None
    for mask in range(1, 1 << len(members)):
        pick = [m for i, m in enumerate(members) if mask >> i & 1]
        cover = sum(v for _, v in pick) / total
        if len(pick) < 2 or not 0.9 <= cover <= 1.001 or _nested(pick, baskets):
            continue
        key = _partition_key(pick, total)
        if best_key is None or key > best_key:
            best, best_key = pick, key
    return best


def _partition_key(pick, total):
    cover = sum(v for _, v in pick) / total
    exact = cover >= 0.999
    return exact, -round(abs(1 - cover), 4) if exact else cover, len(pick)


def _xbrl_contexts(root):
    xbrli, xbrldi = "{http://www.xbrl.org/2003/instance}", "{http://xbrl.org/2006/xbrldi}"
    contexts = {}
    for c in root.iter(f"{xbrli}context"):
        period = c.find(f"{xbrli}period")
        start, end = period.find(f"{xbrli}startDate"), period.find(f"{xbrli}endDate")
        if start is None or end is None:
            continue
        dims = tuple((m.get("dimension", "").split(":")[-1], (m.text or "").strip())
                     for m in c.iter(f"{xbrldi}explicitMember"))
        contexts[c.get("id")] = (dims, start.text.strip(), end.text.strip())
    units = {u.get("id"): (u.findtext(f".//{xbrli}measure") or "").split(":")[-1]
             for u in root.iter(f"{xbrli}unit")}
    return contexts, units


def _annual(start, end):
    return 330 <= (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days <= 380


def parse_revenue_geography(xml_bytes):
    """The latest fiscal year's revenue by region from an XBRL instance:
    {'period_end', 'currency', 'total', 'rows': [(label, amount)], 'unallocated'},
    or None when no geographic split covers 90% of revenue. Never raises."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_bytes)
        contexts, units = _xbrl_contexts(root)
        with open(_COUNTRY_RISK, encoding="utf-8") as f:
            table = json.load(f)["country_risk_premium"]
        facts = []
        for el in root:
            concept = el.tag.split("}")[-1]
            if concept in _REVENUE_CONCEPTS and el.get("contextRef") in contexts and (el.text or "").strip():
                dims, start, end = contexts[el.get("contextRef")]
                facts.append((concept, dims, start, end, float(el.text), units.get(el.get("unitRef"), "")))
        for concept in _REVENUE_CONCEPTS:
            totals = [f for f in facts if f[0] == concept and not f[1] and _annual(f[2], f[3])]
            if not totals:
                continue
            _, _, start, end, total, currency = max(totals, key=lambda f: f[3])
            families = {}
            for c, dims, s, e, value, _ in facts:
                if c != concept or (s, e) != (start, end):
                    continue
                for axis, member in dims:
                    label = _member_label(member)
                    if (axis in _GEO_AXES or axis in _SEGMENT_AXES) and _is_geographic(axis, label, table):
                        rest = frozenset(d for d in dims if d[0] != axis)
                        families.setdefault((axis, rest), {})[label] = value
            picks = [p for p in (_best_partition(list(m.items()), total, table) for m in families.values()) if p]
            if not picks:
                continue
            pick = max(picks, key=lambda p: _partition_key(p, total))
            covered = sum(v for _, v in pick)
            return {"period_end": end, "currency": currency, "total": total,
                    "rows": sorted(pick, key=lambda m: -m[1]),
                    "unallocated": total - covered if covered / total < 0.999 else 0}
    except Exception:
        return None
    return None


def _latest_annual_filing(cik):
    """(form, dashed accession, primary document) of the newest 10-K, 20-F or 40-F."""
    r = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers=SEC_HEADERS, timeout=10)
    recent = r.json()["filings"]["recent"]
    for target in ("10-K", "20-F", "40-F"):
        for i, form in enumerate(recent["form"]):
            if form == target:
                return form, recent["accessionNumber"][i], recent["primaryDocument"][i]
    return None


def get_revenue_geography(cik):
    """Revenue by region from the latest annual filing's XBRL instance, with the
    form and accession it came from; None when unavailable. Never raises."""
    if not cik:
        return None
    try:
        filing = _latest_annual_filing(cik)
        if not filing:
            return None
        form, accession, _ = filing
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        names = [i["name"] for i in requests.get(base + "index.json", headers=SEC_HEADERS,
                                                  timeout=10).json()["directory"]["item"]]
        instance = next((n for n in names if n.endswith("_htm.xml")), None) or next(
            (n for n in names if n.endswith(".xml") and n != "FilingSummary.xml"
             and not re.search(r"_(cal|def|lab|pre)\.xml$", n)), None)
        if not instance:
            return None
        r = requests.get(base + instance, headers=SEC_HEADERS, timeout=20)
        geo = parse_revenue_geography(r.content) if r.status_code == 200 else None
        return dict(geo, form=form, accession=accession) if geo else None
    except Exception:
        return None


def build_revenue_geography_block(geography, sec_filer):
    """REVENUE BY GEOGRAPHY: the latest annual revenue by region, sourced and
    dated, or a plain statement that it is unsourced. RACE (2026-10-05) is why."""
    lines = ["    --- 🗺️ REVENUE BY GEOGRAPHY ---"]
    if not geography:
        why = ("the latest annual filing's XBRL has no revenue split by region that adds up to revenue"
               if sec_filer else "no SEC filing for this listing")
        return "\n".join(lines + [f"    REVENUE BY GEOGRAPHY: not available from filings — revenue geography "
                                  f"unsourced ({why}). Do not infer it."])
    cur, total = geography["currency"], geography["total"]
    rows = geography["rows"] + ([(_UNALLOCATED, geography["unallocated"])] if geography["unallocated"] else [])
    lines += [f"    Source: {geography['form']}, fiscal year ended {geography['period_end']}, accession "
              f"{geography.get('accession', 'n/a')} — revenue facts on the filing's geographic or "
              "regional-segment axis [DATA: SEC XBRL instance]",
              "    | Region | Revenue | Share |", "    |---|---|---|"]
    lines += [f"    | {label} | {cur} {amount / 1e6:,.0f}m | {amount / total:.1%} |" for label, amount in rows]
    lines += [f"    | Total revenue | {cur} {total / 1e6:,.0f}m | 100% |",
              "    Regions are the members of one axis that add up to revenue; single countries the filing "
              "also shows inside a region are not counted twice."]
    return "\n".join(lines)


# --- Pricing-power evidence ---------------------------------------------------
# RMS.PA and RACE, 2026-10-06: Munger's franchise-premium tests 2-4 (margins,
# demand over supply, price-led growth) came back UNPROVEN for want of data.
# Hermès had two sourced years of operating margin, Ferrari's order book was
# [MEDIA] only, and neither dossier split price from volume. This block puts
# the filed margins and the companies' own sentences in front of him.

_MARGIN_CONCEPTS = {
    "revenue": (("us-gaap", "Revenues"), ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                ("us-gaap", "SalesRevenueNet"), ("ifrs-full", "Revenue"),
                ("ifrs-full", "RevenueFromContractsWithCustomers")),
    "gross_profit": (("us-gaap", "GrossProfit"), ("ifrs-full", "GrossProfit")),
    "cost": (("us-gaap", "CostOfGoodsAndServicesSold"), ("us-gaap", "CostOfRevenue"),
             ("us-gaap", "CostOfGoodsSold"), ("ifrs-full", "CostOfSales")),
    "operating_income": (("us-gaap", "OperatingIncomeLoss"), ("ifrs-full", "ProfitLossFromOperatingActivities")),
}
_ANNUAL_FORMS = ("10-K", "20-F", "40-F")


def _full_year(entry):
    try:
        days = (datetime.fromisoformat(entry["end"]) - datetime.fromisoformat(entry["start"])).days
    except (KeyError, TypeError, ValueError):
        return False
    return 330 <= days <= 380


def _annual_values(concept):
    """{fiscal-year end: (value, currency, form, filed)}: full-year facts from
    annual filings only; a restated value (latest filed) wins."""
    best = {}
    for unit, entries in concept.get("units", {}).items():
        currency = _unit_currency(unit)
        for e in entries if currency else ():
            if e.get("form") not in _ANNUAL_FORMS or e.get("val") is None or not _full_year(e):
                continue
            if e["end"] not in best or e.get("filed", "") > best[e["end"]][3]:
                best[e["end"]] = (e["val"], currency, e["form"], e.get("filed", ""))
    return best


def _component(facts, concepts):
    values = {}
    for taxonomy, name in concepts:
        concept = facts.get("facts", {}).get(taxonomy, {}).get(name)
        for end, v in (_annual_values(concept).items() if concept else ()):
            values.setdefault(end, v)
    return values


def margin_history(facts, years=5):
    """Revenue, gross profit and operating income for the last `years` fiscal
    years from SEC companyfacts, newest first; None when none is filed. A
    component the filing does not tag is None, never 0. Gross profit not
    tagged is revenue less cost of sales, flagged gross_derived."""
    comps = {k: _component(facts or {}, c) for k, c in _MARGIN_CONCEPTS.items()}
    ends = sorted(set(comps["revenue"]) | set(comps["gross_profit"]) | set(comps["operating_income"]),
                  reverse=True)[:years]
    if not ends:
        return None
    val = lambda key, end: comps[key][end][0] if end in comps[key] else None
    rows = []
    for end in ends:
        revenue, gross, cost = val("revenue", end), val("gross_profit", end), val("cost", end)
        derived = gross is None and revenue is not None and cost is not None
        rows.append({"end": end, "revenue": revenue, "gross_profit": revenue - cost if derived else gross,
                     "gross_derived": derived, "operating_income": val("operating_income", end)})
    _, currency, form, _ = next(comps[k][ends[0]] for k in ("revenue", "gross_profit", "operating_income")
                                if ends[0] in comps[k])
    return {"source": "SEC XBRL", "form": form, "currency": currency, "rows": rows}


def yf_margin_history(stock, currency, years=5):
    """The same table from yfinance's annual financials, for listings with no
    SEC filing (RMS.PA, MC.PA). None when yfinance has nothing."""
    try:
        fin = stock.financials
        rev_label = _revenue_label(fin)
        if rev_label is None:
            return None

        def cell(label, col):
            v = fin.loc[label, col] if label in fin.index else None
            return None if v is None or pd.isna(v) else float(v)
        rows = [{"end": str(col)[:10], "revenue": cell(rev_label, col),
                 "gross_profit": cell("Gross Profit", col), "gross_derived": False,
                 "operating_income": cell("Operating Income", col)} for col in fin.columns]
        rows = [r for r in rows if any(r[k] is not None for k in ("revenue", "gross_profit", "operating_income"))]
        rows = sorted(rows, key=lambda r: r["end"], reverse=True)[:years]
        if not rows:
            return None
        return {"source": "yfinance", "form": None, "currency": currency, "rows": rows}
    except Exception:
        return None


_PRICE_VOLUME = re.compile(
    r"\bpric(?:e|es|ing)\b|\bmix\b|average selling price|\bASPs?\b|\bvolumes?\b|\bshipments?\b|\bshipped\b"
    r"|\bdeliveries\b|\bunits? (?:sold|shipped|delivered|sales|volumes?)\b|\bpairs\b", re.I)
_ORDER_BOOK = re.compile(r"order[- ]?books?|order intake|backlog|waiting[- ]?lists?|wait[- ]?lists?|waiting time"
                         r"|(?:dealer|model|product|vehicle|car) allocations?|allocations? (?:to|by|among) (?:dealers|clients)",
                         re.I)
_PRICING_NOISE = re.compile(
    r"share price|stock price|price of (?:our|the) (?:common |ordinary )?shares|exercise price|strike price"
    r"|purchase price|price paid|transfer pricing|market price|trading volume|option pricing|price per share"
    r"|fair value|forward-looking|tax rate|earnings mix|\binventor(?:y|ies)\b", re.I)
_NUMBER = re.compile(
    r"\d(?:[\d,.]*\d)?\s*(?:%|percent\b|per cent\b|percentage points?\b|basis points\b|bps\b)"
    r"|[€$£¥]\s?\d|\b\d[\d,.]*\s*(?:million|billion|thousand|units|cars|vehicles|pairs)\b|\b\d{1,3}(?:,\d{3})+\b",
    re.I)
_YEAR = re.compile(r"\b20\d\d\b")
_BLOCK_TAGS = ("p", "div", "li", "td", "h1", "h2", "h3", "h4", "h5", "h6")
_ITEM_HEADING = re.compile(r"^item\s+(\d{1,2}[a-z]?)\b", re.I)
_RISK_ITEMS = {"1A", "3", "7A", "11"}          # 10-K risk factors / market risk; 20-F Items 3 and 11
_MDNA_ITEMS = {"10-K": "7", "20-F": "5"}
# Annual-report-layout 20-Fs (Ferrari) carry Item numbers only in a
# cross-reference index; their body is headed by these.
_SECTION_HEADINGS = {
    "risk factors": "risk", "quantitative and qualitative disclosures about market risk": "risk",
    "operating and financial review and prospects": "mdna", "financial overview": "mdna",
    "results of operations": "mdna", "operating results": "mdna", "liquidity and capital resources": "mdna",
    "management's discussion and analysis of financial condition and results of operations": "mdna",
    "overview of our business": "other", "business overview": "other", "information on the company": "other",
    "corporate governance": "other", "consolidated financial statements": "other",
}
_ABBREVIATION_END = re.compile(r"(?:\b[A-Z]\.){1,3}$|\b(?:Inc|Co|Corp|Ltd|No|approx|vs)\.$")


def _paragraphs(html):
    """The text of each innermost block element, inline spans joined as written."""
    soup = BeautifulSoup(html, "html.parser")
    for el in soup.find_all(_BLOCK_TAGS):
        if el.find(_BLOCK_TAGS):
            continue
        text = re.sub(r"\s+", " ", el.get_text("")).strip()
        if text:
            yield text


def _sentences(paragraph):
    parts, merged = re.split(r"(?<=[.!?])\s+(?=[A-Z“\"(€$£])", paragraph), []
    for part in parts:
        if merged and _ABBREVIATION_END.search(merged[-1]):
            merged[-1] += " " + part
        else:
            merged.append(part)
    return merged


def _section(paragraph, form):
    """(label, kind) when the paragraph is a section heading, else None."""
    if len(paragraph) > 200:
        return None
    m = _ITEM_HEADING.match(paragraph)
    if m:
        item = m.group(1).upper()
        kind = "risk" if item in _RISK_ITEMS else "mdna" if _MDNA_ITEMS.get(form) == item else "other"
        return f"Item {item}", kind
    key = paragraph.lower().replace("’", "'").rstrip(" .:")
    return (paragraph.rstrip(" .:"), _SECTION_HEADINGS[key]) if key in _SECTION_HEADINGS else None


def extract_pricing_statements(html, source, by_item=False):
    """Sentences, verbatim, that quantify or attribute price/mix, pricing, ASP,
    volume, shipments or units, or that speak to an order book, backlog,
    waiting list or allocation. With by_item (an annual filing) each is tagged
    with its section; risk factors are skipped, and outside the MD&A only
    sentences carrying a number are kept. Never raises."""
    try:
        form = source.split()[0]
        label, kind, found, seen = None, None, [], set()
        for para in _paragraphs(html):
            heading = _section(para, form) if by_item else None
            if heading:
                # A named sub-heading inside a numbered Item keeps the Item.
                if heading[0].startswith("Item ") or not (label or "").startswith("Item "):
                    label, kind = heading
                continue
            if kind == "risk":
                continue
            for s in _sentences(para):
                s = s.lstrip("•●▪–—- ")
                if s in seen or not 30 <= len(s) <= 700 or _PRICING_NOISE.search(s):
                    continue
                book, price = bool(_ORDER_BOOK.search(s)), bool(_PRICE_VOLUME.search(s))
                numeric = bool(_NUMBER.search(s)) or (book and bool(_YEAR.search(s)))
                if not (book or (price and (numeric or kind in ("mdna", None)))):
                    continue
                seen.add(s)
                tag = f"[SEC: {source}, {label}]" if by_item and label else f"[SEC: {source}]"
                found.append({"text": s, "tag": tag, "numeric": numeric, "order_book": book,
                              "mdna": kind != "other"})
        return found
    except Exception:
        return []


def select_pricing_statements(annual, latest, older, cap=12):
    """At most `cap` sentences: dated order-book horizons first, then sentences
    carrying numbers, then the rest, MD&A before elsewhere, taken in turn from
    each document. Older releases add only order-book sentences, which show
    the horizon over time."""
    docs = [annual, latest] + [[s for s in doc if s["order_book"]] for doc in older]
    tier = lambda s: (not (s["order_book"] and s["numeric"]), not s["numeric"], not s["order_book"],
                      not s.get("mdna", True))
    ranked = []
    for d, doc in enumerate(docs):
        for pos, s in enumerate(sorted(doc, key=tier)):
            ranked.append((tier(s), pos, d, s))
    picked, seen = [], set()
    for *_, s in sorted(ranked, key=lambda r: r[:3]):
        if s["text"] not in seen:
            seen.add(s["text"])
            picked.append(s)
    return picked[:cap]


def _sec_get(url, timeout=20):
    r = requests.get(url, headers=SEC_HEADERS, timeout=timeout)
    return r.content if r.status_code == 200 else None


def _release_exhibit(cik_num, accession, primary):
    """The press-release document of an 8-K or 6-K: its Ex-99 exhibit, else its
    largest HTML document other than the cover."""
    base = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession}/"
    items = requests.get(base + "index.json", headers=SEC_HEADERS, timeout=10).json()["directory"]["item"]
    pages = [i for i in items if i["name"].lower().endswith((".htm", ".html")) and "index" not in i["name"]]
    ex99 = next((i["name"] for i in pages if re.search(r"ex-?99", i["name"], re.I)), None)
    if ex99:
        return base + ex99
    others = [i for i in pages if i["name"] != primary] or pages
    return base + max(others, key=lambda i: int(i.get("size") or 0))["name"] if others else None


def _results_releases(recent, cik_num, limit):
    """(label, url) of the latest `limit` earnings releases: 8-K Item 2.02
    filings, or 6-Ks whose document name says results or earnings."""
    found = []
    for i, form in enumerate(recent["form"]):
        if len(found) >= limit:
            break
        doc = recent["primaryDocument"][i]
        if form == "8-K" and "2.02" in (recent.get("items", [""] * (i + 1))[i] or ""):
            label = f"8-K {recent['filingDate'][i]} Ex.99.1"
        elif form == "6-K" and re.search(r"result|earning", doc, re.I):
            label = f"6-K {recent['filingDate'][i]} press release"
        else:
            continue
        try:
            url = _release_exhibit(cik_num, recent["accessionNumber"][i].replace("-", ""), doc)
        except Exception:
            continue
        if url:
            found.append((label, url))
    return found


def _read_statements(url, source, searched, by_item=False):
    try:
        html = _sec_get(url)
    except Exception:
        return []
    if html is None:
        return []
    searched.append(source)
    return extract_pricing_statements(html, source, by_item=by_item)


def get_pricing_statements(cik, releases=4):
    """Price/mix, volume and order-book sentences from the latest annual filing
    (10-K MD&A, 20-F operating review) and the latest earnings releases (8-K
    Ex.99.1, or a 20-F filer's results 6-K), with the documents searched.
    None when the filing index cannot be read. Never raises."""
    if not cik:
        return None
    try:
        recent = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers=SEC_HEADERS,
                              timeout=10).json()["filings"]["recent"]
    except Exception:
        return None
    cik_num, searched, annual = str(int(cik)), [], []
    idx = next((i for target in _ANNUAL_FORMS for i, f in enumerate(recent["form"]) if f == target), None)
    if idx is not None:
        fy = (recent.get("reportDate", [""] * (idx + 1))[idx] or "")[:4]
        source = f"{recent['form'][idx]} FY{fy}" if fy else recent["form"][idx]
        url = (f"https://www.sec.gov/Archives/edgar/data/{cik_num}/"
               f"{recent['accessionNumber'][idx].replace('-', '')}/{recent['primaryDocument'][idx]}")
        annual = _read_statements(url, source, searched, by_item=True)
    found = [_read_statements(url, label, searched) for label, url in _results_releases(recent, cik_num, releases)]
    latest, older = (found[0], found[1:]) if found else ([], [])
    return {"statements": select_pricing_statements(annual, latest, older), "searched": searched}


def _pct(part, whole):
    return f"{part / whole:.1%}" if part is not None and whole else "n/a"


def _margin_lines(hist):
    if not hist or not hist["rows"]:
        return ["    Margin history: not available (no annual revenue, gross profit or operating income found)."]
    if hist["source"] == "yfinance":
        lines = ["    Margin history — yfinance annual financials, not from filings [yfinance]; margins [CALC]:"]
        source = lambda r: "[yfinance]; margins [CALC]"
    else:
        lines = [f"    Margin history — filed figures (SEC XBRL companyfacts, latest {hist['form']}); "
                 "margins computed [CALC]:"]
        source = lambda r: (f"[SEC XBRL {hist['form']}]; margins [CALC]"
                            + ("; gross profit = revenue − cost of sales [CALC]" if r["gross_derived"] else ""))
    lines += ["    | FY end | Revenue | Gross margin | Operating margin | Source |", "    |---|---|---|---|---|"]
    for r in hist["rows"]:
        revenue = f"{hist['currency']} {r['revenue'] / 1e6:,.0f}m" if r["revenue"] is not None else "n/a"
        lines.append(f"    | {r['end']} | {revenue} | {_pct(r['gross_profit'], r['revenue'])} | "
                     f"{_pct(r['operating_income'], r['revenue'])} | {source(r)} |")
    lines.append("    n/a means the source does not report that line for that year; it is not zero.")
    return lines


def _statement_lines(evidence, sec_filer):
    head = "    Price/mix, volume and order-book statements"
    if not sec_filer:
        return [f"{head}: not available from filings (no SEC filing for this listing). Do not infer them."]
    if not evidence:
        return [f"{head}: not available — the SEC filing index could not be read."]
    searched = "; ".join(evidence["searched"]) or "no readable filing"
    if not evidence["statements"]:
        return [f"{head}: no price/mix or order-book statement found in {searched}."]
    return ([f"{head} — verbatim from the company's own filings, no paraphrase (searched: {searched}):"]
            + [f'    - "{s["text"]}" {s["tag"]}' for s in evidence["statements"]])


def build_pricing_power_block(margins, evidence, sec_filer):
    """PRICING POWER EVIDENCE: margin history and the filings' own price/mix,
    volume and order-book sentences, for franchise-premium tests 2-4."""
    return "\n".join(["    --- 🏷️ PRICING POWER EVIDENCE ---"] + _margin_lines(margins)
                     + _statement_lines(evidence, sec_filer))


def _proxy_basket(label, table):
    """(proxy name, Damodaran countries it averages) for a filing region, or None when unmapped."""
    head, _, excluded = label.lower().partition(" excluding ")
    for pattern, name, basket in _REGION_PROXIES:
        if re.search(pattern, head):
            kept = tuple(c for c in basket if c.lower() not in excluded)
            dropped = [c for c in basket if c not in kept]
            return (name + (" excluding " + ", ".join(dropped) if dropped else ""), kept) if kept else None
    match = next((c for c in table if re.search(rf"\b{re.escape(c)}\b", head, re.I)), None)
    return (match, (match,)) if match else None


def _crp_proxy(label, table):
    """(proxy description, CRP) for a filing region, or None when unmapped."""
    found = _proxy_basket(label, table)
    if not found:
        return None
    name, kept = found
    crp = sum(table[c] for c in kept) / len(kept)
    return (name if len(kept) == 1 else f"{name} — average of {', '.join(kept)}"), crp


def _revenue_weighted_crp_lines(geography, table, edition, hq, hq_crp, mature, risk_free, local, local_risk_free):
    total = geography["total"]
    rows = geography["rows"] + ([(_UNALLOCATED, geography["unallocated"])] if geography["unallocated"] else [])
    parts, audit = [], []
    for label, amount in rows:
        proxy = _crp_proxy(label, table) if label != _UNALLOCATED else None
        if proxy:
            audit.append(f"      {label} → {proxy[0]} {proxy[1]:.2%}")
        else:
            audit.append(f"      {label} → UNMAPPED, charged the HQ premium "
                         f"({hq} {f'{hq_crp:.2%}' if hq_crp is not None else 'not in the table'})")
        parts.append((label, amount / total, proxy[1] if proxy else hq_crp))
    if any(crp is None for _, _, crp in parts):
        return ["    Country risk premium, revenue-weighted: not computed — a region is unmapped and the HQ "
                "premium is not in the table.", "    Region proxies:"] + audit
    weighted = sum(share * crp for _, share, crp in parts)
    terms = ", ".join(f"{label} {crp:.2%} × {share:.0%}" for label, share, crp in parts)
    lines = [f"    Country risk premium, revenue-weighted: {weighted:.2%} ({terms}) "
             f"[DATA: {geography['form']} FY ended {geography['period_end']} + Damodaran, {edition}]",
             "    Region proxies (Damodaran rows; unmapped regions pay the HQ premium):"] + audit
    if risk_free is not None:
        lines.append(f"    USD COST OF EQUITY, revenue-weighted (beta 1): {risk_free + mature + weighted:.2%}")
    if local and local_risk_free:
        lines.append(f"    LOCAL ({local}) COST OF EQUITY, revenue-weighted (beta 1): "
                     f"{local_risk_free[0] + mature + weighted:.2%}")
    lines.append("    Damodaran weights the CRP by where the revenue is, not the headquarters: build the hurdle "
                 "on the revenue-weighted line unless you name and size a reason not to.")
    return lines


def _us_ten_year():
    """The US 10-year yield as a fraction, or None when Yahoo will not say."""
    try:
        return float(yf.Ticker("^TNX").history(period="5d")["Close"].dropna().iloc[-1]) / 100
    except Exception:
        return None


# Price currency → FRED's copy of the OECD 10-year government yield (monthly,
# percent). EUR reads the Bund: the euro's default-free rate.
_LOCAL_TEN_YEAR = {"EUR": "DE", "CHF": "CH", "GBP": "GB", "JPY": "JP", "CAD": "CA",
                   "SEK": "SE", "DKK": "DK", "NOK": "NO", "AUD": "AU"}


def local_ten_year(currency):
    """The 10-year government yield for the currency a stock is PRICED in, as
    (fraction, source), or None when unmapped or unreachable — never the US rate
    standing in for another currency's. HKD is pegged to the dollar, so it is
    the US rate by construction.

    MC.PA, 2026-10-04: a EUR valuation was discounted at a USD risk-free rate.
    """
    if currency in ("USD", "HKD"):
        rate = _us_ten_year()
        return None if rate is None else (rate, "^TNX" if currency == "USD" else "^TNX — HKD is pegged to USD")
    country = _LOCAL_TEN_YEAR.get(currency)
    if not country:
        return None
    series = f"IRLTLT01{country}M156N"
    try:
        r = requests.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}", timeout=8)
        if r.status_code != 200:
            return None
        rows = [line.split(",") for line in r.text.strip().splitlines()[1:]]
        date, value = [row for row in rows if len(row) == 2 and row[1].strip() not in ("", ".")][-1]
        return float(value) / 100, f"FRED {series}, {date[:7]}"
    except Exception:
        return None


def balance_sheet_position(bs, fx_rate=1.0):
    """Cash, borrowings and leases from the latest balance-sheet column.

    YUMC (2026-09-25) is why this exists: the dossier printed no balance sheet
    and its anchors netted Total Debt — $2.23B of it restaurant leases — against
    Cash And Cash Equivalents alone, missing $0.90B of short-term investments.
    Leases are kept apart from borrowings; short-term investments count as cash.
    Long-term financial assets are reported, never netted: they may be bank
    deposits (YUMC) or a strategic stake, and that is the council's call.
    """
    if bs is None or getattr(bs, "empty", True):
        return None

    def row(key):
        try:
            value = bs.loc[key].iloc[0]
        except (KeyError, IndexError):
            return None
        return None if value != value else float(value) * fx_rate   # NaN is missing

    total_debt = row("Total Debt") or 0.0
    leases = row("Capital Lease Obligations") or 0.0
    cash = row("Cash Cash Equivalents And Short Term Investments")
    if cash is None:
        cash = (row("Cash And Cash Equivalents") or 0.0) + (row("Other Short Term Investments") or 0.0)
    borrowings = total_debt - leases
    return {"borrowings": borrowings, "leases": leases, "cash_and_st_investments": cash,
            "lt_financial_assets": row("Investmentin Financial Assets") or 0.0,
            "net_debt": borrowings - cash}


def _net_debt(bs, fx_rate, fallback=None):
    """Borrowings less cash and short-term investments; the annual sheet (already
    converted) when the quarterly one is empty; 0 when neither can be read."""
    position = balance_sheet_position(bs, fx_rate) or balance_sheet_position(fallback)
    return position["net_debt"] if position else 0.0


def _balance_sheet_section(stock, fx_rate, c_sym):
    """The latest quarter's balance sheet, else the fiscal year's, dated."""
    for bs in (stock.quarterly_balance_sheet, stock.balance_sheet):
        position = balance_sheet_position(bs, fx_rate)
        if position:
            return build_balance_sheet_block(position, c_sym, f"{bs.columns[0]:%Y-%m-%d}")
    return build_balance_sheet_block(None, c_sym)


def build_balance_sheet_block(position, c_sym='$', as_of=""):
    """The balance sheet the council reads, with net debt stated the way the anchors use it."""
    if position is None:
        return "    BALANCE SHEET: not present in the raw dossier"
    b = lambda v: f"{c_sym}{v / 1e9:.2f}B"
    net = position["net_debt"]
    return "\n".join([
        f"    --- 🏦 BALANCE SHEET ({as_of}) ---" if as_of else "    --- 🏦 BALANCE SHEET ---",
        f"    Cash + short-term investments: {b(position['cash_and_st_investments'])}",
        f"    Borrowings (debt excluding leases): {b(position['borrowings'])}",
        f"    {'NET CASH' if net < 0 else 'NET DEBT'}: {b(abs(net))}  ← used by the valuation anchors",
        f"    Lease liabilities: {b(position['leases'])} — not netted. Under US GAAP operating-lease "
        "payments already sit in operating cash flow; under IFRS 16 they sit in financing, so charge "
        "them against owner earnings or add them to debt.",
        f"    Long-term financial assets: {b(position['lt_financial_assets'])} — not netted; deposits or "
        "a strategic stake? Check the filing before counting them as cash.",
    ])


def _book_value_per_price_unit(stock, info, price, fx_rate=1.0):
    """Book value per share in the units the price is quoted in, or None.

    yfinance's bookValue is per local share; an ADS price can stand for many
    (FMX: 36.07 MXN per share against $115.68 per ADS printed P/B 58x). Equity
    over market cap / price counts shares in the price's own units."""
    try:
        bs = stock.balance_sheet
        equity = float(bs.loc['Stockholders Equity'].iloc[0])
    except Exception:
        return None
    market_cap = info.get('marketCap')
    if not (market_cap and price and equity == equity and equity > 0):
        return None
    return equity * fx_rate / (market_cap / price)


def build_carry_block(info, price, fx_rate=1.0, c_sym='$', book_per_share=None):
    """Return-of-capital and sustainable growth — the downside-protection math.

    A dividend is what pays you to wait, and for an income-paying franchise it is
    the whole "tails I don't lose much" mechanism. It is also where the honest
    growth rate comes from: g = ROE x retention, which a valuation must use
    rather than assume.

    yfinance's bookValue is denominated in FILING currency while price is in
    PRICE currency, so info['priceToBook'] is meaningless for a foreign filer
    (Kaspi.kz reads 0.0085x against a true ~3.9x) and is never used here.
    """
    roe = info.get('returnOnEquity') or 0
    payout = info.get('payoutRatio') or 0
    div_rate = info.get('dividendRate') or 0

    lines = ["    --- 💰 CARRY & RETURN OF CAPITAL ---"]

    if div_rate and price:
        lines.append(f"    Dividend / share: {c_sym}{div_rate:.2f}   "
                     f"Yield at {c_sym}{price:.2f}: {div_rate / price:.2%}")
        lines.append(f"    Payout ratio: {payout:.0%}")
        lines.append("    NOTE: yfinance dividend data is TRAILING. If the company has "
                     "announced an increase or a resumption, the forward yield is higher — "
                     "check the latest earnings release before citing this number.")
    else:
        lines.append("    NO DIVIDEND reported. There is no carry: the entire return must "
                     "come from price appreciation, and nothing pays you to wait.")

    if roe:
        retention = max(0.0, 1.0 - payout)
        lines.append(f"    ROE: {roe:.1%}   Retention: {retention:.0%}   "
                     f"-> Sustainable growth g = ROE x retention = {roe * retention:.1%}")
        lines.append("    ⚠️ g is derived from the payout ratio above, so it inherits any "
                     "staleness in that trailing figure. A company that has just raised or "
                     "resumed its dividend will show an understated payout and therefore an "
                     "OVERSTATED g. Recompute from the latest declared dividend before use.")
        if not div_rate:
            lines.append("    ⚠️ Retention reads 100% only because no dividend is paid. If capital "
                         "is returned through BUYBACKS, that cash is not reinvested and "
                         "g = ROE x retention overstates reinvestment-driven growth — compare "
                         "against realized revenue growth in FINANCIAL PHYSICS before using g.")
        lines.append("    MANDATORY: any valuation that assumes a growth rate must justify "
                     "departing from this figure. Holding g fixed while varying the discount "
                     "rate hides the assumption that drives the answer.")

    bv = info.get('bookValue')
    if (bv or book_per_share) and price:
        bv_conv = book_per_share or bv * fx_rate
        if bv_conv > 0:
            lines.append(f"    Book value / share: {c_sym}{bv_conv:.2f}   "
                         f"P/B: {price / bv_conv:.2f}x")
            lines.append("    ⚠️ P/B / ROE is identically P/E — an algebraic identity, not an "
                         "independent check. Never present it as a second witness.")

    return "\n".join(lines) + "\n"


def _latest_fcf(stock, fx_rate=1.0):
    """Latest fiscal-year free cash flow (OCF less capex) in price currency, or None."""
    try:
        cf = stock.cashflow
        if cf is None or cf.empty or 'Operating Cash Flow' not in cf.index:
            return None
        ocf = float(cf.loc['Operating Cash Flow'].iloc[0])
        capex = abs(float(cf.loc['Capital Expenditure'].iloc[0])) if 'Capital Expenditure' in cf.index else 0.0
        fcf = (ocf - capex) * fx_rate
        return fcf if fcf == fcf and fcf > 0 else None  # fcf != fcf guards NaN
    except Exception:
        return None


def build_stress_test_table(forensic_data, c_sym='$', is_lender=False, actual_fcf=None):
    """Build revenue decline stress test with simple and adjusted FCF columns.

    Lenders take a different branch: an opex-stickiness model applied to a bank
    produces margins EXPANDING into a bust (KSPI: 69.1% FCF margin at -30%
    revenue), because it never models credit losses rising as conditions worsen.

    The adjusted model is revenue minus (COGS + R&D + SG&A + SBC): no tax, no
    capex. On ADBE that put the base row at $14.98B against actual FCF of
    $10.28B and a synthesis built a "fortress" claim on it. When actual_fcf is
    supplied, the stickiness model sets the SHAPE of the decline and the real
    FCF sets the LEVEL; when it is not, the column is labelled as the pre-tax
    proxy it is.
    """
    if not forensic_data:
        return ""
    latest = forensic_data.get('latest', {})
    dates = forensic_data.get('sorted_dates', [])
    revenue = latest.get('revenue', 0)
    if not revenue and dates:
        revenue = forensic_data['yearly'].get(dates[0], {}).get('revenue', 0)
    if not revenue:
        return ""

    sga = latest.get('sga_expense', 0)
    rd = latest.get('rd_expense', 0)
    sbc = latest.get('sbc', 0)
    cogs = latest.get('cost_of_goods_sold', 0)
    if not sga and dates:
        d0 = forensic_data['yearly'].get(dates[0], {})
        sga = d0.get('sga_expense', 0)
        rd = d0.get('rd_expense', 0)
        sbc = d0.get('sbc', 0)
        cogs = d0.get('cost_of_goods_sold', 0)
    # Yahoo's SG&A is a fraction of opex for many non-US filers (DNP.WA FY2025:
    # 1.25B of 5.85B, so the base row read 6.66B against 2.06B operating income).
    # 'Operating Expense' is the whole of it and already holds R&D and SG&A
    # (INTC: 13.77B + 4.62B = 18.40B), so the remainder joins SG&A's stickiness.
    opex_row = latest if latest.get('operating_expense') else (
        forensic_data['yearly'].get(dates[0], {}) if dates else {})
    opex = opex_row.get('operating_expense', 0) or 0
    if opex > rd + sga:
        sga = opex - rd

    # Simple model (backward compat): SGA as fixed
    if revenue > 0 and sga > 0:
        simple_fixed_ratio = min(sga / revenue, 0.50)
    else:
        simple_fixed_ratio = 0.35
    simple_fixed = revenue * simple_fixed_ratio
    base_margin = 0.50
    simple_base_fcf = revenue * base_margin

    # Adjusted model: data-derived cost stickiness
    if is_lender:
        _ni = latest.get('net_income', 0)
        return (
            "\n        --- 📉 STRESS TEST (CREDIT CYCLE) ---\n"
            "    A revenue-decline / opex-stickiness table is the wrong model for a\n"
            "    lender: credit losses RISE as conditions worsen, so that model returns\n"
            "    the impossible result of margins expanding into a bust.\n"
            f"    Base revenue {c_sym}{revenue/1e9:.2f}B, net income {c_sym}{_ni/1e9:.2f}B.\n\n"
            "    MANDATORY for every expert: build the downside from CREDIT COST, not\n"
            "    revenue decline. State (a) the company's OWN disclosed NPL ratio and its\n"
            "    trend, (b) provisioning coverage and its trend, (c) loan book size, and\n"
            "    (d) the basis-point rise in credit cost that eliminates pre-tax income.\n"
            "    Do NOT substitute system-wide or peer NPL where the company discloses its\n"
            "    own — on KSPI the company figure was 7.0% against a system 3.7%.\n"
        )

    stickiness, source_year = _derive_cost_stickiness(forensic_data)
    total_costs = cogs + rd + sga + sbc

    scenarios = [("Base", 0), ("-10%", -0.10), ("-20%", -0.20), ("-30%", -0.30)]

    lines = [f"    --- 📉 STRESS TEST (Revenue Decline Scenarios) ---"]
    if source_year:
        lines.append(f"    Cost stickiness derived from FY{source_year} revenue decline")
    else:
        lines.append(f"    Cost stickiness: industry defaults (no historical decline found)")
    anchored = bool(actual_fcf and actual_fcf > 0 and total_costs > 0 and revenue > total_costs)
    if anchored:
        lines.append(f"    Adjusted column anchored to actual FCF {c_sym}{actual_fcf/1e9:.2f}B: "
                     f"the stickiness model sets the shape of the decline, real FCF sets the level.")
        adj_header = "Est. FCF (Adjusted)"
    else:
        lines.append("    ⚠️ Adjusted column is a PRE-TAX, PRE-CAPEX operating-profit proxy "
                     "(revenue minus COGS, R&D, SG&A, SBC). NOT comparable to FCF.")
        adj_header = "Adj. Op. Profit (pre-tax)"
    lines.append(f"    | Scenario | Revenue | Est. FCF (Simple) | {adj_header} | Adj. Margin |")
    lines.append(f"    |----------|---------|-------------------|---------------------|-------------|")
    scale = (actual_fcf / (revenue - total_costs)) if anchored else 1.0

    for label, pct in scenarios:
        rev = revenue * (1 + pct)

        # Simple model
        var_costs = (revenue - simple_fixed) * (1 + pct) * 0.5
        simple_fcf = rev - simple_fixed - var_costs

        # Adjusted model
        if total_costs > 0:
            adj_cogs = cogs * (stickiness.get('cost_of_goods_sold', 0.10) + (1 - stickiness.get('cost_of_goods_sold', 0.10)) * (1 + pct))
            adj_rd = rd * (stickiness.get('rd_expense', 0.70) + (1 - stickiness.get('rd_expense', 0.70)) * (1 + pct))
            adj_sga = sga * (stickiness.get('sga_expense', 0.80) + (1 - stickiness.get('sga_expense', 0.80)) * (1 + pct))
            adj_sbc = sbc * (stickiness.get('sbc', 0.90) + (1 - stickiness.get('sbc', 0.90)) * (1 + pct))
            adj_total_costs = adj_cogs + adj_rd + adj_sga + adj_sbc
            adj_fcf = (rev - adj_total_costs) * scale
        else:
            adj_fcf = simple_fcf

        adj_margin = (adj_fcf / rev * 100) if rev > 0 else 0

        lines.append(
            f"    | {label:8s} | {c_sym}{rev/1e9:.2f}B "
            f"| {c_sym}{simple_fcf/1e9:.2f}B "
            f"| {c_sym}{adj_fcf/1e9:.2f}B | {adj_margin:.1f}% |"
        )

    # FCF break-even (adjusted model)
    if total_costs > 0:
        for test_pct in range(-10, -100, -5):
            test_rev = revenue * (1 + test_pct / 100)
            t_cogs = cogs * (stickiness.get('cost_of_goods_sold', 0.10) + (1 - stickiness.get('cost_of_goods_sold', 0.10)) * (1 + test_pct / 100))
            t_rd = rd * (stickiness.get('rd_expense', 0.70) + (1 - stickiness.get('rd_expense', 0.70)) * (1 + test_pct / 100))
            t_sga = sga * (stickiness.get('sga_expense', 0.80) + (1 - stickiness.get('sga_expense', 0.80)) * (1 + test_pct / 100))
            t_sbc = sbc * (stickiness.get('sbc', 0.90) + (1 - stickiness.get('sbc', 0.90)) * (1 + test_pct / 100))
            if test_rev - t_cogs - t_rd - t_sga - t_sbc <= 0:
                what = "Adjusted FCF" if anchored else "Adjusted operating profit"
                lines.append(f"    ⚠️ {what} turns negative at approximately {test_pct}% revenue decline")
                break

    return "\n".join(lines)


def _tavily_search_with_relevance(query, company_name, max_results=3):
    """Tavily search with company name relevance filtering."""
    try:
        response = tavily.search(query=query, search_depth='basic', max_results=max_results + 2)
        results = []
        name_lower = company_name.lower().split()[0] if company_name else ""
        for r in response.get('results', []):
            content = r.get('content', '')
            title = r.get('title', '')
            if name_lower and name_lower in (content + title).lower():
                results.append(f"SOURCE: {title}\n{content[:600]}\n")
        if not results:
            for r in response.get('results', [])[:max_results]:
                results.append(f"SOURCE: {r.get('title', '')}\n{r.get('content', '')[:600]}\n")
        return "\n".join(results[:max_results])
    except Exception:
        return ""


def get_ecosystem_intel(ticker, company_name):
    """Search for ecosystem health: customer dynamics, competitor trends, market share shifts."""
    print(f"🌿 Searching for Ecosystem Intelligence...")
    query = f"{company_name} customer churn competitor market share trend {CURRENT_YEAR}"
    return _tavily_search_with_relevance(query, company_name)


def get_cultural_intel(ticker, company_name):
    """Search for cultural/demographic signals: brand perception, generational adoption."""
    print(f"🏛️  Searching for Cultural Intelligence...")
    query = f"{company_name} brand perception generation Z millennials demographics user trends"
    return _tavily_search_with_relevance(query, company_name)


def get_disruptor_intel(company_name):
    """Search for disruption threats: new competitors, AI replacement, regulatory risks."""
    print(f"⚡ Searching for Disruption Intelligence...")
    query = f"{company_name} disruption threat new competitor AI replacement {CURRENT_YEAR}"
    return _tavily_search_with_relevance(query, company_name)


def build_earnings_velocity(quarterly_revenues, c_sym='$', quarter_labels=None):
    """Build earnings velocity display showing quarterly trajectory and implied run rate.

    Args:
        quarterly_revenues: List of quarterly revenues, most recent first.
        c_sym: Currency symbol.
        quarter_labels: Optional period-end dates, same order as the revenues.

    The list is most-recent-first, and it used to be labelled Q1..Q4 — so "Q1"
    was the LATEST quarter and the ADBE dossier had to be hand-annotated to stop
    twelve experts reading the trend backwards. Label by period end, and say the
    ordering in the header.
    """
    if not quarterly_revenues or len(quarterly_revenues) < 2:
        return ""

    lines = ["    --- EARNINGS VELOCITY ---"]
    lines.append("    QUARTERLY REVENUE TRAJECTORY (most recent first):")

    quarters = quarterly_revenues[:4]
    labels = list(quarter_labels or [])[:len(quarters)]
    for i, rev in enumerate(quarters):
        label = f"Q ending {labels[i]}" if i < len(labels) and labels[i] else \
                ("Latest" if i == 0 else f"Latest-{i}")
        if i < len(quarters) - 1:
            prev = quarters[i + 1]
            qoq = ((rev - prev) / prev * 100) if prev > 0 else 0
            lines.append(f"      {label}: {c_sym}{rev/1e9:.1f}B ({qoq:+.0f}% QoQ)")
        else:
            lines.append(f"      {label}: {c_sym}{rev/1e9:.1f}B")

    latest = quarters[0]
    ttm = sum(quarters[:4]) if len(quarters) >= 4 else latest * 4
    run_rate = latest * 4
    growth_vs_ttm = ((run_rate - ttm) / ttm * 100) if ttm > 0 else 0

    lines.append(f"\n    IMPLIED ANNUAL RUN RATE: {c_sym}{run_rate/1e9:.0f}B (latest quarter x 4)")
    lines.append(f"    IMPLIED GROWTH vs TTM: {growth_vs_ttm:+.1f}%")
    lines.append(f"\n    Run rate is mechanical extrapolation, not a forecast.")
    lines.append(f"      See STRESS TEST for downside scenarios.")

    return "\n".join(lines)


def build_cash_conversion(q_cashflow, q_income, c_sym='$', fx_rate=1.0):
    """Build a quarterly cash-conversion table: revenue vs OCF vs FCF.

    ADBE's Q2 FY2026 print was revenue +13% YoY against operating cash flow
    essentially flat (-1% YoY) — a divergence no expert caught, because the
    dossier carried quarterly revenue (EARNINGS VELOCITY) but no quarterly
    cash flow at all. This block puts OCF, capex and FCF next to revenue,
    quarter by quarter, so a growth headline that isn't converting to cash
    is visible before the council opens its mouth.

    Args:
        q_cashflow: stock.quarterly_cashflow (yfinance DataFrame). Columns
            are period-end Timestamps, most recent first. Rows include
            'Operating Cash Flow' and 'Capital Expenditure' (negative).
        q_income: stock.quarterly_financials (yfinance DataFrame), same
            column convention. Row 'Total Revenue' or 'Operating Revenue'.
        c_sym: Currency symbol.
        fx_rate: Multiplier applied to all filing-currency values.

    Returns "" for anything that isn't a well-formed pair of DataFrames
    (dossier tests pass a MagicMock `stock`) rather than raising, and for
    fewer than 2 quarters of history.
    """
    if not isinstance(q_cashflow, pd.DataFrame) or not isinstance(q_income, pd.DataFrame):
        return ""
    if not {'Operating Cash Flow', 'Capital Expenditure'}.issubset(set(q_cashflow.index)):
        return ""
    rev_label = _revenue_label(q_income)
    if rev_label is None:
        return ""

    cols = list(q_cashflow.columns)
    if len(cols) < 2:
        return ""

    def _val(df, row, col):
        try:
            if col not in df.columns:
                return None
            v = float(df.loc[row, col])
            return v * fx_rate if v == v else None  # NaN guard
        except Exception:
            return None

    def _yoy(latest, prior):
        if latest is None or prior is None or prior == 0:
            return None
        return (latest - prior) / abs(prior) * 100

    def _fmt_pct(x):
        return f"{x:+.1f}%" if x is not None else "n/a"

    quarters = cols[:4]
    lines = ["    --- 💵 CASH CONVERSION (last 4 quarters, most recent first) ---"]
    lines.append("    | Q ending | Revenue | OCF | Capex | FCF | FCF/Rev | Rev YoY | OCF YoY |")

    ttm_rev = ttm_ocf = ttm_capex = ttm_fcf = 0.0
    latest_rev_yoy = latest_ocf_yoy = None

    for i, col in enumerate(quarters):
        rev = _val(q_income, rev_label, col)
        ocf = _val(q_cashflow, 'Operating Cash Flow', col)
        capex = _val(q_cashflow, 'Capital Expenditure', col)
        fcf = (ocf - abs(capex)) if (ocf is not None and capex is not None) else None
        fcf_rev = (fcf / rev * 100) if (fcf is not None and rev) else None

        prior_col = cols[i + 4] if i + 4 < len(cols) else None
        rev_prior = _val(q_income, rev_label, prior_col) if prior_col is not None else None
        ocf_prior = _val(q_cashflow, 'Operating Cash Flow', prior_col) if prior_col is not None else None
        rev_yoy = _yoy(rev, rev_prior)
        ocf_yoy = _yoy(ocf, ocf_prior)
        if i == 0:
            latest_rev_yoy, latest_ocf_yoy = rev_yoy, ocf_yoy

        label = f"Q ending {str(col)[:10]}"
        rev_s = f"{c_sym}{rev/1e9:.2f}B" if rev is not None else "n/a"
        ocf_s = f"{c_sym}{ocf/1e9:.2f}B" if ocf is not None else "n/a"
        capex_s = f"{c_sym}{abs(capex)/1e9:.2f}B" if capex is not None else "n/a"  # spend, not sign
        fcf_s = f"{c_sym}{fcf/1e9:.2f}B" if fcf is not None else "n/a"
        fcf_rev_s = f"{fcf_rev:.0f}%" if fcf_rev is not None else "n/a"
        lines.append(f"    | {label} | {rev_s} | {ocf_s} | {capex_s} | {fcf_s} | {fcf_rev_s} | "
                     f"{_fmt_pct(rev_yoy)} | {_fmt_pct(ocf_yoy)} |")

        if rev is not None:
            ttm_rev += rev
        if ocf is not None:
            ttm_ocf += ocf
        if capex is not None:
            ttm_capex += abs(capex)
        if fcf is not None:
            ttm_fcf += fcf

    ttm_fcf_rev = (ttm_fcf / ttm_rev * 100) if ttm_rev else 0
    lines.append(f"\n    TTM: Revenue {c_sym}{ttm_rev/1e9:.2f}B | OCF {c_sym}{ttm_ocf/1e9:.2f}B | "
                 f"Capex {c_sym}{ttm_capex/1e9:.2f}B | FCF {c_sym}{ttm_fcf/1e9:.2f}B | "
                 f"FCF/Rev {ttm_fcf_rev:.0f}%")

    if (latest_rev_yoy is not None and latest_ocf_yoy is not None
            and (latest_rev_yoy - latest_ocf_yoy) >= 5):
        lines.append(
            f"\n    ⚠️ CASH CONVERSION LAGGING REVENUE: revenue grew {latest_rev_yoy:+.1f}% YoY "
            f"while operating cash flow grew {latest_ocf_yoy:+.1f}% YoY — one quarter, confirm "
            f"before calling it a trend."
        )

    return "\n".join(lines)


def _get_acquisition_from_8k(cik):
    """Scan recent 8-K filings for acquisition disclosures (Item 2.01).

    Scans SEC submissions JSON for 8-Ks whose primaryDocDescription or items
    field contains acquisition-related keywords, then extracts Item 2.01.
    """
    try:
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        r = requests.get(url, headers=SEC_HEADERS)
        filings = r.json()['filings']['recent']

        acquisition_keywords = ['acquisition', 'completion of', 'merger', 'purchase agreement']
        target_accession = None
        target_doc = None
        cik_num = cik.lstrip("0") or "0"

        for i, form in enumerate(filings['form']):
            if form != '8-K':
                continue
            desc = (filings.get('primaryDocDescription', [''])[i] or '').lower()
            items_str = (filings.get('items', [''])[i] or '').lower()
            if any(kw in desc for kw in acquisition_keywords) or '2.01' in items_str:
                target_accession = filings['accessionNumber'][i].replace("-", "")
                target_doc = filings['primaryDocument'][i]
                break

        if not target_accession:
            return ""

        doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{target_accession}/{target_doc}"
        r_doc = requests.get(doc_url, headers=SEC_HEADERS)

        try:
            html = r_doc.content.decode('utf-8')
        except UnicodeDecodeError:
            html = r_doc.content.decode('latin-1')

        soup = BeautifulSoup(html, 'html.parser')
        text = soup.get_text(separator="\n")

        pattern = re.compile(
            r'(Item\s*2\.01[^\n]*\n(?:.*?\n){0,60})',
            re.IGNORECASE
        )
        match = pattern.search(text)
        if match:
            content = match.group()[:3000]
            return f"--- 🏦 ACQUISITION DETAILS (from 8-K) ---\n{content}"

        return f"--- 🏦 ACQUISITION FILING (8-K) ---\n{text[:2000]}"

    except Exception as e:
        print(f"   ⚠️ 8-K acquisition extraction failed: {e}")
        return ""


_LATEST_QUARTER_KEY_PATTERN = re.compile(
    r'cash flows? from operations|operating cash flow|free cash flow'
    r'|repurchas'
    r'|weighted average|diluted shares|shares outstanding'
    r'|guidance|targets|expects|outlook'
    r'|\bARR\b|annualized recurring'
    r'|acquisition|including approximately'
    r'|cash and short-term|cash, cash equivalents'
    r'|remaining performance obligations',
    re.IGNORECASE
)


_RELEASE_BOILERPLATE = re.compile(
    r'forward-looking|undue reliance|assumes no obligation|reconciliation between GAAP',
    re.IGNORECASE)


def get_latest_earnings_release(cik):
    """Fetch the most recent 8-K Item 2.02 earnings release (Ex-99.1 exhibit).

    The 10-K is the pipeline's newest primary source by default, but the
    freshest numbers — OCF, buybacks, diluted shares, guidance deltas, ARR —
    sit in the latest quarterly earnings release 8-K, which the dossier never
    fetched. Never raises; returns "" on any miss (no 2.02 8-K, no exhibit,
    network failure), mirroring _get_acquisition_from_8k.
    """
    try:
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        r = requests.get(url, headers=SEC_HEADERS)
        filings = r.json()['filings']['recent']

        cik_num = cik.lstrip("0") or "0"
        target_accession = None
        filed_date = None
        for i, form in enumerate(filings['form']):
            if form != '8-K':
                continue
            items_str = (filings.get('items', [''])[i] or '')
            if '2.02' in items_str:
                target_accession = filings['accessionNumber'][i].replace("-", "")
                filed_date = filings['filingDate'][i]
                break

        if not target_accession:
            return ""

        index_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{target_accession}/index.json"
        r_idx = requests.get(index_url, headers=SEC_HEADERS)
        idx_items = r_idx.json().get('directory', {}).get('item', [])

        exhibit_name = None
        for it in idx_items:
            name = it.get('name', '')
            if re.search(r'ex-?99', name, re.IGNORECASE) and name.lower().endswith(('.htm', '.html')):
                exhibit_name = name
                break

        if not exhibit_name:
            return ""

        doc_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{target_accession}/{exhibit_name}"
        r_doc = requests.get(doc_url, headers=SEC_HEADERS)

        try:
            html = r_doc.content.decode('utf-8')
        except UnicodeDecodeError:
            html = r_doc.content.decode('latin-1')

        soup = BeautifulSoup(html, 'html.parser')
        text = soup.get_text("\n")
        raw_lines = [line.strip() for line in text.split("\n") if line.strip()]

        # (a) opening — from the headline line (inclusive, so its bullets are
        # kept) past the contact-info preamble; from the top if none is found.
        start = 0
        for i, line in enumerate(raw_lines):
            if re.search(r'reports|results', line, re.IGNORECASE):
                start = i
                break
        opening = "\n".join(l for l in raw_lines[start:] if not _RELEASE_BOILERPLATE.search(l))[:1200]

        # (b) the guidance table, verbatim. It is label/value pairs on
        # alternating lines ("Total Adobe ending ARR growth" / "10.2% year over
        # year"), so keyword matching alone keeps the label and loses the value.
        targets = []
        for i, line in enumerate(raw_lines):
            if re.match(r'^(financial\s+)?(targets|outlook|guidance)\b', line, re.IGNORECASE):
                for t in raw_lines[i:i + 45]:
                    if re.search(r'conference call|forward-looking|^about ', t, re.IGNORECASE):
                        break
                    targets.append(t)
                break

        # (c) every other line hitting a key-metric keyword, deduplicated, in
        # order of first appearance; boilerplate is not evidence.
        seen = set(targets)
        key_lines = []
        for line in raw_lines:
            if line in seen or _RELEASE_BOILERPLATE.search(line):
                continue
            if _LATEST_QUARTER_KEY_PATTERN.search(line):
                seen.add(line)
                key_lines.append(line)

        body = opening
        if targets:
            body += "\n\nTARGETS:\n" + "\n".join(targets)
        body += "\n\nKEY LINES:\n" + "\n".join(key_lines)
        body = body[:6000]

        return f"--- 📰 LATEST QUARTER (8-K Ex.99.1 filed {filed_date}) --- [SEC]\n{body}"

    except Exception as e:
        print(f"   ⚠️ 8-K earnings release extraction failed: {e}")
        return ""


# --- Peer Company Discovery & Benchmarking ---

# Keys are lowercased with non-alphanumeric chars stripped for fuzzy matching
SECTOR_PEERS = {
    'Technology': {
        'software application': ['MSFT', 'CRM', 'INTU', 'NOW', 'ORCL'],
        'software infrastructure': ['MSFT', 'ORCL', 'SNOW', 'MDB', 'DDOG'],
        'semiconductors': ['NVDA', 'AMD', 'INTC', 'AVGO', 'QCOM', 'TXN'],
        'consumer electronics': ['AAPL', 'SONY', 'DELL', 'HPQ'],
        'information technology services': ['ACN', 'IBM', 'CTSH', 'INFY'],
    },
    'Communication Services': {
        'internet content information': ['GOOG', 'META', 'SNAP', 'PINS'],
        'entertainment': ['NFLX', 'DIS', 'WBD', 'PARA'],
    },
    'Consumer Cyclical': {
        'internet retail': ['AMZN', 'BABA', 'JD', 'MELI'],
    },
    'Healthcare': {
        'drug manufacturers': ['LLY', 'JNJ', 'PFE', 'MRK', 'ABBV'],
        'drug manufacturers specialty generic': ['TCNNF', 'CURLF', 'GTBIF', 'CRLBF', 'MRMD'],
    },
    'Financial Services': {
        'banks': ['JPM', 'BAC', 'WFC', 'GS', 'MS'],
    },
    'Basic Materials': {
        'gold': ['NEM', 'AEM', 'GFI', 'KGC', 'AGI', 'WPM'],
        'copper': ['FCX', 'SCCO', 'HBM', 'TECK'],
        'steel': ['NUE', 'STLD', 'CLF', 'X'],
    },
}


def _validate_ticker(candidate, target_mcap):
    """Validate a ticker exists in yfinance and has reasonable market cap."""
    try:
        t = yf.Ticker(candidate)
        info = t.info
        if not info.get('longName'):
            return None
        mcap = info.get('marketCap', 0)
        mcap_floor = 200e6 if (target_mcap and target_mcap < 5e9) else 1e9
        if mcap < mcap_floor:
            return None
        # Market cap range: relaxed for mega-caps
        if target_mcap and target_mcap > 500e9:
            if mcap < target_mcap * 0.01 or mcap > target_mcap * 100:
                return None
        elif target_mcap:
            if mcap < target_mcap * 0.05 or mcap > target_mcap * 20:
                return None
        return candidate
    except Exception:
        return None


def get_superinvestor_registry(ticker, company_name):
    """Find sophisticated holders, their position size, and their COST BASIS.

    Cost basis is the point of this block: it reveals the price at which informed
    capital actually acted, which is a different question from what the business
    is worth. Position size reveals conviction — a 0.05% stake in a concentrated
    fund and a 43% stake are not the same signal.
    """
    print(f"{Fore.CYAN}🏦 Searching for superinvestor holdings ({ticker})...{Style.RESET_ALL}")
    queries = [
        f"{company_name} {ticker} 13F superinvestor holdings percent of portfolio average price",
        f"{ticker} hedge fund guru portfolio position cost basis shares held {CURRENT_YEAR}",
        f"{company_name} strategic investor stake purchase price block trade {CURRENT_YEAR}",
    ]
    hits = []
    for q in queries:
        try:
            r = _tavily_query(q, max_results=2, content_limit=700, label="HOLDER", topic="finance")
            if r:
                hits.append(r)
        except Exception:
            continue

    body = "\n".join(h for h in hits if h).strip()
    if not body:
        return ""

    return (
        "\n    --- 🏦 SUPERINVESTOR REGISTRY ---\n"
        "    For each holder below extract: name, % of portfolio, share count, "
        "AVERAGE COST BASIS, and quarter opened.\n"
        "    Compare every cost basis to the current price. A sophisticated buyer's "
        "entry answers a different question than intrinsic value: it tells you where "
        "informed capital was willing to act. If every named holder bought materially "
        "below spot, the council is not disagreeing with them — it is agreeing with "
        "them at a different price, and must say so explicitly.\n"
        "    Weigh POSITION SIZE as conviction: a token stake in a concentrated fund is "
        "curiosity, not a fat pitch. Note the DATE of any public thesis — a claim "
        "restated at today's price is a different claim from one formed at a much "
        "lower entry.\n\n"
        f"{body}\n"
    )


def get_peer_companies(ticker, company_name, info):
    """Identify 4-5 publicly traded peer companies for benchmarking.

    Three-layer discovery: Tavily search -> sector fallback map -> validation.
    """
    print(f"{Fore.CYAN}🏟️  Identifying peer companies for {ticker}...{Style.RESET_ALL}")

    target_mcap = info.get('marketCap', 0)
    sector = info.get('sector', '')
    industry = info.get('industry', '')
    candidates = set()

    # Layer 1: Tavily search for competitors
    try:
        result = _tavily_query(
            f"{company_name} top competitors publicly traded stock ticker {CURRENT_YEAR}",
            max_results=3, content_limit=800, label="PEERS", topic="finance"
        )
        if result:
            ticker_pattern = re.compile(r'(?:\(|\$|NASDAQ:\s*|NYSE:\s*|AMEX:\s*)([A-Z]{1,5})(?:\)|\s|,|\.)')
            found = ticker_pattern.findall(result)
            noise = {'CEO', 'CFO', 'COO', 'CTO', 'IPO', 'ETF', 'LLC', 'INC', 'USA', 'NYSE', 'SEC',
                     'THE', 'AND', 'FOR', 'NOT', 'ALL', 'NOW', 'NEW', 'ONE', 'TWO', 'ANY', 'OUR'}
            candidates.update(t for t in found if t != ticker and t not in noise and len(t) >= 2)
    except Exception:
        pass

    # Layer 2: Sector fallback map
    # Always add sector fallback peers (Tavily may return noise that fails validation)
    sector_map = SECTOR_PEERS.get(sector, {})
    # Normalize industry string for fuzzy matching (strip dashes, collapse spaces, lowercase)
    industry_normalized = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9 ]', '', industry.lower())).strip()
    industry_peers = []
    for key, peers_list in sector_map.items():
        if key in industry_normalized or industry_normalized in key:
            industry_peers = peers_list
            break
    if not industry_peers:
        try:
            result = _tavily_query(
                f"{sector} {industry} largest publicly traded companies stock tickers",
                max_results=2, content_limit=600, label="PEERS"
            )
            if result:
                ticker_pattern = re.compile(r'(?:\(|\$|NASDAQ:\s*|NYSE:\s*)([A-Z]{2,5})(?:\)|\s|,|\.)')
                found = ticker_pattern.findall(result)
                industry_peers = [t for t in found if t != ticker][:5]
        except Exception:
            pass
    candidates.update(t for t in industry_peers if t != ticker)

    # Layer 3: Validate candidates in parallel
    candidates_list = list(candidates)[:8]  # Cap at 8 to validate
    validated = []
    with ThreadPoolExecutor(max_workers=len(candidates_list) or 1) as pool:
        futures = {pool.submit(_validate_ticker, c, target_mcap): c for c in candidates_list}
        for future in futures:
            result = future.result()
            if result:
                validated.append(result)

    return validated[:5]  # Return top 5


def _extract_company_metrics(ticker_str):
    """Extract key financial metrics from a yfinance ticker for benchmarking."""
    try:
        t = yf.Ticker(ticker_str)
        info = t.info
        fin = t.financials
        bs = t.balance_sheet
        cf = t.cashflow

        # Revenue and growth
        try:
            revs = fin.loc[_revenue_label(fin)].iloc[:2]
            revenue = revs.iloc[0]
            rev_prior = revs.iloc[1]
            rev_growth = (revenue - rev_prior) / rev_prior if rev_prior > 0 else 0
        except Exception:
            revenue = 0
            rev_growth = 0

        # Gross margin
        try:
            gp = fin.loc['Gross Profit'].iloc[0]
            gross_margin = gp / revenue if revenue > 0 else 0
        except Exception:
            gross_margin = 0

        # Net income for ROIC
        try:
            ni = fin.loc['Net Income'].iloc[0]
        except Exception:
            ni = 0

        # Invested capital (equity + LT debt)
        try:
            equity = bs.loc['Stockholders Equity'].iloc[0] if 'Stockholders Equity' in bs.index else 0
            lt_debt = bs.loc['Long Term Debt'].iloc[0] if 'Long Term Debt' in bs.index else 0
            invested = equity + lt_debt
            roic = ni / invested if invested > 0 else 0
        except Exception:
            roic = 0

        # FCF margin
        try:
            fcf = cf.loc['Free Cash Flow'].iloc[0]
            fcf_margin = fcf / revenue if revenue > 0 else 0
        except Exception:
            fcf_margin = 0

        # SBC / Revenue
        try:
            sbc = cf.loc['Stock Based Compensation'].iloc[0]
            sbc_rev = sbc / revenue if revenue > 0 else 0
        except Exception:
            sbc_rev = 0

        # P/E
        pe = info.get('trailingPE', 0) or 0

        return {
            'roic': roic, 'fcf_margin': fcf_margin, 'sbc_rev': sbc_rev,
            'gross_margin': gross_margin, 'rev_growth': rev_growth, 'pe_ratio': pe
        }
    except Exception:
        return None


def compute_peer_benchmarks(ticker, target_data, peer_data):
    """Format a peer comparison table with medians.

    Args:
        ticker: Target company ticker
        target_data: Dict with keys: roic, fcf_margin, sbc_rev, gross_margin, rev_growth, pe_ratio
        peer_data: Dict of {peer_ticker: {same keys}} — pre-computed or pass empty for insufficient data
    """
    if len(peer_data) < 2:
        return "PEER COMPARISON: Insufficient peer data (fewer than 2 valid peers found)"

    metrics = [
        ('ROIC', 'roic', '%', 100),
        ('FCF Margin', 'fcf_margin', '%', 100),
        ('SBC/Revenue', 'sbc_rev', '%', 100),
        ('Gross Margin', 'gross_margin', '%', 100),
        ('Rev Growth', 'rev_growth', '%', 100),
        ('P/E Ratio', 'pe_ratio', 'x', 1),
    ]

    peer_tickers = list(peer_data.keys())

    # Sanity gate: a peer set auto-selected from wrong sector metadata is worse
    # than no peer set. KSPI (a Kazakh bank) drew SNOW/MDB/DDOG and printed a
    # peer median P/E of 476.6x that every expert then had to be told to ignore.
    _pes = [(p.get('pe_ratio', 0) or 0) for p in peer_data.values()]
    if len([p for p in _pes if 0 < p < 100]) < 2:
        return (
            "\n    --- PEER COMPARISON SUPPRESSED ---\n"
            f"    Auto-selected peers ({', '.join(peer_tickers)}) failed the sanity gate: "
            "fewer than two returned a usable P/E between 0x and 100x.\n"
            "    This usually means the sector metadata is wrong for this company. No peer "
            "table is emitted — experts must not reason from a fabricated median.\n"
            "    If peer context matters here, name comparables manually by business model "
            "and geography.\n"
        )


    lines = ["--- PEER COMPARISON ---"]
    lines.append(f"Peers: {', '.join(peer_tickers)}\n")

    # Header
    header = f"| {'Metric':<12} | {ticker:<7}"
    for pt in peer_tickers:
        header += f" | {pt:<7}"
    header += f" | {'Peer Median':<11} |"
    lines.append(header)

    separator = f"|{'-'*14}|{'-'*9}"
    for _ in peer_tickers:
        separator += f"|{'-'*9}"
    separator += f"|{'-'*13}|"
    lines.append(separator)

    summary_parts = []

    for label, key, suffix, mult in metrics:
        target_val = target_data.get(key, 0)
        peer_vals = [peer_data[pt].get(key, 0) for pt in peer_tickers if peer_data[pt].get(key, 0) != 0]
        median_val = statistics.median(peer_vals) if peer_vals else 0

        if suffix == '%':
            row = f"| {label:<12} | {target_val*mult:>5.1f}% "
            for pt in peer_tickers:
                v = peer_data[pt].get(key, 0)
                row += f" | {v*mult:>5.1f}% "
            row += f" | {median_val*mult:>5.1f}%      |"
            diff = (target_val - median_val) * mult
            summary_parts.append(f"{label} {diff:+.1f}pp")
        else:
            row = f"| {label:<12} | {target_val*mult:>5.1f}x "
            for pt in peer_tickers:
                v = peer_data[pt].get(key, 0)
                row += f" | {v*mult:>5.1f}x "
            row += f" | {median_val*mult:>5.1f}x       |"
            diff = (target_val - median_val) * mult
            summary_parts.append(f"{label} {diff:+.1f}x")

        lines.append(row)

    lines.append(f"\n{ticker} vs Peer Median: {' | '.join(summary_parts)}")

    return "\n".join(lines)


def get_customer_segmentation(ticker, company_name):
    """Search for enterprise vs SMB/prosumer revenue breakdown."""
    print(f"{Fore.CYAN}🏢 Searching for customer segmentation...{Style.RESET_ALL}")
    return _tavily_query(
        f"{company_name} enterprise vs SMB individual revenue breakdown percentage {CURRENT_YEAR}",
        max_results=3, content_limit=800,
        label="SEGMENTATION", topic="finance"
    )


def build_initial_dossier(ticker):
    print(f"\n{Fore.MAGENTA}🏗️  Constructing Base Dossier for {ticker}...{Style.RESET_ALL}")

    with ThreadPoolExecutor(max_workers=12) as pool:
        # Phase 1: Fire independent root tasks
        fut_yf = pool.submit(_fetch_yf, ticker)
        fut_cik = pool.submit(get_cik, ticker)

        # Phase 2b: As soon as yfinance is ready, get company name + fire all Tavily
        stock, info = fut_yf.result()
        company_name = info.get('longName') or info.get('shortName') or ticker
        fut_val = pool.submit(get_advanced_valuations, ticker, info, stock)

        # All Tavily searches use company name for better relevance
        fut_news = pool.submit(get_tavily_strategy, ticker, company_name)
        # Extract CEO name from yfinance info if available
        ceo_name = None
        try:
            officers = info.get('companyOfficers', [])
            for officer in officers:
                if 'CEO' in officer.get('title', '').upper() or 'CHIEF EXECUTIVE' in officer.get('title', '').upper():
                    ceo_name = officer.get('name')
                    break
        except Exception:
            pass

        fut_transcript = pool.submit(get_earnings_transcript_intel, ticker, company_name, ceo_name)
        fut_nrr = pool.submit(get_nrr_intel, ticker, company_name)
        fut_product_econ = pool.submit(get_product_economics, ticker, company_name)
        fut_ecosystem = pool.submit(get_ecosystem_intel, ticker, company_name)
        fut_cultural = pool.submit(get_cultural_intel, ticker, company_name)
        fut_disruptor = pool.submit(get_disruptor_intel, company_name)
        fut_peers = pool.submit(get_peer_companies, ticker, company_name, info)
        fut_holders = pool.submit(get_superinvestor_registry, ticker, company_name)
        fut_segmentation = pool.submit(get_customer_segmentation, ticker, company_name)

        # Phase 2a: As soon as CIK is ready, fan out SEC-dependent tasks
        cik = fut_cik.result()
        fut_xbrl = pool.submit(get_xbrl_facts, cik) if cik else None
        fut_release = pool.submit(get_latest_earnings_release, cik) if cik else None
        fut_geography = pool.submit(get_revenue_geography, cik) if cik else None
        fut_pricing = pool.submit(get_pricing_statements, cik) if cik else None
        fut_sec_sections = pool.submit(get_sec_sections, ticker, "10-K", cik)
        fut_sec_ars = pool.submit(get_sec_text, ticker, "ARS", cik)

        # Phase 3: Collect SEC results first (needed for competitive intel + fallbacks)
        val_report = fut_val.result()
        xbrl_data = fut_xbrl.result() if fut_xbrl else None
        release_block = fut_release.result() if fut_release else ""
        geography = fut_geography.result() if fut_geography else None
        pricing_evidence = fut_pricing.result() if fut_pricing else None

        # Extract quarterly revenues for velocity display
        quarterly_revenues, quarter_labels = [], []
        try:
            q_fin = stock.quarterly_financials
            q_rev_label = _revenue_label(q_fin)
            if q_rev_label:
                for col, v in q_fin.loc[q_rev_label].iloc[:4].items():
                    if v > 0:
                        quarterly_revenues.append(v)
                        quarter_labels.append(str(col)[:10])  # Timestamp -> YYYY-MM-DD
        except Exception:
            pass
        sec_result = fut_sec_sections.result()
        sec_ars = fut_sec_ars.result()

        # Extract sections
        sections = sec_result.get('sections', {}) if sec_result else {}
        item1, item1a, item7 = _drop_duplicate_sections(
            sections.get('item1', ''), sections.get('item1a', ''), sections.get('item7', ''))

        # Phase 3b: If SEC sections are empty (non-US company), fetch narrative fallbacks
        if not item1 and not item1a and not item7:
            fallbacks = _get_narrative_fallbacks(company_name, pool)
            item1 = fallbacks.get('item1', '')
            item1a = fallbacks.get('item1a', '')
            item7 = fallbacks.get('item7', '')

        # Phase 2c: Competitive intel (use whatever narrative text we have)
        fut_competitive = pool.submit(
            get_competitive_intel, ticker,
            item1, item1a, company_name
        )

        # Collect remaining results
        news = fut_news.result()
        transcript = fut_transcript.result()
        nrr_data = fut_nrr.result()
        product_econ = fut_product_econ.result()
        competitive_intel = fut_competitive.result()
        ecosystem_intel = fut_ecosystem.result()
        cultural_intel = fut_cultural.result()
        disruptor_intel = fut_disruptor.result()

        # Peer benchmarks (safe — won't break if peer discovery fails)
        peer_block = ""
        _peer_bench_data = None
        try:
            peer_tickers = fut_peers.result()
            if peer_tickers:
                target_metrics = _extract_company_metrics(ticker)
                if target_metrics:
                    with ThreadPoolExecutor(max_workers=len(peer_tickers)) as peer_pool:
                        peer_futures = {peer_pool.submit(_extract_company_metrics, pt): pt for pt in peer_tickers}
                        peer_metrics = {}
                        for future in peer_futures:
                            pt = peer_futures[future]
                            r = future.result()
                            if r:
                                peer_metrics[pt] = r
                    peer_block = compute_peer_benchmarks(ticker, target_metrics, peer_metrics)
                    # Preserve structured data for HTML dashboard (merged into key_metrics later)
                    _peer_bench_data = {
                        'target': target_metrics,
                        'peers': peer_metrics,
                    }
        except Exception as e:
            print(f"   ⚠️ Peer benchmarks failed: {e}")

        segmentation_data = ""
        try:
            segmentation_data = fut_segmentation.result() or ""
        except Exception:
            pass

    # Currency symbol — needed by multiple formatters below
    price_curr = info.get('currency', 'USD')
    fin_curr = info.get('financialCurrency', price_curr)
    if price_curr == 'GBp' or fin_curr == 'GBP':
        c_sym = '£'
    else:
        c_sym = get_currency_symbol(info)

    try:
        holder_block = fut_holders.result()
    except Exception:
        holder_block = ""

    # A foreign private issuer files in its home currency but lists in another
    # (Kaspi.kz: KZT filings, USD listing). Everything below stamps c_sym — the
    # PRICE currency — onto figures pulled straight from the filings, so those
    # figures must be converted first or KZT 4.0tn of revenue prints as "$4046B".
    # GBp vs GBP is a denomination difference, not a currency one.
    _norm = lambda c: 'GBP' if c == 'GBp' else c
    _fx_rate = 1.0
    if _norm(fin_curr) != _norm(price_curr):
        _fx_rate = _fetch_fx_rate(_norm(fin_curr)) or 1.0

    # Assemble (pure CPU, no I/O)
    # Use XBRL data if available, otherwise fall back to yfinance extraction
    forensic_data = xbrl_data
    if not forensic_data:
        # get_xbrl_facts already returns USD; the yfinance fallback does not, so
        # convert here rather than widen extract_yf_forensic's signature.
        forensic_data = _to_price_currency(extract_yf_forensic(stock, info), _fx_rate)

    forensic_block = format_forensic_block(forensic_data, c_sym)

    # Conditional acquisition search: fire only when goodwill jumped >50% AND
    # no iXBRL acquisition disclosure was found
    acquisition_context = ""
    if forensic_data and len(forensic_data.get('sorted_dates', [])) >= 2:
        dates_sorted = forensic_data['sorted_dates']
        gw_latest = forensic_data['yearly'].get(dates_sorted[0], {}).get('goodwill', 0)
        gw_prior = forensic_data['yearly'].get(dates_sorted[1], {}).get('goodwill', 0)
        if gw_prior > 0 and ((gw_latest - gw_prior) / gw_prior) > 0.50:
            textblocks_dict_local = sec_result.get('textblocks', {}) if sec_result else {}
            if 'acquisitions' not in textblocks_dict_local:
                print(f"{Fore.YELLOW}🔍 Goodwill jumped >50% — scanning for acquisition details...{Style.RESET_ALL}")
                # Layer 2: Try 8-K filing
                if cik:
                    acquisition_context = _get_acquisition_from_8k(cik)
                # Layer 3: Improved Tavily fallback
                if not acquisition_context:
                    try:
                        fiscal_year = dates_sorted[0][:4]
                        gw_change = gw_latest - gw_prior
                        gw_change_b = abs(gw_change) / 1e9
                        acq_response = tavily.search(
                            query=f"{company_name} completed acquisition {fiscal_year} ${gw_change_b:.0f} billion deal closed",
                            search_depth='basic', max_results=3
                        )
                        for r in acq_response.get('results', []):
                            acquisition_context += f"ACQUISITION: {r['title']}\n{r['content'][:600]}\n\n"
                    except Exception as e:
                        print(f"   ⚠️ Acquisition search failed: {e}")

    # Controversy-anchored transcript query (needs forensic data, so runs in Phase 4)
    controversy_transcript = ""
    if ceo_name and forensic_data:
        controversy_topic = "competitive threats growth sustainability"
        latest_fd = forensic_data.get('latest', {})
        if not latest_fd and forensic_data.get('sorted_dates'):
            latest_fd = forensic_data['yearly'].get(forensic_data['sorted_dates'][0], {})
        fd_dates = forensic_data.get('sorted_dates', [])
        if len(fd_dates) >= 2:
            gw_curr = forensic_data['yearly'].get(fd_dates[0], {}).get('goodwill', 0)
            gw_prev = forensic_data['yearly'].get(fd_dates[1], {}).get('goodwill', 0)
            if gw_prev > 0 and (gw_curr - gw_prev) / gw_prev > 0.5:
                controversy_topic = "acquisition goodwill overpayment"
        sbc = latest_fd.get('sbc', 0)
        rev = latest_fd.get('revenue', 0)
        if rev > 0 and sbc / rev > 0.05:
            controversy_topic = "stock compensation dilution earnings quality"
        # Fire targeted query
        controversy_result = _tavily_query(
            f"{company_name} {ceo_name} responds {controversy_topic} earnings call {CURRENT_YEAR}",
            max_results=2, content_limit=2000,
            label="TRANSCRIPT", topic="finance", search_depth="basic",
            relevance_filter=company_name.split()[0] if company_name else None
        )
        if controversy_result:
            controversy_transcript = f"\n--- CEO CONTROVERSY RESPONSE ---\n{controversy_result}"
            controversy_transcript += "\n[TRANSCRIPT_QUALITY: CONTROVERSY_DIALOGUE]"
        else:
            controversy_transcript = "\n[TRANSCRIPT_QUALITY: SUMMARY_ONLY]"

    textblocks_dict = sec_result.get('textblocks', {}) if sec_result else {}
    textblocks = format_textblocks(textblocks_dict)
    buyback_block = format_buyback_analysis(forensic_data)
    opex_block = format_opex_breakdown(forensic_data, textblocks_dict.get('sbc_allocation', ''), c_sym)

    # Scan MD&A for NRR mentions
    nrr_from_mda = _scan_for_nrr(item7)
    nrr_combined = "\n".join(filter(None, [nrr_data, nrr_from_mda]))

    if sec_ars:
        strategy_section = f"--- CEO LETTER (SEC) ---\n{sec_ars[:20000]}"
    else:
        strategy_section = f"--- TRANSCRIPTS & STRATEGY (TAVILY) ---\n{transcript}"

    rev_label = _revenue_label(stock.financials)
    try:
        revs = stock.financials.loc[rev_label].iloc[:3][::-1]
        trend_line = " -> ".join([f"{c_sym}{x * _fx_rate/1e9:.1f}B" for x in revs])
    except Exception:
        trend_line = "N/A"
    if rev_label is None:
        trend_line = ("N/A — ⚠️ DATA WARNING: no revenue row in yfinance financials "
                      "(neither 'Total Revenue' nor 'Operating Revenue'); margins and stress test are blank.")

    # Compute key_metrics for HTML dashboard hero card
    key_metrics = {
        'price': info.get('currentPrice', 0) or info.get('regularMarketPrice', 0),
        'pe_ratio': info.get('trailingPE', 0) or 0,
        'roic': 0,
        'fcf': 0,
        'owner_yield': 0,
    }
    try:
        fcf = stock.cashflow.loc['Free Cash Flow'].iloc[0]
        key_metrics['fcf'] = fcf * _fx_rate
        mcap = info.get('marketCap', 0)
        if mcap > 0:
            key_metrics['owner_yield'] = key_metrics['fcf'] / mcap
    except Exception:
        pass
    try:
        ni = stock.financials.loc['Net Income'].iloc[0]
        equity = stock.balance_sheet.loc['Stockholders Equity'].iloc[0] if 'Stockholders Equity' in stock.balance_sheet.index else 0
        lt_debt = stock.balance_sheet.loc['Long Term Debt'].iloc[0] if 'Long Term Debt' in stock.balance_sheet.index else 0
        invested = equity + lt_debt
        if invested > 0:
            key_metrics['roic'] = ni / invested
    except Exception:
        pass
    try:
        gf_match = re.search(r'GRAHAM FLOOR.*?:\s*\$?([\d,.]+)', val_report)
        if gf_match:
            key_metrics['graham_floor'] = float(gf_match.group(1).replace(',', ''))
        parsed_yield = _parse_owner_yield(val_report)
        if parsed_yield is not None:
            key_metrics['owner_yield'] = parsed_yield
        dcf_match = re.search(r'CONSERVATIVE.*?:\s*\$?([\d,.]+)', val_report)
        if dcf_match:
            key_metrics['dcf_conservative'] = float(dcf_match.group(1).replace(',', ''))
    except Exception:
        pass
    # Merge peer bench data if available
    if _peer_bench_data:
        key_metrics['peer_bench'] = _peer_bench_data
    actual_fcf = _latest_fcf(stock, _fx_rate)
    # Save key_metrics for HTML assembly
    key_metrics['ticker'] = ticker
    key_metrics['currency'] = 'GBP' if price_curr == 'GBp' else price_curr
    try:
        import json as _json
        import os as _os
        _os.makedirs(f'/tmp/silicon_council/{ticker}', exist_ok=True)
        with open(f'/tmp/silicon_council/{ticker}/key_metrics.json', 'w') as _f:
            _json.dump(key_metrics, _f)
    except Exception as e:
        print(f"⚠️  Could not save key_metrics.json: {e}")

    _px = info.get('currentPrice', 0) or info.get('regularMarketPrice', 0)
    return f"""
    TARGET: {ticker}
    COMPANY: {company_name}
    CURRENCY: {price_curr}{f" (converted from {fin_curr} filings @ {_fx_rate:.6f})" if _fx_rate != 1.0 else ""}
    {prior_council_run(ticker)}
    REVENUE TREND: {trend_line}
    {val_report}

    {forensic_block}

    {release_block}

    {buyback_block}

    {opex_block}

    {textblocks}

    {"--- 🏦 ACQUISITION CONTEXT (Tavily) ---" + chr(10) + acquisition_context if acquisition_context else ""}
    {holder_block}

    --- SECTION A: STRATEGY & VISION ---
    {strategy_section}

    --- SECTION B: MARKET CONTEXT ---
    {news}

    --- SECTION C: BUSINESS OVERVIEW (10-K Item 1) ---
    {item1[:10000] if item1 else '(Not extracted — non-US companies may not have SEC filings)'}

    --- SECTION D: RISK FACTORS (10-K Item 1A) ---
    {item1a[:15000] if item1a else '(Not extracted)'}

    --- SECTION E: MANAGEMENT DISCUSSION (10-K Item 7) ---
    {item7[:30000] if item7 else '(Not extracted)'}

    --- SECTION F: EARNINGS CALL HIGHLIGHTS ---
    {transcript if transcript else '(No transcript data found)'}
    {controversy_transcript}

    --- SECTION G: NET REVENUE RETENTION ---
    {nrr_combined if nrr_combined else '(No NRR data found)'}

    --- SECTION H: COMPETITIVE LANDSCAPE ---
    {competitive_intel if competitive_intel else '(No competitive data found)'}

    --- SECTION I: PRODUCT UNIT ECONOMICS ---
    {product_econ if product_econ else '(No product economics data found)'}

    --- SECTION J: ECOSYSTEM DYNAMICS ---
    {ecosystem_intel if ecosystem_intel else '(No ecosystem data found)'}

    --- SECTION K: CULTURAL & DEMOGRAPHIC ---
    {cultural_intel if cultural_intel else '(No cultural data found)'}

    --- SECTION L: DISRUPTION LANDSCAPE ---
    {disruptor_intel if disruptor_intel else '(No disruption data found)'}

    --- SECTION M: PEER COMPARISON ---
    {peer_block if peer_block else '(No peer comparison data found)'}

    --- SECTION N: CUSTOMER SEGMENTATION ---
    {segmentation_data if segmentation_data else '(No segmentation data found)'}

    {build_stress_test_table(forensic_data, c_sym, _is_lender(info, forensic_data), actual_fcf=actual_fcf)}
    {build_carry_block(info, _px, _fx_rate, c_sym, book_per_share=_book_value_per_price_unit(stock, info, _px, _fx_rate))}
    {build_earnings_velocity([q * _fx_rate for q in quarterly_revenues], c_sym, quarter_labels)}
    {build_cash_conversion(stock.quarterly_cashflow, stock.quarterly_financials, c_sym, _fx_rate)}
    {_balance_sheet_section(stock, _fx_rate, c_sym)}
    {build_pricing_power_block((xbrl_data or {}).get('margin_history') or yf_margin_history(stock, _norm(fin_curr)),
                               pricing_evidence, sec_filer=bool(cik))}
    {build_revenue_geography_block(geography, sec_filer=bool(cik))}
    {build_cost_of_equity_block(info.get('country'), _us_ten_year(), currency=_norm(price_curr),
                                local_risk_free=local_ten_year(_norm(price_curr)), geography=geography)}
    """

    # --- Data quality warning: count empty Tavily-dependent sections ---
    _tavily_sections = {
        'F (Earnings Call)': transcript, 'G (NRR)': nrr_combined,
        'H (Competitive)': competitive_intel, 'I (Product Econ)': product_econ,
        'J (Ecosystem)': ecosystem_intel, 'K (Cultural)': cultural_intel,
        'L (Disruption)': disruptor_intel, 'M (Peers)': peer_block,
        'N (Segmentation)': segmentation_data,
    }
    _empty = [k for k, v in _tavily_sections.items() if not v]
    if _empty:
        _total = len(_tavily_sections)
        print(f"\n{Fore.YELLOW}⚠️  DATA QUALITY: {len(_empty)}/{_total} Tavily sections empty "
              f"({', '.join(_empty)}). API may be exhausted.{Style.RESET_ALL}")
        _sec_ok = [s for s in ['C (10-K Item 1)', 'D (Risk Factors)', 'E (MD&A)']
                   if any([item1, item1a, item7])]
        if _sec_ok:
            print(f"   SEC sections populated: {', '.join(_sec_ok)}")

DEFAULT_REPORT_DIR = "/Users/tallempert/Library/Mobile Documents/iCloud~md~obsidian/Documents/Tal/reports"


def prior_council_run(ticker, index_path=None):
    """The last council verdict on this ticker, from the corpus index, as one
    dossier line, or "" on a first run or when the index cannot be read.

    MC.PA, 2026-10-04: a re-run's buy zone can move a long way on a changed
    method alone (here, the hurdle's risk-free leg). The synthesist must see
    the prior zone to say what moved it.
    """
    path = index_path or os.path.join(DEFAULT_REPORT_DIR, "CORPUS_INDEX.md")
    try:
        with open(path, encoding="utf-8") as f:
            rows = [[c.strip() for c in line.strip().strip("|").split("|")]
                    for line in f if line.startswith("|")]
        row = next(r for r in rows[1:] if r[0].startswith(f"[{ticker}]("))
        cell = dict(zip(rows[0], row))
        return (f"PRIOR COUNCIL RUN: {cell['Date']} {cell['Decision'].strip('*')}, "
                f"buy zone {cell['Buy Zone']}, price {cell['Price @ Analysis']}")
    except Exception:
        return ""

def clean_ansi(text):
    """Remove ANSI color codes from text."""
    if not isinstance(text, str): return str(text)
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return ansi_escape.sub('', text)

def save_to_markdown(ticker, verdict, reports, simple_report=None, base_dir=None):
    """
    Smarter Save Function: Handles both 'Deep Dive' and 'Simple' reports.
    Returns a dictionary of filenames: {'full': path, 'simple': path}
    """

    # --- 1. CONFIGURATION ---
    base_dir = base_dir or DEFAULT_REPORT_DIR

    if not os.path.exists(base_dir):
        os.makedirs(base_dir)

    date_str = datetime.now().strftime("%Y-%m-%d")

    # --- 3. HELPER: FILE WRITER ---
    def write_file(suffix, content_body):
        filename = f"{base_dir}/{ticker}_{suffix}_{date_str}.md"
        try:
            with open(filename, "w", encoding="utf-8") as f:
                f.write(content_body)
            return filename
        except Exception as e:
            print(f"❌ Error saving {suffix}: {e}")
            return None

    saved_paths = {}

    # --- 4. BUILD FULL REPORT ---
    # Only build if we have the verdict and reports
    if verdict and reports:
        full_content = f"# 🦁 THE SILICON COUNCIL REPORT: {ticker}\n"
        full_content += f"**Date:** {datetime.now().strftime('%B %d, %Y')}\n\n"
        
        # A. Verdict
        full_content += "---\n## ⚖️ MUNGER'S VERDICT\n"
        full_content += f"{clean_ansi(verdict)}\n\n"
        
        # B. The Teacher
        if "teacher" in reports:
            full_content += "---\n## 👨‍🏫 THE BUSINESS EXPLANATION\n"
            full_content += f"{clean_ansi(reports['teacher'])}\n\n"

        # C. The Evidence
        full_content += "---\n## 📂 EVIDENCE & ANALYSIS\n"
        for key, text in reports.items():
            if key == "teacher": continue
            if key == "reality_check": continue # Skip here, we want it at the end!
            if key == "memo": continue          # its own file below
            full_content += f"### 🕵️ {key.replace('_', ' ').upper()} REPORT\n"
            full_content += f"{clean_ansi(text)}\n"
            full_content += "\n" + "-"*40 + "\n\n"
        
        # D. The Reality Check (New Section at the Bottom)
        if 'reality_check' in reports:
            full_content += "---\n# 🏛️ THE FINAL REALITY CHECK\n"
            full_content += "*A critique from the historical personas of Munger and Buffett.*\n\n"
            full_content += f"{clean_ansi(reports['reality_check'])}\n\n"
            
        # Save it
        saved_paths['full'] = write_file("Analysis", full_content)

    # --- 5. BUILD SIMPLE REPORT ---
    if simple_report:
        simple_content = f"# 🍷 {ticker}: The 'Dinner Table' Analysis\n"
        simple_content += f"**Date:** {datetime.now().strftime('%B %d, %Y')}\n\n"
        simple_content += f"{clean_ansi(simple_report)}\n"
        
        # Save it
        saved_paths['simple'] = write_file("SIMPLE", simple_content)

    # --- 6. INVESTOR MEMO: the council's conclusion as one analyst's letter ---
    if reports and reports.get("memo"):
        memo_content = f"**{ticker} — Silicon Council investor memo, {datetime.now().strftime('%B %d, %Y')}**\n\n"
        memo_content += f"{clean_ansi(reports['memo'])}\n"
        saved_paths['memo'] = write_file("Memo", memo_content)

    return saved_paths


import html as _html

_EXPERT_LABELS = {
    "jeff_bezos": "Jeff Bezos — Flywheel",
    "warren_buffett": "Warren Buffett — Moat",
    "michael_burry": "Michael Burry — Forensic",
    "tim_cook": "Tim Cook — Operations",
    "steve_jobs": "Steve Jobs — Product Soul",
    "psychologist": "Behavioral Psychologist",
    "sherlock": "Sherlock — Corporate Biography",
    "futurist": "Futurist — Growth Premium",
    "biologist": "Biologist — Ecosystem",
    "historian": "Historian — Disruption Patterns",
    "anthropologist": "Anthropologist — Culture",
    "lynch": "Peter Lynch — Contrarian Optimist",
}

def _parse_expert_summary(report_text):
    """Extract structured fields from expert report.

    Handles multiple formats:
    1. Structured ---SUMMARY--- block (with or without ---END SUMMARY---)
    2. VERDICT:/CONFIDENCE: lines anywhere in the text
    3. Free-form "Verdict: BUY" or "**Verdict:** HOLD" patterns
    """
    def clean(val):
        """Strip markdown formatting from extracted value."""
        return val.strip('*').strip(':').strip().strip('*').strip()

    def extract_from(text, pattern, default=''):
        m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if not m:
            return default
        return clean(m.group(1))

    # Try structured ---SUMMARY--- block first
    block = None
    match = re.search(r'#*\s*---SUMMARY---(.*?)---END SUMMARY---', report_text, re.DOTALL)
    if not match:
        match = re.search(r'#*\s*---SUMMARY---(.*?)(?=\n##|\n---[^S]|\Z)', report_text, re.DOTALL)
    if match:
        block = match.group(1)

    # If no block found, search the entire text
    search_text = block if block else report_text

    # Extract verdict — multiple patterns (including common aliases)
    verdict = ''
    for pattern in [
        r'VERDICT:\s*\**\s*(.+?)(?:\n|$)',
        r'SIGNAL:\s*\**\s*(.+?)(?:\n|$)',
        r'STANCE:\s*\**\s*(.+?)(?:\n|$)',
        r'RECOMMENDATION:\s*\**\s*(.+?)(?:\n|$)',
        r'\*\*(?:Verdict|VERDICT|Signal|Stance)[:\s]*\**\s*(.+?)(?:\*\*|\n|$)',
        r'(?:^|\n)\s*(?:Verdict|Signal|Stance)[:\s]+\**(.+?)(?:\*\*|\n|$)',
    ]:
        v = extract_from(search_text, pattern)
        if v and len(v) < 80:
            verdict = v
            break
    # Extract just the signal word from longer verdict text
    _VERDICT_WORDS = ['STRONG BUY', 'CAUTIOUS BUY', 'BUY', 'SELL', 'HOLD', 'WAIT', 'PASS', 'TOO UNCERTAIN']
    # Also map non-standard verdict phrases to standard words
    _VERDICT_ALIASES = {
        'GROWTH PREMIUM JUSTIFIED': 'BUY', 'PREMIUM JUSTIFIED': 'BUY',
        'KEYSTONE SPECIES': 'BUY', 'SURVIVOR': 'BUY', 'DURABLE COMPOUNDER': 'BUY',
        'CAUTIOUS WATCH': 'HOLD', 'ACCUMULATE': 'BUY', 'CAUTIOUS HOLD': 'HOLD',
    }
    if not verdict or len(verdict) > 20:
        scan = verdict.upper() if verdict else search_text[:800].upper()
        # Try exact verdict words first
        for word in _VERDICT_WORDS:
            if word in scan:
                verdict = word
                break
        # Then try aliases
        if not verdict or len(verdict) > 20:
            for alias, mapped in _VERDICT_ALIASES.items():
                if alias in scan:
                    verdict = mapped
                    break

    # Extract confidence — multiple field names
    conf_str = ''
    for conf_pattern in [
        r'CONFIDENCE[:\s]*\**\s*(\d+)',
        r'CONVICTION[:\s]*\**\s*(\d+)',
    ]:
        conf_str = extract_from(search_text, conf_pattern)
        if conf_str:
            break
    confidence = int(conf_str) if conf_str else 0
    # Fallback: look for "XX% confidence" or "XX/100" patterns
    if not confidence:
        m = re.search(r'(\d{2,3})%?\s*(?:confidence|conviction)', search_text, re.IGNORECASE)
        if not m:
            m = re.search(r'(\d{2,3})/100', search_text, re.IGNORECASE)
        if m:
            confidence = int(m.group(1))

    # Extract other fields (with aliases)
    key_metric = extract_from(search_text, r'KEY (?:METRIC|INSIGHT|FINDING)[:\s]*\**(.+?)(?:\n|$)')
    key_risk = extract_from(search_text, r'(?:KEY RISK|TRIPWIRE|PRIMARY RISK)[:\s]*\**(.+?)(?:\n|$)')
    bull_case = extract_from(search_text, r'BULL CASE[:\s]*\**(.+?)(?:\n|$)')
    moat_flag = extract_from(search_text, r'MOAT FLAG[:\s]*\**(.+?)(?:\n|$)')

    # Last-resort fallback: if we have a ---SUMMARY--- block but no structured fields,
    # scan the block text for verdict words and use the first sentence as key_metric
    if not verdict and block:
        for word in _VERDICT_WORDS:
            if word in block.upper():
                verdict = word
                break
        if not key_metric and block.strip():
            # Use first non-empty line as key_metric
            for line in block.strip().split('\n'):
                line = line.strip()
                if line and not line.startswith('EXPERT:') and not line.startswith('TICKER:'):
                    key_metric = line[:80]
                    break

    # If we got at least a verdict, return results
    if verdict or confidence or key_metric:
        return {
            'verdict': verdict,
            'confidence': confidence,
            'key_metric': key_metric[:80] if key_metric else '',
            'key_risk': key_risk,
            'bull_case': bull_case,
            'moat_flag': moat_flag,
        }

    return None


_MD_CODE = re.compile(r"^```[^\n]*\n.*?^```[ \t]*$|`[^`\n]+`", re.M | re.S)


def md_to_html(text):
    """Convert markdown text to HTML, with HTML-injection prevention.

    Prose is escaped before Markdown sees it. Code — fenced blocks and
    backtick spans — is left to Markdown, which escapes it itself; escaping
    it here too rendered every quote in the model ledger as a literal
    ``&quot;``. A fence's info string is cut to its first word
    (``json model_ledger`` → ``json``); Python-Markdown treats a two-word
    info string as no fence at all."""
    import markdown as _md
    cleaned = clean_ansi(str(text))
    parts, pos = [], 0
    for m in _MD_CODE.finditer(cleaned):
        parts.append(_html.escape(cleaned[pos:m.start()]))
        code = m.group(0)
        parts.append(re.sub(r"^```(\w+)[^\n]*", r"```\1", code) if code.startswith("```") else code)
        pos = m.end()
    parts.append(_html.escape(cleaned[pos:]))
    return _md.markdown("".join(parts), extensions=["tables", "fenced_code"])


_CITATION = re.compile(r" ?\[(\d+); (filing|calculation|media|search|judgment)\]")
_SOURCES_HEADING = "<h2>Sources and scope</h2>"


def memo_to_html(memo):
    """The memo's `[n; type]` tags as footnote marks that jump to source n in
    *Sources and scope*; the type rides along as the tooltip."""
    html = _CITATION.sub(r'<sup class="cite"><a href="#src-\1" title="\2">\1</a></sup>',
                         md_to_html(memo))
    head, heading, tail = html.partition(_SOURCES_HEADING)
    start, end = tail.find("<ol"), tail.find("</ol>")
    if heading and 0 <= start < end:
        numbered = itertools.count(1)
        items = re.sub(r"<li>", lambda _: f'<li id="src-{next(numbered)}">', tail[start:end])
        tail = tail[:start] + items + tail[end:]
    return head + heading + tail


PAGES_BASE = "https://tlempert.github.io/investor-reports"


def save_memo_html(ticker, memo, base_dir=None):
    """The investor memo as its own page: {TICKER}_Memo_{date}.html, one
    column, linking back to the dashboard. Returns {'memo_html': path} or {}."""
    if not memo or not str(memo).strip():
        return {}
    base_dir = base_dir or DEFAULT_REPORT_DIR
    os.makedirs(base_dir, exist_ok=True)
    m = re.search(r"^# (.+?)\s*$", clean_ansi(str(memo)), re.M)
    title = _html.escape(m.group(1)) if m else f"{ticker.upper()} — investor memo"
    date_display = datetime.now().strftime("%B %d, %Y")
    page = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        f'<title>{title}</title>'
        '<style>body{font-family:-apple-system,Georgia,serif;max-width:760px;margin:0 auto;padding:32px 20px;'
        'color:#1F2937;line-height:1.6;font-size:17px}h1{font-size:30px;line-height:1.2;margin-bottom:4px}'
        'h2{font-size:22px;margin-top:36px;border-bottom:1px solid #E5E7EB;padding-bottom:4px}h3{font-size:18px;margin-top:24px}'
        'table{border-collapse:collapse;margin:16px 0;width:100%;font-size:15px}th,td{border:1px solid #E5E7EB;padding:6px 10px;text-align:left}'
        'td:not(:first-child),th:not(:first-child){text-align:right}em{color:#4B5563}'
        '.meta{color:#6B7280;font-size:14px;margin-bottom:28px}.meta a{color:#2563EB}'
        'code{background:#F3F4F6;padding:1px 4px;border-radius:3px;font-size:14px}'
        'sup.cite{font-size:11px;line-height:0}sup.cite a{color:#2563EB;text-decoration:none}'
        'li:target{background:#FEF3C7}</style></head><body>'
        f'<div class="meta">Silicon Council investor memo · {ticker.upper()} · {date_display} · '
        f'<a href="{PAGES_BASE}/{ticker.upper()}.html">full council dashboard</a></div>'
        f'{memo_to_html(memo)}'
        f'<div class="meta" style="margin-top:40px">Generated by Silicon Council · {date_display}</div>'
        '</body></html>'
    )
    filename = f"{base_dir}/{ticker.upper()}_Memo_{datetime.now().strftime('%Y-%m-%d')}.html"
    try:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(page)
        return {"memo_html": filename}
    except Exception as e:
        print(f"Error saving memo HTML: {e}")
        return {}


def _ledger_price(verdict_text):
    """The `price` field of the memo's ```json model_ledger block, or None."""
    m = re.search(r"```json model_ledger\s*\n(.*?)```", verdict_text or "", re.S)
    if not m:
        return None
    pm = re.search(r'"price"\s*:\s*([\d.]+)', m.group(1))
    return float(pm.group(1)) if pm else None


def _parse_verdict_highlights(verdict_text):
    """Extract key fields from Munger's verdict for the hero card.

    Reads the structured EXECUTIVE SUMMARY block (anywhere in the file).
    If the block is missing, returns a DEGRADED result with minimal info
    derived from the council vote count. Does NOT fall back to legacy
    regex parsing of the prose — that's what produced the BABA bug.
    """
    result = {
        'decision': '',
        'trigger': '',
        'conviction': '',
        'council_vote': '',
        'thesis_sentence': '',
        'buy_zone_low': None,
        'buy_zone_high': None,
        'load_bearing': [],
        'primary_disagreement': '',
        'evidence_to_watch': [],
        'degraded': False,
    }

    block_match = re.search(
        r'(?:^|\n)(?:#{1,3}\s*)?(?:---\s*)?EXECUTIVE\s+SUMMARY[^\n]*\n(.*?)(?=\n##[^#]|\Z)',
        verdict_text,
        re.DOTALL | re.IGNORECASE,
    )

    if block_match:
        block = block_match.group(1)

        def extract_field(pattern, default=''):
            m = re.search(pattern, block, re.IGNORECASE)
            if not m:
                return default
            val = m.group(1).strip()
            val = val.strip('*').strip('_').strip()
            return val

        result['decision'] = (
            extract_field(r'\*\*Decision:\*\*\s*([^\n]+)')
            or extract_field(r'(?:^|\n)VERDICT:\s*([^\n]+)')
            or extract_field(r'(?:^|\n)DECISION:\s*([^\n]+)')
        ).upper()
        result['trigger'] = (
            extract_field(r'\*\*Trigger:\*\*\s*([^\n]+)')
            or extract_field(r'(?:^|\n)BUY[ _]ZONE:\s*([^\n]+)')
        )
        result['conviction'] = (
            extract_field(r'\*\*Conviction:\*\*\s*([^\n]+)')
            or extract_field(r'(?:^|\n)CONVICTION:\s*([^\n]+)')
        )
        result['council_vote'] = (
            extract_field(r'\*\*Council Vote:\*\*\s*([^\n]+)')
            or extract_field(r'(?:^|\n)COUNCIL[ _](?:VOTE|SPLIT):\s*([^\n]+)')
        )
        result['thesis_sentence'] = (
            extract_field(r'\*\*Thesis in One Sentence:\*\*\s*([^\n]+)')
            or extract_field(r'(?:^|\n)ONE[- ]LINE:\s*([^\n]+)')
            or extract_field(r'(?:^|\n)THESIS:\s*([^\n]+)')
        )

        # Prices may carry thousands separators ($1,900) — match commas and
        # strip them before float(), else "$1,900" parses as just "1".
        _NUM = r'\d[\d,]*(?:\.\d+)?'

        def _money(s):
            return float(s.replace(',', ''))

        # The memo states the zone twice: an explicit `**Buy Zone: $181–$268**`
        # line and, less reliably, inside the Trigger prose. Read the line first.
        zone_line = (extract_field(r'\*\*Buy Zone:\s*([^\n]+?)\*\*')
                     or extract_field(r'(?:^|\n)BUY[ _]ZONE:\s*([^\n]+)'))
        zone_match = (re.search(rf'\$({_NUM})\s*[-–—]\s*\$?({_NUM})', zone_line)
                      or re.search(rf'\$({_NUM})\s*[-–—]\s*\$?({_NUM})', result['trigger']))
        if zone_match:
            try:
                result['buy_zone_low'] = _money(zone_match.group(1))
                result['buy_zone_high'] = _money(zone_match.group(2))
            except ValueError:
                pass
        else:
            single_match = re.search(rf'[≤<=]\s*~?\$?({_NUM})', result['trigger'])
            if single_match:
                try:
                    result['buy_zone_high'] = _money(single_match.group(1))
                except ValueError:
                    pass
            floor_match = re.search(rf'floor\s+~?\$?({_NUM})', result['trigger'], re.IGNORECASE)
            if floor_match:
                try:
                    result['buy_zone_low'] = _money(floor_match.group(1))
                except ValueError:
                    pass

        lb_section = re.search(
            r'(?:###\s*Load[- ]Bearing\s+Factors|TRIPWIRES:|LOAD[- ]BEARING)[^\n]*\n(.*?)(?=###|\n[A-Z]{2,}[:\s]|\Z)',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        if lb_section:
            # Format 1: numbered with bold names: "1. **Name** — description"
            for m in re.finditer(
                r'^\s*\d+\.\s+\*\*([^*]+)\*\*\s*[—\-–]\s*(.+?)$',
                lb_section.group(1),
                re.MULTILINE,
            ):
                result['load_bearing'].append((m.group(1).strip(), m.group(2).strip()))
            # Format 2: bullet list: "- description → action"
            if not result['load_bearing']:
                for m in re.finditer(
                    r'^\s*[-*]\s+(.+?)$',
                    lb_section.group(1),
                    re.MULTILINE,
                ):
                    line = m.group(1).strip()
                    parts = re.split(r'\s*[→—\-–]\s*', line, maxsplit=1)
                    name = parts[0][:60]
                    desc = parts[1] if len(parts) > 1 else ''
                    result['load_bearing'].append((name, desc))

        pd_match = re.search(
            r'###\s*Primary\s+Disagreement\s*\n(.*?)(?=###|\Z)',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        if pd_match:
            result['primary_disagreement'] = pd_match.group(1).strip()

        ev_match = re.search(
            r'###\s*Evidence[^\n]*\n(.*?)(?=###|\Z|---)',
            block,
            re.DOTALL | re.IGNORECASE,
        )
        if ev_match:
            for m in re.finditer(r'^\s*[-*]\s+(.+?)$', ev_match.group(1), re.MULTILINE):
                result['evidence_to_watch'].append(m.group(1).strip())

        return result

    # Degraded path: structured block is missing
    print("⚠️ No EXECUTIVE SUMMARY block found in verdict — hero card degraded", file=sys.stderr)
    result['degraded'] = True

    vote_match = re.search(
        r'(\d+)\s*BUY[^.\n]*?(\d+)\s*HOLD(?:[^.\n]*?(\d+)\s*PASS)?[^.\n]*?(\d+)\s*SELL',
        verdict_text,
        re.IGNORECASE | re.DOTALL,
    )
    if vote_match:
        buy_n = int(vote_match.group(1))
        hold_n = int(vote_match.group(2))
        pass_n = int(vote_match.group(3) or 0)
        sell_n = int(vote_match.group(4))
        result['council_vote'] = f"{buy_n} BUY, {hold_n} HOLD, {pass_n} PASS, {sell_n} SELL"
        total = buy_n + hold_n + pass_n + sell_n
        if total > 0:
            if buy_n / total >= 0.5:
                result['decision'] = 'BUY'
            elif sell_n / total >= 0.25:
                result['decision'] = 'SELL'
            else:
                result['decision'] = 'HOLD'

    return result


def _dossier_ticker(dossier_path):
    """The ticker in the dossier's FINANCIAL PHYSICS header, or None."""
    try:
        with open(dossier_path, encoding='utf-8') as f:
            m = re.search(r'FINANCIAL PHYSICS \(([^)]+)\)', f.read())
        return m.group(1).strip() if m else None
    except OSError:
        return None


def load_key_metrics(tmp_dir, ticker):
    """key_metrics.json for the assemble step, or {} when none can be trusted.

    build_initial_dossier stamps the file with the ticker it was built from
    and writes it under that ticker's directory. When Yahoo stopped resolving
    ROG.SW (2026-09-18) the dossier was rebuilt from RO.SW: the good metrics
    landed in RO.SW/, and the job directory held only the zeroed file the
    failed ROG.SW build had left behind — which matched the job ticker and
    put $0 / 0.0% on the published hero card. So a file is accepted when it
    carries the job ticker or the ticker the dossier header names, the built
    ticker's own directory is tried as a fallback, and a file with no price
    (a build that got no quote) is never used.
    """
    import json
    built = _dossier_ticker(os.path.join(tmp_dir, 'initial_dossier.txt'))
    accepted = {t.upper() for t in (ticker, built) if t}
    candidates = [os.path.join(tmp_dir, 'key_metrics.json')]
    if built and built.upper() != ticker.upper():
        candidates.append(os.path.join(os.path.dirname(tmp_dir), built, 'key_metrics.json'))
    for km_path in candidates:
        if not os.path.exists(km_path):
            continue
        try:
            with open(km_path) as f:
                key_metrics = json.load(f)
        except (OSError, ValueError):
            continue
        stamped = key_metrics.get('ticker', '')
        if stamped.upper() not in accepted:
            print(f"⚠️  STALE key_metrics.json detected: contains {stamped}, expected {ticker}. Discarding.")
            continue
        if not key_metrics.get('price'):
            print(f"⚠️  key_metrics.json for {stamped} has no price (build got no quote). Discarding.")
            continue
        return key_metrics
    return {}


def save_to_html(ticker, verdict, reports, simple_report=None, base_dir=None,
                 key_metrics=None):
    """Save an interactive HTML dashboard alongside the markdown reports.
    Returns dict with 'html' key pointing to saved file path."""
    import string as _string
    base_dir = base_dir or DEFAULT_REPORT_DIR
    if not os.path.exists(base_dir):
        os.makedirs(base_dir)

    if not verdict or not reports:
        return {}

    date_str = datetime.now().strftime("%Y-%m-%d")
    date_display = datetime.now().strftime("%B %d, %Y")
    esc = lambda t: _html.escape(clean_ansi(str(t)))

    md2html = md_to_html

    def _verdict_visual(decision_str, degraded=False):
        """Map parsed decision to badge color, icon, and subtitle template."""
        d = (decision_str or '').upper().strip()
        if degraded:
            return {
                'color': '#9CA3AF',
                'bg': '#F3F4F6',
                'icon': '⚠',
                'subtitle': 'Structured summary unavailable — see full synthesis below',
                'word': d or 'ANALYSIS',
            }
        if d == 'STRONG BUY':
            return {'color': '#15803D', 'bg': '#DCFCE7', 'icon': '✓✓',
                    'subtitle': 'At or below the absurdly-cheap floor', 'word': 'STRONG BUY'}
        if d == 'BUY':
            return {'color': '#16A34A', 'bg': '#F0FDF4', 'icon': '✓',
                    'subtitle': 'At or below fair value limit', 'word': 'BUY'}
        if d == 'WAIT':
            return {'color': '#D97706', 'bg': '#FFFBEB', 'icon': '⏳',
                    'subtitle': '', 'word': 'WAIT'}
        if d == 'HOLD':
            return {'color': '#6B7280', 'bg': '#F3F4F6', 'icon': '◎',
                    'subtitle': "For existing holders — don't add, don't sell", 'word': 'HOLD'}
        if d == 'PASS':
            return {'color': '#6B7280', 'bg': '#F3F4F6', 'icon': '✗',
                    'subtitle': 'Outside circle of competence — move on', 'word': 'PASS'}
        if d == 'SELL':
            return {'color': '#DC2626', 'bg': '#FEF2F2', 'icon': '▼',
                    'subtitle': 'Thesis broken — exit recommendation', 'word': 'SELL'}
        if d in ('TOO UNCERTAIN', 'TOO_UNCERTAIN'):
            return {'color': '#7C3AED', 'bg': '#F5F3FF', 'icon': '?',
                    'subtitle': 'Dominant variable is uncalculable — deliberate step-away',
                    'word': 'TOO UNCERTAIN'}
        return {'color': '#D97706', 'bg': '#FFFBEB', 'icon': '◎',
                'subtitle': '', 'word': d or 'ANALYSIS'}

    # --- Parse verdict for badge color and highlights ---
    verdict_clean = clean_ansi(str(verdict))
    vh = _parse_verdict_highlights(verdict_clean)
    visual = _verdict_visual(vh.get('decision', ''), degraded=vh.get('degraded', False))
    badge_color = visual['color']
    badge_bg = visual['bg']
    badge_word = visual['word']
    badge_icon = visual['icon']

    # --- Hero rationale: first non-blank line of verdict ---
    hero_rationale = ""
    for line in verdict_clean.splitlines():
        line = line.strip().strip('*').strip('"').strip("'").strip()
        # Skip headers, separators, short lines, table rows, metadata lines
        if (len(line) > 40 and
            not line.startswith('#') and
            not line.startswith('|') and
            not line.startswith('---') and
            not line.startswith('Date:') and
            not line.startswith('Price:') and
            not re.match(r'^[\-=*_\s]+$', line)):
            hero_rationale = esc(line[:200])
            break

    # --- Metrics strip ---
    metrics_html = ""
    c_sym = get_currency_symbol(key_metrics or {})
    if key_metrics:
        boxes = []
        price = key_metrics.get("price")
        roic = key_metrics.get("roic")
        fcf = key_metrics.get("fcf")
        pe = key_metrics.get("pe_ratio")
        if price is not None:
            boxes.append(("Price", f"{c_sym}{price:,.0f}"))
        if roic is not None:
            boxes.append(("ROIC", f"{roic*100:.1f}%"))
        if fcf is not None:
            fcf_b = fcf / 1e9
            boxes.append(("FCF", f"{c_sym}{fcf_b:.1f}B"))
        if pe is not None:
            boxes.append(("P/E", f"{pe:.1f}x"))
        for label, value in boxes:
            boxes_html = (
                f'<div class="metric-box">'
                f'<div class="metric-value">{esc(value)}</div>'
                f'<div class="metric-label">{esc(label)}</div>'
                f'</div>'
            )
            metrics_html += boxes_html
        if metrics_html:
            metrics_html = f'<div class="metrics-strip">{metrics_html}</div>'

    # --- WAIT subtitle with actual price context ---
    badge_subtitle = visual['subtitle']
    if (vh.get('decision', '').upper() == 'WAIT' and vh.get('buy_zone_high')
            and key_metrics and key_metrics.get('price')):
        current_price = key_metrics['price']
        bz_high_sub = vh['buy_zone_high']
        bz_low_sub = vh.get('buy_zone_low') or bz_high_sub
        if current_price > bz_high_sub and bz_high_sub > 0:
            pct_above = ((current_price - bz_high_sub) / bz_high_sub) * 100
            badge_subtitle = (f"Currently {c_sym}{current_price:.2f}, {pct_above:.0f}% above buy trigger "
                              f"of {c_sym}{bz_low_sub:.0f}-{c_sym}{bz_high_sub:.0f}")

    # --- Thesis sentence ---
    thesis_html = ""
    if vh.get('thesis_sentence'):
        thesis_html = (f'<div class="hero-thesis" style="font-size:14px;color:#374151;'
                       f'font-style:italic;margin:12px 0;padding:10px 14px;'
                       f'background:#F9FAFB;border-left:3px solid {badge_color};border-radius:4px">'
                       f'"{esc(vh["thesis_sentence"])}"</div>')

    # --- Load-bearing factors ---
    load_bearing_html = ""
    if vh.get('load_bearing') and len(vh['load_bearing']) >= 2:
        items = ''.join(
            f'<li style="margin-bottom:4px"><strong>{esc(name)}</strong> — {esc(desc)}</li>'
            for name, desc in vh['load_bearing'][:3]
        )
        load_bearing_html = (f'<div class="hero-load-bearing" style="margin-top:12px;'
                             f'font-size:13px;color:#374151">'
                             f'<div style="font-weight:600;color:#111827;margin-bottom:6px;'
                             f'font-size:12px;text-transform:uppercase;letter-spacing:0.04em">'
                             f'Load-Bearing Factors</div>'
                             f'<ol style="padding-left:18px;margin:0">{items}</ol></div>')

    # --- Degraded warning banner ---
    degraded_html = ""
    if vh.get('degraded'):
        degraded_html = (f'<div style="background:#FEF3C7;border:1px solid #FCD34D;'
                         f'border-radius:6px;padding:8px 12px;margin-bottom:12px;'
                         f'font-size:12px;color:#92400E">'
                         f'⚠ Structured summary unavailable — hero card showing minimal info. '
                         f'See full synthesis below.</div>')

    # --- Headline under the title: the price the verdict was written at, and the zone ---
    def _plain(v):
        return f"{v:,.2f}".rstrip("0").rstrip(".")

    buy_zone_text = ""
    if vh.get("buy_zone_low") and vh.get("buy_zone_high"):
        buy_zone_text = f"Buy Zone: {c_sym}{_plain(vh['buy_zone_low'])} \u2013 {c_sym}{_plain(vh['buy_zone_high'])}"
    headline_price = _ledger_price(verdict_clean) or (key_metrics or {}).get("price")
    headline_parts = ([f"{c_sym}{headline_price:,.2f}"] if headline_price else []) + ([buy_zone_text] if buy_zone_text else [])
    headline_html = f'<div class="headline">{esc(" · ".join(headline_parts))}</div>' if headline_parts else ""

    # --- Conviction and council vote ---
    conviction = esc(vh.get('conviction', '') or '—')
    council_vote = esc(vh["council_vote"]) if vh.get("council_vote") else ""

    # --- Price gauge ---
    price_gauge_html = ""
    price = key_metrics.get("price") if key_metrics else None
    bz_low = vh["buy_zone_low"]
    bz_high = vh["buy_zone_high"]
    if price and bz_low and bz_high:
        margin = (bz_high - bz_low) * 0.5
        g_min = min(price, bz_low) - margin
        g_max = max(price, bz_high) + margin
        g_range = g_max - g_min or 1

        def pct(v):
            return max(0.0, min(100.0, (v - g_min) / g_range * 100))

        bz_left = pct(bz_low)
        bz_width = pct(bz_high) - bz_left
        curr_left = pct(price)

        price_gauge_html = f'''
<div class="gauge-container">
  <div class="gauge-track">
    <div class="gauge-buy-zone" style="left:{bz_left:.1f}%;width:{bz_width:.1f}%"></div>
    <div class="gauge-marker gauge-current" style="left:{curr_left:.1f}%"></div>
  </div>
  <div class="gauge-labels">
    <span style="left:{bz_left:.1f}%">{c_sym}{bz_low:,}<br>BZ Low</span>
    <span style="left:{curr_left:.1f}%">{c_sym}{price:,.0f}<br>Current</span>
    <span style="left:{pct(bz_high):.1f}%">{c_sym}{bz_high:,}<br>BZ High</span>
  </div>
</div>'''

    # --- Peer comparison table ---
    peer_table_html = ""
    if key_metrics and key_metrics.get('peer_bench'):
        pb = key_metrics['peer_bench']
        t_data = pb.get('target', {})
        p_data = pb.get('peers', {})
        if t_data and len(p_data) >= 2:
            peer_tickers = list(p_data.keys())
            _peer_metrics = [
                ('ROIC', 'roic', '%', 100),
                ('FCF Margin', 'fcf_margin', '%', 100),
                ('SBC/Rev', 'sbc_rev', '%', 100),
                ('Gross Margin', 'gross_margin', '%', 100),
                ('Rev Growth', 'rev_growth', '%', 100),
                ('P/E', 'pe_ratio', 'x', 1),
            ]
            # Header row
            th = f'<th style="text-align:left">Metric</th><th>{esc(ticker)}</th>'
            for pt in peer_tickers:
                th += f'<th>{esc(pt)}</th>'
            th += '<th>Peer Median</th>'
            rows = ""

            def _num(v):
                # nan is truthy in Python, so `or 0` doesn't scrub it — coerce
                # missing/NaN metrics (e.g. an unparsed SBC) to 0 = "not available".
                if v is None or (isinstance(v, float) and math.isnan(v)):
                    return 0
                return v

            for label, key, suffix, mult in _peer_metrics:
                t_val = _num(t_data.get(key, 0))
                p_vals = [pv for pt in peer_tickers
                          if (pv := _num(p_data[pt].get(key, 0)))]
                median_val = statistics.median(p_vals) if p_vals else 0
                # Format helper
                def _fmt(v, s=suffix, m=mult):
                    if not v:
                        return '—'
                    return f'{v*m:.1f}{s}' if s == '%' else f'{v*m:.1f}x'
                # Color: green if target beats median (higher is better, except P/E and SBC where lower is better)
                lower_is_better = key in ('pe_ratio', 'sbc_rev')
                if t_val and median_val:
                    beats = t_val < median_val if lower_is_better else t_val > median_val
                    t_color = '#16A34A' if beats else '#DC2626'
                else:
                    t_color = '#374151'
                t_cell = f'<td style="color:{t_color};font-weight:600">{_fmt(t_val)}</td>'
                p_cells = ''.join(f'<td>{_fmt(p_data[pt].get(key, 0))}</td>' for pt in peer_tickers)
                m_cell = f'<td style="font-weight:600">{_fmt(median_val)}</td>'
                rows += f'<tr><td style="text-align:left">{label}</td>{t_cell}{p_cells}{m_cell}</tr>'
            peer_table_html = (
                f'<section style="margin:24px 0">'
                f'<h2 style="font-size:16px;margin-bottom:12px">Peer Comparison</h2>'
                f'<div style="overflow-x:auto">'
                f'<table style="width:100%;border-collapse:collapse;font-size:13px">'
                f'<thead><tr style="border-bottom:2px solid #E5E7EB">{th}</tr></thead>'
                f'<tbody>{rows}</tbody></table></div></section>'
            )

    # --- Expert grid and accordions ---
    expert_keys = [k for k in reports if k not in ("teacher", "reality_check", "memo")]

    # Guard: detect expert reports accidentally concatenated into verdict
    _all_empty = expert_keys and all(not reports.get(k, "").strip() for k in expert_keys)
    if _all_empty and verdict:
        _EXPERT_MARKER_MAP = {
            "jeff_bezos": r'JEFF\s+BEZOS\s+REPORT',
            "warren_buffett": r'WARREN\s+BUFFETT\s+REPORT',
            "michael_burry": r'MICHAEL\s+BURRY\s+REPORT',
            "tim_cook": r'TIM\s+COOK\s+REPORT',
            "steve_jobs": r'STEVE\s+JOBS\s+REPORT',
            "psychologist": r'PSYCHOLOGIST\s+REPORT',
            "sherlock": r'SHERLOCK\s+REPORT',
            "futurist": r'FUTURIST\s+REPORT',
            "biologist": r'BIOLOGIST\s+REPORT',
            "historian": r'HISTORIAN\s+REPORT',
            "anthropologist": r'ANTHROPOLOGIST\s+REPORT',
            "lynch": r'(?:PETER\s+)?LYNCH\s+REPORT',
        }
        # Find all expert marker positions in the verdict
        _marker_hits = []
        for _key, _pat in _EXPERT_MARKER_MAP.items():
            _m = re.search(r'(?:^|\n).*?' + _pat, verdict, re.IGNORECASE)
            if _m:
                _marker_hits.append((_m.start(), _key, _pat))
        if _marker_hits:
            print(f"⚠️  Expert reports found embedded in verdict text — extracting {len(_marker_hits)} experts", file=sys.stderr)
            _marker_hits.sort()
            for _i, (_pos, _key, _pat) in enumerate(_marker_hits):
                # Slice from this marker's line start to the next marker (or end)
                _line_start = verdict.rfind('\n', 0, _pos)
                _line_start = _line_start + 1 if _line_start >= 0 else _pos
                _end = _marker_hits[_i + 1][0] if _i + 1 < len(_marker_hits) else len(verdict)
                _next_line = verdict.rfind('\n', 0, _end)
                _end = _next_line if _next_line > _line_start else _end
                reports[_key] = verdict[_line_start:_end].strip()

    # Parse summaries and sort by verdict strength then confidence
    _verdict_order = {"STRONG BUY": 0, "BUY": 1, "HOLD": 2, "PASS": 2, "WAIT": 3, "SELL": 4, "AVOID": 4}
    def _sort_key(k):
        s = _parse_expert_summary(reports[k])
        v = (s.get("verdict", "") or "").upper() if s else ""
        order = _verdict_order.get(v, 5)
        conf = s.get("confidence", 0) if s else 0
        return (order, -conf)

    expert_keys_sorted = sorted(expert_keys, key=_sort_key)

    def _verdict_colors(v):
        v_up = (v or "").upper()
        if "BUY" in v_up:
            return "#16A34A", "#F0FDF4"
        elif "SELL" in v_up or "AVOID" in v_up:
            return "#DC2626", "#FEF2F2"
        else:
            return "#D97706", "#FFFBEB"

    expert_grid_html = '<div class="expert-grid">'
    expert_accordions = ""

    for key in expert_keys_sorted:
        label = _EXPERT_LABELS.get(key, key.replace("_", " ").title())
        parts = label.split(" \u2014 ")
        name = parts[0]
        role = parts[1] if len(parts) > 1 else ""
        summary = _parse_expert_summary(reports[key])
        ev = summary["verdict"] if summary else ""
        conf = summary["confidence"] if summary else 0
        key_metric = summary["key_metric"] if summary else ""
        ev_color, ev_bg = _verdict_colors(ev)

        # Grid card
        expert_grid_html += (
            f'<div class="expert-card" onclick="scrollToExpert(\'{esc(key)}\')" '
            f'style="border-top:3px solid {ev_color}">'
            f'<div class="card-verdict" style="color:{ev_color}">{esc(ev) if ev else "—"}</div>'
            f'<div class="card-name">{esc(name)}</div>'
            f'<div class="card-role">{esc(role)}</div>'
            f'<div class="card-metric" title="{esc(key_metric)}">{esc(key_metric) if key_metric else ""}</div>'
            f'<div class="card-confidence">{conf}% confidence</div>'
            f'</div>'
        )

        # Accordion with badge
        content_formatted = md2html(reports[key])
        badge_sm = (
            f'<span class="verdict-badge-sm" style="color:{ev_color};background:{ev_bg}">'
            f'{esc(ev) if ev else "—"}</span>'
        )
        conf_sm = f'<span style="font-size:11px;color:#9CA3AF">{conf}%</span>' if conf else ""
        expert_accordions += f'''
<div class="accordion" id="expert-{esc(key)}">
  <button class="accordion-btn" onclick="toggleAccordion(this)" aria-expanded="false">
    <span>{badge_sm}{esc(label)}{conf_sm}</span>
    <svg class="chevron" width="20" height="20" viewBox="0 0 20 20" fill="none">
      <path d="M6 8l4 4 4-4" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    </svg>
  </button>
  <div class="accordion-body">
    <div class="accordion-content">{content_formatted}</div>
  </div>
</div>'''

    expert_grid_html += "</div>"

    # --- Collapsible verdict ---
    verdict_formatted = md2html(verdict)
    verdict_lines = verdict_formatted.splitlines()
    # Show first ~5 lines as summary
    summary_lines = verdict_lines[:5]
    full_lines = verdict_lines[5:]
    verdict_summary = "\n".join(summary_lines)
    verdict_full = "\n".join(full_lines)

    # --- Newsletter tab ---
    newsletter_html = ""
    if simple_report:
        nr = md2html(simple_report)
        newsletter_html = (
            f'<div class="tab-panel tab-content" id="tab-newsletter" style="display:none">{nr}</div>'
        )

    # --- Investor Memo tab ---
    memo_html = ""
    if reports.get("memo"):
        memo_html = (f'<div class="tab-panel tab-content" id="tab-memo" style="display:none">'
                     f'<p class="subtitle"><a href="{PAGES_BASE}/{esc(ticker.upper())}_memo.html">Open as a standalone page ↗</a></p>'
                     f'{memo_to_html(reports["memo"])}</div>')

    # --- Teacher / Business Explainer tab ---
    teacher_html = ""
    if "teacher" in reports:
        th = md2html(reports["teacher"])
        teacher_html = (
            f'<div class="tab-panel tab-content" id="tab-teacher" style="display:none">{th}</div>'
        )

    # --- Reality Check tab ---
    reality_html = ""
    if "reality_check" in reports:
        rc = md2html(reports["reality_check"])
        reality_html = (
            f'<div class="tab-panel tab-content" id="tab-reality" style="display:none">'
            f'<div class="card reality-card">'
            f'<h2>Reality Check</h2>'
            f'<p class="subtitle">A red team critique from the historical personas of Munger and Buffett.</p>'
            f'{rc}'
            f'</div>'
            f'</div>'
        )

    # --- Tab buttons ---
    tab_buttons = '<button class="tab active" onclick="switchTab(\'experts\',this)">Expert Council</button>'
    if reports.get("memo"):
        tab_buttons += '<button class="tab" onclick="switchTab(\'memo\',this)">Investor Memo</button>'
    if "teacher" in reports:
        tab_buttons += '<button class="tab" onclick="switchTab(\'teacher\',this)">Business Explainer</button>'
    if "reality_check" in reports:
        tab_buttons += '<button class="tab" onclick="switchTab(\'reality\',this)">Reality Check</button>'
    if simple_report:
        tab_buttons += '<button class="tab" onclick="switchTab(\'newsletter\',this)">Family Newsletter</button>'

    # --- Load template ---
    template_path = os.path.join(os.path.dirname(__file__), "templates", "dashboard.html")
    try:
        with open(template_path, encoding="utf-8") as f:
            template_src = f.read()
        tmpl = _string.Template(template_src)
        page = tmpl.safe_substitute(
            ticker=esc(ticker),
            date_display=esc(date_display),
            badge_word=esc(badge_word),
            badge_color=badge_color,
            badge_bg=badge_bg,
            badge_icon=badge_icon,
            badge_subtitle=esc(badge_subtitle),
            thesis_html=thesis_html,
            load_bearing_html=load_bearing_html,
            degraded_html=degraded_html,
            hero_rationale=hero_rationale,
            metrics_html=metrics_html,
            buy_zone_text=esc(buy_zone_text),
            headline_html=headline_html,
            price_gauge_html=price_gauge_html,
            council_vote=council_vote,
            conviction=conviction,
            peer_table_html=peer_table_html,
            expert_grid_html=expert_grid_html,
            verdict_summary=verdict_summary,
            verdict_full=verdict_full,
            tab_buttons=tab_buttons,
            expert_accordions=expert_accordions,
            memo_html=memo_html,
            teacher_html=teacher_html,
            newsletter_html=newsletter_html,
            reality_html=reality_html,
            footer_date=esc(date_display),
        )
    except FileNotFoundError:
        # Minimal inline fallback
        verdict_formatted = md2html(verdict)
        page = (
            f'<!DOCTYPE html><html lang="en"><head>'
            f'<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">'
            f'<title>Silicon Council: {esc(ticker)}</title>'
            f'<style>body{{font-family:sans-serif;max-width:900px;margin:0 auto;padding:24px}}'
            f'.expert-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:16px 0}}'
            f'.metrics-strip{{display:flex;gap:12px;margin:16px 0}}'
            f'</style></head><body>'
            f'<h1>Silicon Council: {esc(ticker)}</h1>'
            f'{headline_html}'
            f'<div class="expert-grid">{expert_grid_html}</div>'
            f'<div class="metrics-strip">{metrics_html}</div>'
            f'{verdict_formatted}'
            f'{expert_accordions}'
            f'{memo_html}'
            f'{reality_html}'
            f'</body></html>'
        )

    filename = f"{base_dir}/{ticker}_Dashboard_{date_str}.html"
    try:
        with open(filename, "w", encoding="utf-8") as f:
            f.write(page)
        return {"html": filename}
    except Exception as e:
        print(f"Error saving HTML dashboard: {e}")
        return {}


REPORTS_REPO = "/Users/tallempert/src-tal/investor/investor-reports"


def deploy_report_to_github_pages(html_path: str, ticker: str) -> dict:
    """Copy an HTML report to the investor-reports repo and push to GitHub Pages.

    Returns dict with 'url' on success or 'error' on failure.
    """
    import shutil
    import subprocess

    dest = f"{REPORTS_REPO}/{ticker.upper()}.html"
    try:
        shutil.copy2(html_path, dest)
    except Exception as e:
        return {"error": f"Copy failed: {e}"}

    _update_index(ticker)
    return _push_pages(f"Deploy {ticker.upper()} report") or {"url": f"{PAGES_BASE}/{ticker.upper()}.html"}


def deploy_memo_to_github_pages(html_path: str, ticker: str) -> dict:
    """Publish the investor memo beside the dashboard as {TICKER}_memo.html.
    The index lists dashboards only; the dashboard's memo tab links here."""
    import shutil
    dest = f"{REPORTS_REPO}/{ticker.upper()}_memo.html"
    try:
        shutil.copy2(html_path, dest)
    except Exception as e:
        return {"error": f"Copy failed: {e}"}
    return _push_pages(f"Deploy {ticker.upper()} memo") or {"url": f"{PAGES_BASE}/{ticker.upper()}_memo.html"}


def _push_pages(message: str):
    """git add/commit/push in the reports repo. None on success, {'error'} on failure."""
    import subprocess
    try:
        subprocess.run(["git", "add", "."], cwd=REPORTS_REPO, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", message], cwd=REPORTS_REPO, check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=REPORTS_REPO, check=True, capture_output=True, timeout=30)
    except subprocess.CalledProcessError as e:
        return {"error": f"Git failed: {e.stderr.decode() if e.stderr else str(e)}"}
    return None


def _update_index(ticker: str):
    """Add a report link to index.html if not already present."""
    from datetime import date

    index_path = f"{REPORTS_REPO}/index.html"
    with open(index_path, "r", encoding="utf-8") as f:
        content = f.read()

    link = f'{ticker.upper()}.html'
    if link in content:
        return

    today = date.today().strftime("%Y-%m-%d")
    entry = f'        <li><a href="{ticker.upper()}.html">{ticker.upper()}</a><span class="date">{today}</span></li>\n'
    content = content.replace("<!-- Reports will be listed here -->", f"<!-- Reports will be listed here -->\n{entry}")
    content = content.replace(
        '<p class="empty" id="empty">No reports yet. Run <code>/analyze-company</code> to generate one.</p>',
        '',
    )

    with open(index_path, "w", encoding="utf-8") as f:
        f.write(content)