import re
import os
import pytest
from unittest.mock import patch, MagicMock


# We need to mock config imports before importing tools
@pytest.fixture(autouse=True)
def patch_config(monkeypatch):
    """Mock the config module so tools.py can import without real API keys."""
    import sys
    mock_config = MagicMock()
    mock_config.tavily = MagicMock()
    mock_config.SEC_HEADERS = {"User-Agent": "test"}
    mock_config.CURRENT_YEAR = 2026
    mock_config.LAST_YEAR = 2025
    monkeypatch.setitem(sys.modules, "modules.config", mock_config)


# --- normalize_ticker ---

class TestNormalizeTicker:
    def _normalize(self, ticker):
        from modules.tools import normalize_ticker
        return normalize_ticker(ticker)

    def test_london_prefix(self):
        assert self._normalize("LON:SHEL") == "SHEL.L"

    def test_paris_prefix(self):
        assert self._normalize("EPA:MC") == "MC.PA"

    def test_frankfurt_prefix(self):
        assert self._normalize("FRA:SAP") == "SAP.DE"

    def test_amsterdam_prefix(self):
        assert self._normalize("AMS:ASML") == "ASML.AS"

    def test_swiss_prefix(self):
        assert self._normalize("SWX:NESN") == "NESN.SW"

    def test_plain_ticker_unchanged(self):
        assert self._normalize("AAPL") == "AAPL"

    def test_lowercase_uppercased(self):
        assert self._normalize("aapl") == "AAPL"

    def test_already_suffixed_unchanged(self):
        assert self._normalize("SHEL.L") == "SHEL.L"


# --- get_cik (foreign-ticker EDGAR contamination guard) ---

class TestGetCik:
    """Regression guard: non-US (.L/.OL/.DE/...) tickers must NEVER hit EDGAR.

    Bug: get_cik stripped the exchange suffix and looked the bare root up in
    EDGAR, so ADM.L (Admiral Group, UK) collided with the US ticker ADM
    (Archer-Daniels-Midland) and contaminated ~2/3 of the dossier with the
    wrong company's 10-K. UK/EU companies don't file 10-Ks; they must fall
    through to the non-US narrative path instead.
    """

    # Simulates the real EDGAR company_tickers.json payload where the bare
    # root "ADM" maps to Archer-Daniels-Midland.
    _EDGAR_ADM = {
        "0": {"cik_str": 7084, "ticker": "ADM", "title": "Archer-Daniels-Midland Co"},
        "1": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    }

    def _mock_edgar(self, payload):
        resp = MagicMock()
        resp.json.return_value = payload
        return resp

    def test_london_ticker_returns_none(self):
        from modules.tools import get_cik
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(self._EDGAR_ADM)
            assert get_cik("ADM.L") is None

    def test_london_ticker_never_queries_edgar(self):
        """The strongest guarantee: ADM.L yields zero ADM-US content because
        EDGAR is never even contacted for a suffixed ticker."""
        from modules.tools import get_cik
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(self._EDGAR_ADM)
            get_cik("ADM.L")
            mock_get.assert_not_called()

    @pytest.mark.parametrize("ticker", [
        "ADM.L", "RMV.L", "GRG.L", "AKRBP.OL", "CHG.DE", "SHEL.L", "NESN.SW",
    ])
    def test_all_foreign_suffixes_return_none(self, ticker):
        from modules.tools import get_cik
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(self._EDGAR_ADM)
            assert get_cik(ticker) is None
            mock_get.assert_not_called()

    def test_bare_us_ticker_still_resolves(self):
        """US tickers (no suffix) must keep resolving — including legit
        foreign-private-issuer filers like BEPC that have a real CIK."""
        from modules.tools import get_cik
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(self._EDGAR_ADM)
            assert get_cik("ADM") == "0000007084"

    def test_us_share_class_hyphen_still_resolves(self):
        """yfinance uses a hyphen (BRK-B), not a dot, for US share classes —
        the dot guard must not block them."""
        from modules.tools import get_cik
        payload = {"0": {"cik_str": 1067983, "ticker": "BRK-B",
                         "title": "BERKSHIRE HATHAWAY INC"}}
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(payload)
            assert get_cik("BRK-B") == "0001067983"

    def test_dossier_sec_entrypoint_bails_for_foreign_ticker(self):
        """End-to-end guard: the entry point build_initial_dossier uses to pull
        10-K sections must return nothing (and never hit EDGAR) for ADM.L, so
        zero Archer-Daniels-Midland content can leak into the dossier."""
        from modules.tools import get_sec_sections
        with patch("modules.tools.requests.get") as mock_get:
            mock_get.return_value = self._mock_edgar(self._EDGAR_ADM)
            assert get_sec_sections("ADM.L", "10-K", cik=None) is None
            mock_get.assert_not_called()


# --- get_currency_symbol ---

class TestGetCurrencySymbol:
    def _get_sym(self, currency):
        from modules.tools import get_currency_symbol
        return get_currency_symbol({"currency": currency})

    def test_usd(self):
        assert self._get_sym("USD") == "$"

    def test_eur(self):
        assert self._get_sym("EUR") == "€"

    def test_gbp(self):
        assert self._get_sym("GBP") == "£"

    def test_unknown_currency_returns_code(self):
        assert self._get_sym("AUD") == "AUD "

    def test_missing_key_defaults_usd(self):
        from modules.tools import get_currency_symbol
        assert get_currency_symbol({}) == "$"


# --- clean_ansi ---

class TestCleanAnsi:
    def _clean(self, text):
        from modules.tools import clean_ansi
        return clean_ansi(text)

    def test_strips_color_codes(self):
        assert self._clean("\x1b[31mRed Text\x1b[0m Normal") == "Red Text Normal"

    def test_no_ansi_unchanged(self):
        assert self._clean("Just plain text") == "Just plain text"

    def test_non_string_converted(self):
        assert self._clean(42) == "42"

    def test_none_converted(self):
        assert self._clean(None) == "None"


# --- save_to_markdown ---

class TestSaveToMarkdown:
    def test_full_and_simple_reports_saved(self, tmp_path):
        from modules.tools import save_to_markdown

        reports = {"jeff_bezos": "analysis", "reality_check": "critique"}
        result = save_to_markdown(
            "TEST", "BUY", reports,
            simple_report="Simple summary",
            base_dir=str(tmp_path),
        )

        assert "full" in result
        assert "simple" in result

        # Full report has verdict, evidence, and reality check at the end
        full_content = open(result["full"], encoding="utf-8").read()
        assert "TEST" in full_content
        assert "BUY" in full_content
        assert "JEFF BEZOS" in full_content
        assert "REALITY CHECK" in full_content

        # Simple report has the simple summary
        simple_content = open(result["simple"], encoding="utf-8").read()
        assert "TEST" in simple_content
        assert "Simple summary" in simple_content

    def test_memo_is_saved_as_its_own_file_and_kept_out_of_the_evidence(self, tmp_path):
        from modules.tools import save_to_markdown
        reports = {"jeff_bezos": "analysis", "reality_check": "critique", "memo": "# Acme as an investment\nLetter."}
        result = save_to_markdown("TEST", "BUY", reports, base_dir=str(tmp_path))
        assert result["memo"].endswith("TEST_Memo_" + __import__("datetime").date.today().isoformat() + ".md")
        memo = open(result["memo"], encoding="utf-8").read()
        assert "# Acme as an investment" in memo and "Letter." in memo
        full = open(result["full"], encoding="utf-8").read()
        assert "MEMO REPORT" not in full and "Letter." not in full

    def test_ansi_stripped_in_output(self, tmp_path):
        from modules.tools import save_to_markdown

        reports = {"test": "\x1b[31mRed\x1b[0m"}
        result = save_to_markdown(
            "ANSI", "\x1b[32mGreen verdict\x1b[0m", reports,
            base_dir=str(tmp_path),
        )

        full_content = open(result["full"], encoding="utf-8").read()
        assert "\x1b" not in full_content
        assert "Green verdict" in full_content
        assert "Red" in full_content

    def test_creates_directory_if_missing(self, tmp_path):
        from modules.tools import save_to_markdown

        new_dir = str(tmp_path / "nested" / "reports")
        result = save_to_markdown(
            "DIR", "verdict", {"a": "b"},
            base_dir=new_dir,
        )
        assert os.path.isdir(new_dir)
        assert os.path.isfile(result["full"])

    def test_no_save_without_verdict(self, tmp_path):
        from modules.tools import save_to_markdown

        result = save_to_markdown("X", None, {}, base_dir=str(tmp_path))
        assert "full" not in result


# --- save_to_html ---

class TestSaveToHtml:
    def _save(self, tmp_path, ticker="TEST", verdict="BUY at $100-120",
              reports=None, simple_report=None):
        from modules.tools import save_to_html
        reports = reports or {
            "jeff_bezos": "Flywheel analysis content",
            "warren_buffett": "Moat analysis content",
            "reality_check": "Red team critique",
        }
        return save_to_html(
            ticker, verdict, reports,
            simple_report=simple_report,
            base_dir=str(tmp_path),
        )

    def test_returns_html_path(self, tmp_path):
        result = self._save(tmp_path)
        assert "html" in result
        assert result["html"].endswith(".html")
        assert os.path.isfile(result["html"])

    def test_a_strong_buy_gets_its_own_hero_badge(self, tmp_path):
        verdict = ("Prose.\n\n---\n\n## EXECUTIVE SUMMARY (distilled from synthesis above)\n\n"
                   "**Decision:** STRONG BUY\n**Trigger:** At current price (at or below the $80 floor)\n"
                   "**Conviction:** High\n**Council Vote:** 9 BUY, 3 HOLD\n**Thesis in One Sentence:** Cheap.\n")
        content = open(self._save(tmp_path, verdict=verdict)["html"], encoding="utf-8").read()
        assert "STRONG BUY" in content
        assert "At or below the absurdly-cheap floor" in content

    def test_html_is_valid_structure(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "<!DOCTYPE html>" in content
        assert "<html" in content
        assert "</html>" in content
        assert "<style>" in content
        assert "<script>" in content

    def test_contains_ticker_and_verdict(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "TEST" in content
        assert "BUY" in content

    def test_expert_reports_in_accordions(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "Flywheel analysis content" in content
        assert "Moat analysis content" in content
        # Each expert should be in an accordion section
        assert "accordion" in content.lower() or "collapsible" in content.lower()

    def test_reality_check_in_tab(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "Red team critique" in content

    def test_expert_grid_present(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "expert-grid" in content

    def test_hero_card_with_metrics(self, tmp_path):
        from modules.tools import save_to_html
        reports = {
            "jeff_bezos": (
                "---SUMMARY---\nVERDICT: BUY\nCONFIDENCE: 82%\nKEY METRIC: test metric\n"
                "KEY RISK: risk\nBULL CASE: bull\nMOAT FLAG: NONE\n---END SUMMARY---\nAnalysis."
            ),
            "warren_buffett": "Moat analysis",
        }
        result = save_to_html(
            "TEST", "Decision: BUY\nBuy Zone: $100 - $200\nConviction: 75%",
            reports, base_dir=str(tmp_path),
            key_metrics={"price": 150.0, "roic": 0.25, "fcf": 5e9, "pe_ratio": 20.0},
        )
        content = open(result["html"], encoding="utf-8").read()
        assert "metrics-strip" in content
        assert "25.0%" in content

    def test_memo_in_its_own_tab_not_in_the_expert_grid(self, tmp_path):
        reports = {"jeff_bezos": "Flywheel", "memo": "# Acme as an investment\nMemo letter body."}
        result = self._save(tmp_path, reports=reports)
        content = open(result["html"], encoding="utf-8").read()
        assert "Memo letter body." in content
        assert 'id="tab-memo"' in content
        assert "switchTab('memo'" in content
        grid = content[content.index('class="expert-grid"'):content.index("Munger&#39;s Verdict")]
        assert "memo" not in grid.lower()

    def test_newsletter_in_tab(self, tmp_path):
        result = self._save(tmp_path, simple_report="Family newsletter content")
        content = open(result["html"], encoding="utf-8").read()
        assert "Family newsletter content" in content

    def test_ansi_stripped(self, tmp_path):
        reports = {"test_expert": "\x1b[31mRed flag\x1b[0m"}
        result = self._save(tmp_path, verdict="\x1b[32mBUY\x1b[0m", reports=reports)
        content = open(result["html"], encoding="utf-8").read()
        assert "\x1b" not in content
        assert "Red flag" in content

    def test_creates_directory_if_missing(self, tmp_path):
        from modules.tools import save_to_html
        new_dir = str(tmp_path / "nested" / "html")
        result = save_to_html("DIR", "verdict", {"a": "b"}, base_dir=new_dir)
        assert os.path.isdir(new_dir)
        assert os.path.isfile(result["html"])

    def test_no_save_without_verdict(self, tmp_path):
        from modules.tools import save_to_html
        result = save_to_html("X", None, {}, base_dir=str(tmp_path))
        assert "html" not in result

    def test_mobile_responsive_meta(self, tmp_path):
        result = self._save(tmp_path)
        content = open(result["html"], encoding="utf-8").read()
        assert "viewport" in content

    def test_special_chars_escaped(self, tmp_path):
        reports = {"expert": 'Analysis with <script>alert("xss")</script> and & symbols'}
        result = self._save(tmp_path, reports=reports)
        content = open(result["html"], encoding="utf-8").read()
        assert '<script>alert("xss")</script>' not in content


# --- build_initial_dossier ---

def _dossier_patches(func):
    """Apply all 15 patches needed for build_initial_dossier tests.

    Patch application order: last in list = first positional arg (after self).
    So _fetch_yf is last → becomes first arg, disruptor_intel is first → becomes last arg.
    """
    patches = [
        patch("modules.tools._fetch_yf"),                # → 1st arg: mock_fetch_yf
        patch("modules.tools.get_advanced_valuations"),  # → 2nd: mock_val
        patch("modules.tools.get_cik"),                  # → 3rd: mock_cik
        patch("modules.tools.get_xbrl_facts"),           # → 4th: mock_xbrl
        patch("modules.tools.get_sec_sections"),         # → 5th: mock_sec_sections
        patch("modules.tools.get_sec_text"),             # → 6th: mock_sec_text
        patch("modules.tools.get_earnings_transcript_intel"),  # → 7th: mock_intel
        patch("modules.tools.get_tavily_strategy"),      # → 8th: mock_strat
        patch("modules.tools.get_nrr_intel"),            # → 9th: mock_nrr
        patch("modules.tools.get_competitive_intel"),    # → 10th: mock_competitive
        patch("modules.tools.get_product_economics"),    # → 11th: mock_product_econ
        patch("modules.tools.get_ecosystem_intel"),      # → 12th: mock_ecosystem
        patch("modules.tools.get_cultural_intel"),       # → 13th: mock_cultural
        patch("modules.tools.get_disruptor_intel"),      # → 14th: mock_disruptor
        patch("modules.tools.get_latest_earnings_release", return_value=""),  # → 15th: mock_release
    ]
    for p in patches:
        func = p(func)
    return func


class TestBuildInitialDossier:
    def _mock_stock(self):
        mock_stock = MagicMock()
        mock_stock.info = {"currentPrice": 100, "longName": "Test Corp", "currency": "USD"}
        mock_stock.financials.loc.__getitem__.side_effect = KeyError("no data")
        return mock_stock

    def _setup_defaults(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                        mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                        mock_nrr, mock_competitive, mock_product_econ,
                        mock_ecosystem=None, mock_cultural=None, mock_disruptor=None):
        mock_stock = self._mock_stock()
        mock_fetch_yf.return_value = (mock_stock, mock_stock.info)
        mock_val.return_value = "VALUATION DATA"
        mock_cik.return_value = "0000001234"
        mock_xbrl.return_value = {
            'yearly': {'2025-01-01': {'sbc': 1000000000, 'revenue': 10000000000,
                                      'rd_expense': 4000000000, 'sga_expense': 3000000000}},
            'sorted_dates': ['2025-01-01'],
            'latest': {},
        }
        mock_sec_sections.return_value = {
            'textblocks': {'segment_table': 'Digital Media $17B',
                          'sbc_allocation': 'Research and development 1,010 Sales and marketing 557 General and administrative 253'},
            'sections': {'item1': 'Business overview text ' * 50, 'item7': 'MD&A text ' * 50},
        }
        mock_sec_text.return_value = None
        mock_intel.return_value = "Transcript intel"
        mock_strat.return_value = "Strategy news"
        mock_nrr.return_value = "NRR: 120%"
        mock_competitive.return_value = "Canva revenue $2.5B"
        mock_product_econ.return_value = "Firefly margin 80%"
        if mock_ecosystem: mock_ecosystem.return_value = "Agent churn 5%"
        if mock_cultural: mock_cultural.return_value = "Gen Z adoption declining"
        if mock_disruptor: mock_disruptor.return_value = "CoStar entering UK"
        return mock_stock

    @_dossier_patches
    def test_assembles_all_sections(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                                    mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                                    mock_nrr, mock_competitive, mock_product_econ,
                                    mock_ecosystem, mock_cultural, mock_disruptor, mock_release):
        from modules.tools import build_initial_dossier
        self._setup_defaults(mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                            mock_nrr, mock_competitive, mock_product_econ,
                            mock_ecosystem, mock_cultural, mock_disruptor)

        result = build_initial_dossier("AAPL")

        assert "AAPL" in result
        assert "VALUATION DATA" in result
        assert "FORENSIC BLOCK" in result
        assert "SEGMENT PROFITABILITY" in result
        assert "BUSINESS OVERVIEW" in result
        assert "MANAGEMENT DISCUSSION" in result
        assert "Strategy news" in result
        # New sections
        assert "EARNINGS CALL HIGHLIGHTS" in result
        assert "NET REVENUE RETENTION" in result
        assert "COMPETITIVE LANDSCAPE" in result
        assert "PRODUCT UNIT ECONOMICS" in result
        assert "ECOSYSTEM DYNAMICS" in result
        assert "CULTURAL & DEMOGRAPHIC" in result
        assert "DISRUPTION LANDSCAPE" in result
        assert "STRESS TEST" in result
        mock_val.assert_called_once()

    @_dossier_patches
    def test_handles_missing_xbrl_and_sec(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                                          mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                                          mock_nrr, mock_competitive, mock_product_econ,
                                          mock_ecosystem, mock_cultural, mock_disruptor, mock_release):
        """Dossier should still build even when XBRL and SEC extraction fail."""
        from modules.tools import build_initial_dossier
        self._setup_defaults(mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                            mock_nrr, mock_competitive, mock_product_econ,
                            mock_ecosystem, mock_cultural, mock_disruptor)
        mock_cik.return_value = None
        mock_xbrl.return_value = None
        mock_sec_sections.return_value = None
        mock_sec_text.return_value = None

        result = build_initial_dossier("AAPL")

        assert "AAPL" in result
        assert "VALUATION DATA" in result
        assert "Not Available" in result or "Not extracted" in result

    @_dossier_patches
    def test_cik_fetched_once(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                              mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                              mock_nrr, mock_competitive, mock_product_econ,
                              mock_ecosystem, mock_cultural, mock_disruptor, mock_release):
        """get_cik should be called exactly once."""
        from modules.tools import build_initial_dossier
        self._setup_defaults(mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                            mock_nrr, mock_competitive, mock_product_econ,
                            mock_ecosystem, mock_cultural, mock_disruptor)

        build_initial_dossier("AAPL")

        mock_cik.assert_called_once_with("AAPL")
        mock_sec_sections.assert_called_once_with("AAPL", "10-K", "0000001234")
        mock_sec_text.assert_called_once_with("AAPL", "ARS", "0000001234")

    @_dossier_patches
    def test_transcript_always_in_section_f(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                                            mock_nrr, mock_competitive, mock_product_econ,
                                            mock_ecosystem, mock_cultural, mock_disruptor, mock_release):
        """Transcript always appears in Section F, even when ARS is found."""
        from modules.tools import build_initial_dossier
        self._setup_defaults(mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                            mock_nrr, mock_competitive, mock_product_econ,
                            mock_ecosystem, mock_cultural, mock_disruptor)
        mock_sec_text.return_value = "ARS content found"

        result = build_initial_dossier("AAPL")

        assert "CEO LETTER" in result
        assert "EARNINGS CALL HIGHLIGHTS" in result
        assert "Transcript intel" in result  # Always in Section F

    @_dossier_patches
    def test_opex_breakdown_in_dossier(self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                                       mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                                       mock_nrr, mock_competitive, mock_product_econ,
                                       mock_ecosystem, mock_cultural, mock_disruptor, mock_release):
        """OpEx breakdown should appear when XBRL has R&D and SGA data."""
        from modules.tools import build_initial_dossier
        self._setup_defaults(mock_fetch_yf, mock_val, mock_cik, mock_xbrl,
                            mock_sec_sections, mock_sec_text, mock_intel, mock_strat,
                            mock_nrr, mock_competitive, mock_product_econ,
                            mock_ecosystem, mock_cultural, mock_disruptor)

        result = build_initial_dossier("AAPL")

        assert "OPEX BREAKDOWN" in result


# --- format_forensic_block: working capital ---

class TestWorkingCapitalExtraction:
    def test_format_forensic_block_includes_working_capital(self):
        from modules.tools import format_forensic_block
        xbrl_data = {
            'yearly': {
                '2026-01-25': {
                    'sbc': 6.39e9, 'revenue': 215.9e9, 'accounts_receivable': 38.47e9,
                    'shares_outstanding': 24304e6, 'total_debt_par': 8.47e9,
                    'rd_expense': 18.5e9, 'goodwill': 20.8e9,
                    'inventory': 5.28e9, 'accounts_payable': 6.12e9,
                    'cost_of_goods_sold': 53.97e9,
                },
            },
            'sorted_dates': ['2026-01-25'],
            'latest': {},
        }
        result = format_forensic_block(xbrl_data, '$')
        assert 'WORKING CAPITAL' in result
        assert 'INVENTORY' in result
        assert 'DIO' in result

    def test_format_forensic_block_fabless_shows_na(self):
        from modules.tools import format_forensic_block
        xbrl_data = {
            'yearly': {
                '2026-01-25': {
                    'sbc': 6.39e9, 'revenue': 215.9e9, 'accounts_receivable': 38.47e9,
                    'shares_outstanding': 24304e6, 'total_debt_par': 8.47e9,
                    'rd_expense': 18.5e9, 'goodwill': 20.8e9,
                },
            },
            'sorted_dates': ['2026-01-25'],
            'latest': {},
        }
        result = format_forensic_block(xbrl_data, '$')
        assert 'N/A' in result or 'fabless' in result.lower()


# --- Acquisition Disclosures ---

class TestAcquisitionDisclosures:
    def test_extract_textblocks_includes_acquisitions(self):
        from modules.tools import _extract_textblocks
        from bs4 import BeautifulSoup

        html = '''<html>
        <div name="us-gaap:BusinessCombinationDisclosureTextBlock">
            Acquired WidgetCo for $15.6B in cash. Purchase price allocation includes
            $10B goodwill, $3B intangibles, $2.6B net assets.
        </div>
        </html>'''
        soup = BeautifulSoup(html, 'html.parser')
        result = _extract_textblocks(soup, None)
        assert 'acquisitions' in result
        assert 'WidgetCo' in result['acquisitions']

    def test_format_textblocks_labels_acquisitions(self):
        from modules.tools import format_textblocks
        textblocks = {'acquisitions': 'Acquired WidgetCo for $15.6B'}
        result = format_textblocks(textblocks)
        assert 'ACQUISITIONS' in result
        assert 'WidgetCo' in result

    def test_goodwill_alert_on_large_yoy_change(self):
        from modules.tools import format_forensic_block
        xbrl_data = {
            'yearly': {
                '2026-01-25': {
                    'sbc': 6e9, 'revenue': 200e9, 'accounts_receivable': 30e9,
                    'shares_outstanding': 24000e6, 'total_debt_par': 8e9,
                    'rd_expense': 18e9, 'goodwill': 20.8e9,
                },
                '2025-01-26': {
                    'sbc': 4e9, 'revenue': 130e9, 'accounts_receivable': 23e9,
                    'shares_outstanding': 24400e6, 'total_debt_par': 8e9,
                    'rd_expense': 13e9, 'goodwill': 5.2e9,
                },
            },
            'sorted_dates': ['2026-01-25', '2025-01-26'],
            'latest': {},
        }
        result = format_forensic_block(xbrl_data, '$')
        assert 'GOODWILL ALERT' in result

    def test_no_goodwill_alert_on_stable_goodwill(self):
        from modules.tools import format_forensic_block
        xbrl_data = {
            'yearly': {
                '2026-01-25': {
                    'sbc': 6e9, 'revenue': 200e9, 'accounts_receivable': 30e9,
                    'shares_outstanding': 24000e6, 'total_debt_par': 8e9,
                    'rd_expense': 18e9, 'goodwill': 5.5e9,
                },
                '2025-01-26': {
                    'sbc': 4e9, 'revenue': 130e9, 'accounts_receivable': 23e9,
                    'shares_outstanding': 24400e6, 'total_debt_par': 8e9,
                    'rd_expense': 13e9, 'goodwill': 5.2e9,
                },
            },
            'sorted_dates': ['2026-01-25', '2025-01-26'],
            'latest': {},
        }
        result = format_forensic_block(xbrl_data, '$')
        assert 'GOODWILL ALERT' not in result


# --- _get_acquisition_from_8k ---

class TestAcquisitionFrom8K:
    def test_finds_acquisition_8k_by_items_field(self):
        """Should find an 8-K with Item 2.01 in the items field."""
        from modules.tools import _get_acquisition_from_8k

        mock_submissions = {
            'filings': {
                'recent': {
                    'form': ['8-K', '10-Q', '8-K', '8-K'],
                    'accessionNumber': ['0001-23-000001', '0001-23-000002', '0001-23-000003', '0001-23-000004'],
                    'primaryDocument': ['doc1.htm', 'doc2.htm', 'doc3.htm', 'doc4.htm'],
                    'primaryDocDescription': ['Current Report', 'Quarterly Report', 'Current Report', 'Current Report'],
                    'items': ['8.01,9.01', '', '2.01,9.01', '5.02'],
                }
            }
        }

        mock_8k_html = '<html><body>Item 2.01 Completion of Acquisition\nAcquired WidgetCo for $15B in cash.\nPurchase price includes $10B goodwill.\n</body></html>'

        with patch('modules.tools.requests.get') as mock_get:
            mock_resp1 = MagicMock()
            mock_resp1.status_code = 200
            mock_resp1.json.return_value = mock_submissions
            mock_resp2 = MagicMock()
            mock_resp2.content = mock_8k_html.encode('utf-8')
            mock_get.side_effect = [mock_resp1, mock_resp2]

            result = _get_acquisition_from_8k('0000001234')
            assert 'WidgetCo' in result
            assert 'ACQUISITION' in result
            assert mock_get.call_count == 2

    def test_returns_empty_when_no_acquisition_8k(self):
        """Should return empty string when no 8-K has acquisition keywords."""
        from modules.tools import _get_acquisition_from_8k

        mock_submissions = {
            'filings': {
                'recent': {
                    'form': ['8-K', '8-K'],
                    'accessionNumber': ['0001-23-000001', '0001-23-000002'],
                    'primaryDocument': ['doc1.htm', 'doc2.htm'],
                    'primaryDocDescription': ['Earnings Release', 'Leadership Change'],
                    'items': ['2.02,9.01', '5.02'],
                }
            }
        }

        with patch('modules.tools.requests.get') as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = mock_submissions
            mock_get.return_value = mock_resp

            result = _get_acquisition_from_8k('0000001234')
            assert result == ""
            assert mock_get.call_count == 1


# --- get_earnings_transcript_intel ---

class TestCeoQuoteTranscript:
    def test_transcript_includes_ceo_quote_query(self):
        """Verify the function fires a CEO-name-targeted query."""
        from modules.tools import get_earnings_transcript_intel
        with patch('modules.tools._tavily_query') as mock_tavily:
            mock_tavily.return_value = "Jensen said AI needs 1000x compute"
            result = get_earnings_transcript_intel("NVDA", company_name="NVIDIA Corporation",
                                                    ceo_name="Jensen Huang")
            calls = [str(c) for c in mock_tavily.call_args_list]
            ceo_calls = [c for c in calls if 'Jensen Huang' in c]
            assert len(ceo_calls) >= 1, f"No CEO-targeted query found in: {calls}"

    def test_controversy_query_replaces_generic_ceo_query(self):
        """When controversy_topic is provided, search for CEO response to that issue."""
        from modules.tools import get_earnings_transcript_intel
        with patch('modules.tools._tavily_query') as mock_tavily:
            mock_tavily.return_value = "Jensen defended capex spending"
            result = get_earnings_transcript_intel(
                "NVDA", company_name="NVIDIA Corporation",
                ceo_name="Jensen Huang",
                controversy_topic="customer concentration capex dependency"
            )
            calls = [str(c) for c in mock_tavily.call_args_list]
            controversy_calls = [c for c in calls if 'capex' in c.lower() or 'concentration' in c.lower()]
            assert len(controversy_calls) >= 1, f"No controversy query found in: {calls}"

    def test_transcript_quality_marker_when_controversy_provided(self):
        """Should append TRANSCRIPT_QUALITY marker when controversy_topic is provided."""
        from modules.tools import get_earnings_transcript_intel
        with patch('modules.tools._tavily_query') as mock_tavily:
            mock_tavily.return_value = ""
            result = get_earnings_transcript_intel(
                "NVDA", company_name="NVIDIA Corporation",
                ceo_name="Jensen Huang",
                controversy_topic="capex sustainability"
            )
            assert 'TRANSCRIPT_QUALITY' in result

    def test_no_marker_without_controversy(self):
        """Without controversy_topic, no quality marker appended."""
        from modules.tools import get_earnings_transcript_intel
        with patch('modules.tools._tavily_query') as mock_tavily:
            mock_tavily.return_value = "generic transcript"
            result = get_earnings_transcript_intel("NVDA", company_name="NVIDIA Corporation")
            assert 'TRANSCRIPT_QUALITY' not in result


# --- build_stress_test_table ---

class TestStressTestModel:
    def _make_forensic_data(self, years):
        """Helper: create forensic data with multiple years."""
        sorted_dates = sorted(years.keys(), reverse=True)
        return {
            'yearly': years,
            'sorted_dates': sorted_dates,
            'latest': years[sorted_dates[0]],
        }

    def test_stress_test_has_adjusted_column(self):
        from modules.tools import build_stress_test_table
        data = self._make_forensic_data({
            '2026-01-25': {'revenue': 216e9, 'sga_expense': 4.6e9, 'rd_expense': 18.5e9,
                           'sbc': 6.4e9, 'cost_of_goods_sold': 54e9},
            '2025-01-26': {'revenue': 130e9, 'sga_expense': 3.5e9, 'rd_expense': 12.9e9,
                           'sbc': 4.7e9, 'cost_of_goods_sold': 32e9},
        })
        result = build_stress_test_table(data, '$')
        assert 'Adjusted' in result

    def test_stress_test_uses_decline_year_for_ratios(self):
        """When a revenue decline year exists, the model should derive ratios from it."""
        from modules.tools import build_stress_test_table
        # FY2023 had revenue decline vs FY2022
        data = self._make_forensic_data({
            '2024-01-28': {'revenue': 61e9, 'sga_expense': 2.65e9, 'rd_expense': 8.68e9,
                           'sbc': 3.55e9, 'cost_of_goods_sold': 15e9},
            '2023-01-29': {'revenue': 27e9, 'sga_expense': 2.44e9, 'rd_expense': 7.34e9,
                           'sbc': 2.71e9, 'cost_of_goods_sold': 11e9},
            '2022-01-30': {'revenue': 27e9, 'sga_expense': 2.17e9, 'rd_expense': 5.27e9,
                           'sbc': 2.0e9, 'cost_of_goods_sold': 10e9},
        })
        result = build_stress_test_table(data, '$')
        assert 'derived' in result.lower() or 'stickiness' in result.lower() or 'decline' in result.lower()

    def test_table_shows_a_minus_thirty_percent_scenario(self):
        """The deepest scenario row is present."""
        from modules.tools import build_stress_test_table
        data = self._make_forensic_data({
            '2026-01-25': {'revenue': 216e9, 'sga_expense': 4.6e9, 'rd_expense': 18.5e9,
                           'sbc': 6.4e9, 'cost_of_goods_sold': 54e9},
            '2025-01-26': {'revenue': 130e9, 'sga_expense': 3.5e9, 'rd_expense': 12.9e9,
                           'sbc': 4.7e9, 'cost_of_goods_sold': 32e9},
        })
        result = build_stress_test_table(data, '$')
        lines = result.split('\n')
        minus_30_lines = [l for l in lines if '-30%' in l]
        assert len(minus_30_lines) >= 1

    def test_selects_oi_crash_year_over_ancient_revenue_decline(self):
        """When recent year has flat revenue but crashed OI, prefer it over old revenue decline."""
        from modules.tools import _derive_cost_stickiness
        data = self._make_forensic_data({
            '2026-01-25': {'revenue': 216e9, 'sga_expense': 4.6e9, 'rd_expense': 18.5e9,
                           'sbc': 6.4e9, 'cost_of_goods_sold': 54e9, 'operating_income': 120e9},
            '2025-01-26': {'revenue': 130e9, 'sga_expense': 3.5e9, 'rd_expense': 12.9e9,
                           'sbc': 4.7e9, 'cost_of_goods_sold': 32e9, 'operating_income': 73e9},
            '2024-01-28': {'revenue': 61e9, 'sga_expense': 2.65e9, 'rd_expense': 8.68e9,
                           'sbc': 3.55e9, 'cost_of_goods_sold': 15e9, 'operating_income': 30e9},
            '2023-01-29': {'revenue': 27e9, 'sga_expense': 2.44e9, 'rd_expense': 7.34e9,
                           'sbc': 2.71e9, 'cost_of_goods_sold': 11e9, 'operating_income': 4.2e9},
            '2022-01-30': {'revenue': 27e9, 'sga_expense': 2.17e9, 'rd_expense': 5.27e9,
                           'sbc': 2.0e9, 'cost_of_goods_sold': 10e9, 'operating_income': 10.1e9},
            '2018-01-28': {'revenue': 9.7e9, 'sga_expense': 1.0e9, 'rd_expense': 2.4e9,
                           'sbc': 0.6e9, 'cost_of_goods_sold': 4e9, 'operating_income': 3.2e9},
            '2017-01-29': {'revenue': 10.9e9, 'sga_expense': 1.1e9, 'rd_expense': 2.2e9,
                           'sbc': 0.5e9, 'cost_of_goods_sold': 4.5e9, 'operating_income': 3.9e9},
        })
        ratios, source_year = _derive_cost_stickiness(data)
        assert source_year == '2023', f"Expected 2023 but got {source_year}"

    def test_falls_back_to_defaults_when_no_decline(self):
        """When no revenue decline or OI crash exists, return defaults."""
        from modules.tools import _derive_cost_stickiness
        data = self._make_forensic_data({
            '2026-01-25': {'revenue': 200e9, 'operating_income': 100e9,
                           'rd_expense': 18e9, 'sga_expense': 4e9, 'sbc': 6e9, 'cost_of_goods_sold': 50e9},
            '2025-01-26': {'revenue': 130e9, 'operating_income': 70e9,
                           'rd_expense': 13e9, 'sga_expense': 3.5e9, 'sbc': 5e9, 'cost_of_goods_sold': 33e9},
        })
        ratios, source_year = _derive_cost_stickiness(data)
        assert source_year is None
        assert ratios['rd_expense'] == 0.70


# --- build_earnings_velocity ---

class TestEarningsVelocity:
    def test_builds_velocity_block(self):
        from modules.tools import build_earnings_velocity
        result = build_earnings_velocity([68e9, 57e9, 46.7e9, 35e9], '$')
        assert 'EARNINGS VELOCITY' in result
        assert 'QUARTERLY REVENUE' in result

    def test_velocity_shows_qoq_growth(self):
        from modules.tools import build_earnings_velocity
        result = build_earnings_velocity([68e9, 57e9, 46.7e9, 35e9], '$')
        assert 'QoQ' in result

    def test_velocity_shows_run_rate(self):
        from modules.tools import build_earnings_velocity
        result = build_earnings_velocity([68e9, 57e9, 46.7e9, 35e9], '$')
        assert 'RUN RATE' in result

    def test_velocity_empty_on_insufficient_data(self):
        from modules.tools import build_earnings_velocity
        assert build_earnings_velocity([], '$') == ""
        assert build_earnings_velocity([50e9], '$') == ""


# --- Peer Benchmarks ---

class TestPeerBenchmarks:
    def test_compute_peer_benchmarks_formats_table(self):
        """Should produce a formatted comparison table with peer median."""
        from modules.tools import compute_peer_benchmarks

        target_data = {
            'roic': 0.621, 'fcf_margin': 0.434, 'sbc_rev': 0.103,
            'gross_margin': 0.881, 'rev_growth': 0.104, 'pe_ratio': 16.4
        }
        peer_data = {
            'MSFT': {'roic': 0.312, 'fcf_margin': 0.371, 'sbc_rev': 0.072,
                     'gross_margin': 0.694, 'rev_growth': 0.152, 'pe_ratio': 31.2},
            'CRM': {'roic': 0.184, 'fcf_margin': 0.332, 'sbc_rev': 0.184,
                    'gross_margin': 0.768, 'rev_growth': 0.111, 'pe_ratio': 42.1},
        }
        result = compute_peer_benchmarks('ADBE', target_data, peer_data)
        assert 'PEER COMPARISON' in result
        assert 'MSFT' in result
        assert 'CRM' in result
        assert 'Peer Median' in result
        assert 'ADBE' in result

    def test_compute_peer_benchmarks_empty_peers(self):
        """Should return message when fewer than 2 peers."""
        from modules.tools import compute_peer_benchmarks
        target_data = {'roic': 0.5, 'fcf_margin': 0.3, 'sbc_rev': 0.1,
                       'gross_margin': 0.8, 'rev_growth': 0.1, 'pe_ratio': 20}
        result = compute_peer_benchmarks('TEST', target_data, {})
        assert 'Insufficient' in result

    def test_get_peer_companies_extracts_tickers(self):
        """Should extract valid tickers from Tavily results."""
        from modules.tools import get_peer_companies
        with patch('modules.tools._tavily_query') as mock_tavily, \
             patch('modules.tools._validate_ticker') as mock_validate:
            mock_tavily.return_value = "Top competitors include Microsoft (MSFT), Salesforce (CRM), and Intuit (INTU)"
            mock_validate.side_effect = lambda t, *a: t  # pass through
            result = get_peer_companies('ADBE', 'Adobe Inc.', {'sector': 'Technology', 'industry': 'Software—Application', 'marketCap': 100e9})
            assert 'MSFT' in result
            assert 'ADBE' not in result  # should exclude self


# --- _parse_expert_summary ---

class TestParseExpertSummary:
    def test_parses_complete_summary_block(self):
        from modules.tools import _parse_expert_summary
        text = """Some analysis text here.

---SUMMARY---
VERDICT: BUY
CONFIDENCE: 85%
KEY METRIC: ROIC 62.1% — double Coca-Cola's
KEY RISK: Gen Z workflow formation (5-year watch)
BULL CASE: 57% discount to DCF is irrational given moat quality
MOAT FLAG: NONE
---END SUMMARY---

More analysis below."""
        result = _parse_expert_summary(text)
        assert result is not None
        assert result['verdict'] == 'BUY'
        assert result['confidence'] == 85
        assert 'ROIC' in result['key_metric']
        assert result['moat_flag'] == 'NONE'

    def test_parses_strong_buy(self):
        from modules.tools import _parse_expert_summary
        text = "---SUMMARY---\nVERDICT: STRONG BUY\nCONFIDENCE: 82%\nKEY METRIC: 9.6x P/FCF\nKEY RISK: risk\nBULL CASE: bull\nMOAT FLAG: MINOR\n---END SUMMARY---"
        result = _parse_expert_summary(text)
        assert result['verdict'] == 'STRONG BUY'
        assert result['confidence'] == 82

    def test_returns_none_when_no_summary_block(self):
        from modules.tools import _parse_expert_summary
        text = "Just regular analysis text without any summary block."
        result = _parse_expert_summary(text)
        assert result is None

    def test_handles_sell_verdict(self):
        from modules.tools import _parse_expert_summary
        text = "---SUMMARY---\nVERDICT: SELL\nCONFIDENCE: 72%\nKEY METRIC: DIO 125 days\nKEY RISK: capex\nBULL CASE: if CUDA holds\nMOAT FLAG: MODERATE\n---END SUMMARY---"
        result = _parse_expert_summary(text)
        assert result['verdict'] == 'SELL'
        assert result['moat_flag'] == 'MODERATE'


# --- _parse_verdict_highlights ---

class TestParseVerdictHighlights:
    STRUCTURED_VERDICT = """# MUNGER VERDICT: TEST

## Full prose synthesis goes here.

The moat tribunal found 0 severe flags. The council voted 5 BUY.
The fair value limit is $105.

---

## EXECUTIVE SUMMARY (distilled from synthesis above)

**Decision:** WAIT
**Trigger:** Buy anywhere ≤ $105 (absurdly cheap floor $95 | fair value limit $105)
**Conviction:** Moderate
**Council Vote:** 3 BUY, 6 HOLD, 2 PASS, 1 SELL
**Thesis in One Sentence:** World-class business inside a regime that can override fundamentals — wait for the margin of safety the regime risk demands.

### Load-Bearing Factors (ranked)
1. **Chinese government posture** — dominates all other variables
2. **Cloud segment growth rate** — validates the pivot
3. **Gross margin in core commerce** — indicates pricing power

### Primary Disagreement
**Lynch (BUY, 72%)** sees a cash machine at 4x P/E.
**Jobs (PASS, 65%)** argues no margin of safety compensates for regime risk.
The disagreement is about framing — whether fundamentals are the right frame.

### Evidence That Would Resolve This
- Xi's language about private enterprise
- Any new anti-monopoly enforcement action
- Cloud external revenue growth rate
"""

    def test_parses_decision_from_structured_block(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert result['decision'] == 'WAIT'
        assert result.get('degraded') is False or result.get('degraded') is None

    def test_parses_buy_zone_from_trigger_field(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert result['buy_zone_low'] == 95
        assert result['buy_zone_high'] == 105

    def test_parses_conviction_as_qualitative_string(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert result['conviction'] == 'Moderate'

    def test_parses_thesis_sentence(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert 'regime' in result['thesis_sentence'].lower()

    def test_parses_council_vote(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert '3 BUY' in result['council_vote']
        assert '6 HOLD' in result['council_vote']

    def test_parses_load_bearing_factors(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert len(result['load_bearing']) >= 2
        assert 'Chinese government posture' in result['load_bearing'][0][0]

    def test_parses_evidence_to_watch(self):
        from modules.tools import _parse_verdict_highlights
        result = _parse_verdict_highlights(self.STRUCTURED_VERDICT)
        assert len(result['evidence_to_watch']) >= 2
        assert any('Xi' in e for e in result['evidence_to_watch'])

    def test_degraded_when_no_structured_block(self):
        from modules.tools import _parse_verdict_highlights
        prose_only = """# Munger Verdict
**Decision: BUY**
Buy zone: $95 - $105
Council voted 5 BUY, 7 HOLD."""
        result = _parse_verdict_highlights(prose_only)
        assert result.get('degraded') is True
        assert result['decision'] in ('BUY', 'HOLD', 'SELL', '')
        assert result['buy_zone_low'] is None
        assert result['buy_zone_high'] is None

    def test_degraded_uses_majority_vote_for_decision(self):
        from modules.tools import _parse_verdict_highlights
        prose = "Some prose. Council: 2 BUY, 7 HOLD, 2 PASS, 1 SELL. More prose."
        result = _parse_verdict_highlights(prose)
        assert result['decision'] == 'HOLD'
        assert result['degraded'] is True

    def test_parses_too_uncertain_verdict(self):
        from modules.tools import _parse_verdict_highlights
        too_uncertain = """# Munger Verdict
Prose synthesis here.
---

## EXECUTIVE SUMMARY (distilled from synthesis above)

**Decision:** TOO UNCERTAIN
**Trigger:** None — variable is uncalculable
**Conviction:** Too Uncertain
**Council Vote:** 1 BUY, 4 HOLD, 6 PASS, 1 SELL
**Thesis in One Sentence:** The dominant variable is uncalculable; the Too Hard pile is the right answer.

### Load-Bearing Factors (ranked)
1. **Political regime** — cannot be priced
2. **Binary event risk** — we cannot forecast
3. **Fundamental unknowability** — our edge is zero
"""
        result = _parse_verdict_highlights(too_uncertain)
        assert result['decision'] == 'TOO UNCERTAIN'
        assert result['buy_zone_low'] is None
        assert result['conviction'] == 'Too Uncertain'

    def test_parses_dashed_executive_summary_format(self):
        """Verdict using ---EXECUTIVE SUMMARY--- wrapper (TCEHY format)."""
        from modules.tools import _parse_verdict_highlights
        verdict = """# Munger Verdict
Prose synthesis here.
---

---EXECUTIVE SUMMARY---
VERDICT: BUY
CONFIDENCE: 72
PRICE: $63.98
BUY_ZONE_LOW: $32.89
BUY_ZONE_HIGH: $69.00

HEADLINE: WeChat moat at 18x earnings.

TRIPWIRES:
- Sanctions list addition
- CCP regulatory re-escalation

MOAT_TRIBUNAL: 0/5 SEVERE, 5/5 MODERATE
---END EXECUTIVE SUMMARY---"""
        result = _parse_verdict_highlights(verdict)
        assert result.get('degraded') is False
        assert result['decision'] == 'BUY'


class TestExpertExtractionFromVerdict:
    """When expert reports are accidentally concatenated into the verdict,
    save_to_html should detect and extract them into the expert grid."""

    VERDICT_WITH_EXPERTS = """# Munger Verdict: ACME

The council votes BUY.

## EXECUTIVE SUMMARY

**Decision:** BUY
**Trigger:** $100–$120
**Conviction:** High
**Council Vote:** 8 BUY, 2 HOLD, 1 PASS, 1 SELL
**Thesis in One Sentence:** Great company at a discount.

## EVIDENCE & ANALYSIS

### 🕵️ JEFF BEZOS REPORT
Flywheel analysis content here.

---SUMMARY---
VERDICT: BUY
CONFIDENCE: 85%
KEY METRIC: ROIC 40%
KEY RISK: competition
BULL CASE: flywheel
MOAT FLAG: NONE
---END SUMMARY---

### 🕵️ WARREN BUFFETT REPORT
Moat analysis content here.

---SUMMARY---
VERDICT: BUY
CONFIDENCE: 78%
KEY METRIC: P/E 13x
KEY RISK: disruption
BULL CASE: pricing power
MOAT FLAG: NONE
---END SUMMARY---

### 🕵️ MICHAEL BURRY REPORT
Forensic accounting content here.

---SUMMARY---
VERDICT: HOLD
CONFIDENCE: 65%
KEY METRIC: SBC 20%
KEY RISK: cash flow
BULL CASE: hidden value
MOAT FLAG: MODERATE
---END SUMMARY---
"""

    def test_extracts_experts_from_verdict_into_grid(self, tmp_path):
        from modules.tools import save_to_html
        reports = {
            "jeff_bezos": "",
            "warren_buffett": "",
            "michael_burry": "",
            "reality_check": "Red team critique",
        }
        result = save_to_html(
            "ACME", self.VERDICT_WITH_EXPERTS, reports,
            base_dir=str(tmp_path),
        )
        content = open(result["html"], encoding="utf-8").read()
        assert 'expert-jeff_bezos' in content
        assert 'expert-warren_buffett' in content
        assert 'expert-michael_burry' in content
        assert 'Flywheel analysis content' in content

    def test_no_extraction_when_experts_already_populated(self, tmp_path):
        from modules.tools import save_to_html
        reports = {
            "jeff_bezos": "Separate flywheel report",
            "warren_buffett": "Separate moat report",
            "michael_burry": "",
            "reality_check": "Red team critique",
        }
        result = save_to_html(
            "ACME", self.VERDICT_WITH_EXPERTS, reports,
            base_dir=str(tmp_path),
        )
        content = open(result["html"], encoding="utf-8").read()
        # Should use the explicitly provided report, not extract from verdict
        assert 'Separate flywheel report' in content


class TestRevenueTrendCurrency:
    """The dossier header's REVENUE TREND is the first number all 12 experts read.

    For a foreign private issuer (Kaspi.kz: price USD, financials KZT) the raw
    yfinance revenue is in KZT while the currency symbol comes from the PRICE
    currency. Printed together they read as '$4027.8B' of revenue for a company
    with a $19B market cap — off by the ~462 KZT/USD rate.
    """

    def _kzt_stock(self):
        import pandas as pd
        mock_stock = MagicMock()
        mock_stock.info = {
            "currentPrice": 101.48, "longName": "Joint Stock Company Kaspi.kz",
            "currency": "USD", "financialCurrency": "KZT", "marketCap": 19283968000,
        }
        # Real filed KZT revenue: 2023, 2024, 2025
        mock_stock.financials = pd.DataFrame(
            {
                pd.Timestamp("2025-12-31"): [4046074000000],
                pd.Timestamp("2024-12-31"): [2532156000000],
                pd.Timestamp("2023-12-31"): [1890300000000],
            },
            index=["Total Revenue"],
        )
        return mock_stock

    @patch("modules.tools._fetch_fx_rate")
    @_dossier_patches
    def test_converts_revenue_trend_to_price_currency(
            self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor, mock_release, mock_fx):
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(
            mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor)
        stock = self._kzt_stock()
        mock_fetch_yf.return_value = (stock, stock.info)
        mock_fx.return_value = 0.00216

        result = build_initial_dossier("KSPI")

        # KZT 4,046,074M -> ~$8.7B, not "$4046.1B"
        assert "$8.7B" in result
        assert "4046" not in result

    @patch("modules.tools._fetch_fx_rate")
    @_dossier_patches
    def test_labels_the_currency_financials_were_filed_in(
            self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor, mock_release, mock_fx):
        """'CURRENCY: USD' alone hides that the source filings are in KZT."""
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(
            mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor)
        stock = self._kzt_stock()
        mock_fetch_yf.return_value = (stock, stock.info)
        mock_fx.return_value = 0.00216

        result = build_initial_dossier("KSPI")

        assert "KZT" in result

    @patch("modules.tools._fetch_fx_rate")
    @_dossier_patches
    def test_usd_filer_trend_needs_no_fx_lookup(
            self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor, mock_release, mock_fx):
        """Regression guard: a domestic filer must not gain an FX round-trip."""
        import pandas as pd
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(
            mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor)
        stock = MagicMock()
        stock.info = {"currentPrice": 500, "longName": "Adobe Inc", "currency": "USD"}
        stock.financials = pd.DataFrame(
            {pd.Timestamp("2025-11-28"): [23769000000]}, index=["Total Revenue"])
        mock_fetch_yf.return_value = (stock, stock.info)

        result = build_initial_dossier("ADBE")

        assert "$23.8B" in result
        mock_fx.assert_not_called()

    @patch("modules.tools._fetch_fx_rate")
    @_dossier_patches
    def test_converts_quarterly_revenue_velocity_to_price_currency(
            self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor, mock_release, mock_fx):
        """EARNINGS VELOCITY reads stock.quarterly_financials, which is also raw KZT."""
        import pandas as pd
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(
            mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor)
        stock = self._kzt_stock()
        # KZT 1,143,500M for a quarter -> ~$2.5B, not "$1143.5B"
        stock.quarterly_financials = pd.DataFrame(
            {
                pd.Timestamp("2026-06-30"): [1143500000000],
                pd.Timestamp("2026-03-31"): [1079400000000],
            },
            index=["Total Revenue"],
        )
        mock_fetch_yf.return_value = (stock, stock.info)
        mock_fx.return_value = 0.00216

        result = build_initial_dossier("KSPI")

        assert "$2.5B" in result
        assert "1143.5B" not in result

    @patch("modules.tools._fetch_fx_rate")
    @_dossier_patches
    def test_converts_yfinance_forensic_fallback_to_price_currency(
            self, mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor, mock_release, mock_fx):
        """When SEC XBRL is unavailable the forensic block falls back to yfinance,
        which is raw KZT. Share COUNTS must survive unscaled."""
        import pandas as pd
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(
            mock_fetch_yf, mock_val, mock_cik, mock_xbrl, mock_sec_sections,
            mock_sec_text, mock_intel, mock_strat, mock_nrr, mock_competitive,
            mock_product_econ, mock_ecosystem, mock_cultural, mock_disruptor)
        mock_xbrl.return_value = None  # force the yfinance fallback
        stock = self._kzt_stock()
        mock_fetch_yf.return_value = (stock, stock.info)
        mock_fx.return_value = 0.00216

        with patch("modules.tools.extract_yf_forensic") as mock_yf_forensic:
            mock_yf_forensic.return_value = {
                'yearly': {'2025-12-31': {
                    'revenue': 4046074000000,        # KZT -> ~$8.7B
                    'goodwill': 271000000000,        # KZT -> ~$0.6B
                    'shares_outstanding': 190027266,  # a COUNT, not money
                }},
                'sorted_dates': ['2025-12-31'],
                'latest': {},
            }
            result = build_initial_dossier("KSPI")

        assert "$8.74B" in result or "$8.7B" in result
        assert "190M" in result   # share count untouched by FX
        assert "4046" not in result


class TestCarryBlock:
    """Return-of-capital is the downside mechanism the KSPI council was blind to.

    Twelve experts, the synthesis and the adversarial brief all missed an 8.55%
    dividend yield sitting in the dossier. For an income-paying franchise the
    coupon IS the 'tails I don't lose much' leg, and g = ROE x retention is the
    growth rate a valuation must use rather than assume.
    """

    def _block(self, info, price=101.48, fx_rate=0.002169):
        from modules.tools import build_carry_block
        return build_carry_block(info, price, fx_rate)

    def test_reports_dividend_yield_at_current_price(self):
        info = {'dividendRate': 8.68, 'payoutRatio': 0.74, 'returnOnEquity': 0.40}
        assert "8.6" in self._block(info)

    def test_computes_sustainable_growth_from_roe_and_retention(self):
        """Munger held g fixed at 6% while varying the discount rate; the whole
        'warranted value is today's price' conclusion rode on that choice."""
        info = {'dividendRate': 8.68, 'payoutRatio': 0.74, 'returnOnEquity': 0.40}
        block = self._block(info)
        assert "10.4%" in block  # 0.40 * (1 - 0.74)

    def test_converts_book_value_from_filing_currency(self):
        """yfinance bookValue is in FILING currency, so priceToBook is garbage for
        a foreign filer — KSPI reads 0.0085x against a true ~3.9x."""
        info = {'bookValue': 11908.487, 'priceToBook': 0.008521654,
                'returnOnEquity': 0.40, 'payoutRatio': 0.74, 'dividendRate': 8.68}
        block = self._block(info)
        assert "3.9" in block
        assert "0.0085" not in block

    def test_domestic_filer_book_value_untouched(self):
        info = {'bookValue': 25.0, 'returnOnEquity': 0.20,
                'payoutRatio': 0.30, 'dividendRate': 2.0}
        assert "4.00x" in self._block(info, price=100.0, fx_rate=1.0)

    def test_flags_absent_dividend_rather_than_printing_zero(self):
        block = self._block({'returnOnEquity': 0.15, 'payoutRatio': 0.0})
        assert "NO DIVIDEND" in block.upper()

    def test_growth_warning_names_its_dependence_on_the_stale_payout(self):
        """g = ROE x (1 - payout), so a stale payout silently poisons g.

        KSPI: yfinance reports a trailing payout of 31% (pre-dividend-increase),
        yielding g = 30.9% — implausible for a lender. The true forward payout of
        74% gives 11.5%. The block warns the DIVIDEND is trailing; it must warn
        that g inherits that staleness, or a reader trusts a poisoned number.
        """
        info = {'dividendRate': 3.59, 'payoutRatio': 0.31, 'returnOnEquity': 0.448}
        block = self._block(info)
        assert "30.9%" in block
        g_line = [l for l in block.split("\n") if "Sustainable growth" in l][0]
        idx = block.index(g_line)
        assert "payout" in block[idx:].lower()
        assert "stale" in block[idx:].lower() or "trailing" in block[idx:].lower()

    def test_warns_that_pb_over_roe_is_an_identity(self):
        """The tautology that carried the KSPI verdict must be labelled at source."""
        info = {'bookValue': 25.0, 'returnOnEquity': 0.20, 'payoutRatio': 0.30,
                'dividendRate': 2.0}
        assert "identity" in self._block(info, price=100.0, fx_rate=1.0).lower()


class TestLenderAwareMechanics:
    """Generic templates applied to a lender produced three failures on KSPI."""

    def test_detects_a_lender_from_sector_metadata(self):
        from modules.tools import _is_lender
        assert _is_lender({'sector': 'Financial Services',
                           'industry': 'Banks - Regional'}, None) is True

    def test_detects_a_lender_misclassified_as_software(self):
        """yfinance labels Kaspi.kz 'Technology / Software - Infrastructure'
        despite a multi-billion loan book. Filings outrank the label."""
        from modules.tools import _is_lender
        info = {'sector': 'Technology', 'industry': 'Software - Infrastructure'}
        assert _is_lender(info, {'latest': {'net_interest_income': 5e9}}) is True

    def test_software_company_is_not_a_lender(self):
        from modules.tools import _is_lender
        assert _is_lender({'sector': 'Technology',
                           'industry': 'Software - Infrastructure'},
                          {'latest': {'revenue': 1e9}}) is False

    def test_lender_stress_test_uses_credit_losses_not_cost_stickiness(self):
        """The opex-stickiness table implied a 69.1% FCF margin at -30% revenue.
        For a lender that inversion is proof the model is wrong."""
        from modules.tools import build_stress_test_table
        forensic = {'latest': {'revenue': 8.76e9, 'net_income': 2.32e9},
                    'yearly': {'2025-12-31': {'revenue': 8.76e9}},
                    'sorted_dates': ['2025-12-31']}
        table = build_stress_test_table(forensic, '$', is_lender=True)
        assert "CREDIT" in table.upper()
        assert "cost stickiness" not in table.lower()

    def test_non_lender_stress_test_is_unchanged(self):
        """Regression guard: the existing opex path must be untouched."""
        from modules.tools import build_stress_test_table
        forensic = {'latest': {'revenue': 1e10, 'rd_expense': 1e9,
                               'sga_expense': 1e9, 'cost_of_goods_sold': 2e9},
                    'yearly': {'2025-01-01': {'revenue': 1e10}},
                    'sorted_dates': ['2025-01-01']}
        table = build_stress_test_table(forensic, '$')
        assert "CREDIT CYCLE" not in table.upper()


class TestPeerSanityGate:
    def test_abstains_when_peer_median_pe_is_absurd(self):
        """SNOW/MDB/DDOG for a Kazakh bank produced a peer median P/E of 476.6x.
        Emitting that is worse than emitting nothing."""
        from modules.tools import compute_peer_benchmarks
        target = {'pe_ratio': 8.7, 'roic': 0.378, 'fcf_margin': 0.12}
        peers = {'SNOW': {'pe_ratio': 0.0, 'roic': -0.317, 'fcf_margin': 0.239},
                 'MDB': {'pe_ratio': 0.0, 'roic': 0.0, 'fcf_margin': 0.203},
                 'DDOG': {'pe_ratio': 476.6, 'roic': 0.023, 'fcf_margin': 0.267}}
        assert "PEER COMPARISON SUPPRESSED" in compute_peer_benchmarks(
            'KSPI', target, peers).upper()

    def test_emits_table_for_a_sane_peer_set(self):
        from modules.tools import compute_peer_benchmarks
        target = {'pe_ratio': 25.0, 'roic': 0.30, 'fcf_margin': 0.25}
        peers = {'MSFT': {'pe_ratio': 30.0, 'roic': 0.28, 'fcf_margin': 0.30},
                 'ORCL': {'pe_ratio': 22.0, 'roic': 0.20, 'fcf_margin': 0.22}}
        assert "SUPPRESSED" not in compute_peer_benchmarks(
            'ADBE', target, peers).upper()


class TestSuperinvestorRegistry:
    """Cost basis is the highest-value fact about a sophisticated holder.

    The KSPI run surfaced Pabrai's $74.07 average cost and 4.80%/0.05% sizing
    only by accident via unstructured search, and never surfaced Tencent's
    implied $86.33 at all — the red team had to derive it by hand.
    """

    def _registry(self, ticker="KSPI", name="Kaspi.kz"):
        from modules.tools import get_superinvestor_registry
        return get_superinvestor_registry(ticker, name)

    @patch("modules.tools._tavily_query")
    def test_returns_block_with_holder_and_cost_basis(self, mock_q):
        mock_q.return_value = ("Mohnish Pabrai Wagons ETF holds Kaspi.kz KSPI 4.80% "
                               "of portfolio, 96,490 shares, average price $74.07.")
        block = self._registry()
        assert "SUPERINVESTOR REGISTRY" in block
        assert "74.07" in block

    @patch("modules.tools._tavily_query")
    def test_returns_empty_string_when_nothing_found(self, mock_q):
        """No holders is a normal outcome and must not emit a bare header."""
        mock_q.return_value = ""
        assert self._registry() == ""

    @patch("modules.tools._tavily_query")
    def test_survives_search_failure(self, mock_q):
        mock_q.side_effect = Exception("tavily down")
        assert self._registry() == ""

    @patch("modules.tools._tavily_query")
    def test_instructs_reader_to_compare_cost_basis_to_spot(self, mock_q):
        """Raw holdings text is useless unless the reader is told what to do."""
        mock_q.return_value = "Pabrai average price $74.07 4.80% of portfolio"
        assert "cost basis" in self._registry().lower()

    @patch("modules.tools._tavily_query")
    def test_instructs_reader_to_weigh_position_size_as_conviction(self, mock_q):
        """0.05% of a concentrated fund and 43% are not the same signal."""
        mock_q.return_value = "Dalal Street KSPI 0.05% of portfolio 1,702 shares"
        assert "conviction" in self._registry().lower()


def _lines(dcf_standard, dcf_opt, c_sym):
    from modules.tools import _dcf_scenario_lines
    return _dcf_scenario_lines(dcf_standard, dcf_opt, c_sym)


# --- DCF scenario labelling -------------------------------------------------
# The two anchors are computed from different bases (standard FCF vs owner
# earnings). Which base yields the LOWER number varies by company, so the
# labels must follow the values, not the bases.

def test_labels_the_lower_anchor_conservative_when_owner_earnings_is_higher():
    # GTT.PA shape: FCF 0.38B < owner earnings 0.40B
    lines = _lines(151.52, 157.45, "€")
    assert "CONSERVATIVE" in lines[0] and "151.52" in lines[0]
    assert "OPTIMISTIC" in lines[1] and "157.45" in lines[1]


def test_labels_the_lower_anchor_conservative_when_fcf_is_higher():
    # ACN shape: FCF 12.58B > owner earnings 11.77B, so the standard-FCF
    # anchor is the HIGHER one and must not be labelled conservative.
    lines = _lines(340.68, 318.80, "$")
    assert "CONSERVATIVE" in lines[0] and "318.80" in lines[0], \
        "the lower value must carry the conservative label"
    assert "OPTIMISTIC" in lines[1] and "340.68" in lines[1]


def test_names_the_basis_that_produced_each_anchor():
    lines = _lines(340.68, 318.80, "$")
    joined = " ".join(lines)
    assert "Owner Earnings" in joined and "Standard FCF" in joined


def test_equal_anchors_do_not_crash_and_stay_ordered():
    lines = _lines(100.0, 100.0, "$")
    assert "CONSERVATIVE" in lines[0] and "OPTIMISTIC" in lines[1]


# --- owner yield: one number, one source of truth ---------------------------
# The dossier prose computes owner yield from OWNER EARNINGS over market cap.
# key_metrics separately computed it from FREE CASH FLOW, so the report and the
# dashboard disagreed (ACN: 10.6% prose vs 9.80% dashboard). Worse, fcf was
# FX-adjusted while marketCap was not, mixing currencies for foreign issuers.

def _owner_yield(report_text):
    from modules.tools import _parse_owner_yield
    return _parse_owner_yield(report_text)


REPORT_SNIPPET = """
        --- VALUATION ANCHORS (TTM) ---
        CURRENT PRICE: $181.35

        1. GRAHAM FLOOR (No Growth): $143.82

        3. OWNER YIELD: 10.6%
"""


def test_reads_owner_yield_from_the_same_report_the_dossier_prints():
    assert _owner_yield(REPORT_SNIPPET) == pytest.approx(0.106)


def test_reads_a_euro_denominated_owner_yield():
    assert _owner_yield("3. OWNER YIELD: 5.3%") == pytest.approx(0.053)


def test_returns_none_when_the_report_has_no_owner_yield_line():
    assert _owner_yield("no anchors here") is None


def test_returns_none_rather_than_zero_on_unparseable_input():
    assert _owner_yield("3. OWNER YIELD: n/a%") is None


# --- share count must never silently become zero ----------------------------

def _shares(balance_sheet_value, info_value):
    from modules.tools import _resolve_shares_outstanding
    return _resolve_shares_outstanding(balance_sheet_value, info_value)


def test_prefers_the_balance_sheet_share_count():
    assert _shares(632_435_108, 999_999) == 632_435_108


def test_falls_back_to_info_when_the_balance_sheet_field_is_missing():
    # ACN: both yfinance balance-sheet fields returned nothing and the forensic
    # block printed SHARES 0M, so an expert had to guess the count.
    assert _shares(None, 632_435_108) == 632_435_108


def test_falls_back_to_info_when_the_balance_sheet_field_is_zero():
    assert _shares(0, 632_435_108) == 632_435_108


def test_returns_none_when_no_source_has_a_count():
    assert _shares(None, None) is None, "must be None so callers can flag it, not 0"


def test_treats_a_zero_from_both_sources_as_unknown():
    assert _shares(0, 0) is None


# --- a missing share count must read as missing, not as zero ----------------

def _forensic_row(shares_value):
    from modules.tools import format_forensic_block
    data = {
        "sorted_dates": ["2025-12-31"],
        "source": "SEC XBRL",
        "yearly": {"2025-12-31": {
            "sbc": 4.6e8, "revenue": 1.0e10, "accounts_receivable": 1.05e9,
            "shares_outstanding": shares_value, "total_debt_par": 1.229e10,
            "rd_expense": 2.36e9, "goodwill": 1.03e10}},
    }
    return format_forensic_block(data)


def test_prints_a_real_share_count():
    assert "253M" in _forensic_row(253_000_000)


def test_prints_n_a_when_the_share_count_is_missing():
    # NXPI and ACN do not file CommonStockSharesOutstanding, so this arrived as
    # 0 and rendered "0M" — which reads as a real zero and misled an expert
    # into triangulating a wrong count from ownership percentages.
    row = _forensic_row(0)
    assert "0M" not in row, "a missing count must not render as a real zero"
    assert "n/a" in row.lower()


def test_prints_n_a_when_the_share_count_is_none():
    row = _forensic_row(None)
    assert "n/a" in row.lower()


def _forensic_row_rev(revenue_value):
    from modules.tools import format_forensic_block
    data = {
        "sorted_dates": ["2025-12-31"],
        "source": "SEC XBRL",
        "yearly": {"2025-12-31": {
            "sbc": 4.6e8, "revenue": revenue_value, "accounts_receivable": 1.05e9,
            "shares_outstanding": 275_000_000, "total_debt_par": 1.229e10,
            "rd_expense": 2.36e9, "goodwill": 1.03e10}},
    }
    return format_forensic_block(data)


def test_prints_a_real_sbc_ratio_when_revenue_is_known():
    assert "3.6%" in _forensic_row_rev(1.27e10)


def test_prints_n_a_for_the_sbc_ratio_when_revenue_is_missing():
    # NXPI's XBRL dict carried no revenue, so SBC/Rev rendered "0.0%" — which
    # reads as "stock comp is immaterial" when it is ~3.6% of revenue.
    row = _forensic_row_rev(0)
    assert "0.0%" not in row, "a missing ratio must not render as a real zero"
    assert "n/a" in row.lower()


# --- issued shares are not outstanding shares -------------------------------

def test_does_not_treat_shares_issued_as_shares_outstanding():
    """Issued includes treasury stock; outstanding does not.

    OTIS repurchased ~$3.45B over four years while CommonStockSharesIssued rose
    435M -> 439M, because the buybacks went into treasury. Mapping issued to
    shares_outstanding made the forensic table report a RISING count for a
    company shrinking its float (true outstanding ~380.7M), and inverted the
    buyback analysis derived from the share-count delta.
    """
    import inspect
    from modules import tools
    src = inspect.getsource(tools)
    mapping = re.findall(r"'(\w+)':\s*'shares_outstanding'", src)
    assert 'CommonStockSharesIssued' not in mapping, \
        "issued shares include treasury and must not stand in for outstanding"


def test_still_maps_the_genuine_outstanding_tags():
    import inspect
    from modules import tools
    src = inspect.getsource(tools)
    mapping = re.findall(r"'(\w+)':\s*'shares_outstanding'", src)
    assert 'CommonStockSharesOutstanding' in mapping
    assert 'EntityCommonStockSharesOutstanding' in mapping


def _rows_with_shares(series):
    from modules.tools import format_forensic_block
    dates = [f"{2025-i}-12-31" for i in range(len(series))]
    return format_forensic_block({
        "sorted_dates": dates, "source": "SEC XBRL",
        "yearly": {d: {"sbc": 8e7, "revenue": 1.4e10, "accounts_receivable": 3.69e9,
                       "shares_outstanding": n, "total_debt_par": 7.78e9,
                       "rd_expense": 1.5e8, "goodwill": 1.7e9}
                   for d, n in zip(dates, series)},
    })


def test_flags_a_share_series_that_switches_reporting_basis():
    # OTIS: 2021-24 resolve to shares ISSUED (435-439M), 2025 to a genuine
    # outstanding figure (393M). Reading the jump as a buyback would invent a
    # 10% share reduction that never happened.
    row = _rows_with_shares([393e6, 439e6, 437e6, 436e6, 435e6])
    assert "SHARE COUNT BASIS" in row.upper()


def test_does_not_flag_a_consistent_share_series():
    row = _rows_with_shares([380e6, 388e6, 396e6, 403e6, 409e6])
    assert "SHARE COUNT BASIS" not in row.upper()


# --- owner earnings must deduct maintenance capex, not purchase accounting ---

def _proxy(depreciation, d_and_a, capex):
    from modules.tools import _maintenance_capex_proxy
    return _maintenance_capex_proxy(depreciation, d_and_a, capex)


def test_prefers_ppe_depreciation_over_total_d_and_a():
    """NXPI: D&A $832M includes $272M of acquired-intangible amortisation.

    PP&E depreciation is $560M and actual capex $542M — within $18M. Using the
    full $832M deducts a purchase-accounting charge as if it were maintenance
    spending, understating owner earnings by ~$272M (~$1.07/share, ~$16 of
    ceiling at 15x). Owner yield is the metric the whole council leans on.
    """
    value, basis = _proxy(560e6, 832e6, 542e6)
    assert value == 560e6
    assert "depreciation" in basis.lower() and "amort" not in basis.lower()


def test_falls_back_to_d_and_a_when_depreciation_is_not_broken_out():
    value, basis = _proxy(None, 832e6, 542e6)
    assert value == 832e6
    assert "amort" in basis.lower(), "the fallback must say it includes amortisation"


def test_falls_back_to_a_capex_proportion_when_neither_is_available():
    value, basis = _proxy(None, 0, 542e6)
    assert value == pytest.approx(542e6 * 0.7)
    assert "estimate" in basis.lower()


def test_ignores_a_zero_depreciation_line():
    value, _ = _proxy(0, 832e6, 542e6)
    assert value == 832e6


# --- owner earnings must not credit stock compensation -----------------------
# Operating cash flow adds SBC back because it is non-cash. Owner earnings
# struck as OCF - depreciation therefore treat share issuance as if it were
# free. PTON FY2026: SBC $198.6M against EBITDA $227.4M, so the printed owner
# yield was 14.0% and the real one ~5.6% — the pipeline said STRONG BUY on a
# stock trading at 37x GAAP earnings.

def _owner(ocf, dep, sbc):
    from modules.tools import _owner_earnings
    return _owner_earnings(ocf, dep, sbc)


def test_deducts_stock_compensation_from_owner_earnings():
    # PTON: OCF 0.38B, PP&E depreciation ~0.05B, SBC 0.1986B
    assert _owner(380e6, 50e6, 198.6e6) == pytest.approx(131.4e6)


def test_matches_the_old_result_when_there_is_no_stock_compensation():
    assert _owner(380e6, 50e6, 0) == pytest.approx(330e6)


def test_treats_a_missing_sbc_figure_as_zero_rather_than_crashing():
    assert _owner(380e6, 50e6, None) == pytest.approx(330e6)


def test_can_go_negative_when_stock_compensation_exceeds_cash_generation():
    # A company paying more in stock than it generates in cash has negative
    # owner earnings, and the number should say so rather than flooring at zero.
    assert _owner(100e6, 20e6, 200e6) == pytest.approx(-120e6)


# --- the verdict must agree with the labels the table prints -----------------

def _verdict(price, dcf_standard, dcf_opt):
    from modules.tools import _valuation_verdict
    return _valuation_verdict(price, dcf_standard, dcf_opt)


def test_below_conservative_means_below_the_LOWER_anchor():
    # PTON post-SBC: owner-earnings DCF $2.75, FCF DCF $10.03, price $5.38.
    # The table labels $2.75 CONSERVATIVE, so "below Conservative" must mean
    # below $2.75 — not below the $10.03 the old code compared against.
    assert "Between DCF anchors" in _verdict(5.38, 10.03, 2.75)


def test_below_both_anchors_says_so_without_borrowing_a_council_verdict():
    # STRONG BUY is the council's word now; the dossier's DCF line must not use it
    label = _verdict(2.00, 10.03, 2.75)
    assert "Below conservative DCF" in label
    assert "BUY" not in label


def test_above_optimistic_when_above_both():
    assert "Above optimistic DCF" in _verdict(12.00, 10.03, 2.75)


def test_does_not_depend_on_which_basis_produced_which_anchor():
    """Same three values, arguments swapped, must give the same verdict."""
    assert _verdict(5.38, 10.03, 2.75) == _verdict(5.38, 2.75, 10.03)


# =============================================================================
# ADBE 2026-09-01 regressions — pipeline defects that cost Reality Check passes
# =============================================================================

class TestShareCountChoice:
    """`get_advanced_valuations` forced shares = market_cap / price for EVERY
    ticker under an 'ADR Adjustment' label. On ADBE (no ADR) that printed
    397.50M against 413M filed, moved owner EPS from $18.62 to $19.35, and the
    synthesist cited the pipeline line as corroboration — FATAL P2-3, one gate
    pass burned. The implied count is right for BIDU-style ADRs where the
    reported count is the foreign share class; it is wrong when the reported
    count already agrees with market cap."""

    def _choose(self, market_cap, price, reported):
        from modules.tools import _choose_share_count
        return _choose_share_count(market_cap, price, reported)

    def test_uses_reported_count_when_it_agrees_with_market_cap(self):
        # ADBE: 413M reported, implied 397.5M — 3.8% apart, same share class
        shares, note = self._choose(116.4e9, 292.79, 413e6)
        assert shares == 413e6
        assert "ADR" not in note

    def test_uses_implied_count_when_reported_is_a_foreign_share_class(self):
        # BIDU-style: reported 2.8B HK shares vs ~350M ADS implied by cap/price
        shares, note = self._choose(43e9, 124.0, 2.8e9)
        assert abs(shares - 43e9 / 124.0) < 1
        assert "ADR" in note

    def test_falls_back_to_implied_when_nothing_is_reported(self):
        shares, note = self._choose(43e9, 124.0, None)
        assert abs(shares - 43e9 / 124.0) < 1

    def test_falls_back_to_reported_when_market_cap_is_missing(self):
        shares, _ = self._choose(None, 124.0, 350e6)
        assert shares == 350e6

    def test_note_always_prints_both_counts_so_the_reader_can_see_the_gap(self):
        _, note = self._choose(116.4e9, 292.79, 413e6)
        assert "413" in note and "397" in note


class TestStressTestAnchoredToActualFcf:
    """The Adjusted column was revenue minus (COGS + R&D + SG&A + SBC): no tax,
    no capex. ADBE base row read $14.98B against actual FCF of $10.28B, 46%
    high, and the memo built a 'fortress until -90% revenue' claim on it."""

    def _data(self):
        return {
            'sorted_dates': ['2025-11-28', '2024-11-29'],
            'yearly': {
                '2025-11-28': {'revenue': 23.77e9, 'cost_of_goods_sold': 2.55e9,
                               'rd_expense': 4.29e9, 'sga_expense': 8.0e9, 'sbc': 1.94e9},
                '2024-11-29': {'revenue': 21.5e9, 'cost_of_goods_sold': 2.36e9,
                               'rd_expense': 3.94e9, 'sga_expense': 7.4e9, 'sbc': 1.83e9},
            },
            'latest': {'revenue': 23.77e9, 'cost_of_goods_sold': 2.55e9,
                       'rd_expense': 4.29e9, 'sga_expense': 8.0e9, 'sbc': 1.94e9},
        }

    def _base_adjusted(self, table):
        row = [l for l in table.split('\n') if '| Base' in l][0]
        cells = [c.strip() for c in row.split('|')]
        return cells[3]  # Adjusted column

    def test_base_row_equals_actual_fcf_when_provided(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._data(), '$', actual_fcf=10.28e9)
        assert self._base_adjusted(table) == '$10.28B'

    def test_declines_keep_their_shape_but_scale_from_the_real_base(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._data(), '$', actual_fcf=10.28e9)
        rows = {l.split('|')[1].strip(): l for l in table.split('\n') if l.strip().startswith('| ')}
        base = float(rows['Base'].split('|')[3].strip().strip('$B'))
        m30 = float(rows['-30%'].split('|')[3].strip().strip('$B'))
        assert 0 < m30 < base

    def test_unanchored_column_is_labelled_as_a_pre_tax_proxy_not_fcf(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._data(), '$')
        assert 'pre-tax' in table.lower()
        assert 'not comparable to fcf' in table.lower()


class TestEarningsVelocityLabels:
    """Quarters arrive most-recent-first but were labelled Q1..Q4, so 'Q1' was
    the LATEST quarter and every expert read the trend backwards until the
    dossier was hand-annotated."""

    def test_does_not_label_the_latest_quarter_q1(self):
        from modules.tools import build_earnings_velocity
        block = build_earnings_velocity([6.62e9, 6.40e9, 6.19e9, 6.0e9], '$')
        latest_line = [l for l in block.split('\n') if '6.6B' in l][0]
        assert 'Q1' not in latest_line

    def test_header_states_the_ordering(self):
        from modules.tools import build_earnings_velocity
        block = build_earnings_velocity([6.62e9, 6.40e9, 6.19e9, 6.0e9], '$')
        assert 'most recent first' in block.lower()

    def test_uses_period_end_dates_when_given(self):
        from modules.tools import build_earnings_velocity
        block = build_earnings_velocity([6.62e9, 6.40e9], '$',
                                        quarter_labels=['2026-05-29', '2026-02-27'])
        assert '2026-05-29' in block
        first = [l for l in block.split('\n') if '6.6B' in l][0]
        assert '2026-05-29' in first


class TestCarryBlockBuybackCaveat:
    """`g = ROE × retention = 63%` printed as 'sustainable growth' for ADBE,
    whose retention is 100% only because it returns capital via $11B/yr of
    buybacks. Every expert had to route around the number."""

    def test_no_dividend_company_gets_a_buyback_caveat_on_g(self):
        from modules.tools import build_carry_block
        block = build_carry_block({'returnOnEquity': 0.63, 'payoutRatio': 0.0}, 292.79)
        g_idx = block.index('Sustainable growth')
        assert 'buyback' in block[g_idx:].lower()

    def test_dividend_payer_does_not_get_the_caveat(self):
        from modules.tools import build_carry_block
        block = build_carry_block({'returnOnEquity': 0.40, 'payoutRatio': 0.74,
                                   'dividendRate': 8.68}, 101.48)
        assert 'buyback' not in block.lower()


class TestTenKSectionDeduplication:
    """ADBE's 10-K arrived as a PDF, so the regex path ran. Its TOC has no dot
    leaders, so 'Item 1. Business 3', 'Item 1A. Risk Factors 17' and 'Item 7.
    Management's Discussion 32' each matched as a section start and all three
    sections captured the same TOC tail plus the start of Item 1. Sections
    C, D and E of the dossier were three copies of the same 10KB."""

    PDF_STYLE = (
        "Table of Contents\n"
        "PART I\nItem 1.\nBusiness\n3\nItem 1A.\nRisk Factors\n17\nItem 1B.\n"
        "Unresolved Staff Comments\n29\nItem 7.\nManagement's Discussion and Analysis\n32\n"
        "Item 8.\nFinancial Statements\n46\nSignatures\n92\n"
        + "Forward-Looking Statements\n" + "x " * 300 + "\n"
        "PART I\nITEM 1. BUSINESS\nOVERVIEW\nAdobe's mission is to empower everyone to create. "
        + "body text one. " * 80 + "\n"
        "ITEM 1A. RISK FACTORS\nAs previously discussed, our actual results could differ. "
        + "risk text two. " * 80 + "\n"
        "ITEM 7.\xa0\xa0MANAGEMENT'S DISCUSSION AND ANALYSIS\n\xa0\nThe following discussion. "
        "Discussion for fiscal 2024 is included in Item 7 of our Annual Report on Form 10-K. "
        + "mdna text three. " * 80 + "\n"
    )

    def test_regex_path_skips_toc_entries_and_returns_the_body(self):
        from modules.tools import _extract_sections_by_regex
        s = _extract_sections_by_regex(self.PDF_STYLE)
        assert s['item1'].lstrip().startswith('OVERVIEW')
        assert s['item1a'].lstrip().startswith('As previously discussed')
        assert s['item7'].lstrip().startswith('The following discussion')

    def test_identical_sections_are_dropped_not_printed_three_times(self):
        from modules.tools import _drop_duplicate_sections
        same = "TOC tail " * 100 + "Adobe's mission " * 50
        i1, i1a, i7 = _drop_duplicate_sections(same, same, same + " extra")
        assert i1 == same
        assert 'duplicate' in i1a.lower() and len(i1a) < 200
        assert 'duplicate' in i7.lower() and len(i7) < 200

    def test_distinct_sections_pass_through_untouched(self):
        from modules.tools import _drop_duplicate_sections
        a, b, c = "alpha " * 200, "beta " * 200, "gamma " * 200
        assert _drop_duplicate_sections(a, b, c) == (a, b, c)


class TestCashConversion:
    """ADBE's Q2 FY2026 print was revenue +13% YoY against operating cash
    flow essentially flat (-1% YoY). The dossier carried quarterly revenue
    (EARNINGS VELOCITY) but no quarterly cash flow at all, so no expert saw
    that the growth headline wasn't converting to cash."""

    def _dates(self):
        import pandas as pd
        return [pd.Timestamp(d) for d in
                ['2026-05-29', '2026-02-27', '2025-11-28', '2025-08-29', '2025-05-30']]

    def _frames(self, revenues, ocfs, capexes):
        import pandas as pd
        dates = self._dates()[:len(revenues)]
        q_income = pd.DataFrame({d: {'Total Revenue': r} for d, r in zip(dates, revenues)})
        q_cashflow = pd.DataFrame({
            d: {'Operating Cash Flow': o, 'Capital Expenditure': c}
            for d, o, c in zip(dates, ocfs, capexes)
        })
        return q_cashflow, q_income

    def _adbe_like(self):
        # latest quarter (idx0) vs the quarter 4 back (idx4): revenue +13% YoY,
        # OCF -1% YoY — the exact ADBE Q2 FY2026 divergence.
        revenues = [5.87e9, 5.60e9, 5.41e9, 5.31e9, 5.19e9]
        ocfs = [2.20e9, 2.35e9, 2.10e9, 2.05e9, 2.222e9]
        capexes = [-0.08e9, -0.07e9, -0.09e9, -0.06e9, -0.08e9]
        return self._frames(revenues, ocfs, capexes)

    def test_returns_empty_string_for_non_dataframe_input(self):
        from modules.tools import build_cash_conversion
        assert build_cash_conversion(MagicMock(), MagicMock()) == ""
        assert build_cash_conversion(None, None) == ""

    def test_returns_empty_string_for_fewer_than_two_quarters(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._frames([5.87e9], [2.20e9], [-0.08e9])
        assert build_cash_conversion(q_cashflow, q_income) == ""

    def test_lists_up_to_four_quarters_most_recent_first_with_dates(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income)
        rows = [l for l in block.split('\n') if 'Q ending 20' in l]
        assert len(rows) == 4
        assert '2026-05-29' in rows[0]
        assert '2026-02-27' in rows[1]
        assert '2025-11-28' in rows[2]
        assert '2025-08-29' in rows[3]

    def test_fcf_is_ocf_minus_absolute_capex(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income)
        latest_row = [l for l in block.split('\n') if '2026-05-29' in l][0]
        cells = [c.strip() for c in latest_row.split('|')]
        fcf_cell = cells[5]  # | Q ending | Revenue | OCF | Capex | FCF | ...
        assert fcf_cell == '$2.12B'  # 2.20B - |-0.08B|

    def test_yoy_computed_when_a_fifth_quarter_exists(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income)
        latest_row = [l for l in block.split('\n') if '2026-05-29' in l][0]
        cells = [c.strip() for c in latest_row.split('|')]
        rev_yoy, ocf_yoy = cells[7], cells[8]
        assert rev_yoy == '+13.1%'
        assert ocf_yoy == '-1.0%'

    def test_yoy_is_n_a_without_a_quarter_four_back(self):
        from modules.tools import build_cash_conversion
        # Only 4 quarters — no column exists four quarters before any of them.
        revenues = [5.87e9, 5.60e9, 5.41e9, 5.31e9]
        ocfs = [2.20e9, 2.35e9, 2.10e9, 2.05e9]
        capexes = [-0.08e9, -0.07e9, -0.09e9, -0.06e9]
        q_cashflow, q_income = self._frames(revenues, ocfs, capexes)
        from modules.tools import build_cash_conversion
        block = build_cash_conversion(q_cashflow, q_income)
        for l in block.split('\n'):
            if 'Q ending 20' in l:
                cells = [c.strip() for c in l.split('|')]
                assert cells[7] == 'n/a' and cells[8] == 'n/a'

    def test_lagging_flag_fires_on_the_adbe_divergence(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income)
        assert 'CASH CONVERSION LAGGING REVENUE' in block

    def test_lagging_flag_does_not_fire_when_growth_is_aligned(self):
        from modules.tools import build_cash_conversion
        # Revenue and OCF both up ~10% YoY — no divergence to flag.
        revenues = [5.90e9, 5.60e9, 5.41e9, 5.31e9, 5.36e9]
        ocfs = [2.42e9, 2.35e9, 2.10e9, 2.05e9, 2.20e9]
        capexes = [-0.08e9, -0.07e9, -0.09e9, -0.06e9, -0.08e9]
        q_cashflow, q_income = self._frames(revenues, ocfs, capexes)
        block = build_cash_conversion(q_cashflow, q_income)
        assert 'LAGGING REVENUE' not in block

    def test_applies_fx_rate_to_printed_values(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income, c_sym='$', fx_rate=2.0)
        latest_row = [l for l in block.split('\n') if '2026-05-29' in l][0]
        cells = [c.strip() for c in latest_row.split('|')]
        assert cells[2] == '$11.74B'  # 5.87B revenue * fx_rate 2.0

    def test_header_names_the_block_and_the_ordering(self):
        from modules.tools import build_cash_conversion
        q_cashflow, q_income = self._adbe_like()
        block = build_cash_conversion(q_cashflow, q_income)
        assert 'CASH CONVERSION' in block
        assert 'most recent first' in block.lower()


# --- LATEST FILED SHARE COUNT (dei cover page, all forms) -------------------

class TestLatestFiledShareCount:
    """ADBE's dossier carried the FY-end 413M share count while the true
    current count (~397-402M) sat unread on the latest 10-Q cover page —
    get_xbrl_facts only scanned us-gaap/ifrs-full ANNUAL forms and never
    looked at the dei EntityCommonStockSharesOutstanding block at all."""

    def _min_gaap(self):
        # Minimal annual us-gaap fact so get_xbrl_facts doesn't bail early.
        return {
            'Revenues': {
                'units': {'USD': [
                    {'end': '2025-11-28', 'val': 1.0e10, 'form': '10-K', 'filed': '2026-01-15'},
                ]}
            }
        }

    def _payload(self, dei_entries):
        payload = {'facts': {'us-gaap': self._min_gaap()}}
        if dei_entries is not None:
            payload['facts']['dei'] = {
                'EntityCommonStockSharesOutstanding': {
                    'units': {'shares': dei_entries}
                }
            }
        return payload

    def _mock_response(self, payload):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = payload
        return resp

    def test_picks_the_latest_10q_cover_count_over_the_10k(self):
        from modules.tools import get_xbrl_facts
        dei_entries = [
            {'end': '2025-11-28', 'val': 413000000, 'form': '10-K', 'filed': '2026-01-10'},
            {'end': '2026-02-27', 'val': 405000000, 'form': '10-Q', 'filed': '2026-03-05'},
            {'end': '2026-05-29', 'val': 402100000, 'form': '10-Q', 'filed': '2026-06-10'},
        ]
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.return_value = self._mock_response(self._payload(dei_entries))
            result = get_xbrl_facts('0000001234')

        assert result['latest_shares']['value'] == 402100000
        assert result['latest_shares']['end'] == '2026-05-29'
        assert result['latest_shares']['form'] == '10-Q'

    def test_ties_on_end_date_are_broken_by_the_later_filed_date(self):
        from modules.tools import get_xbrl_facts
        dei_entries = [
            {'end': '2026-05-29', 'val': 402100000, 'form': '10-Q', 'filed': '2026-06-10'},
            {'end': '2026-05-29', 'val': 397800000, 'form': '10-Q/A', 'filed': '2026-06-25'},
        ]
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.return_value = self._mock_response(self._payload(dei_entries))
            result = get_xbrl_facts('0000001234')

        assert result['latest_shares']['value'] == 397800000
        assert result['latest_shares']['filed'] == '2026-06-25'

    def test_no_dei_block_leaves_the_key_absent_without_crashing(self):
        from modules.tools import get_xbrl_facts
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.return_value = self._mock_response(self._payload(None))
            result = get_xbrl_facts('0000001234')

        assert 'latest_shares' not in result


class TestFormatForensicBlockLatestFiledShareCount:
    def _data(self, fy_shares, latest_shares):
        data = {
            'sorted_dates': ['2025-11-28'],
            'source': 'SEC XBRL',
            'yearly': {'2025-11-28': {
                'sbc': 4.6e8, 'revenue': 1.0e10, 'accounts_receivable': 1.05e9,
                'shares_outstanding': fy_shares, 'total_debt_par': 1.229e10,
                'rd_expense': 2.36e9, 'goodwill': 1.03e10}},
        }
        if latest_shares is not None:
            data['latest_shares'] = latest_shares
        return data

    def test_prints_the_line_with_the_pct_vs_fy_end(self):
        from modules.tools import format_forensic_block
        data = self._data(413_000_000, {
            'value': 402100000, 'end': '2026-06-27', 'form': '10-Q', 'filed': '2026-07-01',
        })
        block = format_forensic_block(data)
        assert ("LATEST FILED SHARE COUNT: 402.1M as of 2026-06-27 "
                "(10-Q cover, filed 2026-07-01) — vs FY-end 413M: -2.6%") in block

    def test_omits_the_vs_fy_end_clause_when_fy_end_shares_are_missing(self):
        from modules.tools import format_forensic_block
        data = self._data(0, {
            'value': 402100000, 'end': '2026-06-27', 'form': '10-Q', 'filed': '2026-07-01',
        })
        block = format_forensic_block(data)
        assert "LATEST FILED SHARE COUNT: 402.1M as of 2026-06-27 (10-Q cover, filed 2026-07-01)" in block
        assert "vs FY-end" not in block

    def test_omits_the_line_entirely_when_latest_shares_is_absent(self):
        from modules.tools import format_forensic_block
        block = format_forensic_block(self._data(413_000_000, None))
        assert "LATEST FILED SHARE COUNT" not in block


# --- get_latest_earnings_release (8-K Ex.99.1) -------------------------------

class TestLatestEarningsRelease:
    """The pipeline's newest primary source used to be the 10-K. Astra's edge
    on ADBE was the Q2 earnings release: OCF, buybacks, diluted shares,
    guidance, and Semrush's $480M inside ARR — all sitting in the 8-K Item
    2.02 exhibit the dossier never fetched."""

    def _submissions(self, second_items='2.02,9.01'):
        return {
            'filings': {
                'recent': {
                    'form': ['8-K', '8-K'],
                    'accessionNumber': ['0001-23-000010', '0001-23-000011'],
                    'items': ['5.02', second_items],
                    'filingDate': ['2026-05-01', '2026-06-15'],
                }
            }
        }

    def _index_json(self, with_ex99=True):
        items = []
        if with_ex99:
            items.append({'name': 'adbe-ex991_20260611.htm', 'type': 'text.htm', 'size': 50000})
        items.append({'name': 'adbe-8k_20260611.htm', 'type': 'text.htm', 'size': 9000})
        return {'directory': {'item': items}}

    def _exhibit_html(self):
        filler = "Adobe today reported financial results for its second fiscal quarter. " * 20
        return f"""<html><body>
        <p>Adobe Reports Second Quarter Fiscal Year 2026 Financial Results</p>
        <p>{filler}</p>
        <p>Cash flows from operations were $2.2 billion for the quarter.</p>
        <p>The company repurchased approximately 2.5 million shares during the quarter.</p>
        <p>Diluted shares outstanding were approximately 411 million.</p>
        <p>AI-first ARR more than tripled year-over-year, including approximately $480 million from Semrush.</p>
        <p>The company lowered its fiscal 2026 outlook, now targeting ARR growth of 10.2%.</p>
        </body></html>""".encode('utf-8')

    def _fake_get(self, submissions=None, index=None, exhibit=None, raise_error=False):
        def _get(url, headers=None):
            if raise_error:
                raise ConnectionError("network down")
            resp = MagicMock()
            resp.status_code = 200
            if 'submissions' in url:
                resp.json.return_value = submissions
            elif url.endswith('index.json'):
                resp.json.return_value = index
            else:
                resp.content = exhibit
            return resp
        return _get

    def test_selects_the_202_8k_and_extracts_key_lines_even_when_not_first(self):
        """The 2.02 8-K is second in the filings list — selection must not
        just take the first 8-K it sees."""
        from modules.tools import get_latest_earnings_release
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.side_effect = self._fake_get(
                submissions=self._submissions(),
                index=self._index_json(),
                exhibit=self._exhibit_html(),
            )
            result = get_latest_earnings_release('0000001234')

        assert "--- 📰 LATEST QUARTER (8-K Ex.99.1 filed 2026-06-15) --- [SEC]" in result
        assert "KEY LINES:" in result
        assert "Cash flows from operations were $2.2 billion" in result
        assert "repurchased approximately 2.5 million shares" in result
        assert "including approximately $480 million from Semrush" in result
        assert "targeting ARR growth of 10.2%" in result

    def test_returns_empty_string_when_no_202_8k_exists(self):
        from modules.tools import get_latest_earnings_release
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.side_effect = self._fake_get(
                submissions=self._submissions(second_items='7.01,9.01'),
            )
            result = get_latest_earnings_release('0000001234')
        assert result == ""

    def test_returns_empty_string_when_no_ex99_exhibit_in_index(self):
        from modules.tools import get_latest_earnings_release
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.side_effect = self._fake_get(
                submissions=self._submissions(),
                index=self._index_json(with_ex99=False),
            )
            result = get_latest_earnings_release('0000001234')
        assert result == ""

    def test_never_raises_and_returns_empty_string_on_request_failure(self):
        from modules.tools import get_latest_earnings_release
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.side_effect = self._fake_get(raise_error=True)
            result = get_latest_earnings_release('0000001234')
        assert result == ""


class TestLatestEarningsReleaseLayout:
    """Live ADBE Q3 FY2026 exhibit (filed 2026-09-10) showed three extraction
    misses: contact-info junk precedes the headline and the opening skipped the
    headline bullets; the guidance table is label/value pairs on alternating
    lines, so key-line matching captured "Total Adobe ending ARR growth" but
    not the "10.2% year over year" beneath it; and the forward-looking
    boilerplate matched the keyword net."""

    EXHIBIT = b"""<html><body>
    <p>EX-99.1</p><p>Investor Relations Contact</p><p>Doug Clark</p><p>ir@adobe.com</p>
    <p>Adobe Reports Record Revenue in Q3 Fiscal 2026</p>
    <p>\xe2\x80\xa2 Record Q3 revenue of $6.72 billion, up 12% year over year</p>
    <p>\xe2\x80\xa2 Adobe AI-first ARR grew more than 150% year over year</p>
    <p>SAN JOSE, Calif. - Sept. 10, 2026 - Adobe today reported financial results for its third quarter.</p>
    <p>Record Q3 cash flows from operations were $2.52 billion.</p>
    <p>Financial Targets</p>
    <p>The following table summarizes Adobe's fourth quarter FY2026 targets:</p>
    <p>Total revenue</p><p>$6.80 billion to $6.85 billion</p>
    <p>Total Adobe ending ARR growth</p><p>10.2% year over year</p>
    <p>Targets assume non-GAAP operating margin of ~44.0% and diluted share count of ~389 million.</p>
    <p>Adobe to Host Conference Call</p>
    <p>Adobe will webcast its earnings call today at 2:00 p.m. Pacific Time.</p>
    <p>In addition to historical information, this press release contains "forward-looking statements" and expects results to vary.</p>
    <p>Undue reliance should not be placed on the outlook set forth in this press release.</p>
    </body></html>"""

    def _run(self):
        from modules.tools import get_latest_earnings_release
        base = TestLatestEarningsRelease()
        with patch('modules.tools.requests.get') as mock_get:
            mock_get.side_effect = base._fake_get(
                submissions=base._submissions(), index=base._index_json(), exhibit=self.EXHIBIT)
            return get_latest_earnings_release('0000001234')

    def test_opening_starts_at_the_headline_and_keeps_its_bullets(self):
        out = self._run()
        head = out.split("KEY LINES:")[0]
        assert "Adobe Reports Record Revenue in Q3 Fiscal 2026" in head
        assert "Record Q3 revenue of $6.72 billion" in head
        assert "Investor Relations Contact" not in head

    def test_targets_table_is_captured_with_its_values(self):
        out = self._run()
        assert "TARGETS:" in out
        targets = out.split("TARGETS:")[1].split("KEY LINES:")[0]
        assert "$6.80 billion to $6.85 billion" in targets
        assert "10.2% year over year" in targets
        assert "diluted share count of ~389 million" in targets
        assert "Conference Call" not in targets

    def test_forward_looking_boilerplate_is_excluded(self):
        out = self._run()
        assert "forward-looking statements" not in out
        assert "Undue reliance" not in out


class TestDropEmptyQuarters:
    """yfinance returns a placeholder all-NaN column for the quarter that was
    just reported (ADBE 2026-08-31, three days after the 8-K). iloc[:4] then
    spans three real quarters and pandas' NaN-skipping sum silently reports
    a three-quarter 'TTM': net income $5.46B against a true ~$7.2B, ROIC and
    the Graham floor down by a quarter with it."""

    def _df(self):
        import pandas as pd
        cols = [pd.Timestamp('2026-08-31'), pd.Timestamp('2026-05-31'),
                pd.Timestamp('2026-02-28'), pd.Timestamp('2025-11-30'), pd.Timestamp('2025-08-31')]
        # The placeholder column is NOT all-NaN: yfinance fills EPS and share
        # counts from the release while the flow rows stay empty.
        return pd.DataFrame({cols[0]: [float('nan'), float('nan'), 4.62],
                             cols[1]: [6.618e9, 1.712e9, 4.25], cols[2]: [6.398e9, 1.889e9, 4.67],
                             cols[3]: [6.194e9, 1.856e9, 4.43], cols[4]: [5.988e9, 1.772e9, 4.05]},
                            index=['Total Revenue', 'Net Income', 'Diluted EPS'])

    def test_leading_all_nan_column_is_dropped(self):
        from modules.tools import _drop_empty_quarters
        out = _drop_empty_quarters(self._df())
        assert len(out.columns) == 4
        assert str(out.columns[0])[:10] == '2026-05-31'

    def test_ttm_over_four_real_quarters_after_drop(self):
        from modules.tools import _drop_empty_quarters
        out = _drop_empty_quarters(self._df())
        assert abs(out.loc['Net Income'].iloc[:4].sum() - 7.229e9) < 1e6

    def test_passes_non_dataframes_through(self):
        from modules.tools import _drop_empty_quarters
        m = MagicMock()
        assert _drop_empty_quarters(m) is m


class TestDashboardLedgerRendering:
    """The Munger memo ends with a ```json model_ledger fence. Python-Markdown's
    fenced_code only recognises a one-word info string, so the block fell through
    as a paragraph, and the pre-escape then double-escaped every quote."""

    VERDICT = ('## EXECUTIVE SUMMARY\n**Decision:** BUY\n**Trigger:** ≤ $268\n'
               '**Buy Zone: $181–$268**\n\n```json model_ledger\n'
               '{\n  "price": 252.23,\n  "ceiling": 267.72\n}\n```\n')

    def _content(self, tmp_path):
        from modules.tools import save_to_html
        result = save_to_html("LEDG", self.VERDICT, {"jeff_bezos": "x"}, base_dir=str(tmp_path))
        return open(result["html"], encoding="utf-8").read()

    def test_ledger_renders_as_a_code_block(self, tmp_path):
        content = self._content(tmp_path)
        assert '<pre><code class="language-json">' in content

    def test_ledger_quotes_are_escaped_once(self, tmp_path):
        content = self._content(tmp_path)
        assert "&amp;quot;" not in content
        assert "&quot;price&quot;: 252.23" in content

    def test_inline_code_quotes_are_escaped_once(self, tmp_path):
        from modules.tools import save_to_html
        verdict = self.VERDICT + '\nThe row `{"name": "exit_multiple"}` is fixed.\n'
        result = save_to_html("LEDG", verdict, {"jeff_bezos": "x"}, base_dir=str(tmp_path))
        content = open(result["html"], encoding="utf-8").read()
        assert '<code>{"name": "exit_multiple"}</code>' in content

    def test_prose_is_still_escaped(self, tmp_path):
        from modules.tools import save_to_html
        verdict = self.VERDICT + "\n<script>alert(1)</script>\n"
        result = save_to_html("LEDG", verdict, {"jeff_bezos": "x"}, base_dir=str(tmp_path))
        content = open(result["html"], encoding="utf-8").read()
        assert "<script>alert(1)</script>" not in content


class TestDashboardHeadline:
    """The page header said only 'Silicon Council: ADBE'. The price the verdict
    was written at and the buy zone belong beside the title."""

    def _content(self, tmp_path, verdict, key_metrics=None):
        from modules.tools import save_to_html
        result = save_to_html("HEAD", verdict, {"jeff_bezos": "x"}, base_dir=str(tmp_path),
                              key_metrics=key_metrics)
        return open(result["html"], encoding="utf-8").read()

    def test_header_carries_ledger_price_and_buy_zone(self, tmp_path):
        content = self._content(tmp_path, TestDashboardLedgerRendering.VERDICT)
        assert '<div class="headline">$252.23 · Buy Zone: $181 – $268</div>' in content

    def test_header_falls_back_to_key_metrics_price(self, tmp_path):
        verdict = "## EXECUTIVE SUMMARY\n**Decision:** WAIT\n**Trigger:** ≤ $1,900\n**Buy Zone: $1,500 – $1,900**\n"
        content = self._content(tmp_path, verdict, key_metrics={"price": 2100.5})
        assert '<div class="headline">$2,100.50 · Buy Zone: $1,500 – $1,900</div>' in content

    def test_header_omits_headline_when_nothing_is_known(self, tmp_path):
        content = self._content(tmp_path, "BUY at $100-120")
        assert 'class="headline"' not in content


class TestMemoHtml:
    """The memo is a standalone document, so it gets its own page on GitHub
    Pages beside the dashboard, and the dashboard's memo tab links to it."""

    MEMO = "# Acme as an investment\n*A subtitle*\n\nOpening [1; filing].\n\n## What you would own\nProse.\n"

    def test_saves_a_standalone_page(self, tmp_path):
        from modules.tools import save_memo_html
        result = save_memo_html("TEST", self.MEMO, base_dir=str(tmp_path))
        assert result["memo_html"].endswith("TEST_Memo_" + __import__("datetime").date.today().isoformat() + ".html")
        content = open(result["memo_html"], encoding="utf-8").read()
        assert "<title>Acme as an investment</title>" in content
        assert "<h1>Acme as an investment</h1>" in content
        assert 'href="https://tlempert.github.io/investor-reports/TEST.html"' in content
        assert "viewport" in content

    def test_nothing_saved_without_a_memo(self, tmp_path):
        from modules.tools import save_memo_html
        assert save_memo_html("TEST", "", base_dir=str(tmp_path)) == {}

    CITED = ("# Acme as an investment\n\nRevenue $10B [1; filing], margin 40% [2; calculation].\n\n"
             "| Unit | Revenue |\n|---|---|\n| Media | $10B [1; filing] |\n\n"
             "## Sources and scope\n\nA reading of the gated report.\n\n"
             "1. filing — 10-K segment table\n2. calculation — council arithmetic\n")

    def test_citation_tags_become_footnote_marks_that_jump_to_their_source(self, tmp_path):
        """ADBE 2026-09-17: every number in the memo page carried a literal
        `[1; filing]`, in tables too — the spec's tag, never rendered."""
        from modules.tools import save_memo_html
        content = open(save_memo_html("TEST", self.CITED, base_dir=str(tmp_path))["memo_html"],
                       encoding="utf-8").read()
        assert "[1; filing]" not in content
        assert 'Revenue $10B<sup class="cite"><a href="#src-1" title="filing">1</a></sup>,' in content
        assert '<td>$10B<sup class="cite"><a href="#src-1" title="filing">1</a></sup></td>' in content
        assert '<li id="src-1">filing — 10-K segment table</li>' in content
        assert '<li id="src-2">calculation — council arithmetic</li>' in content

    def test_dashboard_memo_tab_renders_the_same_footnote_marks(self, tmp_path):
        from modules.tools import save_to_html
        result = save_to_html("TEST", "BUY", {"jeff_bezos": "x", "memo": self.CITED}, base_dir=str(tmp_path))
        tab = open(result["html"], encoding="utf-8").read().split('id="tab-memo"', 1)[1]
        assert "[1; filing]" not in tab
        assert '<a href="#src-1" title="filing">1</a>' in tab
        assert '<li id="src-1">' in tab

    def test_expert_reports_keep_bracketed_text_as_written(self, tmp_path):
        from modules.tools import save_to_html
        result = save_to_html("TEST", "BUY", {"jeff_bezos": "Score [1; filing] stays."}, base_dir=str(tmp_path))
        assert "Score [1; filing] stays." in open(result["html"], encoding="utf-8").read()

    def test_dashboard_tab_links_to_the_standalone_page(self, tmp_path):
        from modules.tools import save_to_html
        result = save_to_html("TEST", "BUY", {"jeff_bezos": "x", "memo": self.MEMO}, base_dir=str(tmp_path))
        content = open(result["html"], encoding="utf-8").read()
        tab = content[content.index('id="tab-memo"'):]
        assert 'href="https://tlempert.github.io/investor-reports/TEST_memo.html"' in tab

    def test_deploys_beside_the_dashboard_under_its_own_name(self, tmp_path, monkeypatch):
        import subprocess
        import modules.tools as tools
        repo = tmp_path / "repo"; repo.mkdir()
        (repo / "index.html").write_text("<!-- Reports will be listed here -->\n")
        src = tmp_path / "TEST_Memo_2026-09-13.html"; src.write_text("<html>memo</html>")
        calls = []
        monkeypatch.setattr(tools, "REPORTS_REPO", str(repo))
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        result = tools.deploy_memo_to_github_pages(str(src), "test")
        assert result == {"url": "https://tlempert.github.io/investor-reports/TEST_memo.html"}
        assert (repo / "TEST_memo.html").read_text() == "<html>memo</html>"
        assert "TEST" not in (repo / "index.html").read_text()      # the index lists dashboards, not memos
        assert [c[1] for c in calls] == ["add", "commit", "push"]


# --- load_key_metrics ---
# ROG.SW 2026-09-18: Yahoo no longer resolves ROG.SW, so the dossier was rebuilt
# from RO.SW. build_initial_dossier stamps key_metrics.json with the ticker it
# was built from and writes it under that ticker's directory, so the assemble
# step found only the zeroed file the failed ROG.SW build had left behind and
# published a hero card of $0 / 0.0% / $0.0B / 0.0x.

class TestLoadKeyMetrics:
    DOSSIER = "--- 📊 FINANCIAL PHYSICS (RO.SW) ---\n| YEAR | ROIC |\n"

    def _job(self, tmp_path, dossier=DOSSIER):
        job = tmp_path / "ROG.SW"
        job.mkdir()
        if dossier:
            (job / "initial_dossier.txt").write_text(dossier, encoding="utf-8")
        return job

    def _write(self, path, **metrics):
        import json
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(metrics))

    def _load(self, job):
        from modules.tools import load_key_metrics
        return load_key_metrics(str(job), "ROG.SW")

    def test_keeps_metrics_stamped_with_the_ticker_the_dossier_was_built_from(self, tmp_path):
        job = self._job(tmp_path)
        self._write(job / "key_metrics.json", ticker="RO.SW", price=371.6, roic=0.21)
        assert self._load(job)["price"] == 371.6

    def test_keeps_metrics_stamped_with_the_job_ticker(self, tmp_path):
        job = self._job(tmp_path, dossier=None)
        self._write(job / "key_metrics.json", ticker="ROG.SW", price=371.6)
        assert self._load(job)["price"] == 371.6

    def test_discards_metrics_from_a_different_company(self, tmp_path):
        job = self._job(tmp_path)
        self._write(job / "key_metrics.json", ticker="AAPL", price=230.0)
        assert self._load(job) == {}

    def test_discards_the_zeroed_file_a_failed_build_leaves_behind(self, tmp_path):
        job = self._job(tmp_path)
        self._write(job / "key_metrics.json", ticker="ROG.SW", price=0, roic=0, fcf=0)
        assert self._load(job) == {}

    def test_falls_back_to_the_built_tickers_own_directory(self, tmp_path):
        job = self._job(tmp_path)
        self._write(job / "key_metrics.json", ticker="ROG.SW", price=0)
        self._write(tmp_path / "RO.SW" / "key_metrics.json", ticker="RO.SW", price=371.6)
        assert self._load(job)["price"] == 371.6

    def test_missing_file_yields_no_metrics(self, tmp_path):
        assert self._load(self._job(tmp_path)) == {}


class TestHeroCardCurrency:
    """The hero card printed '$' in front of a CHF 371.60 price."""

    def _content(self, tmp_path, key_metrics):
        from modules.tools import save_to_html
        verdict = "## EXECUTIVE SUMMARY\n**Decision:** WAIT\n**Buy Zone: $216 – $311**\n"
        result = save_to_html("ROG.SW", verdict, {"jeff_bezos": "x"}, base_dir=str(tmp_path),
                              key_metrics=key_metrics)
        return open(result["html"], encoding="utf-8").read()

    def test_hero_uses_the_dossier_currency_symbol(self, tmp_path):
        content = self._content(tmp_path, {"price": 371.6, "fcf": 13.07e9, "currency": "CHF"})
        assert '<div class="metric-value">Fr372</div>' in content
        assert '<div class="metric-value">Fr13.1B</div>' in content
        assert "Fr371.60" in content
        assert "$371" not in content and "$372" not in content

    def test_hero_defaults_to_dollars_without_a_currency(self, tmp_path):
        content = self._content(tmp_path, {"price": 371.6})
        assert '<div class="metric-value">$372</div>' in content


# --- balance sheet: what the council can see, and what net debt the anchors use ---
# YUMC 2026-09-25: the dossier printed no balance sheet, so Munger inferred the
# cash pile from interest income (±$8/share), and the anchors netted $2.23B of
# restaurant leases as debt against $0.49B of cash-equivalents only — ~$1.8B of
# "net debt" on a company holding ~$1.3B net of its borrowings in cash alone.

def _yumc_balance_sheet(**drop):
    import pandas as pd
    rows = {
        "Total Debt": 2.296e9, "Capital Lease Obligations": 2.230e9,
        "Cash And Cash Equivalents": 0.485e9, "Other Short Term Investments": 0.901e9,
        "Cash Cash Equivalents And Short Term Investments": 1.386e9,
        "Investmentin Financial Assets": 0.741e9,
    }
    for key in drop:
        rows.pop(key)
    return pd.DataFrame({pd.Timestamp("2026-06-30"): rows})


class TestBalanceSheetPosition:
    def test_leases_are_not_borrowings_and_short_term_investments_are_cash(self):
        from modules.tools import balance_sheet_position
        p = balance_sheet_position(_yumc_balance_sheet())
        assert p["borrowings"] == pytest.approx(0.066e9)
        assert p["leases"] == pytest.approx(2.230e9)
        assert p["cash_and_st_investments"] == pytest.approx(1.386e9)
        assert p["lt_financial_assets"] == pytest.approx(0.741e9)
        assert p["net_debt"] == pytest.approx(0.066e9 - 1.386e9)

    def test_cash_plus_short_term_investments_when_yahoo_gives_no_total(self):
        from modules.tools import balance_sheet_position
        p = balance_sheet_position(_yumc_balance_sheet(**{"Cash Cash Equivalents And Short Term Investments": 1}))
        assert p["cash_and_st_investments"] == pytest.approx(1.386e9)

    def test_no_lease_line_means_all_debt_is_borrowing(self):
        from modules.tools import balance_sheet_position
        p = balance_sheet_position(_yumc_balance_sheet(**{"Capital Lease Obligations": 1}))
        assert p["borrowings"] == pytest.approx(2.296e9)
        assert p["leases"] == 0

    def test_values_are_converted_to_the_price_currency(self):
        from modules.tools import balance_sheet_position
        assert balance_sheet_position(_yumc_balance_sheet(), fx_rate=2.0)["net_debt"] == \
            pytest.approx(2 * (0.066e9 - 1.386e9))

    def test_an_empty_or_missing_balance_sheet_gives_no_position(self):
        import pandas as pd
        from modules.tools import balance_sheet_position
        assert balance_sheet_position(pd.DataFrame()) is None
        assert balance_sheet_position(None) is None


class TestBalanceSheetBlock:
    def test_the_block_shows_net_cash_and_says_why_leases_are_apart(self):
        from modules.tools import balance_sheet_position, build_balance_sheet_block
        block = build_balance_sheet_block(balance_sheet_position(_yumc_balance_sheet()), "$", "2026-06-30")
        assert "--- 🏦 BALANCE SHEET (2026-06-30) ---" in block
        assert "NET CASH" in block and "$1.32B" in block
        assert "$2.23B" in block and "lease" in block.lower()
        assert "$0.74B" in block

    def test_a_missing_balance_sheet_is_declared_not_silent(self):
        from modules.tools import build_balance_sheet_block
        assert "BALANCE SHEET: not present in the raw dossier" in build_balance_sheet_block(None, "$")


# --- cost of equity: a sourced country premium, not a judgment that drifts ---
# YUMC 2026-09-26: the refine step wrote the China hurdle from judgment; it moved
# 10.2% → 14% across review passes and spanned ~$14 of value. The dossier also
# never printed the COUNTRY: line the refine skill told it to read.

class TestCostOfEquityBlock:
    def test_the_hurdle_is_the_us_ten_year_plus_the_country_s_total_premium(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("China", 0.042)
        assert "--- 🌍 COST OF EQUITY INPUTS ---" in block
        assert "COUNTRY: China" in block
        assert "0.91%" in block and "5.14%" in block
        assert "9.34%" in block
        assert "Damodaran" in block and "January 2026" in block

    def test_yahoo_country_names_find_their_damodaran_row(self):
        from modules.tools import build_cost_of_equity_block
        assert "0.64%" in build_cost_of_equity_block("South Korea", 0.042)

    def test_a_country_missing_from_the_table_is_declared_not_guessed(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Atlantis", 0.042)
        assert "COUNTRY: Atlantis" in block and "not in the Damodaran table" in block

    def test_no_country_and_no_yield_are_both_said_out_loud(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block(None, None)
        assert "COUNTRY: not reported" in block
        assert "US 10-year: unavailable" in block


# --- the hurdle's risk-free leg is in the currency the stock is priced in ---
# MC.PA 2026-10-04: the dossier valued LVMH in EUR but the hurdle was the US
# 10-year + Damodaran ERP (10.3%); the memo itself said the USD leg overstated
# a EUR hurdle and the record had no EUR rate to size it.

_FRED_CSV = ("observation_date,IRLTLT01DEM156N\n"
             "2026-06-01,2.96\n2026-07-01,3.07\n2026-08-01,3.18\n2026-09-01,\n")


class TestLocalTenYear:
    def test_eur_reads_the_latest_bund_yield_from_fred(self):
        from modules.tools import local_ten_year
        with patch("modules.tools.requests.get") as get:
            get.return_value = MagicMock(status_code=200, text=_FRED_CSV)
            rate, source = local_ten_year("EUR")
        assert "IRLTLT01DEM156N" in get.call_args[0][0]
        assert rate == pytest.approx(0.0318)
        assert source == "FRED IRLTLT01DEM156N, 2026-08"

    def test_each_listed_currency_reads_its_own_government_s_series(self):
        from modules.tools import local_ten_year
        for cur, series in [("CHF", "CHM"), ("GBP", "GBM"), ("JPY", "JPM"), ("CAD", "CAM"),
                            ("SEK", "SEM"), ("DKK", "DKM"), ("NOK", "NOM"), ("AUD", "AUM")]:
            with patch("modules.tools.requests.get") as get:
                get.return_value = MagicMock(status_code=200, text=_FRED_CSV)
                local_ten_year(cur)
            assert f"IRLTLT01{series}156N" in get.call_args[0][0], cur

    def test_usd_and_the_usd_pegged_hkd_use_the_us_ten_year(self):
        from modules.tools import local_ten_year
        with patch("modules.tools._us_ten_year", return_value=0.042):
            assert local_ten_year("USD") == (0.042, "^TNX")
            rate, source = local_ten_year("HKD")
        assert rate == 0.042 and "^TNX" in source and "peg" in source

    def test_an_unmapped_currency_or_a_failed_fetch_is_none_never_a_raise(self):
        from modules.tools import local_ten_year
        assert local_ten_year("PLN") is None
        assert local_ten_year(None) is None
        with patch("modules.tools.requests.get", side_effect=Exception("timeout")):
            assert local_ten_year("EUR") is None
        with patch("modules.tools.requests.get") as get:
            get.return_value = MagicMock(status_code=500, text="")
            assert local_ten_year("CHF") is None


class TestLocalCostOfEquity:
    def test_a_eur_price_gets_a_local_hurdle_built_on_the_bund(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("France", 0.042, currency="EUR",
                                           local_risk_free=(0.0318, "FRED IRLTLT01DEM156N, 2026-08"))
        assert "US 10-year: 4.20% [LIVE: ^TNX]" in block
        assert "EUR 10-year: 3.18% [LIVE: FRED IRLTLT01DEM156N, 2026-08]" in block
        assert "LOCAL (EUR) COST OF EQUITY (beta 1): 8.19%" in block   # 3.18% + 4.23% + 0.78%
        assert "valuation in EUR" in block
        assert "already carries the EUR inflation gap" in block and "a non-USD price's inflation gap" not in block

    def test_a_missing_local_rate_is_declared_and_the_us_rate_is_not_substituted(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Switzerland", 0.042, currency="CHF", local_risk_free=None)
        assert "CHF 10-year: unavailable" in block
        assert "do not substitute the US rate" in block
        assert "LOCAL (CHF) COST OF EQUITY" not in block

    def test_perpetual_growth_is_capped_at_the_local_ten_year(self):
        # NESN.SW 2026-10-05: CHF CoE 4.70% less a USD-ish 3% growth is ~59x cash.
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Switzerland", 0.0527, currency="CHF",
                                           local_risk_free=(0.0047, "FRED IRLTLT01CHM156N, 2026-08"))
        assert "PERPETUAL GROWTH CAP (CHF): g ≤ 0.47%" in block

    def test_a_usd_price_caps_growth_at_the_us_ten_year(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("United States", 0.042, currency="USD")
        assert "PERPETUAL GROWTH CAP (USD): g ≤ 4.20%" in block

    def test_no_local_rate_means_no_cap_is_invented(self):
        from modules.tools import build_cost_of_equity_block
        assert "PERPETUAL GROWTH CAP" not in build_cost_of_equity_block("Switzerland", 0.042, currency="CHF")

    def test_a_usd_price_prints_no_local_line(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("United States", 0.042, currency="USD", local_risk_free=(0.042, "^TNX"))
        assert "LOCAL (" not in block and "USD COST OF EQUITY (beta 1)" in block

    def test_the_dossier_passes_the_price_currency_and_its_local_rate(self):
        import inspect
        from modules import tools
        src = inspect.getsource(tools.build_initial_dossier)
        assert "currency=_norm(price_curr)" in src
        assert "local_risk_free=local_ten_year(_norm(price_curr))" in src


# --- a re-run must explain a moved buy zone; the prior run is on file ---

_CORPUS = """# Silicon Council — Corpus Index

| Ticker | Held | Decision | Δ vs Prior | Buy Zone | Price @ Analysis | Conv. | Council Vote | Date | Updated | Runs | Stale |
|--------|------|----------|-----------|---------|------------------|-------|-------------|------|------|------|-------|
| [MC.PA](MC.PA_Analysis_2026-10-04.md) |  | **WAIT** | ＝ | €233–€280 | €378.55 | Moderate | 0 BUY, 5 WAIT | 2026-10-04 |  | 2 |  |
| [MC](MC_Analysis_2026-01-01.md) |  | **PASS** | NEW | — | $50.00 | Low | — | 2026-01-01 |  | 1 |  |
"""


class TestPriorCouncilRun:
    def test_the_prior_verdict_zone_and_price_come_from_the_corpus_index(self, tmp_path):
        from modules.tools import prior_council_run
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(_CORPUS, encoding="utf-8")
        assert prior_council_run("MC.PA", str(index)) == \
            "PRIOR COUNCIL RUN: 2026-10-04 WAIT, buy zone €233–€280, price €378.55"

    def test_a_first_run_or_a_missing_index_prints_nothing(self, tmp_path):
        from modules.tools import prior_council_run
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(_CORPUS, encoding="utf-8")
        assert prior_council_run("NESN.SW", str(index)) == ""
        assert prior_council_run("MC.PA", str(tmp_path / "missing.md")) == ""

    def test_the_dossier_carries_the_prior_run_line(self):
        import inspect
        from modules import tools
        assert "prior_council_run(ticker)" in inspect.getsource(tools.build_initial_dossier)


# --- IFRS filers spell debt, payables, receivables and revenue differently ---

class TestIfrsAlternateConcepts:
    """FMX, 2026-10-04: FEMSA's 20-F files LongtermBorrowings,
    TradeAndOtherCurrentPayables, TradeAndOtherCurrentReceivables and
    RevenueFromContractsWithCustomers. None were mapped, so the forensic block
    showed debt, payables and receivables as zero and the experts set them
    aside as defects."""

    def _result(self):
        from modules.tools import get_xbrl_facts
        def fact(val):
            return {'units': {'USD': [{'end': '2024-12-31', 'val': val, 'form': '20-F', 'filed': '2025-04-20'}]}}
        payload = {'facts': {'ifrs-full': {
            'RevenueFromContractsWithCustomers': fact(3.75e10),
            'LongtermBorrowings': fact(6.78e9),
            'TradeAndOtherCurrentPayables': fact(4.65e9),
            'TradeAndOtherCurrentReceivables': fact(2.07e9),
        }}}
        resp = MagicMock(status_code=200)
        resp.json.return_value = payload
        with patch('modules.tools.requests.get', return_value=resp):
            return get_xbrl_facts('0001061736')['yearly']['2024-12-31']

    def test_revenue_from_contracts_with_customers_is_revenue(self):
        assert self._result()['revenue'] == 3.75e10

    def test_long_term_borrowings_are_long_term_debt(self):
        assert self._result()['long_term_debt'] == 6.78e9

    def test_current_trade_payables_are_accounts_payable(self):
        assert self._result()['accounts_payable'] == 4.65e9

    def test_current_trade_receivables_are_accounts_receivable(self):
        assert self._result()['accounts_receivable'] == 2.07e9


# --- an unsourced balance-sheet line must read as missing, not as zero -------

def _forensic_block_missing(**missing):
    from modules.tools import format_forensic_block
    row = {"sbc": 4.6e8, "revenue": 1.0e10, "accounts_receivable": 1.05e9,
           "shares_outstanding": 275_000_000, "total_debt_par": 1.229e10,
           "rd_expense": 2.36e9, "goodwill": 1.03e10, "inventory": 8.0e8,
           "accounts_payable": 9.0e8, "cost_of_goods_sold": 6.0e9}
    for key in missing:      # absent, as an unmapped concept arrives
        row.pop(key)
    return format_forensic_block({"sorted_dates": ["2025-12-31"], "source": "SEC XBRL",
                                  "yearly": {"2025-12-31": row}}, '$')


def _cells(block, header_start):
    line = next(l for l in block.splitlines() if l.startswith("| 2025"))
    if header_start == "WC":
        line = [l for l in block.splitlines() if l.startswith("| 2025")][1]
    return [c.strip() for c in line.strip("|").split("|")]


def test_missing_receivables_debt_and_goodwill_read_n_a():
    # FMX: "receivables, debt and goodwill zeros are defective" — every expert
    # had to work out that $0.00B meant 'not sourced', and several said so.
    cells = _cells(_forensic_block_missing(accounts_receivable=None, total_debt_par=None, goodwill=None), "")
    assert cells[3] == "n/a" and cells[5] == "n/a" and cells[7] == "n/a"


def test_missing_payables_read_n_a_and_so_does_dpo():
    # FMX: "accounts payable $0.00B / DPO 0 is a pipeline defect".
    cells = _cells(_forensic_block_missing(accounts_payable=None), "WC")
    assert cells[2] == "n/a" and cells[5] == "n/a"


# --- book value per share in the units the price is quoted in ----------------

class TestBookValuePerPriceUnit:
    """FMX, 2026-10-04: yfinance's bookValue (36.07 MXN) is per local share,
    the price ($115.68) is per ADS — many local shares. Converting only the
    currency printed book $1.99 and P/B 58.19x. Equity over the share count
    implied by market cap / price is in the price's own units."""

    def _stock(self, equity):
        import pandas as pd
        stock = MagicMock()
        stock.balance_sheet = pd.DataFrame({pd.Timestamp('2025-12-31'): [equity]},
                                           index=['Stockholders Equity'])
        return stock

    def test_book_per_ads_comes_from_equity_over_price_unit_shares(self):
        from modules.tools import _book_value_per_price_unit
        info = {'marketCap': 39_410_032_640, 'bookValue': 36.07}
        bvps = _book_value_per_price_unit(self._stock(244.982e9), info, 115.68, 0.0548)
        assert 39.0 < bvps < 39.8          # 244.98B MXN x 0.0548 / 340.7M ADS

    def test_none_when_equity_or_market_cap_is_missing(self):
        from modules.tools import _book_value_per_price_unit
        assert _book_value_per_price_unit(self._stock(244.982e9), {}, 115.68, 0.0548) is None
        stock = MagicMock()
        stock.balance_sheet = __import__('pandas').DataFrame()
        assert _book_value_per_price_unit(stock, {'marketCap': 1e10}, 100.0, 1.0) is None

    def test_the_carry_block_prints_the_price_unit_book_value_when_given(self):
        from modules.tools import build_carry_block
        block = build_carry_block({'bookValue': 36.07, 'returnOnEquity': 0.1}, 115.68, 0.0548,
                                  book_per_share=39.39)
        assert "P/B: 2.94x" in block and "58." not in block


# --- revenue by geography: the CRP weighted by where the revenue is ----------
# RACE 2026-10-05: Italy's 2.46-point CRP, keyed on Ferrari's headquarters, was
# the swing input — it moved the hurdle from 9.5% to 12% and the value from $278
# to $186. Ferrari sells worldwide; the memo said "no revenue-by-region table"
# was available, so the council could only bracket it. Damodaran weights the
# CRP by where the revenue is, and the filing's XBRL instance tags it.

def _xbrl(facts, unit="EUR"):
    """A small XBRL instance: facts are (concept, start, end, [(axis, member)], value)."""
    ctxs, body = [], []
    for i, (concept, start, end, dims, value) in enumerate(facts):
        members = "".join(f'<xbrldi:explicitMember dimension="{a}">{m}</xbrldi:explicitMember>' for a, m in dims)
        seg = f"<xbrli:segment>{members}</xbrli:segment>" if dims else ""
        ctxs.append(f'<xbrli:context id="c{i}"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1'
                    f'</xbrli:identifier>{seg}</xbrli:entity><xbrli:period><xbrli:startDate>{start}</xbrli:startDate>'
                    f'<xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>')
        body.append(f'<{concept} contextRef="c{i}" unitRef="u1" decimals="-3">{value}</{concept}>')
    return ('<?xml version="1.0" encoding="utf-8"?><xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
            'xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
            'xmlns:ifrs-full="https://xbrl.ifrs.org/taxonomy/2025-03-27/ifrs-full" '
            'xmlns:us-gaap="http://fasb.org/us-gaap/2025">'
            f'<xbrli:unit id="u1"><xbrli:measure>iso4217:{unit}</xbrli:measure></xbrli:unit>'
            + "".join(ctxs) + "".join(body) + "</xbrli:xbrl>").encode()


_GEO = "ifrs-full:GeographicalAreasAxis"
# Ferrari's 20-F FY2025 (EUR): the five regions sum to revenue; the country
# members (US, DE, GB, CN) sit INSIDE them and must not be double-counted.
_RACE = _xbrl([("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [], "7145768000"),
               ("ifrs-full:Revenue", "2024-01-01", "2024-12-31", [], "6677468000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "country:IT")], "527727000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "race:EMEAExcludingItalyMember")], "2996719000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "srt:AmericasMember")], "2252780000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31",
                [(_GEO, "race:MainlandChinaHongKongAndTaiwanMember")], "491285000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "race:APACExcludingChinaMember")], "877257000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "country:US")], "1981359000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "country:DE")], "576371000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "country:GB")], "617361000"),
               ("ifrs-full:Revenue", "2025-01-01", "2025-12-31", [(_GEO, "country:CN")], "311732000"),
               ("ifrs-full:Revenue", "2024-01-01", "2024-12-31", [(_GEO, "country:IT")], "462832000")])

# Nike's 10-K FY2026 (USD): geography is the NIKE Brand subsegments; Converse
# and corporate are not allocated; a lone country:US fact sits on the geo axis.
_R = "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
_SEG = [("srt:ConsolidationItemsAxis", "us-gaap:OperatingSegmentsMember"),
        ("us-gaap:StatementBusinessSegmentsAxis", "nke:NIKEBrandMember")]
_NKE = _xbrl([(_R, "2025-06-01", "2026-05-31", [], "46398000000"),
              (_R, "2025-06-01", "2026-05-31", [("srt:StatementGeographicalAxis", "country:US")], "20358000000"),
              (_R, "2025-06-01", "2026-05-31", _SEG + [("us-gaap:SubsegmentsAxis", "nke:NorthAmericaSegmentMember")],
               "20511000000"),
              (_R, "2025-06-01", "2026-05-31",
               _SEG + [("us-gaap:SubsegmentsAxis", "nke:EuropeMiddleEastAndAfricaSegmentMember")], "12572000000"),
              (_R, "2025-06-01", "2026-05-31", _SEG + [("us-gaap:SubsegmentsAxis", "nke:GreaterChinaSegmentMember")],
               "5847000000"),
              (_R, "2025-06-01", "2026-05-31",
               _SEG + [("us-gaap:SubsegmentsAxis", "nke:AsiaPacificAndLatinAmericaSegmentMember")], "6243000000"),
              (_R, "2025-06-01", "2026-05-31", [("srt:ProductOrServiceAxis", "nke:FootwearMember")], "30538000000"),
              (_R, "2025-06-01", "2026-05-31", [("srt:ProductOrServiceAxis", "nke:ApparelMember")], "15860000000")],
             unit="USD")

# McDonald's 10-K FY2025: geography is the segment axis itself.
_MCD_SEG = "us-gaap:StatementBusinessSegmentsAxis"
_MCD = _xbrl([("us-gaap:Revenues", "2025-01-01", "2025-12-31", [], "26885000000"),
              ("us-gaap:Revenues", "2025-01-01", "2025-12-31", [(_MCD_SEG, "mcd:USMarketMember")], "10825000000"),
              ("us-gaap:Revenues", "2025-01-01", "2025-12-31",
               [(_MCD_SEG, "mcd:InternationalOperatedMarketsMember")], "13633000000"),
              ("us-gaap:Revenues", "2025-01-01", "2025-12-31",
               [(_MCD_SEG, "mcd:InternationalDevelopmentalLicensedMarketsandCorporateMember")], "2427000000")],
             unit="USD")


class TestParseRevenueGeography:
    def test_a_20f_picks_the_regions_that_sum_to_revenue_not_the_nested_countries(self):
        from modules.tools import parse_revenue_geography
        geo = parse_revenue_geography(_RACE)
        assert geo["period_end"] == "2025-12-31" and geo["currency"] == "EUR"
        assert geo["total"] == 7145768000
        assert [label for label, _ in geo["rows"]] == ["EMEA excluding Italy", "Americas", "APAC excluding China",
                                                       "Italy", "Mainland China Hong Kong and Taiwan"]
        assert geo["unallocated"] == 0

    def test_a_10k_reads_geographic_subsegments_and_states_the_unallocated_rest(self):
        from modules.tools import parse_revenue_geography
        geo = parse_revenue_geography(_NKE)
        assert geo["period_end"] == "2026-05-31" and geo["currency"] == "USD"
        assert dict(geo["rows"]) == {"North America": 20511000000, "Europe Middle East and Africa": 12572000000,
                                     "Asia Pacific and Latin America": 6243000000, "Greater China": 5847000000}
        assert geo["unallocated"] == 46398000000 - 45173000000

    def test_geographic_segments_count_as_geography(self):
        from modules.tools import parse_revenue_geography
        geo = parse_revenue_geography(_MCD)
        assert dict(geo["rows"])["US Market"] == 10825000000
        assert len(geo["rows"]) == 3 and geo["unallocated"] == 0

    def test_no_geographic_split_or_a_broken_document_is_none_never_a_raise(self):
        from modules.tools import parse_revenue_geography
        product_only = _xbrl([(_R, "2025-01-01", "2025-12-31", [], "100"),
                              (_R, "2025-01-01", "2025-12-31", [("srt:ProductOrServiceAxis", "x:AMember")], "60"),
                              (_R, "2025-01-01", "2025-12-31", [("srt:ProductOrServiceAxis", "x:BMember")], "40")])
        assert parse_revenue_geography(product_only) is None
        assert parse_revenue_geography(b"<html>not xbrl") is None
        assert parse_revenue_geography(b"") is None


class TestGetRevenueGeography:
    def _responses(self, instance):
        def get(url, **kwargs):
            if "submissions" in url:
                return MagicMock(status_code=200, json=lambda: {"filings": {"recent": {
                    "form": ["6-K", "20-F"], "accessionNumber": ["0001-26-000001", "0001648416-26-000024"],
                    "primaryDocument": ["x.htm", "race-20251231.htm"]}}})
            if url.endswith("index.json"):
                return MagicMock(status_code=200, json=lambda: {"directory": {"item": [
                    {"name": "race-20251231.htm"}, {"name": "race-20251231_cal.xml"},
                    {"name": "race-20251231_htm.xml"}, {"name": "FilingSummary.xml"}]}})
            assert url.endswith("race-20251231_htm.xml")
            return MagicMock(status_code=200, content=instance)
        return get

    def test_it_reads_the_latest_annual_filing_s_xbrl_instance_and_names_it(self):
        from modules.tools import get_revenue_geography
        with patch("modules.tools.requests.get", side_effect=self._responses(_RACE)) as get:
            geo = get_revenue_geography("0001648416")
        assert geo["form"] == "20-F" and geo["accession"] == "0001648416-26-000024"
        assert len(geo["rows"]) == 5
        assert all(c.kwargs.get("timeout") for c in get.call_args_list)

    def test_a_network_failure_is_none_never_a_raise(self):
        from modules.tools import get_revenue_geography
        with patch("modules.tools.requests.get", side_effect=Exception("timeout")):
            assert get_revenue_geography("0001648416") is None
        assert get_revenue_geography(None) is None


class TestRevenueGeographyBlock:
    def test_the_block_prints_each_region_s_amount_and_share_sourced_and_dated(self):
        from modules.tools import parse_revenue_geography, build_revenue_geography_block
        geo = dict(parse_revenue_geography(_RACE), form="20-F", accession="0001648416-26-000024")
        block = build_revenue_geography_block(geo, sec_filer=True)
        assert "--- 🗺️ REVENUE BY GEOGRAPHY ---" in block
        assert "20-F" in block and "2025-12-31" in block and "0001648416-26-000024" in block
        assert "Italy" in block and "EUR 528m" in block and "7.4%" in block
        assert "EUR 7,146m" in block

    def test_unallocated_revenue_is_a_row_of_its_own(self):
        from modules.tools import parse_revenue_geography, build_revenue_geography_block
        block = build_revenue_geography_block(dict(parse_revenue_geography(_NKE), form="10-K", accession="a"), True)
        assert "Not allocated to a region in the filing" in block and "USD 1,225m" in block

    def test_a_non_sec_filer_is_told_plainly_and_nothing_is_guessed(self):
        from modules.tools import build_revenue_geography_block
        block = build_revenue_geography_block(None, sec_filer=False)
        assert "not available from filings — revenue geography unsourced" in block
        assert "%" not in block

    def test_an_sec_filer_without_a_geographic_split_says_so(self):
        from modules.tools import build_revenue_geography_block
        block = build_revenue_geography_block(None, sec_filer=True)
        assert "revenue geography unsourced" in block and "XBRL" in block


class TestRevenueWeightedCrp:
    def _race(self):
        from modules.tools import parse_revenue_geography
        return dict(parse_revenue_geography(_RACE), form="20-F")

    def test_ferrari_s_crp_is_weighted_by_where_it_sells(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Italy", 0.042, currency="EUR", local_risk_free=(0.0318, "FRED"),
                                           geography=self._race())
        assert "Country risk premium: 2.46%" in block          # the HQ line is kept
        line = next(l for l in block.splitlines() if "revenue-weighted:" in l)
        # IT 2.46×7.4% + Europe-ex-Italy 0.52×41.9% + US 0.23×31.5% + CN/HK/TW 0.82×6.9% + APAC 0.88×12.3%
        assert "Country risk premium, revenue-weighted: 0.64%" in line
        assert "Italy 2.46% × 7%" in line and "[DATA: 20-F FY ended 2025-12-31 + Damodaran" in line
        assert "LOCAL (EUR) COST OF EQUITY, revenue-weighted (beta 1): 8.05%" in block   # 3.18+4.23+0.64

    def test_each_region_s_proxy_is_printed_for_audit(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Italy", 0.042, geography=self._race())
        assert "Americas → United States" in block
        assert "EMEA excluding Italy → Europe excluding Italy — average of France, Germany" in block
        assert "Mainland China Hong Kong and Taiwan → Greater China — average of China, Hong Kong, Taiwan" in block
        assert "USD COST OF EQUITY, revenue-weighted (beta 1): 9.07%" in block      # 4.20+4.23+0.64

    def test_an_unmapped_region_is_named_and_charged_the_hq_premium(self):
        from modules.tools import parse_revenue_geography, build_cost_of_equity_block
        block = build_cost_of_equity_block("United States", 0.042, currency="USD",
                                           geography=dict(parse_revenue_geography(_MCD), form="10-K"))
        assert "International Operated Markets → UNMAPPED, charged the HQ premium (United States 0.23%)" in block
        assert "US Market → United States" in block

    def test_unallocated_revenue_is_charged_the_hq_premium(self):
        from modules.tools import parse_revenue_geography, build_cost_of_equity_block
        block = build_cost_of_equity_block("United States", 0.042, currency="USD",
                                           geography=dict(parse_revenue_geography(_NKE), form="10-K"))
        assert "Not allocated to a region in the filing → UNMAPPED, charged the HQ premium" in block

    def test_without_geography_the_council_is_told_to_bracket_the_crp(self):
        from modules.tools import build_cost_of_equity_block
        block = build_cost_of_equity_block("Italy", 0.042, geography=None)
        assert "revenue-weighted:" not in block
        assert "bracket the CRP between 0% and the HQ premium (2.46%)" in block
        assert "state which end" in block

    def test_the_dossier_prints_the_geography_and_passes_it_to_the_hurdle(self):
        import inspect
        from modules import tools
        src = inspect.getsource(tools.build_initial_dossier)
        assert "build_revenue_geography_block(" in src and "geography=" in src


# --- pricing-power evidence: margin history, price/mix, order book ----------
# RMS.PA and RACE, 2026-10-06: Munger's franchise-premium tests 2-4 came back
# UNPROVEN for want of data, not for weak economics. Hermès had two sourced
# years of operating margin; Ferrari's order book was [MEDIA] only; neither
# dossier carried a price-versus-volume split. These tests pin the block that
# puts the filed figures and the companies' own sentences in front of him.

def _fact(end, val, form="20-F", filed="2026-02-19", start=None):
    """One annual companyfacts entry; a calendar year unless `start` is given."""
    return {"start": start or f"{end[:4]}-01-01", "end": end, "val": val, "form": form, "filed": filed}


# Ferrari-like IFRS facts (EUR): no GrossProfit tag, so gross is revenue less
# cost of sales. 2021's operating profit is missing on purpose.
_RACE_FACTS = {"facts": {"ifrs-full": {
    "Revenue": {"units": {"EUR": [
        _fact("2021-12-31", 4271e6, filed="2022-02-22"), _fact("2022-12-31", 5095e6, filed="2023-02-23"),
        _fact("2023-12-31", 5970e6, filed="2024-02-21"), _fact("2024-12-31", 6677e6, filed="2025-02-20"),
        _fact("2025-12-31", 7146e6),
        # a quarter carried in an annual filing is not a fiscal year
        {"start": "2025-10-01", "end": "2025-12-31", "val": 1800e6, "form": "20-F", "filed": "2026-02-19"},
    ]}},
    "CostOfSales": {"units": {"EUR": [
        _fact("2021-12-31", 2034e6, filed="2022-02-22"), _fact("2022-12-31", 2566e6, filed="2023-02-23"),
        _fact("2023-12-31", 2867e6, filed="2024-02-21"), _fact("2024-12-31", 3243e6, filed="2025-02-20"),
        _fact("2025-12-31", 3394e6),
    ]}},
    "ProfitLossFromOperatingActivities": {"units": {"EUR": [
        _fact("2022-12-31", 1227e6, filed="2023-02-23"), _fact("2023-12-31", 1617e6, filed="2024-02-21"),
        # restated in the next year's filing: the latest filed value wins
        _fact("2024-12-31", 1880e6, filed="2025-02-20"), _fact("2024-12-31", 1888e6, filed="2026-02-19"),
        _fact("2025-12-31", 2110e6),
    ]}},
}}}

# Nike-like US GAAP facts (USD, May year end): GrossProfit is filed, but there
# is no OperatingIncomeLoss line on Nike's income statement.
_NKE_FACTS = {"facts": {"us-gaap": {
    "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
        _fact("2024-05-31", 51362e6, form="10-K", filed="2024-07-25", start="2023-06-01"),
        _fact("2025-05-31", 46309e6, form="10-K", filed="2025-07-24", start="2024-06-01"),
        _fact("2026-05-31", 46100e6, form="10-K", filed="2026-07-23", start="2025-06-01"),
    ]}},
    "GrossProfit": {"units": {"USD": [
        _fact("2024-05-31", 22887e6, form="10-K", filed="2024-07-25", start="2023-06-01"),
        _fact("2025-05-31", 19790e6, form="10-K", filed="2025-07-24", start="2024-06-01"),
        _fact("2026-05-31", 19400e6, form="10-K", filed="2026-07-23", start="2025-06-01"),
    ]}},
}}}


class TestMarginHistory:
    def test_ifrs_margins_come_from_filed_revenue_cost_of_sales_and_operating_profit(self):
        """RACE 2026-10-06: Test 2 needs 3+ years of gross AND operating margin."""
        from modules.tools import margin_history
        hist = margin_history(_RACE_FACTS)
        assert hist["source"] == "SEC XBRL" and hist["currency"] == "EUR" and hist["form"] == "20-F"
        ends = [r["end"] for r in hist["rows"]]
        assert ends == ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31", "2021-12-31"]
        latest = hist["rows"][0]
        assert latest["revenue"] == 7146e6  # the fiscal year, not the quarter
        assert latest["gross_profit"] == 7146e6 - 3394e6 and latest["gross_derived"] is True
        assert hist["rows"][1]["operating_income"] == 1888e6  # restated value

    def test_a_missing_component_is_none_never_zero(self):
        from modules.tools import margin_history
        y2021 = margin_history(_RACE_FACTS)["rows"][-1]
        assert y2021["operating_income"] is None

    def test_a_filed_gross_profit_is_used_as_filed(self):
        from modules.tools import margin_history
        hist = margin_history(_NKE_FACTS)
        assert hist["form"] == "10-K" and hist["currency"] == "USD"
        assert hist["rows"][0]["gross_profit"] == 19400e6 and hist["rows"][0]["gross_derived"] is False
        assert all(r["operating_income"] is None for r in hist["rows"])

    def test_no_income_statement_facts_is_none(self):
        from modules.tools import margin_history
        assert margin_history({"facts": {"us-gaap": {}}}) is None
        assert margin_history({}) is None

    def test_get_xbrl_facts_carries_the_margin_history_from_the_same_fetch(self):
        from modules.tools import get_xbrl_facts
        resp = MagicMock(status_code=200, json=lambda: _NKE_FACTS)
        with patch("modules.tools.requests.get", return_value=resp):
            data = get_xbrl_facts("0000320187")
        assert data["margin_history"]["rows"][0]["end"] == "2026-05-31"

    def test_yfinance_fallback_is_tagged_as_yfinance(self):
        """RMS.PA and MC.PA do not file with the SEC."""
        import pandas as pd
        from modules.tools import yf_margin_history
        cols = [pd.Timestamp("2025-12-31"), pd.Timestamp("2024-12-31"), pd.Timestamp("2023-12-31")]
        nan = float("nan")
        cols.append(pd.Timestamp("2021-12-31"))  # yfinance pads an empty year: dropped, not printed as n/a
        fin = pd.DataFrame({cols[0]: [15.2e9, 10.9e9, 6.1e9], cols[1]: [15.2e9, 10.8e9, 6.2e9],
                            cols[2]: [13.4e9, 9.6e9, nan], cols[3]: [nan, nan, nan]},
                           index=["Total Revenue", "Gross Profit", "Operating Income"])
        stock = MagicMock(financials=fin)
        hist = yf_margin_history(stock, "EUR")
        assert hist["source"] == "yfinance" and hist["currency"] == "EUR"
        assert hist["rows"][0]["end"] == "2025-12-31" and hist["rows"][0]["gross_profit"] == 10.9e9
        assert hist["rows"][2]["operating_income"] is None
        assert [r["end"] for r in hist["rows"]] == ["2025-12-31", "2024-12-31", "2023-12-31"]

    def test_yfinance_without_financials_is_none(self):
        from modules.tools import yf_margin_history

        class _NoFinancials:
            @property
            def financials(self):
                raise Exception("rate limited")
        assert yf_margin_history(_NoFinancials(), "EUR") is None


# A 20-F-like document: Item 3 risk factors (excluded), Item 4 business
# (order-book wording), Item 5 operating review (price/mix and shipments).
_TWENTY_F = """<html><body>
<div><span>Item 3. Key Information</span></div>
<div><span>Our controlled volume strategy may limit potential profits, and if volumes increase by 10 percent our brand exclusivity may be eroded.</span></div>
<div><span>Item 4. Information on the Company</span></div>
<div><span>We determine allocations by geography and dealers based on the current order book of dealers and the average waiting time of the end client.</span></div>
<div><span>Item 5. Operating and Financial Review and Prospects</span></div>
<div><span>Net revenues generated from cars and spare parts for 2025 were </span><span>€6,005 million</span><span>, an increase of 4.8 percent. The increase was primarily attributable to a richer product and country mix, as well as a higher contribution from personalization.</span></div>
<div><span>–€77 million from higher inventories, driven by new models and an enriched product mix;</span></div>
<div><span>Total shipments in 2025 were 13,640 cars, a decrease of 112 units, or 0.8 percent, compared to 13,752 cars in 2024.</span></div>
<div><span>The share price of our common shares may be volatile and fell 12 percent in 2025.</span></div>
<div><span>This document contains forward-looking statements about volumes and pricing in 2026.</span></div>
<div><span>Corporate Governance</span></div>
<div><span>The Board oversees resource allocation, and employees receive up to 15 percent of the value of the first allocation.</span></div>
</body></html>""".encode()

# A 10-K-like document: Item 1A excluded, Item 7 MD&A in scope.
_TEN_K = """<html><body>
<p>ITEM 1A. RISK FACTORS</p>
<p>Price increases of 5% could reduce demand for our products.</p>
<p>ITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS OF FINANCIAL CONDITION AND RESULTS OF OPERATIONS</p>
<p>RESULTS OF OPERATIONS</p>
<p>NIKE Brand footwear revenues decreased 9% due to a 7% decrease in unit sales, while lower average selling price per pair contributed approximately 2 percentage points of the decrease.</p>
<p>•Gross margin decreased 120 basis points, primarily due to higher discounts and lower full-price ASP.</p>
<p>Our reporting units were tested for goodwill impairment.</p>
</body></html>""".encode()

_RELEASE = b"""<html><body>
<p>FERRARI N.V. FY 2025 RESULTS</p>
<p>Demand for Ferrari remains very solid and is managed with discipline in every market reflecting our exclusivity model: our order book extends towards the end of 2027.</p>
<p>Net revenues were Euro 7,146 million, up 7.0%, thanks to a richer product mix and higher personalizations.</p>
</body></html>"""


class TestExtractPricingStatements:
    def test_20f_sentences_are_verbatim_with_their_item(self):
        """RACE 2026-10-06: Test 4(b) had no price-versus-volume split."""
        from modules.tools import extract_pricing_statements
        found = extract_pricing_statements(_TWENTY_F, "20-F FY2025", by_item=True)
        texts = [s["text"] for s in found]
        assert ("Total shipments in 2025 were 13,640 cars, a decrease of 112 units, or 0.8 percent, "
                "compared to 13,752 cars in 2024.") in texts
        assert ("The increase was primarily attributable to a richer product and country mix, as well as "
                "a higher contribution from personalization.") in texts
        shipments = next(s for s in found if s["text"].startswith("Total shipments"))
        assert shipments["tag"] == "[SEC: 20-F FY2025, Item 5]" and shipments["numeric"]

    def test_order_book_wording_is_caught_outside_the_md_and_a(self):
        from modules.tools import extract_pricing_statements
        found = extract_pricing_statements(_TWENTY_F, "20-F FY2025", by_item=True)
        book = [s for s in found if s["order_book"]]
        assert len(book) == 1 and book[0]["tag"] == "[SEC: 20-F FY2025, Item 4]"

    def test_risk_factors_share_prices_and_forward_looking_boilerplate_are_not_evidence(self):
        from modules.tools import extract_pricing_statements
        texts = " ".join(s["text"] for s in extract_pricing_statements(_TWENTY_F, "20-F FY2025", by_item=True))
        assert "may limit potential profits" not in texts
        assert "share price" not in texts
        assert "forward-looking" not in texts
        assert "resource allocation" not in texts  # allocation of capital or shares is not supply rationing
        assert "inventories" not in texts  # a working-capital line, not pricing

    def test_10k_md_and_a_unit_and_asp_sentences_are_kept(self):
        from modules.tools import extract_pricing_statements
        found = extract_pricing_statements(_TEN_K, "10-K FY2026", by_item=True)
        texts = [s["text"] for s in found]
        assert any("7% decrease in unit sales" in t for t in texts)
        assert "Gross margin decreased 120 basis points, primarily due to higher discounts and lower full-price ASP." in texts
        assert not any("Price increases of 5%" in t for t in texts)
        assert not any("reporting units" in t for t in texts)
        assert all(s["tag"] == "[SEC: 10-K FY2026, Item 7]" for s in found)  # a sub-heading keeps the Item

    def test_an_earnings_release_is_tagged_by_form_and_date(self):
        from modules.tools import extract_pricing_statements
        found = extract_pricing_statements(_RELEASE, "6-K 2026-02-10 press release")
        book = next(s for s in found if s["order_book"])
        assert book["text"].endswith("our order book extends towards the end of 2027.")
        assert book["tag"] == "[SEC: 6-K 2026-02-10 press release]"

    def test_unparseable_input_is_empty(self):
        from modules.tools import extract_pricing_statements
        assert extract_pricing_statements(b"", "10-K FY2026", by_item=True) == []


class TestSelectPricingStatements:
    def _s(self, text, numeric=True, order_book=False):
        return {"text": text, "tag": "[SEC: x]", "numeric": numeric, "order_book": order_book}

    def test_capped_at_twelve_with_order_books_then_numbers_first(self):
        from modules.tools import select_pricing_statements
        annual = [self._s(f"Mix sentence {i}.", numeric=False) for i in range(5)] + \
                 [self._s(f"Shipments rose {i}%.") for i in range(10)]
        latest = [self._s("Our order book extends into 2027.", order_book=True)]
        picked = select_pricing_statements(annual, latest, [])
        assert len(picked) == 12
        assert picked[0]["order_book"]
        assert all(s["numeric"] for s in picked[:7])

    def test_a_sourced_price_volume_figure_outranks_an_undated_waiting_list_remark(self):
        """RACE live: qualitative waiting-list sentences crowded out the 20-F's shipments and mix."""
        from modules.tools import select_pricing_statements
        annual = [self._s("We actively manage our waiting lists.", numeric=False, order_book=True)] * 1 + \
                 [self._s(f"We monitor waiting list {i}.", numeric=False, order_book=True) for i in range(12)] + \
                 [self._s("Total shipments were 13,640 cars, down 0.8 percent.")]
        picked = select_pricing_statements(annual, [], [])
        assert picked[0]["text"] == "Total shipments were 13,640 cars, down 0.8 percent."

    def test_older_releases_contribute_order_book_sentences_only_without_repeats(self):
        from modules.tools import select_pricing_statements
        older = [[self._s("Price/mix added 6%."), self._s("Order book covers 2027.", order_book=True)],
                 [self._s("Order book covers 2027.", order_book=True)]]
        picked = select_pricing_statements([], [], older)
        assert [s["text"] for s in picked] == ["Order book covers 2027."]


def _submissions(forms, dates, accessions, docs, items=None, reports=None):
    return {"filings": {"recent": {
        "form": forms, "filingDate": dates, "accessionNumber": accessions, "primaryDocument": docs,
        "items": items or [""] * len(forms), "reportDate": reports or [""] * len(forms)}}}


class TestGetPricingStatements:
    def _ferrari(self, fail_annual=False):
        subs = _submissions(
            ["6-K", "6-K", "20-F", "6-K"], ["2026-10-05", "2026-02-19", "2026-02-19", "2026-02-10"],
            ["0001648416-26-000126", "0001648416-26-000025", "0001648416-26-000024", "0001648416-26-000018"],
            ["fnvbb051026prcov.htm", "fnv19226prarcov.htm", "race-20251231.htm", "coverfnvfy2025resultspress.htm"],
            reports=["", "", "2025-12-31", ""])

        def get(url, **kwargs):
            assert kwargs.get("timeout") and kwargs.get("headers")
            if "submissions" in url:
                return MagicMock(status_code=200, json=lambda: subs)
            if url.endswith("race-20251231.htm"):
                if fail_annual:
                    raise Exception("timeout")
                return MagicMock(status_code=200, content=_TWENTY_F)
            if url.endswith("000164841626000018/index.json"):
                return MagicMock(status_code=200, json=lambda: {"directory": {"item": [
                    {"name": "coverfnvfy2025resultspress.htm", "size": "14063"},
                    {"name": "fnvfy2025results.htm", "size": "337103"}]}})
            if url.endswith("fnvfy2025results.htm"):
                return MagicMock(status_code=200, content=_RELEASE)
            raise AssertionError(f"unexpected fetch {url}")
        return get

    def test_ferrari_reads_its_20f_and_its_results_6k(self):
        """RACE 2026-10-06: the order book was [MEDIA] only; the filings had it."""
        from modules.tools import get_pricing_statements
        with patch("modules.tools.requests.get", side_effect=self._ferrari()):
            ev = get_pricing_statements("0001648416")
        tags = {s["tag"] for s in ev["statements"]}
        assert "[SEC: 20-F FY2025, Item 5]" in tags
        assert "[SEC: 6-K 2026-02-10 press release]" in tags
        assert any("towards the end of 2027" in s["text"] for s in ev["statements"])
        assert ev["searched"] == ["20-F FY2025", "6-K 2026-02-10 press release"]

    def test_a_failed_document_is_skipped_never_raised(self):
        from modules.tools import get_pricing_statements
        with patch("modules.tools.requests.get", side_effect=self._ferrari(fail_annual=True)):
            ev = get_pricing_statements("0001648416")
        assert ev["searched"] == ["6-K 2026-02-10 press release"]

    def test_a_10k_filer_reads_its_8k_exhibit_99_1(self):
        subs = _submissions(["8-K", "10-K"], ["2026-09-30", "2026-07-23"],
                            ["0000320187-26-000050", "0000320187-26-000040"], ["nke-8k.htm", "nke-20260531.htm"],
                            items=["2.02,9.01", ""], reports=["2026-09-30", "2026-05-31"])

        def get(url, **kwargs):
            if "submissions" in url:
                return MagicMock(status_code=200, json=lambda: subs)
            if url.endswith("nke-20260531.htm"):
                return MagicMock(status_code=200, content=_TEN_K)
            if url.endswith("index.json"):
                return MagicMock(status_code=200, json=lambda: {"directory": {"item": [
                    {"name": "nke-8k.htm", "size": "9000"}, {"name": "q1fy27pr-ex991.htm", "size": "90000"}]}})
            if url.endswith("q1fy27pr-ex991.htm"):
                return MagicMock(status_code=200, content=_RELEASE)
            raise AssertionError(url)
        from modules.tools import get_pricing_statements
        with patch("modules.tools.requests.get", side_effect=get):
            ev = get_pricing_statements("0000320187")
        assert ev["searched"] == ["10-K FY2026", "8-K 2026-09-30 Ex.99.1"]
        assert any(s["tag"] == "[SEC: 8-K 2026-09-30 Ex.99.1]" for s in ev["statements"])

    def test_no_cik_or_no_network_is_none(self):
        from modules.tools import get_pricing_statements
        assert get_pricing_statements(None) is None
        with patch("modules.tools.requests.get", side_effect=Exception("down")):
            assert get_pricing_statements("0001648416") is None


class TestPricingPowerBlock:
    def test_the_block_prints_margins_by_year_tagged_and_na_for_gaps(self):
        """RMS.PA 2026-10-06: two sourced years of operating margin failed Test 2."""
        from modules.tools import margin_history, build_pricing_power_block
        block = build_pricing_power_block(margin_history(_RACE_FACTS), None, sec_filer=True)
        assert "--- 🏷️ PRICING POWER EVIDENCE ---" in block
        assert "| 2025-12-31 | EUR 7,146m | 52.5% | 29.5% |" in block
        assert "| 2021-12-31 | EUR 4,271m | 52.4% | n/a |" in block
        assert "[SEC XBRL 20-F]" in block and "[CALC]" in block
        assert "0.0%" not in block

    def test_statements_are_quoted_with_their_tags(self):
        from modules.tools import build_pricing_power_block
        ev = {"statements": [{"text": "Our order book extends towards the end of 2027.",
                              "tag": "[SEC: 6-K 2026-02-10 press release]", "numeric": True, "order_book": True}],
              "searched": ["20-F FY2025", "6-K 2026-02-10 press release"]}
        block = build_pricing_power_block(None, ev, sec_filer=True)
        assert '- "Our order book extends towards the end of 2027." [SEC: 6-K 2026-02-10 press release]' in block

    def test_nothing_found_names_the_documents_searched(self):
        from modules.tools import build_pricing_power_block
        block = build_pricing_power_block(None, {"statements": [], "searched": ["10-K FY2026", "8-K 2026-09-30 Ex.99.1"]},
                                          sec_filer=True)
        assert "no price/mix or order-book statement found in 10-K FY2026; 8-K 2026-09-30 Ex.99.1" in block

    def test_a_non_sec_filer_gets_yfinance_margins_and_no_statements(self):
        from modules.tools import build_pricing_power_block
        hist = {"source": "yfinance", "currency": "EUR", "form": None,
                "rows": [{"end": "2025-12-31", "revenue": 15.2e9, "gross_profit": 10.9e9,
                          "gross_derived": False, "operating_income": 6.1e9}]}
        block = build_pricing_power_block(hist, None, sec_filer=False)
        assert "[yfinance]" in block and "not from filings" in block
        assert "Price/mix, volume and order-book statements: not available from filings" in block

    def test_no_margins_at_all_says_so(self):
        from modules.tools import build_pricing_power_block
        block = build_pricing_power_block(None, None, sec_filer=True)
        assert "Margin history: not available" in block

    def test_the_dossier_prints_the_block(self):
        import inspect
        from modules import tools
        src = inspect.getsource(tools.build_initial_dossier)
        assert "build_pricing_power_block(" in src and "get_pricing_statements" in src


class TestRevenueRowAfterYahooDroppedTotalRevenue:
    """From 2026-12-08 Yahoo files revenue under 'Operating Revenue' only; every
    'Total Revenue' read returned nothing and the dossier printed REVENUE TREND
    N/A, 0.0% margins and no stress test, with no warning."""

    def _frame(self, label, values=(33.63e9, 29.27e9, 25.67e9)):
        import pandas as pd
        cols = [pd.Timestamp("2025-12-31"), pd.Timestamp("2024-12-31"), pd.Timestamp("2023-12-31")]
        return pd.DataFrame({c: [v] for c, v in zip(cols, values)}, index=[label])

    def test_revenue_label_prefers_total_revenue(self):
        import pandas as pd
        from modules.tools import _revenue_label
        df = pd.concat([self._frame("Total Revenue"), self._frame("Operating Revenue", (1, 2, 3))])
        assert _revenue_label(df) == "Total Revenue"

    def test_revenue_label_falls_back_to_operating_revenue(self):
        from modules.tools import _revenue_label
        assert _revenue_label(self._frame("Operating Revenue")) == "Operating Revenue"

    def test_revenue_label_is_none_when_neither_row_exists(self):
        from modules.tools import _revenue_label
        assert _revenue_label(self._frame("Net Income")) is None
        assert _revenue_label(MagicMock()) is None

    def test_forensic_fallback_reads_operating_revenue(self):
        import pandas as pd
        from modules.tools import extract_yf_forensic
        stock = MagicMock()
        stock.financials = self._frame("Operating Revenue")
        stock.balance_sheet = pd.DataFrame({c: [1.0] for c in stock.financials.columns}, index=["Goodwill"])
        stock.cashflow = pd.DataFrame({c: [1.0] for c in stock.financials.columns},
                                      index=["Stock Based Compensation"])
        assert extract_yf_forensic(stock, {})['latest']['revenue'] == 33.63e9

    def test_margin_history_reads_operating_revenue(self):
        from modules.tools import yf_margin_history
        stock = MagicMock()
        stock.financials = self._frame("Operating Revenue")
        hist = yf_margin_history(stock, "PLN")
        assert hist["rows"][0]["revenue"] == 33.63e9

    def test_cash_conversion_reads_operating_revenue(self):
        import pandas as pd
        from modules.tools import build_cash_conversion
        q_income = self._frame("Operating Revenue", (5.87e9, 5.60e9, 5.41e9))
        q_cashflow = pd.DataFrame({c: {'Operating Cash Flow': 2e9, 'Capital Expenditure': -0.1e9}
                                   for c in q_income.columns})
        assert "$5.87B" in build_cash_conversion(q_cashflow, q_income)

    def test_empty_quarter_is_judged_by_operating_revenue(self):
        import pandas as pd
        from modules.tools import _drop_empty_quarters
        cols = [pd.Timestamp("2026-09-30"), pd.Timestamp("2026-06-30")]
        df = pd.DataFrame({cols[0]: [float('nan'), 0.5], cols[1]: [5e9, 0.4]},
                          index=["Operating Revenue", "Basic EPS"])
        assert list(_drop_empty_quarters(df).columns) == [cols[1]]

    def test_financial_physics_margin_reads_operating_revenue(self):
        import pandas as pd
        from modules.tools import get_advanced_valuations
        cols = [pd.Timestamp("2025-12-31"), pd.Timestamp("2024-12-31")]
        stock = MagicMock()
        stock.financials = pd.DataFrame({c: [10e9, 1e9, 1.2e9] for c in cols},
                                        index=["Operating Revenue", "Net Income", "EBIT"])
        stock.balance_sheet = pd.DataFrame({c: [5e9, 1e9, 1e9] for c in cols},
                                           index=["Stockholders Equity", "Total Debt", "Cash And Cash Equivalents"])
        stock.cashflow = pd.DataFrame({c: [1.5e9, -0.3e9] for c in cols},
                                      index=["Operating Cash Flow", "Capital Expenditure"])
        stock.quarterly_financials = pd.DataFrame()
        stock.quarterly_cashflow = pd.DataFrame()
        info = {"currency": "USD", "currentPrice": 10.0, "marketCap": 10e9, "sharesOutstanding": 1e9}
        report = get_advanced_valuations("TEST", info, stock)
        row = [l for l in report.split("\n") if l.strip().startswith("| 2025")][0]
        assert "10.0%" in row


class TestDossierRevenueAfterYahooDroppedTotalRevenue:
    def _stock(self, label):
        import pandas as pd
        stock = MagicMock()
        stock.info = {"currentPrice": 100, "longName": "Dino Polska", "currency": "PLN"}
        cols = [pd.Timestamp("2025-12-31"), pd.Timestamp("2024-12-31"), pd.Timestamp("2023-12-31")]
        stock.financials = pd.DataFrame({c: [v] for c, v in zip(cols, (33.63e9, 29.27e9, 25.67e9))},
                                        index=[label])
        stock.quarterly_financials = pd.DataFrame(
            {pd.Timestamp("2025-09-30"): [8.9e9], pd.Timestamp("2025-06-30"): [8.5e9]}, index=[label])
        return stock

    def _build(self, stock, mocks):
        from modules.tools import build_initial_dossier
        TestBuildInitialDossier()._setup_defaults(*mocks[:14])
        mocks[0].return_value = (stock, stock.info)
        return build_initial_dossier("DNP.WA")

    @_dossier_patches
    def test_revenue_trend_reads_operating_revenue(self, *mocks):
        result = self._build(self._stock("Operating Revenue"), mocks)
        trend = [l for l in result.split("\n") if "REVENUE TREND" in l][0]
        assert "25.7B" in trend and "33.6B" in trend
        assert "DATA WARNING" not in trend

    @_dossier_patches
    def test_earnings_velocity_reads_operating_revenue(self, *mocks):
        result = self._build(self._stock("Operating Revenue"), mocks)
        assert "8.9B" in result

    @_dossier_patches
    def test_missing_revenue_row_raises_a_data_warning(self, *mocks):
        result = self._build(self._stock("Net Income"), mocks)
        trend = [l for l in result.split("\n") if "REVENUE TREND" in l][0]
        assert "DATA WARNING" in trend


class TestStressTestUsesTotalOperatingExpense:
    """Yahoo's SG&A is a fraction of opex for many non-US filers. DNP.WA FY2025:
    SG&A 1.25B of 5.85B opex, so the table showed a 6.66B base profit (19.8%)
    against 2.06B reported operating income, and break-even at -70%."""

    def _dnp(self, with_opex=True):
        row = {'revenue': 33.634e9, 'cost_of_goods_sold': 25.723e9,
               'sga_expense': 1.249e9, 'rd_expense': 0, 'sbc': 0,
               'operating_income': 2.058e9}
        if with_opex:
            row['operating_expense'] = 5.853e9
        prior = {'revenue': 29.274e9, 'cost_of_goods_sold': 22.463e9,
                 'sga_expense': 1.097e9, 'rd_expense': 0, 'sbc': 0,
                 'operating_income': 1.919e9, 'operating_expense': 4.892e9}
        return {'sorted_dates': ['2025-12-31', '2024-12-31'],
                'yearly': {'2025-12-31': row, '2024-12-31': prior}, 'latest': row}

    def _adjusted(self, table, label):
        row = [l for l in table.split('\n') if l.strip().startswith(f'| {label}')][0]
        return float(row.split('|')[3].strip().lstrip('zł$').rstrip('B'))

    def test_base_adjusted_profit_lands_on_reported_operating_income(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(), '$')
        assert abs(self._adjusted(table, 'Base') - 2.06) < 0.05

    def test_anchored_base_still_equals_actual_fcf(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(), '$', actual_fcf=1.5e9)
        assert self._adjusted(table, 'Base') == 1.5

    def test_break_even_decline_is_nowhere_near_minus_seventy(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(), '$')
        pct = int(re.search(r'at approximately (-\d+)% revenue decline', table).group(1))
        assert pct >= -35

    def test_falls_back_to_sga_when_operating_expense_is_missing(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(with_opex=False), '$')
        assert abs(self._adjusted(table, 'Base') - 6.66) < 0.05

    def test_us_filer_whose_opex_is_rd_plus_sga_is_unchanged(self):
        from modules.tools import build_stress_test_table
        row = {'revenue': 52.853e9, 'cost_of_goods_sold': 34.478e9,
               'rd_expense': 13.774e9, 'sga_expense': 4.624e9, 'sbc': 3.0e9}
        plain = {'sorted_dates': ['2025-12-31'], 'yearly': {'2025-12-31': row}, 'latest': row}
        with_opex = dict(row, operating_expense=18.398e9)
        opex = {'sorted_dates': ['2025-12-31'], 'yearly': {'2025-12-31': with_opex}, 'latest': with_opex}
        assert build_stress_test_table(opex, '$') == build_stress_test_table(plain, '$')

    def test_forensic_fallback_carries_operating_expense(self):
        import pandas as pd
        from modules.tools import extract_yf_forensic
        col = pd.Timestamp("2025-12-31")
        stock = MagicMock()
        stock.financials = pd.DataFrame({col: [33.634e9, 1.249e9, 5.853e9]},
                                        index=["Operating Revenue", "Selling General And Administration",
                                               "Operating Expense"])
        stock.balance_sheet = pd.DataFrame({col: [1.0]}, index=["Goodwill"])
        stock.cashflow = pd.DataFrame({col: [1.0]}, index=["Depreciation And Amortization"])
        assert extract_yf_forensic(stock, {})['latest']['operating_expense'] == 5.853e9


class TestStressTestPrintsNoSimpleModel:
    """The 'Est. FCF (Simple)' column assumed a 50% base margin with SG&A as the
    only fixed cost: on DNP.WA it printed 13.89B 'FCF' on 33.63B revenue against
    a real FCF of 0.61B, and the council had to flag it as defective."""

    def _dnp(self):
        row = {'revenue': 33.634e9, 'cost_of_goods_sold': 25.723e9,
               'sga_expense': 1.249e9, 'rd_expense': 0, 'sbc': 0,
               'operating_expense': 5.853e9}
        return {'sorted_dates': ['2025-12-31'], 'yearly': {'2025-12-31': row}, 'latest': row}

    def test_table_has_no_simple_fcf_column(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(), 'zł')
        assert 'Simple' not in table
        assert 'zł13.89B' not in table

    def test_each_row_holds_scenario_revenue_adjusted_value_and_margin(self):
        from modules.tools import build_stress_test_table
        table = build_stress_test_table(self._dnp(), 'zł', actual_fcf=0.61e9)
        header = [l for l in table.split('\n') if '| Scenario' in l][0]
        assert [c.strip() for c in header.strip().strip('|').split('|')] == [
            'Scenario', 'Revenue', 'Est. FCF (Adjusted)', 'Adj. Margin']
        base = [l for l in table.split('\n') if l.strip().startswith('| Base')][0]
        assert [c.strip() for c in base.strip().strip('|').split('|')][2] == 'zł0.61B'

    def test_no_table_when_there_are_no_cost_data(self):
        from modules.tools import build_stress_test_table
        row = {'revenue': 1e10}
        assert build_stress_test_table(
            {'sorted_dates': ['2025-12-31'], 'yearly': {'2025-12-31': row}, 'latest': row}, '$') == ""

    def test_lender_branch_still_needs_no_cost_data(self):
        from modules.tools import build_stress_test_table
        row = {'revenue': 8.76e9, 'net_income': 2.32e9}
        table = build_stress_test_table(
            {'sorted_dates': ['2025-12-31'], 'yearly': {'2025-12-31': row}, 'latest': row}, '$', is_lender=True)
        assert 'CREDIT CYCLE' in table


class TestOpexBlockNamesItsSourceAndCurrency:
    """The block printed '(SEC XBRL)' and '$' for every company, including a
    PLN-reporting Warsaw listing whose figures came from yfinance."""

    def _pln(self):
        return {'yearly': {'2025-12-31': {'rd_expense': 0, 'sga_expense': 1.249e9}},
                'sorted_dates': ['2025-12-31'], 'latest': {}, 'source': 'yfinance'}

    def test_yfinance_data_is_labelled_yfinance(self):
        from modules.tools import format_opex_breakdown
        block = format_opex_breakdown(self._pln(), c_sym='zł')
        assert "(YFINANCE)" in block and "SEC XBRL" not in block

    def test_amounts_carry_the_company_currency(self):
        from modules.tools import format_opex_breakdown
        block = format_opex_breakdown(self._pln(), c_sym='zł')
        assert "zł1.25B" in block and "$" not in block

    def test_sec_data_keeps_its_label_and_dollars(self):
        from modules.tools import format_opex_breakdown
        block = format_opex_breakdown({'yearly': {'2025-01-01': {'rd_expense': 4e9, 'sga_expense': 3e9}},
                                       'sorted_dates': ['2025-01-01'], 'latest': {}})
        assert "(SEC XBRL)" in block and "$4.00B" in block
