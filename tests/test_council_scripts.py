"""Failover, resume and pre-gate scripts for the Silicon Council pipeline.

ADBE 2026-09-01: the Munger/Reality-Check loop ran four passes and five drafts,
~79 minutes and ~789K Opus tokens, roughly 80% of the run. Seven of the ten
FATAL findings were mechanically detectable. The Codex fallback fired only on
an empty file, so a quota-truncated worker would have entered the tribunal.
"""
import glob
import importlib.util
import json
import os
import re
import subprocess
import time
import sys
from types import SimpleNamespace as NS

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SCRIPTS = os.path.join(_ROOT, "scripts")
_STEP_DIR = os.path.join(_ROOT, "skills", "analyze-company")
_STEP_FILES = ["01-dossier.md", "02-forensic.md", "03-refine.md", "04-threats.md",
               "05-experts.md", "06-synthesis.md", "07-gate.md", "08-memo.md",
               "09-assemble.md"]


def skill_text():
    """The skill as the orchestrator reads it across a run: the resident index
    followed by every step file it Reads when it reaches that step."""
    paths = [os.path.join(_ROOT, "skills", "analyze-company.md")]
    paths += sorted(glob.glob(os.path.join(_STEP_DIR, "*.md")))
    return "\n\n".join(open(f, encoding="utf-8").read() for f in paths)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_SCRIPTS, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- validate_worker.sh -------------------------------------------------------

GOOD = ("---SUMMARY---\nVERDICT: HOLD\nCONFIDENCE: 70\nKEY METRIC: x\nTRIGGER PRICE: $200\n"
        "POSITION SIZE: 2%\nKEY RISK: y\nBULL CASE: z\nMOAT FLAG: MODERATE\n---END SUMMARY---\n"
        + "Analysis body. " * 200)


def _validate(tmp_path, body):
    p = tmp_path / "expert.md"
    p.write_text(body, encoding="utf-8")
    return subprocess.run([os.path.join(_SCRIPTS, "validate_worker.sh"), str(p)]).returncode


class TestValidateWorker:
    def test_accepts_a_complete_report(self, tmp_path):
        assert _validate(tmp_path, GOOD) == 0

    def test_rejects_an_empty_file(self, tmp_path):
        assert _validate(tmp_path, "") == 1

    def test_rejects_a_quota_truncated_file_that_is_non_empty(self, tmp_path):
        # codex exec exits 0 and leaves a partial file when the quota runs out
        truncated = "---SUMMARY---\nVERDICT: HOLD\nCONFIDENCE: 70\n" + "prose " * 400
        assert _validate(tmp_path, truncated) == 1

    def test_rejects_a_contamination_error(self, tmp_path):
        assert _validate(tmp_path, GOOD + "\nERROR: Dossier contamination — expected ADBE, found MSFT.") == 1

    def test_rejects_a_summary_with_no_body(self, tmp_path):
        assert _validate(tmp_path, GOOD[:GOOD.index("Analysis")]) == 1

    def test_rejects_a_block_with_no_position_size(self, tmp_path):
        no_position = GOOD.replace("POSITION SIZE: 2%\n", "")
        assert _validate(tmp_path, no_position) == 1

    def test_rejects_a_missing_path(self):
        assert subprocess.run([os.path.join(_SCRIPTS, "validate_worker.sh"), "/nonexistent"]).returncode == 1


# --- codex_preflight.py -------------------------------------------------------

class TestCodexPreflight:
    def _mod(self):
        """The preflight with a binary that exists on any machine, so these
        tests exercise the probe, not where the ChatGPT app keeps Codex."""
        mod = _load("codex_preflight")
        mod.CANDIDATES = (sys.executable,)
        return mod

    def _run_writing(self, text):
        def run(cmd, **kw):
            out = cmd[cmd.index("--output-last-message") + 1]
            open(out, "w").write(text)
        return run

    LIMIT_STDERR = (b"ERROR: You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
                    b"visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 7:51 PM.\n")

    def _run_at_limit(self):
        def run(cmd, **kw):
            out = cmd[cmd.index("--output-last-message") + 1]
            open(out, "w").write("")
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=self.LIMIT_STDERR)
        return run

    def test_reachable_when_the_model_answers(self):
        assert self._mod().preflight(run=self._run_writing("PONG")) == (True, "")

    def test_unavailable_when_the_answer_is_empty(self):
        ok, note = self._mod().preflight(run=self._run_writing(""))
        assert ok is False and note

    def test_unavailable_when_the_binary_is_missing(self):
        def run(cmd, **kw):
            raise FileNotFoundError(cmd[0])
        assert self._mod().preflight(run=run)[0] is False

    def test_unavailable_on_timeout(self):
        def run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 45)
        assert self._mod().preflight(run=run)[0] is False

    def test_reports_the_reset_time_when_codex_is_at_its_limit(self):
        """ADBE 2026-09-13: codex exec returned rc=1 with the reset time on stderr,
        and the preflight said only UNAVAILABLE. The user had to grep the log."""
        assert self._mod().preflight(run=self._run_at_limit()) == (False, "usage limit, try again at 7:51 PM")

    def test_records_the_verdict_in_the_manifest(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("COUNCIL_ROOT", str(tmp_path))
        monkeypatch.delitem(sys.modules, "council_manifest", raising=False)
        _load("council_manifest").init("ADBE")
        rc = self._mod().main(["codex_preflight.py", "ADBE"], run=self._run_at_limit())
        assert rc == 1
        codex = json.load(open(tmp_path / "ADBE" / "manifest.json"))["codex"]
        assert codex["ok"] is False and codex["note"] == "usage limit, try again at 7:51 PM" and codex["ts"] > 0
        assert "try again at 7:51 PM" in capsys.readouterr().out

    def test_no_manifest_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COUNCIL_ROOT", str(tmp_path))
        monkeypatch.delitem(sys.modules, "council_manifest", raising=False)
        assert self._mod().main(["codex_preflight.py", "NOPE"], run=self._run_writing("PONG")) == 0

    def test_fails_loud_when_no_codex_binary_exists(self, tmp_path, capsys):
        """MC.PA 2026-10-06: the ChatGPT app update of 2026-10-04 moved Codex,
        every empty output file read as "Codex down", and the run went
        all-Claude without a word. A missing binary must fail the preflight."""
        mod = _load("codex_preflight")
        gone = str(tmp_path / "codex")
        mod.CANDIDATES = (gone,)
        def run(cmd, **kw):
            raise AssertionError("probed without a binary")
        assert mod.main(["codex_preflight.py"], run=run) == 1
        out = capsys.readouterr().out
        assert "Codex binary not found at " + gone in out and "moved it?" in out

    def test_mirrors_the_resolver_script_candidates(self):
        sh = open(os.path.join(_SCRIPTS, "codex_bin.sh"), encoding="utf-8").read()
        found = re.findall(r"/Applications/\S+?codex(?=[\s\"';])", sh)
        assert tuple(found) == _load("codex_preflight").CANDIDATES
        assert found[0].endswith("codex-cli/bin/codex")


class TestCodexBinaryIsResolved:
    """The 2026-10-04 ChatGPT app update moved Codex from Resources/codex to
    Resources/codex-cli/bin/codex. Every skill pinned the old path."""

    _RESOLVER = "CX=$(/Users/tallempert/src-tal/investor/scripts/codex_bin.sh)"

    def _skills(self):
        files = glob.glob(os.path.join(_ROOT, "skills", "**", "*.md"), recursive=True)
        return {f: open(f, encoding="utf-8").read() for f in files}

    def test_no_skill_pins_a_literal_codex_path(self):
        pinned = [f for f, t in self._skills().items() if re.search(r"ChatGPT\.app/Contents/Resources/codex", t)]
        assert pinned == []

    def test_every_cx_assignment_goes_through_the_resolver(self):
        cx = [(f, m) for f, t in self._skills().items() for m in re.findall(r"CX=\S+", t)]
        assert len(cx) >= 7
        assert all(m.startswith(self._RESOLVER) for _, m in cx), cx

    def test_the_resolver_prints_nothing_and_fails_when_codex_is_gone(self, tmp_path):
        sh = open(os.path.join(_SCRIPTS, "codex_bin.sh"), encoding="utf-8").read()
        fake = tmp_path / "codex_bin.sh"
        fake.write_text(re.sub(r"/Applications/\S+?codex(?=[\s\"';])", str(tmp_path / "nope"), sh))
        proc = subprocess.run(["bash", str(fake)], capture_output=True, text=True)
        assert proc.returncode == 1 and proc.stdout == ""

    def test_the_resolver_prints_the_first_executable(self, tmp_path):
        sh = open(os.path.join(_SCRIPTS, "codex_bin.sh"), encoding="utf-8").read()
        paths = re.findall(r"/Applications/\S+?codex(?=[\s\"';])", sh)
        new, old = tmp_path / "new", tmp_path / "old"
        old.write_text(""); old.chmod(0o755)
        for p, q in zip(paths, (new, old)):
            sh = sh.replace(p, str(q))
        fake = tmp_path / "codex_bin.sh"; fake.write_text(sh)
        assert subprocess.run(["bash", str(fake)], capture_output=True, text=True).stdout.strip() == str(old)
        new.write_text(""); new.chmod(0o755)
        assert subprocess.run(["bash", str(fake)], capture_output=True, text=True).stdout.strip() == str(new)


# --- council_manifest.py ------------------------------------------------------

@pytest.fixture
def manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_ROOT", str(tmp_path))
    return _load("council_manifest")


class TestManifest:
    def test_init_lists_all_twelve_experts_as_pending(self, manifest):
        m = manifest.init("ADBE")
        assert len(manifest.pending(m)) == 12

    def test_a_validated_worker_leaves_the_pending_list(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_worker(m, "tim_cook", "codex:sol", "ok")
        assert "tim_cook" not in manifest.pending(m)

    def test_a_failed_codex_worker_is_routed_to_the_next_pool_alone(self, manifest):
        m = manifest.init("ADBE")
        w = manifest.mark_worker(m, "tim_cook", "codex:sol", "failed", "no_summary_block")
        assert w["next"] == "codex:luna"
        assert manifest.pending(m) == [k for k in manifest.EXPERTS]  # nobody else re-runs

    def test_ladder_ends_at_claude_haiku(self, manifest):
        assert manifest.next_pool("claude:haiku") is None
        assert manifest.next_pool("claude:sonnet") == "claude:haiku"

    def test_state_survives_a_round_trip_to_disk(self, manifest):
        m = manifest.init("ADBE")
        m["steps"]["dossier"] = "done"
        manifest.mark_worker(m, "lynch", "claude:sonnet", "ok")
        manifest.save("ADBE", m)
        again = manifest.load("ADBE")
        assert again["steps"]["dossier"] == "done"
        assert again["workers"]["lynch"]["status"] == "ok"

    def test_cli_round_trip(self, manifest, tmp_path, monkeypatch):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        subprocess.run([sys.executable, script, "worker", "ADBE", "sherlock", "codex:sol", "failed", "empty"], env=env, check=True)
        out = subprocess.run([sys.executable, script, "pending", "ADBE"], env=env, capture_output=True, text=True).stdout
        assert "sherlock" in out

    def test_evidence_hash_is_recorded_and_checked(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COUNCIL_ROOT", str(tmp_path))
        cm = _load("council_manifest")
        cm.init("T")
        (tmp_path / "T" / "refined_dossier.md").write_text("facts v1")
        assert cm.record_evidence("T") == cm.evidence_sha("T")
        assert cm.check_evidence("T")
        (tmp_path / "T" / "refined_dossier.md").write_text("facts v2")
        assert not cm.check_evidence("T")

    def test_evidence_check_cli_reports_changed_and_exits_1(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        (tmp_path / "ADBE" / "refined_dossier.md").write_text("v1")
        subprocess.run([sys.executable, script, "evidence", "ADBE"], env=env, check=True)
        (tmp_path / "ADBE" / "refined_dossier.md").write_text("v2")
        result = subprocess.run([sys.executable, script, "evidence", "ADBE", "--check"],
                                 env=env, capture_output=True, text=True)
        assert result.returncode == 1
        assert "EVIDENCE CHANGED" in result.stdout

    def test_evidence_check_reports_not_recorded_when_no_hash_exists(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COUNCIL_ROOT", str(tmp_path))
        cm = _load("council_manifest")
        cm.init("T")
        (tmp_path / "T" / "refined_dossier.md").write_text("facts")
        rc = cm.main(["council_manifest.py", "evidence", "T", "--check"])
        assert rc == 1

    def test_evidence_check_cli_names_not_recorded(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        (tmp_path / "ADBE" / "refined_dossier.md").write_text("facts")
        result = subprocess.run([sys.executable, script, "evidence", "ADBE", "--check"],
                                 env=env, capture_output=True, text=True)
        assert result.returncode == 1
        assert "EVIDENCE NOT RECORDED" in result.stdout
        assert "council_manifest.py evidence ADBE" in result.stdout

    def test_evidence_check_reports_missing_dossier_instead_of_a_traceback(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        (tmp_path / "ADBE" / "refined_dossier.md").write_text("facts")
        subprocess.run([sys.executable, script, "evidence", "ADBE"], env=env, check=True)
        os.remove(tmp_path / "ADBE" / "refined_dossier.md")  # deleted after hashing
        result = subprocess.run([sys.executable, script, "evidence", "ADBE", "--check"],
                                 env=env, capture_output=True, text=True)
        assert result.returncode == 1
        assert "no refined_dossier.md for ADBE" in result.stdout
        assert "Traceback" not in result.stderr

    def test_evidence_record_reports_missing_dossier_instead_of_a_traceback(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        result = subprocess.run([sys.executable, script, "evidence", "ADBE"],
                                 env=env, capture_output=True, text=True)
        assert result.returncode == 1
        assert "no refined_dossier.md for ADBE" in result.stdout
        assert "Traceback" not in result.stderr

    def test_counter_sets_an_integer_field(self, manifest):
        m = manifest.init("ADBE")
        manifest.save("ADBE", m)
        manifest.main(["council_manifest.py", "counter", "ADBE", "verify_fail_rounds", "2"])
        assert manifest.load("ADBE")["verify_fail_rounds"] == 2

    def test_gate_pass_marked_done_increments_premium_passes(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_step(m, "gate_pass1", "done")
        assert m["premium_passes"] == 1
        manifest.mark_step(m, "gate_pass2", "done")
        assert m["premium_passes"] == 2

    def test_re_marking_the_same_gate_pass_done_is_idempotent(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_step(m, "gate_pass1", "done")
        manifest.mark_step(m, "gate_pass1", "done")
        assert m["premium_passes"] == 1

    def test_marking_a_gate_pass_started_does_not_increment(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_step(m, "gate_pass1", "started")
        assert m.get("premium_passes", 0) == 0


# --- extract_dossier_blocks.py ------------------------------------------------

RAW = """
🏗️  Constructing Base Dossier for ADBE...
DEBUG: Valuation Complete.
    TARGET: ADBE
        --- 📊 FINANCIAL PHYSICS (ADBE) ---
        | TTM | 54.2% |
    --- 🔬 FORENSIC BLOCK (SEC XBRL) ---
| 2025 | $1.94B |
    --- SECTION A: STRATEGY & VISION ---
    prose prose
    --- SECTION C: BUSINESS OVERVIEW (10-K Item 1) ---
    Adobe's mission
    --- SECTION M: PEER COMPARISON ---
    | ROIC | 40.0% |
    --- SECTION N: CUSTOMER SEGMENTATION ---
    seg
        --- 📉 STRESS TEST (Revenue Decline Scenarios) ---
    | Base | $23.77B |
        --- 💰 CARRY & RETURN OF CAPITAL ---
    NO DIVIDEND
"""


class TestExtractDossierBlocks:
    def test_blocks_hold_every_table_and_no_prose(self):
        blocks, narrative = _load("extract_dossier_blocks").split(RAW)
        for must in ("FINANCIAL PHYSICS", "FORENSIC BLOCK", "STRESS TEST", "CARRY & RETURN"):
            assert must in blocks
        assert "Adobe's mission" not in blocks

    def test_narrative_holds_sections_a_to_n_only(self):
        blocks, narrative = _load("extract_dossier_blocks").split(RAW)
        assert "SECTION A" in narrative and "SECTION N" in narrative
        assert "STRESS TEST" not in narrative and "FINANCIAL PHYSICS" not in narrative

    def test_peer_comparison_table_is_a_block_not_narrative(self):
        blocks, narrative = _load("extract_dossier_blocks").split(RAW)
        assert "| ROIC | 40.0% |" in blocks
        assert "PEER COMPARISON" not in narrative
        assert "SECTION N" in narrative

    def test_progress_log_lines_are_dropped(self):
        blocks, _ = _load("extract_dossier_blocks").split(RAW)
        assert "Constructing Base Dossier" not in blocks
        assert "DEBUG:" not in blocks


# --- pregate_check.py ---------------------------------------------------------

SUMMARIES = "".join(
    f"=== EXPERT: {n} ===\n---SUMMARY---\nVERDICT: {v}\nCONFIDENCE: 70\nKEY METRIC: m\n"
    f"TRIGGER PRICE: {t}\nPOSITION SIZE: {p}\nKEY RISK: r\nBULL CASE: b\nMOAT FLAG: MODERATE\n---END SUMMARY---\n\n"
    for n, v, t, p in [
        ("jeff_bezos", "HOLD", "$186-233 @ 8-10%", "1%"),
        ("warren_buffett", "HOLD", "$186-$233 @ 10%-8%", "2% maximum"),
        ("michael_burry", "SELL", "$186-233 to cover", "1% short"),
        ("tim_cook", "HOLD", "$186-233 @ 10%-8%", "1%"),
        ("steve_jobs", "PASS", "$195-240 @ 8-10%", "ZERO"),
        ("psychologist", "PASS", "$193-242", "ZERO"),
        ("sherlock", "HOLD", "$185-235 @ 8-10%", "2-3%"),
        ("futurist", "BUY", "BUY at or below current $292.79", "4%"),
        ("biologist", "BUY", "at or below current ($292.79)", "2.5%"),
        ("historian", "HOLD", "$186-$233 @ 8-10%", "2-3%"),
        ("anthropologist", "HOLD", "$210-230 @ 9%", "2-3%"),
        ("lynch", "BUY", "at or below current ($292.79)", "4%"),
    ])

DOSSIER = ("CURRENT PRICE: $292.79\n| 2025 | $1.94B | 8.2% | $2.34B | 413M |\n"
           "FY2026 guidance: ending ARR growth 10.2%\n| TTM | 54.2% | 28.7% | $7.23B | $10.28B | $7.69B |\n"
           "P/E Ratio | 16.8x | ... | 24.6x |\n")

PASSTHROUGH_BLOCKS = ("--- FORENSIC BLOCK ---\n--- BUYBACK ANALYSIS ---\n--- WORKING CAPITAL ---\n"
                       "--- LATEST QUARTER (8-K Ex.99.1 filed 2026-06-12) ---\n--- CASH CONVERSION ---\n"
                       "--- 🏦 BALANCE SHEET (2026-06-30) ---\n--- 🏷️ PRICING POWER EVIDENCE ---\n"
                       "--- 🗺️ REVENUE BY GEOGRAPHY ---\n--- 🌍 COST OF EQUITY INPUTS ---\n")

TALLY = {"BUY": 3, "HOLD": 6, "PASS": 2, "SELL": 1}


REQUIRED_GROWTH = {
    "horizon_years": 5, "hurdle": 0.10,
    "rows": [
        {"multiple": 15, "required_eps": 31.44, "cagr": 0.110},
        {"multiple": 18, "required_eps": 26.20, "cagr": 0.071},
        {"multiple": 20, "required_eps": 23.58, "cagr": 0.048},
    ],
}


def _ledger(**over):
    base = {"price": 292.79, "shares_m": 413.0, "shares_source": "[SEC] 10-K forensic block, FY-end",
            "owner_eps": 18.62, "owner_eps_source": "DERIVED: $7.69B owner earnings [CALC] / 413M shares [SEC]",
            "hurdle_low": 0.08, "hurdle_high": 0.10,
            "inputs": [{"name": "scenario_A_growth", "value": 0.102, "source": "[MEDIA] guided ARR 10.2%", "varied": [0.08, 0.10, 0.12]},
                       {"name": "terminal_multiple", "value": 19, "source": "JUDGMENT", "varied": [18, 19, 20]}],
            "central_value": 313.0, "ceiling": 282.0, "floor": 175.0,
            "verdict": "WAIT", "position_pct": 0, "council_tally": TALLY,
            "required_growth": {
                "horizon_years": REQUIRED_GROWTH["horizon_years"],
                "hurdle": REQUIRED_GROWTH["hurdle"],
                "rows": [dict(row) for row in REQUIRED_GROWTH["rows"]],
            }}
    base.update(over)
    return base


def _run(tmp_path, ledger, prose="Prose.", summaries=SUMMARIES, dossier=DOSSIER):
    (tmp_path / "verdict.md").write_text(f"{prose}\n```json model_ledger\n{json.dumps(ledger)}\n```\n")
    (tmp_path / "all_summaries.md").write_text(summaries)
    (tmp_path / "refined_dossier.md").write_text(dossier)
    results = _load("pregate_check").run_checks(str(tmp_path))
    return {name: status for status, name, _ in results}, results


class TestPregate:
    def test_clean_draft_passes(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + PASSTHROUGH_BLOCKS)
        assert "FAIL" not in status.values(), status

    def test_missing_ledger_fails(self, tmp_path):
        (tmp_path / "verdict.md").write_text("no ledger here")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        results = _load("pregate_check").run_checks(str(tmp_path))
        assert results[0][0] == "FAIL"

    def test_buying_above_own_central_value_fails(self, tmp_path):
        # draft 2: central $282, ceiling $310, BUY at $292.79
        status, _ = _run(tmp_path, _ledger(central_value=282.0, ceiling=310.0, verdict="BUY", position_pct=2.5))
        assert status["ceiling"] == "FAIL"

    def test_wait_at_or_below_own_ceiling_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(ceiling=300.0))
        assert status["geometry"] == "FAIL"

    def test_invented_tax_rate_fails_as_unsourced(self, tmp_path):
        # draft 2: "~17% effective tax rate" tagged as filed, appears nowhere in the dossier
        led = _ledger()
        led["inputs"].append({"name": "tax_rate", "value": 0.17, "source": "[SEC] 10-K", "varied": []})
        status, _ = _run(tmp_path, led)
        assert status["input:tax_rate"] == "FAIL"

    def test_untagged_input_fails(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "growth", "value": 0.07, "source": "seems right", "varied": []})
        status, _ = _run(tmp_path, led)
        assert status["input:growth"] == "FAIL"

    def test_false_council_tally_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(council_tally={"BUY": 9, "HOLD": 3}))
        assert status["tally"] == "FAIL"

    def test_position_contradicting_verdict_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(position_pct=2.5))
        assert status["position"] == "FAIL"

    def test_trigger_echo_is_flagged_and_a_convergence_claim_on_it_fails(self, tmp_path):
        # 7 of 12 published triggers sit on $18.62 ÷ (8–10%) = $186–$233; Jobs and
        # the Psychologist used the 6.6%-yield variant and are rightly not counted.
        status, results = _run(tmp_path, _ledger(), prose="This council agrees on value: every trigger lands in $180–250.")
        assert status["trigger_echo"] == "WARN"
        assert status["trigger_echo_claim"] == "FAIL"
        detail = [d for s, n, d in results if n == "trigger_echo"][0]
        assert detail.startswith("7 of 12"), detail

    def test_buyers_at_price_counts_buy_votes_with_size_not_hold_caps(self, tmp_path):
        # draft 2's "9 of 12 prescribe a long" counted HOLD caps; the true count is 3
        _, results = _run(tmp_path, _ledger())
        detail = [d for s, n, d in results if n == "buyers_at_price"][0]
        assert detail.startswith("3 expert")


def _council(buys, severe=0):
    """Twelve summary blocks: the first `buys` vote BUY, the first `severe` flag the moat SEVERE."""
    names = ["jeff_bezos", "warren_buffett", "michael_burry", "tim_cook", "steve_jobs", "psychologist",
             "sherlock", "futurist", "biologist", "historian", "anthropologist", "lynch"]
    return "".join(
        f"=== EXPERT: {n} ===\n---SUMMARY---\nVERDICT: {'BUY' if i < buys else 'HOLD'}\nCONFIDENCE: 80\n"
        f"KEY METRIC: m\nTRIGGER PRICE: at or below current\nPOSITION SIZE: {'4%' if i < buys else '0%'}\n"
        f"KEY RISK: r\nBULL CASE: b\nMOAT FLAG: {'SEVERE' if i < severe else 'MODERATE'}\n---END SUMMARY---\n\n"
        for i, n in enumerate(names))


def _strong_buy(**over):
    """A STRONG BUY at $170, under a $175 floor, High conviction — every criterion met."""
    return _ledger(**{"price": 170.0, "verdict": "STRONG BUY", "position_pct": 5,
                      "sizing_basis": {"conviction": "High", "unresolved": [], "cap_pct": 6}, **over})


class TestPregateStrongBuy:
    """STRONG BUY is a BUY at or under the absurdly-cheap floor that the whole
    council stands behind. The dossier's old mechanical STRONG BUY label stamped
    PTON at 37x GAAP; this one has to be earned on every count."""

    def test_a_strong_buy_meeting_every_criterion_passes(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(), summaries=_council(buys=8))
        assert status["strong_buy"] == "OK"

    def test_a_strong_buy_priced_above_its_floor_fails(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(price=200.0), summaries=_council(buys=8))
        assert status["strong_buy"] == "FAIL"

    def test_a_strong_buy_without_high_conviction_fails(self, tmp_path):
        led = _strong_buy(sizing_basis={"conviction": "Moderate", "unresolved": [], "cap_pct": 3})
        status, _ = _run(tmp_path, led, summaries=_council(buys=8))
        assert status["strong_buy"] == "FAIL"

    def test_a_strong_buy_without_a_buy_majority_of_seven_fails(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(), summaries=_council(buys=6))
        assert status["strong_buy"] == "FAIL"

    def test_a_strong_buy_over_a_severe_moat_flag_fails(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(), summaries=_council(buys=8, severe=1))
        assert status["strong_buy"] == "FAIL"

    def test_a_strong_buy_with_no_position_fails(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(position_pct=0), summaries=_council(buys=8))
        assert status["position"] == "FAIL"

    def test_a_strong_buy_above_its_ceiling_fails_the_geometry_like_a_buy(self, tmp_path):
        status, _ = _run(tmp_path, _strong_buy(price=292.79), summaries=_council(buys=8))
        assert status["geometry"] == "FAIL"

    def test_a_plain_buy_is_not_held_to_the_strong_buy_bar(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(price=250.0, verdict="BUY", position_pct=2))
        assert "strong_buy" not in status


class TestPregateRequiredGrowth:
    """Action item 8: the required-growth table is arithmetic on price, owner_eps,
    hurdle and each row's multiple — the pre-gate recomputes it and FAILs drift."""

    def test_clean_rows_pass(self, tmp_path):
        status, _ = _run(tmp_path, _ledger())
        assert status["required_growth:15x"] == "OK"
        assert status["required_growth:18x"] == "OK"
        assert status["required_growth:20x"] == "OK"

    def test_cagr_off_by_two_points_fails(self, tmp_path):
        led = _ledger()
        led["required_growth"]["rows"][1]["cagr"] = 0.091  # 18x row should be 0.071
        status, _ = _run(tmp_path, led)
        assert status["required_growth:18x"] == "FAIL"

    def test_missing_block_fails(self, tmp_path):
        led = _ledger()
        del led["required_growth"]
        status, _ = _run(tmp_path, led)
        assert status["required_growth"] == "FAIL"

    def test_required_eps_off_by_five_percent_fails(self, tmp_path):
        led = _ledger()
        led["required_growth"]["rows"][0]["required_eps"] = 31.44 * 1.05  # 15x row
        status, _ = _run(tmp_path, led)
        assert status["required_growth:15x"] == "FAIL"


class TestPregatePassthroughAndEngagement:
    BLOCKS = "--- FORENSIC BLOCK ---\n--- BUYBACK ANALYSIS ---\n--- WORKING CAPITAL ---\n--- LATEST QUARTER (8-K Ex.99.1 filed 2026-06-12) ---\n--- CASH CONVERSION ---\n"

    def test_a_missing_passthrough_block_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + self.BLOCKS.replace("--- CASH CONVERSION ---\n", ""))
        assert status["passthrough:CASH CONVERSION"] == "FAIL"

    def test_a_dropped_revenue_geography_block_fails(self, tmp_path):
        # RACE 2026-10-05: the CRP swung the value $278 → $186 for want of a revenue split.
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + PASSTHROUGH_BLOCKS.replace(
            "--- 🗺️ REVENUE BY GEOGRAPHY ---\n", ""))
        assert status["passthrough:REVENUE BY GEOGRAPHY"] == "FAIL"
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + PASSTHROUGH_BLOCKS)
        assert status["passthrough:REVENUE BY GEOGRAPHY"] == "OK"

    def test_a_dropped_pricing_power_block_fails(self, tmp_path):
        # RMS.PA and RACE 2026-10-06: franchise tests 2-4 were UNPROVEN for want of this evidence.
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + PASSTHROUGH_BLOCKS.replace(
            "--- 🏷️ PRICING POWER EVIDENCE ---\n", ""))
        assert status["passthrough:PRICING POWER EVIDENCE"] == "FAIL"
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + PASSTHROUGH_BLOCKS)
        assert status["passthrough:PRICING POWER EVIDENCE"] == "OK"

    def test_a_declared_absent_block_passes(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + self.BLOCKS.replace("--- CASH CONVERSION ---", "CASH CONVERSION: not present in the raw dossier"))
        assert status["passthrough:CASH CONVERSION"] == "OK"

    def test_an_expert_never_engaged_is_warned(self, tmp_path):
        prose = "Bezos, Buffett, Burry, Cook, Jobs, the Psychologist, Sherlock, the Futurist, the Biologist, the Historian and the Anthropologist agree."
        status, results = _run(tmp_path, _ledger(), prose=prose)
        assert status["expert_engagement"] == "WARN"
        assert "lynch" in [d for s, n, d in results if n == "expert_engagement"][0]

    def test_a_declared_absent_block_with_a_parenthetical_passes(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + self.BLOCKS.replace(
            "--- LATEST QUARTER (8-K Ex.99.1 filed 2026-06-12) ---",
            "LATEST QUARTER (8-K Ex.99.1): not present in the raw dossier"))
        assert status["passthrough:LATEST QUARTER"] == "OK"

    def test_a_real_emoji_header_from_the_raw_dossier_passes(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=RAW + self.BLOCKS.replace(
            "--- FORENSIC BLOCK ---\n", ""))
        assert status["passthrough:FORENSIC BLOCK"] == "OK"

    def test_a_block_re_headed_as_a_markdown_heading_still_passes(self, tmp_path):
        """DSY.PA, 2026-09-23: the refine subagent copied the tables but
        re-headed them `## …`; the check failed and the orchestrator
        rewrote the dossier by hand mid-run."""
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + self.BLOCKS.replace(
            "--- FORENSIC BLOCK ---", "## 🔬 FORENSIC BLOCK"))
        assert status["passthrough:FORENSIC BLOCK"] == "OK"

    def test_a_block_only_mentioned_in_prose_still_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=DOSSIER + self.BLOCKS.replace(
            "--- FORENSIC BLOCK ---", "See the FORENSIC BLOCK for share counts."))
        assert status["passthrough:FORENSIC BLOCK"] == "FAIL"

    def test_job_cuts_does_not_engage_jobs(self, tmp_path):
        prose = ("Bezos, Buffett, Burry, Cook, the Psychologist, Sherlock, the Futurist, "
                  "the Biologist, the Historian, the Anthropologist and Lynch agree the layoffs "
                  "will cut thousands of jobs.")
        status, results = _run(tmp_path, _ledger(), prose=prose)
        assert status["expert_engagement"] == "WARN"
        assert "steve_jobs" in [d for s, n, d in results if n == "expert_engagement"][0]


# --- council_manifest.py timestamps -------------------------------------------

class TestManifestTimestamps:
    def test_a_step_mark_records_when_it_happened(self, manifest):
        m = manifest.init("ADBE")
        before = int(time.time())
        manifest.mark_step(m, "dossier", "done")
        assert before <= m["steps"]["dossier"]["ts"] <= int(time.time())
        assert m["steps"]["dossier"]["status"] == "done"

    def test_the_first_touch_of_a_step_is_kept_as_its_start(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_step(m, "experts", "started")
        started = m["steps"]["experts"]["started"]
        time.sleep(1.1)
        manifest.mark_step(m, "experts", "done")
        assert m["steps"]["experts"]["started"] == started
        assert m["steps"]["experts"]["ts"] > started

    def test_started_is_a_status_the_cli_accepts(self, manifest, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "ADBE"], env=env, check=True)
        subprocess.run([sys.executable, script, "step", "ADBE", "dossier", "started"], env=env, check=True)
        subprocess.run([sys.executable, script, "step", "ADBE", "dossier", "done"], env=env, check=True)
        m = json.load(open(tmp_path / "ADBE" / "manifest.json"))
        assert m["steps"]["dossier"]["status"] == "done"
        assert "started" in m["steps"]["dossier"]

    def test_a_worker_keeps_the_pool_it_was_first_tried_on(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_worker(m, "lynch", "codex:sol", "failed", "empty")
        manifest.mark_worker(m, "lynch", "codex:luna", "ok")
        assert m["workers"]["lynch"]["first_pool"] == "codex:sol"
        assert m["workers"]["lynch"]["pool"] == "codex:luna"
        assert m["workers"]["lynch"]["ts"] > 0


class TestTheManifestRecordsItsOwnDate:
    """Step 0's "a manifest exists from today" guard had no recorded date to read,
    so the orchestrator guessed."""

    def _status_lines(self, manifest, capsys):
        capsys.readouterr()
        assert manifest.main(["x", "status", "ADBE"]) == 0
        return capsys.readouterr().out.splitlines()

    def test_init_records_a_created_epoch(self, manifest):
        before = int(time.time())
        manifest.main(["x", "init", "ADBE"])
        assert before <= manifest.load("ADBE")["created"] <= int(time.time())

    def test_status_shows_created_at_the_top_of_a_full_manifest(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        for name in manifest.STEPS:
            manifest.main(["x", "step", "ADBE", name, "done"])
        assert '"created"' in self._status_lines(manifest, capsys)[1]

    def test_step_0_can_see_assemble_on_a_full_manifest(self, manifest, capsys):
        """The status line was cut at 20 lines, which ends inside the third step."""
        manifest.main(["x", "init", "ADBE"])
        for name in manifest.STEPS:
            manifest.main(["x", "step", "ADBE", name, "done"])
        assert not any('"assemble"' in line for line in self._status_lines(manifest, capsys)[:20])
        assert "| head -20" not in skill_text().split("**Resume or clean slate.**", 1)[1].split("```", 2)[1]

    def test_the_skill_says_to_read_created_and_what_a_missing_one_means(self):
        rule = skill_text().split("**Resume or clean slate.**", 1)[1].split("Every step below records itself twice", 1)[0]
        assert "its `created` field is **from today**" in rule
        assert "date -r" in rule
        assert "A manifest with no `created` is not from today" in rule


class TestStepRejectsWhatItDoesNotKnow:
    """`gate` -> `bananas` and a new step `gaet` were both accepted, and a typo
    silently fell out of tracking."""

    @pytest.mark.parametrize("args,needle", [(["gaet", "done"], "gaet"), (["gate", "bananas"], "bananas")])
    def test_an_unknown_name_or_status_exits_2_and_writes_nothing(self, manifest, tmp_path, capsys, args, needle):
        manifest.main(["x", "init", "ADBE"])
        before = (tmp_path / "ADBE" / "manifest.json").read_text()
        capsys.readouterr()
        assert manifest.main(["x", "step", "ADBE"] + args) == 2
        assert needle in capsys.readouterr().out
        assert (tmp_path / "ADBE" / "manifest.json").read_text() == before

    def test_a_missing_status_is_a_usage_error(self, manifest):
        manifest.main(["x", "init", "ADBE"])
        assert manifest.main(["x", "step", "ADBE", "gate"]) == 2

    @pytest.mark.parametrize("status", ["started", "done", "partial", "failed"])
    def test_every_known_status_is_accepted(self, manifest, status):
        manifest.main(["x", "init", "ADBE"])
        assert manifest.main(["x", "step", "ADBE", "gate", status]) == 0
        assert manifest.load("ADBE")["steps"]["gate"]["status"] == status

    def test_moving_a_step_backwards_stays_legal(self, manifest):
        manifest.main(["x", "init", "ADBE"])
        manifest.main(["x", "step", "ADBE", "gate", "done"])
        assert manifest.main(["x", "step", "ADBE", "gate", "started"]) == 0
        assert manifest.load("ADBE")["steps"]["gate"]["status"] == "started"

    def test_a_legacy_plain_string_status_is_still_upgraded(self, manifest):
        m = manifest.init("ADBE")
        m["steps"]["gate"] = "done"
        manifest.save("ADBE", m)
        assert manifest.main(["x", "step", "ADBE", "gate", "started"]) == 0
        assert manifest.load("ADBE")["steps"]["gate"]["status"] == "started"

    def test_the_known_names_are_the_ones_the_skill_lists(self, manifest):
        listed = skill_text().split("Step names: ", 1)[1].split("\n", 1)[0]
        assert set(re.findall(r"`(\w+)`", listed)) == set(manifest.STEPS)

    def test_every_step_the_skill_records_is_known(self, manifest):
        text = skill_text()
        used = set(re.findall(r"step \{TICKER\} ([a-z_0-9]+) (?:started|done|partial|failed)", text))
        used |= set(re.findall(r"`([a-z_0-9]+) (?:started|done|partial|failed)`", text))
        assert used and used <= set(manifest.STEPS)

    def test_every_status_the_skill_records_is_known(self, manifest):
        used = set(re.findall(r"step \{TICKER\} [a-z_0-9]+ ([a-z]+)", skill_text()))
        assert used and used <= set(manifest.STATUSES)


class TestSaveIsAtomic:
    """A crash mid-write corrupted the manifest, `load` returned None, and
    05-experts.md says to `init` if it is missing, which wiped the run's progress."""

    def _prior(self, manifest):
        m = manifest.init("ADBE")
        manifest.mark_step(m, "dossier", "done")
        manifest.save("ADBE", m)
        return m

    def test_a_failure_while_writing_leaves_the_prior_manifest_and_no_temp_file(self, manifest, tmp_path, monkeypatch):
        prior = self._prior(manifest)
        def torn(obj, f, **k):
            f.write('{"ticker": "AD')
            raise OSError("disk full")
        with monkeypatch.context() as patched:
            patched.setattr(manifest.json, "dump", torn)
            with pytest.raises(OSError):
                manifest.save("ADBE", dict(prior, steps={}))
        assert manifest.load("ADBE") == prior
        assert os.listdir(tmp_path / "ADBE") == ["manifest.json"]

    def test_a_failure_while_replacing_leaves_the_prior_manifest_and_no_temp_file(self, manifest, tmp_path, monkeypatch):
        prior = self._prior(manifest)
        def refused(src, dst):
            raise OSError("refused")
        with monkeypatch.context() as patched:
            patched.setattr(manifest.os, "replace", refused)
            with pytest.raises(OSError):
                manifest.save("ADBE", dict(prior, steps={}))
        assert manifest.load("ADBE") == prior
        assert os.listdir(tmp_path / "ADBE") == ["manifest.json"]

    def test_the_temp_file_lives_beside_the_manifest_so_the_replace_is_atomic(self, manifest, monkeypatch):
        seen = []
        real = os.replace
        def spy(src, dst):
            seen.append((src, dst))
            real(src, dst)
        monkeypatch.setattr(manifest.os, "replace", spy)
        manifest.init("ADBE")
        (src, dst), = seen
        assert os.path.dirname(src) == os.path.dirname(dst) and src != dst
        assert dst.endswith("manifest.json")


class TestPoolForNamesThePoolARevalidationRecords:
    """The validation loop hardcoded each key's starting pool and re-marked all
    12, so a resume marked a worker that succeeded on claude:haiku `codex:sol ok`."""

    def _pool_for(self, manifest, capsys, key, default="codex:sol"):
        capsys.readouterr()
        assert manifest.main(["council_manifest.py", "pool-for", "ADBE", key, default]) == 0
        return capsys.readouterr().out.strip()

    def test_an_untried_worker_gets_the_default(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        assert self._pool_for(manifest, capsys, "lynch", "claude:sonnet") == "claude:sonnet"

    def test_a_failed_worker_gets_the_pool_it_was_routed_to(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        manifest.main(["x", "worker", "ADBE", "lynch", "codex:sol", "failed", "empty"])
        assert self._pool_for(manifest, capsys, "lynch") == "codex:luna"

    def test_a_worker_that_succeeded_gets_the_pool_it_succeeded_on(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        manifest.main(["x", "worker", "ADBE", "lynch", "codex:sol", "failed", "empty"])
        manifest.main(["x", "worker", "ADBE", "lynch", "claude:haiku", "ok"])
        assert self._pool_for(manifest, capsys, "lynch") == "claude:haiku"

    def test_a_worker_past_the_end_of_the_ladder_stays_on_its_last_pool(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        manifest.main(["x", "worker", "ADBE", "lynch", "claude:haiku", "failed", "empty"])
        assert self._pool_for(manifest, capsys, "lynch") == "claude:haiku"

    def test_a_key_the_manifest_has_never_seen_gets_the_default(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        assert self._pool_for(manifest, capsys, "nobody") == "codex:sol"

    def test_a_missing_argument_is_a_usage_error(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        assert manifest.main(["x", "pool-for", "ADBE", "lynch"]) == 2

    def test_a_resume_re_marking_an_ok_worker_keeps_its_fallback_record(self, manifest, capsys):
        manifest.main(["x", "init", "ADBE"])
        manifest.main(["x", "worker", "ADBE", "lynch", "codex:sol", "failed", "empty"])
        manifest.main(["x", "worker", "ADBE", "lynch", "claude:haiku", "ok"])
        pool = self._pool_for(manifest, capsys, "lynch")
        manifest.main(["x", "worker", "ADBE", "lynch", pool, "ok"])
        w = manifest.load("ADBE")["workers"]["lynch"]
        assert (w["pool"], w["first_pool"], w["status"]) == ("claude:haiku", "codex:sol", "ok")

    def test_the_validation_loop_asks_the_manifest_for_the_pool(self):
        loop = skill_text().split("**Validation and failover", 1)[1].split("```bash", 1)[1].split("```", 1)[0]
        assert 'pool=$(./venv/bin/python3 scripts/council_manifest.py pool-for {TICKER} $k "$default")' in loop
        assert 'worker {TICKER} $k "$pool" ok' in loop
        assert 'worker {TICKER} $k "$pool" failed invalid_output' in loop
        assert "pool=$( [[" not in loop


class TestTheSkillMarksEveryStepTwice:
    """The stepper on the job page is only as honest as the skill's checkpoints:
    without a `started` mark a step has no clock until the moment it ends."""


    def test_every_pipeline_step_records_itself_as_started_exactly_once(self):
        text = skill_text()
        names = ["dossier", "forensic", "condense", "refine", "threats",
                 "experts", "synthesis", "gate", "reports", "assemble"]
        counts = {n: text.count(f"council_manifest.py step {{TICKER}} {n} started") for n in names}
        assert counts == {n: 1 for n in names}

    def test_the_manifest_paragraph_says_a_step_is_recorded_at_both_ends(self):
        text = skill_text()
        assert "records itself twice" in text
        assert "step {TICKER} <step-name> started" in text

    @pytest.mark.parametrize("name", ["dossier", "forensic", "condense", "refine",
                                       "threats", "experts", "gate", "assemble"])
    def test_every_step_also_records_its_own_done_checkpoint(self, name):
        text = skill_text()
        started = f"council_manifest.py step {{TICKER}} {name} started"
        done = f"step {{TICKER}} {name} done"
        assert started in text
        assert done in text
        assert text.index(started) < text.index(done)

    def test_assemble_records_done_and_its_cleanup_keeps_the_manifest(self):
        """KNSL 2026-09-17: the assembly block ended by removing the whole tmp dir,
        manifest included, and `assemble done` was never recorded — so the runner
        saw every finished run as stopped short and resumed it five times."""
        text = skill_text()
        done = "council_manifest.py step {TICKER} assemble done"
        assert text.count(done) == 1
        assert "shutil.rmtree(tmp" not in text
        step8 = text.split("# Step 8 — Assemble", 1)[1]
        cleanup = step8.split("### Step 8.6", 1)[1]
        assert "! -name manifest.json ! -name verdict.md" in cleanup   # the dashboard reads both
        assert step8.index("PYEOF") < step8.index(done)


class TestAssembleOrder:
    """Deleting the folder before the mark let a resume re-assemble from nothing
    and republish an empty report; marking before the index left a `done` job with
    a stale corpus index that the runner never resumes."""

    @property
    def step8(self):
        return skill_text().split("# Step 8 — Assemble", 1)[1].split("### Step 9:", 1)[0]

    def _cleanup_command(self):
        block = self.step8.split("### Step 8.6", 1)[1].split("```bash", 1)[1].split("```", 1)[0]
        return block[block.index("find "):].strip()

    def test_save_then_index_then_mark_then_cleanup(self):
        s = self.step8
        order = [s.index("deploy_memo_to_github_pages(paths"), s.index("scripts/build_corpus_index.py"),
                 s.index("step {TICKER} assemble done"), s.index(self._cleanup_command())]
        assert order == sorted(order)

    def test_the_save_block_deletes_nothing(self):
        block = self.step8.split("PYEOF", 2)[1]
        assert "shutil" not in block and "os.remove" not in block

    def test_the_index_still_runs_when_the_deploy_was_skipped(self):
        assert "even if the GitHub Pages deploy was skipped or denied" in self.step8.split(
            "### Step 8.5", 1)[1].split("step {TICKER} assemble done", 1)[0]

    def test_the_cleanup_keeps_what_the_dashboard_reads_and_can_run_twice(self, tmp_path):
        d = tmp_path / "ADBE"
        (d / "sub").mkdir(parents=True)
        for name in ("manifest.json", "verdict.md", "memo.md", ".hidden", "sub/inner.md"):
            (d / name).write_text("x", encoding="utf-8")
        for _ in range(2):
            r = subprocess.run(["bash", "-c", self._cleanup_command()], env=dict(os.environ, D=str(d)))
            assert r.returncode == 0
            assert sorted(os.listdir(d)) == ["manifest.json", "verdict.md"]

    def test_the_index_of_steps_names_the_cleanup(self):
        assert "| 8, 8.5, 8.6 |" in skill_text()

    def test_the_gate_pass_count_survives_the_cleanup_that_follows_the_mark(self, manifest, tmp_path):
        manifest.main(["x", "init", "ADBE"])
        for n in ("reality_check.md", "reality_check.pass2.md"):
            (tmp_path / "ADBE" / n).write_text("x", encoding="utf-8")
        manifest.main(["x", "step", "ADBE", "assemble", "done"])
        for n in ("reality_check.md", "reality_check.pass2.md"):
            (tmp_path / "ADBE" / n).unlink()
        manifest.main(["x", "step", "ADBE", "assemble", "done"])
        assert manifest.load("ADBE")["gate_passes"] == 2


class TestTheCodexBatchRunsInTheForeground:
    """KNSL 2026-09-16: the batch went out as a background Bash task, the
    orchestrator wrote "Waiting on the Codex batch." and ended its turn, and the
    headless session ended there with the manifest stuck on `experts`."""

    SENTENCE = ("Run this batch in the foreground with a 600000 ms timeout, not as a background "
                "task: in a headless run, a turn that ends while a background task is outstanding "
                "ends the session.")

    def test_the_batch_is_told_to_run_in_the_foreground_exactly_once(self):
        assert skill_text().count(self.SENTENCE) == 1

    def test_the_instruction_stands_immediately_before_the_batch_it_governs(self):
        after = skill_text().split(self.SENTENCE, 1)[1]
        assert after.lstrip().startswith("```bash")
        assert "for x in bezos:jeff_bezos" in after.split("```", 2)[1]


class TestPregateTagConvention:
    """refine-dossier.md prescribes '[SEARCH per Ahrefs]' and '[MEDIA per DOJ
    filings]'; the checker looked for the literal '[SEARCH]' and failed the
    ADBE 2026-09-12 memo on a correctly tagged input. And 7.69 was 'found in
    dossier as 8' — a whole-number rounding of a fractional value matched
    unrelated text."""

    def test_source_tag_with_per_clause_is_accepted(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "organic_arr", "value": 0.083,
                              "source": "[SEARCH per Finsee] ~8.3% organic ex-Semrush", "varied": []})
        status, _ = _run(tmp_path, led, dossier=DOSSIER + "third-party derivation ~8.3% organic\n")
        assert status["input:organic_arr"] == "OK"

    def test_dossier_pseudo_tag_is_not_a_source(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "discount_rate", "value": 0.09,
                              "source": "[DOSSIER] LOCAL COST OF EQUITY midpoint", "varied": []})
        status, _ = _run(tmp_path, led)
        assert status["input:discount_rate"] == "FAIL"

    def test_fractional_value_does_not_match_its_rounded_integer(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "owner_earnings_bn", "value": 7.69,
                              "source": "[CALC] TTM owner earnings", "varied": []})
        # dossier has "8" only as an unrelated number, never 7.69
        status, _ = _run(tmp_path, led, dossier="| 2025 | $1.94B | 8.2% |\nSBC $1.94B\n")
        assert status["input:owner_earnings_bn"] == "FAIL"

    def test_fractional_value_matches_when_actually_present(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "owner_earnings_bn", "value": 7.69,
                              "source": "[CALC] TTM owner earnings", "varied": []})
        status, _ = _run(tmp_path, led, dossier=DOSSIER)  # DOSSIER carries $7.69B
        assert status["input:owner_earnings_bn"] == "OK"


class TestPregateDerivedTag:
    """A value the synthesist computes from dossier inputs (GAAP EPS = TTM net
    income ÷ shares) cannot appear in the dossier. It is tagged DERIVED with
    its formula and is not checked for presence; the formula is the audit."""

    def test_derived_with_formula_is_accepted(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "gaap_eps_ttm", "value": 18.19,
                              "source": "DERIVED: $7.23B TTM net income [CALC] / 397.5M shares [SEC]", "varied": []})
        status, _ = _run(tmp_path, led)
        assert status["input:gaap_eps_ttm"] == "OK"

    def test_derived_without_formula_fails(self, tmp_path):
        led = _ledger()
        led["inputs"].append({"name": "gaap_eps_ttm", "value": 18.19, "source": "DERIVED", "varied": []})
        status, _ = _run(tmp_path, led)
        assert status["input:gaap_eps_ttm"] == "FAIL"


class TestPregateHeadlineSources:
    """Every required-growth row divides by owner_eps and every per-share figure
    divides by shares_m, yet the pre-gate checked the sourcing of the inputs
    list and never of those two. Munger flagged it on ADBE 2026-09-13: the
    ledger had no place to say where owner EPS came from."""

    def test_missing_owner_eps_source_fails(self, tmp_path):
        led = _ledger(); del led["owner_eps_source"]
        status, _ = _run(tmp_path, led)
        assert status["owner_eps_source"] == "FAIL"

    def test_missing_shares_source_fails(self, tmp_path):
        led = _ledger(); del led["shares_source"]
        status, _ = _run(tmp_path, led)
        assert status["shares_source"] == "FAIL"

    def test_owner_eps_derived_with_a_formula_passes(self, tmp_path):
        status, _ = _run(tmp_path, _ledger())
        assert status["owner_eps_source"] == "OK" and status["shares_source"] == "OK"

    def test_owner_eps_derived_without_a_formula_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(owner_eps_source="DERIVED"))
        assert status["owner_eps_source"] == "FAIL"

    def test_tagged_owner_eps_must_appear_in_the_dossier(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(owner_eps=99.99, owner_eps_source="[CALC] owner yield block"))
        assert status["owner_eps_source"] == "FAIL"

    def test_tagged_shares_found_in_the_dossier_pass(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(shares_m=413, shares_source="[SEC] 10-K cover"))
        assert status["shares_source"] == "OK"


class TestPregateConvergenceClaimNegation:
    """The ADBE 2026-09-12 draft-2 memo wrote 'a reader glancing at that column
    sees nine analysts converging on $180–$242 and concludes the council agreed
    on value' — and then refuted it. The check matched the description of the
    error as if it were the error."""

    REFUTING = ("A reader glancing at that column sees nine analysts converging on $180–$242 and "
                "concludes the council agreed on value. It did not: those nine numbers are one "
                "calculation, owner EPS divided by the hurdle, nine times.")
    ASSERTING = "This council agrees on value: every trigger lands in $180–250."

    def test_refuted_convergence_is_not_a_fail(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), prose=self.REFUTING)
        assert status.get("trigger_echo_claim") != "FAIL"

    def test_asserted_convergence_still_fails(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), prose=self.ASSERTING)
        assert status["trigger_echo_claim"] == "FAIL"


# --- validate_memo.py ---------------------------------------------------------

MEMO_HEADINGS = [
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


def _memo(ledger=None, **over):
    """A memo that satisfies every rule in skills/investor-memo.md for `ledger`."""
    L = dict(_ledger(), **(ledger or {}))
    body = {h: "Prose. " * 70 for h in MEMO_HEADINGS}
    body["## Valuation: the bet behind the price"] = (
        f"The central value is ${L['central_value']:.2f} [1; calculation]; the ceiling ${L['ceiling']:.2f} "
        f"and the floor ${L['floor']:.2f} [2; judgment] against a price of ${L['price']:.2f} [3; filing]. "
        + "Prose. " * 30)
    body["### Final investment view"] = (
        f"**Verdict: {L['verdict']} — {L['position_pct']}% position.** Prose about the franchise [4; media]. "
        + "Prose. " * 20)
    tags = " ".join(f"[{n}; {k}]" for n, k in enumerate(["filing", "calculation", "media", "search", "judgment"] * 3, 1))
    text = "# Acme as an investment\n*A subtitle*\n\nOpening paragraph " + tags + "\n\n"
    for h in MEMO_HEADINGS:
        text += f"{h}\n{body[h]}\n\n"
    for k, v in over.items():
        text = text.replace(k, v)
    return text


def _memo_run(tmp_path, memo, ledger=None):
    (tmp_path / "memo.md").write_text(memo)
    (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(dict(_ledger(), **(ledger or {})))}\n```\n")
    return _load("validate_memo").problems(str(tmp_path / "memo.md"), str(tmp_path / "verdict.md"))


class TestValidateMemo:
    """The memo is written by whichever model is available, so the format is
    checked mechanically before it is accepted: the headings the reader
    navigates by, the ledger's numbers, the verdict word, and citations."""

    def test_a_memo_that_follows_the_skill_has_no_problems(self, tmp_path):
        assert _memo_run(tmp_path, _memo()) == []

    def test_a_missing_heading_is_named(self, tmp_path):
        problems = _memo_run(tmp_path, _memo(**{"### Final investment view": "### Final view"}))
        assert any("### Final investment view" in p for p in problems)

    def test_the_ledger_price_points_must_appear(self, tmp_path):
        problems = _memo_run(tmp_path, _memo(**{"$282.00": "$285.00"}))
        assert any("ceiling" in p and "282" in p for p in problems)

    def test_a_rounded_price_point_in_prose_is_accepted(self, tmp_path):
        assert _memo_run(tmp_path, _memo(**{"$282.00": "$282"})) == []

    def test_the_verdict_word_must_match_the_ledger(self, tmp_path):
        problems = _memo_run(tmp_path, _memo(**{"Verdict: WAIT — 0% position": "Verdict: BUY — 0% position"}))
        assert any("verdict" in p.lower() and "WAIT" in p for p in problems)

    def test_too_few_citations_fails(self, tmp_path):
        memo = _memo()
        import re as _re
        memo = _re.sub(r"\[\d+; \w+\]", "", memo)
        problems = _memo_run(tmp_path, memo)
        assert any("citation" in p for p in problems)

    def test_a_memo_that_sprawls_fails(self, tmp_path):
        memo = _memo().replace("## Reading guide", "word " * 700 + "\n\n## Reading guide")
        problems = _memo_run(tmp_path, memo)
        assert any("too long" in p for p in problems)

    def test_too_long_says_how_much_to_cut_and_where_the_words_are(self, tmp_path):
        """BF-B, 2026-09-21: told only its total, the Claude memo writer cut
        one sentence per Edit for sixty edits, re-reading ~200K tokens each."""
        memo = _memo().replace("## Reading guide", "word " * 700 + "\n\n## Reading guide")
        too_long = next(p for p in _memo_run(tmp_path, memo) if "too long" in p)
        over = int(re.search(r"(\d+) words of reading", too_long).group(1)) - 1500
        assert f"cut at least {over}" in too_long
        assert re.search(r"longest sections: ## What you would own \(7\d\d\)", too_long)

    def test_citation_tags_and_the_source_list_are_not_reading(self, tmp_path):
        """The 2026-09-13 ADBE memo was 1,718 words by wc, 1,392 once the 83
        tags and the 199-word source list were set aside. The reader wanted
        1,500 words of reading; that is what is counted."""
        memo = _memo().replace("## Reading guide", "[3; filing] " * 300 + "\n\n## Reading guide")
        memo += "\n" + "source words " * 300
        assert not any("too long" in p for p in _memo_run(tmp_path, memo))

    def test_a_short_memo_fails(self, tmp_path):
        problems = _memo_run(tmp_path, _memo()[:3000])
        assert any("short" in p for p in problems)

    def test_cli_exit_code(self, tmp_path):
        (tmp_path / "memo.md").write_text(_memo())
        (tmp_path / "verdict.md").write_text(f"```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        r = subprocess.run([sys.executable, os.path.join(_SCRIPTS, "validate_memo.py"),
                            str(tmp_path / "memo.md"), str(tmp_path / "verdict.md")], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout
        (tmp_path / "memo.md").write_text("too short")
        r = subprocess.run([sys.executable, os.path.join(_SCRIPTS, "validate_memo.py"),
                            str(tmp_path / "memo.md"), str(tmp_path / "verdict.md")], capture_output=True, text=True)
        assert r.returncode == 1 and "MEMO: FAIL" in r.stdout

    def test_the_brief_names_every_figure_the_validator_will_look_for(self, tmp_path):
        """IBKR, 2026-10-03: both Codex drafts left out the ledger's 42.3 ceiling
        (and one the 35.3 floor) buried in a 37KB verdict. The brief is what
        the writer reads last: the numbers it will be graded on, by value."""
        L = _ledger()
        (tmp_path / "verdict.md").write_text(f"```json model_ledger\n{json.dumps(L)}\n```\n")
        r = subprocess.run([sys.executable, os.path.join(_SCRIPTS, "validate_memo.py"), "--brief",
                            str(tmp_path / "verdict.md")], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        for key in ("price", "central_value", "ceiling", "floor"):
            assert f"{L[key]:.2f}" in r.stdout
        assert f"Verdict: {L['verdict']} — {L['position_pct']:g}% position." in r.stdout
        assert "1,500" in r.stdout


class TestMemoCurrency:
    """DNP.WA, 2026-12-08: the brief told the writer to print the ledger price
    as $36.63, the memo printed złoty as dollars, and validation passed. The
    verdict's own price line ('Price PLN 36.63') names the currency, as it
    does for update-company."""

    PLN = {"price": 36.63, "central_value": 21.9, "ceiling": 20.5, "floor": 14.0,
           "governing": "hurdle", "zones": {"hurdle": {"floor": 14.0, "ceiling": 20.5},
                                            "band": {"floor": 16.0, "ceiling": 28.8}}}

    def _verdict(self, tmp_path, price_line, ledger):
        (tmp_path / "verdict.md").write_text(
            f"Date 2026-12-08. {price_line} [SEARCH]. All figures in PLN.\n"
            f"```json model_ledger\n{json.dumps(_ledger(**ledger))}\n```\n")
        return str(tmp_path / "verdict.md")

    def _pln_memo(self, sym):
        def m(v):
            return f"{sym}{v:.2f}" if sym == "$" else f"{sym} {v:.2f}"
        memo = _memo(self.PLN).replace(
            "## Valuation: the bet behind the price\n",
            "## Valuation: the bet behind the price\n"
            f"| Zone | Floor | Ceiling |\n| hurdle | {m(14.0)} | {m(20.5)} |\n| band | {m(16.0)} | {m(28.8)} |\n"
            "The hurdle zone governs.\n")
        for v in (21.9, 20.5, 14.0, 36.63):
            memo = memo.replace(f"${v:.2f}", m(v))
        return memo

    def test_brief_for_a_pln_ledger_prints_pln_not_dollars(self, tmp_path):
        out = _load("validate_memo").brief(self._verdict(tmp_path, "Price PLN 36.63", self.PLN))
        assert "PLN 36.63" in out and "PLN 20.50" in out and "PLN 14.00–PLN 20.50" in out
        assert not re.search(r"\$\d", out)

    def test_brief_for_a_dollar_ledger_is_unchanged(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        out = _load("validate_memo").brief(str(tmp_path / "verdict.md"))
        assert "- print the ledger price as $292.79 (prose may round to $293)" in out

    def test_a_pln_memo_that_prints_ledger_amounts_in_dollars_fails(self, tmp_path):
        verdict = self._verdict(tmp_path, "Price PLN 36.63", self.PLN)
        (tmp_path / "memo.md").write_text(self._pln_memo("$"))
        problems = _load("validate_memo").problems(str(tmp_path / "memo.md"), verdict)
        assert any("$36.63" in p and "PLN 36.63" in p for p in problems), problems

    def test_the_same_memo_in_pln_passes(self, tmp_path):
        verdict = self._verdict(tmp_path, "Price PLN 36.63", self.PLN)
        (tmp_path / "memo.md").write_text(self._pln_memo("PLN"))
        assert _load("validate_memo").problems(str(tmp_path / "memo.md"), verdict) == []

    def test_a_euro_brief_uses_the_symbol_unspaced(self, tmp_path):
        out = _load("validate_memo").brief(self._verdict(tmp_path, "Price €843.80", {"price": 843.8}))
        assert "€843.80" in out and not re.search(r"\$\d", out)


# --- verify_verdict.py --------------------------------------------------------

class TestVerifyVerdict:
    def test_bundle_collects_pregate_and_semantic_results(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        results = _load("verify_verdict").deterministic(str(tmp_path))
        names = {n for _, n, _ in results}
        assert "geometry" in names and "sizing" in names

    def test_report_ends_with_a_verdict_line(self, tmp_path):
        text = _load("verify_verdict").render([("OK", "geometry", "fine"), ("WARN", "sizing", "x")], {})
        assert text.rstrip().endswith("VERIFY: PASS — 0 FAIL, 1 WARN")

    def test_advisory_checks_write_the_verdict_and_memo_contradiction_reports_to_different_names(self, tmp_path):
        (tmp_path / "verdict.md").write_text("Plain prose with no measures worth pairing at all.")
        (tmp_path / "memo.md").write_text("Plain prose with no measures worth pairing at all.")
        vv = _load("verify_verdict")
        checks = vv.advisory_checks(str(tmp_path), "memo.md")
        fake_client = NS(system_one=lambda state, q: None)  # never called: no pairs in either file
        checks["contradictions"](fake_client)
        checks["memo_contradictions"](fake_client)
        assert (tmp_path / "jev_contradictions.md").exists()
        assert (tmp_path / "jev_contradictions.memo.md").exists()

    def test_main_with_a_trailing_memo_flag_and_no_value_returns_2(self, tmp_path):
        assert _load("verify_verdict").main(["verify_verdict.py", str(tmp_path), "--memo"]) == 2

    def test_a_memo_warn_line_matches_the_skills_grep_pattern(self):
        import re
        text = _load("verify_verdict").render([("WARN", "memo:sizing", "x")], {})
        assert re.search(r"^- (FAIL|WARN) .memo:", text, re.M)

    def test_bundle_reports_evidence_coverage_when_a_ledger_exists(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        (tmp_path / "evidence_ledger.json").write_text(json.dumps([{"id": "E001", "material": True, "numbers": [99.5], "text": "[SEC] x 99.5"}]))
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("WARN", "evidence_coverage", "1 material fact(s) neither used nor set aside: E001") in results

    def test_bundle_reports_info_when_no_ledger_exists(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("INFO", "evidence_coverage", "no evidence_ledger.json — coverage not checked") in results

    def test_unacknowledged_fact_conflicts_are_warned(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        (tmp_path / "argument_map.json").write_text(json.dumps({"claims": [], "dependencies": {}, "contradictions": [
            {"kind": "fact_conflict", "p": 0.8, "a": {"expert": "lynch", "text": "x"}, "b": {"expert": "warren_buffett", "text": "y"}}]}))
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("WARN", "argument_conflicts", "1 fact conflict(s) between experts not named in the verdict: lynch vs warren_buffett") in results

    def test_lowercase_jobs_does_not_count_as_the_expert_named(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Buffett approved. 200 jobs were cut across the division.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        (tmp_path / "argument_map.json").write_text(json.dumps({"claims": [], "dependencies": {}, "contradictions": [
            {"kind": "fact_conflict", "p": 0.8, "a": {"expert": "steve_jobs", "text": "x"}, "b": {"expert": "warren_buffett", "text": "y"}}]}))
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("WARN", "argument_conflicts", "1 fact conflict(s) between experts not named in the verdict: steve_jobs vs warren_buffett") in results

    def test_missing_verdict_file_does_not_raise_when_checking_argument_conflicts(self, tmp_path):
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        (tmp_path / "argument_map.json").write_text(json.dumps({"claims": [], "dependencies": {}, "contradictions": []}))
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("OK", "argument_conflicts", "0 fact conflict(s), all experts named") in results


class TestGatePassesCountsAppendedPasses:
    """Pass 2 appends `### Pass 2` to the same reality_check.md, so counting
    files alone recorded 1 for a two-pass run. The recorded steps are the
    other floor."""

    def test_two_recorded_passes_beat_a_single_reality_check_file(self, manifest, tmp_path):
        m = manifest.init("ADBE")
        (tmp_path / "ADBE").mkdir(exist_ok=True)
        (tmp_path / "ADBE" / "reality_check.md").write_text("pass 1\n### Pass 2\npass 2", encoding="utf-8")
        manifest.mark_step(m, "gate_pass1", "done")
        manifest.mark_step(m, "gate_pass2", "done")
        assert manifest.record_gate_passes("ADBE", m) == 2

    def test_a_single_pass_still_counts_one(self, manifest, tmp_path):
        m = manifest.init("ADBE")
        (tmp_path / "ADBE").mkdir(exist_ok=True)
        (tmp_path / "ADBE" / "reality_check.md").write_text("pass 1", encoding="utf-8")
        manifest.mark_step(m, "gate_pass1", "done")
        assert manifest.record_gate_passes("ADBE", m) == 1

    def test_a_higher_file_count_still_wins(self, manifest, tmp_path):
        m = manifest.init("ADBE")
        (tmp_path / "ADBE").mkdir(exist_ok=True)
        for n in ("reality_check.md", "reality_check.pass2.md", "reality_check.pass3.md"):
            (tmp_path / "ADBE" / n).write_text("x", encoding="utf-8")
        manifest.mark_step(m, "gate_pass1", "done")
        assert manifest.record_gate_passes("ADBE", m) == 3


class TestManifestNotes:
    """Step 8 empties the run folder, so Step 9 reads the shadow evidence out
    of the manifest instead of company_type.json and verification.md."""

    def test_a_note_survives_a_round_trip_to_disk(self, manifest):
        m = manifest.init("KNSL")
        manifest.note(m, "company_type", "insurer_pc 0.97")
        manifest.save("KNSL", m)
        assert manifest.load("KNSL")["notes"]["company_type"] == "insurer_pc 0.97"

    def test_a_second_note_joins_the_first_rather_than_replacing_it(self, manifest):
        m = manifest.init("KNSL")
        manifest.note(m, "company_type", "insurer_pc 0.97")
        manifest.note(m, "type_warns", "3")
        assert m["notes"] == {"company_type": "insurer_pc 0.97", "type_warns": "3"}

    def test_the_cli_stores_a_note_that_status_reports(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "KNSL"], env=env, check=True)
        subprocess.run([sys.executable, script, "note", "KNSL", "company_type", "insurer_pc 0.97"],
                       env=env, check=True)
        out = subprocess.run([sys.executable, script, "status", "KNSL"], env=env,
                             capture_output=True, text=True).stdout
        assert json.loads(out)["notes"]["company_type"] == "insurer_pc 0.97"

    def test_a_note_without_a_value_prints_usage_instead_of_raising(self, tmp_path):
        env = dict(os.environ, COUNCIL_ROOT=str(tmp_path))
        script = os.path.join(_SCRIPTS, "council_manifest.py")
        subprocess.run([sys.executable, script, "init", "KNSL"], env=env, check=True)
        result = subprocess.run([sys.executable, script, "note", "KNSL", "company_type"],
                                env=env, capture_output=True, text=True)
        assert result.returncode == 2


class TestVerifyVerdictConsoleSummary:
    """verification.md keeps the advisory Jev sections; stdout does not — on a
    live run they are thousands of tokens the caller then carries all turn."""

    def test_only_the_deterministic_rows_and_the_verify_line_are_printed(self):
        vv = _load("verify_verdict")
        text = vv.render([("WARN", "sizing", "x")], {"jev_tiers.md": "long advisory prose about tiers"})
        out = vv.summary(text)
        assert "- WARN `sizing`: x" in out
        assert "VERIFY: PASS — 0 FAIL, 1 WARN" in out
        assert "long advisory prose about tiers" not in out
        assert "## jev_tiers.md" not in out

    def test_the_file_still_carries_the_advisory_sections(self, tmp_path):
        vv = _load("verify_verdict")
        text = vv.render([("OK", "geometry", "fine")], {"jev_tiers.md": "long advisory prose about tiers"})
        assert "long advisory prose about tiers" in text

    def test_a_memo_warn_line_survives_the_summary_for_the_skills_grep(self):
        import re
        vv = _load("verify_verdict")
        out = vv.summary(vv.render([("WARN", "memo:sizing", "x")], {"jev_tiers.md": "prose"}))
        assert re.search(r"^- (FAIL|WARN) .memo:", out, re.M)


class TestArgumentConflictsWithAnUnknownExpert:
    def test_an_expert_with_no_name_pattern_counts_as_unnamed_rather_than_raising(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"Prose.\n```json model_ledger\n{json.dumps(_ledger())}\n```\n")
        (tmp_path / "all_summaries.md").write_text(SUMMARIES)
        (tmp_path / "refined_dossier.md").write_text(DOSSIER)
        (tmp_path / "argument_map.json").write_text(json.dumps({"claims": [], "dependencies": {}, "contradictions": [
            {"kind": "fact_conflict", "p": 0.8, "a": {"expert": "the_quant", "text": "x"},
             "b": {"expert": "warren_buffett", "text": "y"}}]}))
        results = _load("verify_verdict").deterministic(str(tmp_path))
        assert ("WARN", "argument_conflicts",
                "1 fact conflict(s) between experts not named in the verdict: the_quant vs warren_buffett") in results


class TestTheGateStrikesValuesBeforeItBranches:
    """The striking used to live in the revision, so an immediate PASS handed
    the memo writer a review still carrying the reviewer's own numbers (ADBE
    pass 3 found its "18x-20x band" copied in verbatim)."""


    @property
    def step6(self):
        text = skill_text()
        return text.split("# Step 6 — Reality Check GATE", 1)[1].split("# Step 7 —", 1)[0]

    def test_jev_findings_runs_in_item_1_before_either_branch(self):
        item1 = self.step6.split("\n2. **PASS", 1)[0]
        assert "gate_policy.py findings $D/reality_check.md" in item1
        assert "jev_findings.py $D" in item1
        assert item1.index("gate_policy.py findings") < item1.index("jev_findings.py $D")

    def test_item_1_says_what_to_do_about_a_parse_mismatch(self):
        item1 = self.step6.split("\n2. **PASS", 1)[0]
        assert "PARSE MISMATCH" in item1 and "fix `findings.json` to match" in item1

    def test_the_revision_forwards_the_findings_file_not_the_review_by_eye(self):
        item3 = self.step6.split("\n3. **REJECT", 1)[1].split("\n4. **Verify", 1)[0]
        assert "from `findings.json`" in item3
        assert "by eye" in item3 and "never re-typed by eye" in item3

    def test_item_4_still_reruns_jev_findings_after_the_revision(self):
        item4 = self.step6.split("\n4. **Verify", 1)[1].split("\n5. **`PASS_BY_VERIFICATION`", 1)[0]
        assert "jev_findings.py $D" in item4
        assert "cache key includes `verdict.md`" in item4

    def test_the_verification_append_is_a_command_not_an_instruction(self):
        item5 = self.step6.split("\n5. **`PASS_BY_VERIFICATION`", 1)[1]
        assert '### Verification of the revision"; cat $D/findings.md' in item5
        assert "grep -E '^(VERIFY:|- (FAIL|WARN))' $D/verification.md" in item5
        assert ">> $D/reality_check.md" in item5


class TestGateDoneIsRecordedOnEveryEndingBranch:
    """`decide` can still call for pass 2, so recording `gate done` next to it
    marked a gate finished that had not finished."""


    @property
    def step6(self):
        text = skill_text()
        return text.split("# Step 6 — Reality Check GATE", 1)[1].split("# Step 7 —", 1)[0]

    def test_item_4_does_not_record_the_gate_as_done(self):
        item4 = self.step6.split("\n4. **Verify", 1)[1].split("\n5. **`PASS_BY_VERIFICATION`", 1)[0]
        assert "gate done" in item4 and "Do **not** record `gate done` here" in item4
        assert "Record `step {TICKER} gate done`" not in item4

    def test_the_immediate_pass_and_both_late_branches_each_record_it(self):
        item2 = self.step6.split("\n2. **PASS", 1)[1].split("\n3. **REJECT", 1)[0]
        item5 = self.step6.split("\n5. **`PASS_BY_VERIFICATION`", 1)[1]
        assert "step {TICKER} gate done" in item2
        assert item5.count("step {TICKER} gate done") == 4      # PASS_BY_VERIFICATION, pass 2's PASS and REJECT, corrections


class TestTheRevisionBranchCountsItsVerificationRounds:
    """Item 2's REVISE path never recorded verify_fail_rounds, so a bundle that
    would not clear there could not trigger the rule that exists for it."""

    COUNTER = "council_manifest.py counter {TICKER} verify_fail_rounds N"

    def _step6(self):
        return skill_text().split("# Step 6 — Reality Check GATE", 1)[1].split("# Step 7 —", 1)[0]

    def test_item_2_records_the_counter_the_way_item_4_does(self):
        step6 = self._step6()
        item2 = step6.split("\n2. **PASS", 1)[1].split("\n3. **REJECT", 1)[0]
        item4 = step6.split("\n4. **Verify", 1)[1].split("\n5. **`PASS_BY_VERIFICATION`", 1)[0]
        assert self.COUNTER in item4 and self.COUNTER in item2

    def test_item_2_records_it_before_decide_reads_it(self):
        item2 = self._step6().split("\n2. **PASS", 1)[1].split("\n3. **REJECT", 1)[0]
        assert item2.index(self.COUNTER) < item2.index("gate_policy.py decide $D")


class TestPass2HasAnEdgeForEitherResult:
    """After PREMIUM_PASS_2 the skill defined only a REJECT, and `decide` does not
    run after pass 2, so a PASS with MAJORs had no written next step."""

    @property
    def pass2(self):
        step6 = skill_text().split("# Step 6 — Reality Check GATE", 1)[1].split("# Step 7 —", 1)[0]
        return step6.split("\n5. **`PASS_BY_VERIFICATION`", 1)[1].split("**`PREMIUM_PASS_2`** →", 1)[1].split(
            "**`PUBLISH_WITH_CORRECTIONS`** →", 1)[0]

    @property
    def edge(self):
        return self.pass2.split("**Pass 2's PASS**", 1)[1].split("**Pass 2's REJECT**", 1)[0]

    def test_a_pass_writes_style_notes_records_the_gate_and_goes_to_step_7(self):
        edge = self.edge
        assert edge.index("gate_policy.py style-notes $D") < edge.index("step {TICKER} gate done") < edge.index("Step 7")

    def test_pass_2_majors_join_the_corrections_block_and_no_third_review_runs(self):
        edge = self.edge
        assert "MAJOR" in edge and "`EDITOR'S CORRECTIONS` block" in edge
        assert "caps premium passes at 2" in edge and "third review" in edge

    def test_a_reject_also_ends_the_gate_and_goes_to_step_7(self):
        reject = self.pass2.split("**Pass 2's REJECT**", 1)[1]
        assert "step {TICKER} gate done" in reject and "Step 7" in reject

    def test_findings_are_not_reparsed_after_pass_2_and_the_cap_guards_a_resume(self):
        assert "PARSE MISMATCH" in self.pass2
        assert "guard for a resumed run" in self.pass2 and "`decide`" in self.pass2

    @pytest.mark.parametrize("command,expected", [
        (r"sed -n '/### Result/,\$p' \$D/reality_check\.md \| grep -m1 -E '[^']+'", "REJECT — 1 FATAL"),
        (r"sed -n '/### Pass 2/,\$p' \$D/reality_check\.md \| grep -E '[^']+' \| tail -1", "PASS — 0 FATAL"),
    ])
    def test_the_commands_that_read_a_result_pick_the_right_pass(self, tmp_path, command, expected):
        (tmp_path / "reality_check.md").write_text(
            "### Findings\n**FATAL — A.** x\n\n### Result\n`REJECT — 1 FATAL: a.`\n\n"
            "### Pass 2\n**MAJOR — B.** y\n\n### Result\n`PASS — 0 FATAL. 1 MAJOR.`\n", encoding="utf-8")
        found = re.search(command, skill_text()).group(0)
        out = subprocess.run(["bash", "-c", found], env=dict(os.environ, D=str(tmp_path)),
                             capture_output=True, text=True).stdout
        assert expected in out and len(out.strip().splitlines()) == 1

    def test_item_2_honours_the_cap_rather_than_reading_it_as_a_pass(self):
        step6 = skill_text().split("# Step 6 — Reality Check GATE", 1)[1]
        item2 = step6.split("\n2. **PASS", 1)[1].split("\n3. **REJECT", 1)[0]
        assert "`PUBLISH_WITH_CORRECTIONS`" in item2
        assert "Any other decision" not in item2


class TestTheGateChecksTheManifestBeforeDoingWork:
    """A resumed run comes back to `gate` and used to walk item 1 from the top:
    snapshot over the baseline, launch pass 1 again, re-mark `gate_pass1 started`."""

    @property
    def step6(self):
        return skill_text().split("# Step 6 — Reality Check GATE", 1)[1].split("# Step 7 —", 1)[0]

    @property
    def rule(self):
        return self.step6.split("**On arrival", 1)[1].split("\n1. **Pass 1.**", 1)[0]

    def test_the_resume_rule_stands_at_the_top_of_the_numbered_flow(self):
        assert self.step6.index("**On arrival") < self.step6.index("\n1. **Pass 1.**")
        assert "council_manifest.py status {TICKER}" in self.rule

    def test_a_done_pass_is_never_launched_again(self):
        assert "`gate_pass1` is already `done`" in self.rule
        assert "`gate_pass2` is already `done`" in self.rule
        assert self.rule.count("do not launch") == 2

    def test_the_files_name_the_point_to_continue_from(self):
        rule = self.rule
        assert "`findings.json` is missing" in rule                 # findings parsed
        assert "cmp -s $D/verdict.pass1.md $D/verdict.md" in rule   # revision
        assert "item 4" in rule                                     # verification, then decide

    def test_a_resume_never_reparses_findings_it_already_has(self):
        assert "never re-run `findings` over a `findings.json` that exists" in self.rule

    def test_a_resume_does_not_append_the_verification_summary_twice(self):
        assert "### Verification of the revision" in self.rule

    def test_the_snapshot_is_said_to_keep_an_existing_baseline(self):
        item1 = self.step6.split("\n1. **Pass 1.**", 1)[1].split("\n2. **PASS", 1)[0]
        assert "keeps an existing baseline" in item1


class TestTheShadowEvidenceOutlivesTheRunFolder:
    """Step 8 empties /tmp/silicon_council/{TICKER}, so Step 9 reporting out of
    company_type.json and verification.md reported nothing at all."""


    def test_step_1_notes_the_company_type_after_classifying(self):
        text = skill_text()
        step1 = text.split("# Step 1 — Build Dossier", 1)[1].split("# Step 2 —", 1)[0]
        assert "classify_company.py {TICKER}" in step1
        assert "council_manifest.py note {TICKER} company_type" in step1
        assert step1.index("classify_company.py {TICKER}") < step1.index("note {TICKER} company_type")

    def test_step_7_notes_the_type_warning_count_from_the_memo_bundle(self):
        text = skill_text()
        step7 = text.split("# Step 7 — Investor Memo", 1)[1].split("### Step 7b:", 1)[0]
        assert "council_manifest.py note {TICKER} type_warns" in step7
        assert "grep -c '^- WARN .type:'" in step7
        # `grep -c || echo 0` prints "0\n0" on a zero match, because grep -c prints
        # its own 0 and still exits 1; the count has to come through a variable.
        assert '"${N:-0}"' in step7 and "|| echo 0" not in step7

    def test_step_9_reads_both_notes_from_the_manifest_not_the_deleted_files(self):
        text = skill_text()
        step9 = text.split("### Step 9: Report to User", 1)[1]
        assert "council_manifest.py status {TICKER}" in step9
        assert "notes.company_type" in step9 and "notes.type_warns" in step9
        assert "`company_type.json`'s `primary`" not in step9


class TestCodexMemoGetsARetryBeforeFallingToClaude:
    """KNSL's last two runs failed the Codex leg only on length — the first
    Codex draft is worth a second try with the validator's own feedback
    before paying for the Claude leg."""


    def _step7(self):
        text = skill_text()
        return text.split("# Step 7 — Investor Memo", 1)[1].split("### Step 7b:", 1)[0]

    def test_the_failed_first_draft_is_moved_aside_before_retrying(self):
        step7 = self._step7()
        claude_leg = step7.index("**Claude leg")
        assert "memo.codex-draft1.md" in step7[:claude_leg]

    def test_the_retry_carries_the_validators_feedback_as_a_fifth_input(self):
        step7 = self._step7()
        claude_leg = step7.index("**Claude leg")
        assert "INPUT 6: validator feedback on your first draft" in step7[:claude_leg]

    def test_only_a_second_codex_failure_falls_through_to_the_claude_leg(self):
        step7 = self._step7()
        claude_leg = step7.index("**Claude leg")
        assert step7.index("memo.codex-draft1.md") < claude_leg
        assert step7.index("INPUT 6: validator feedback on your first draft") < claude_leg


class TestExpertsFullFileReplacesTwelveIndividualReads:
    """The synthesist and the reviewer each used to Read all twelve expert
    reports individually, re-sending the whole context on every call. One
    concatenated file lets both read everything with one Read call."""


    def _text(self):
        return skill_text()

    def _step4(self):
        text = self._text()
        return text.split("# Step 4 —", 1)[1].split("# Step 5 —", 1)[0]

    def _step5(self):
        text = self._text()
        return text.split("# Step 5 —", 1)[1].split("# Step 6 —", 1)[0]

    def _step6(self):
        text = self._text()
        return text.split("# Step 6 —", 1)[1].split("# Step 7 —", 1)[0]

    def test_step_4_writes_the_concatenated_experts_file_after_all_summaries(self):
        step4 = self._step4()
        assert "all_summaries.md" in step4
        assert "experts_full.md" in step4
        assert "=== EXPERT REPORT:" in step4
        assert step4.index("all_summaries.md") < step4.index("experts_full.md")

    def test_step_5_points_the_synthesist_at_the_one_file_not_twelve_paths(self):
        step5 = self._step5()
        assert "experts_full.md" in step5
        assert "read in full with the Read tool from" in step5
        assert "{jeff_bezos,warren_buffett,michael_burry,tim_cook,steve_jobs,psychologist," \
               "sherlock,futurist,biologist,historian,anthropologist,lynch}.md" not in step5
        # all_summaries.md and argument_map.md stay as indexes
        assert "all_summaries.md" in step5
        assert "argument_map.md" in step5

    def test_step_5_keeps_the_f42_knsl_needle_intact(self):
        step5 = self._step5()
        assert 'On KNSL the synthesis called the moat "entirely broker-side"' in step5

    def test_step_6_item_1_names_experts_full_for_the_reviewer(self):
        step6 = self._step6()
        assert "experts_full.md" in step6


class TestStep6BuildsOneGateBundleForTheReviewer:
    """Step 6 item 1 used to hand the Reality Check five separate files by
    name; one `gate_bundle.md` concatenation lets it Read them in one call."""


    def _step6(self):
        text = skill_text()
        return text.split("# Step 6 —", 1)[1].split("# Step 7 —", 1)[0]

    def test_gate_bundle_is_written_before_launching_the_reality_check(self):
        step6 = self._step6()
        item1 = step6.split("1. **Pass 1.**", 1)[1]
        assert "gate_bundle.md" in item1
        assert item1.index("gate_bundle.md") < item1.index("Launch the Reality Check (Opus) with:")

    def test_the_bundle_concatenates_the_expected_files_with_guards(self):
        step6 = self._step6()
        bundle_cmd = step6.split("```bash", 1)[1].split("```", 1)[0]
        for name in ("verification.md", "argument_map.md"):
            assert name in bundle_cmd
        assert "[ -f" in bundle_cmd
        assert ": >" in bundle_cmd
        assert "=== FILE:" in bundle_cmd

    def test_the_reviewer_input_sentence_names_verdict_bundle_and_experts_full(self):
        step6 = self._step6()
        item1 = step6.split("1. **Pass 1.**", 1)[1].split("2. **PASS", 1)[0]
        assert "verdict.md" in item1
        assert "gate_bundle.md" in item1
        assert "experts_full.md" in item1
        assert "every known data-quality defect" in item1
        assert "strongest available counter-argument" in item1

    def test_the_summaries_are_not_bundled_beside_the_reports_that_contain_them(self):
        """BF-B: the reviewer read all_summaries.md in the bundle and then
        experts_full.md in full, which carries every ---SUMMARY--- block."""
        step6 = self._step6()
        bundle_cmd = step6.split("```bash", 1)[1].split("```", 1)[0]
        assert "all_summaries.md" not in bundle_cmd
        item1 = step6.split("1. **Pass 1.**", 1)[1].split("2. **PASS", 1)[0]
        assert "`experts_full.md`, Read in full" in item1

    def test_the_f21_adbe_needle_survives(self):
        step6 = self._step6()
        assert 'on ADBE pass 3 found its own "18x–20x band" copied into the memo verbatim' in step6


class TestStep5RecordsSynthesisDone:
    """Step 5 recorded `synthesis started` but never `synthesis done`, so a
    resumed or watching orchestrator could not tell the step had finished
    until the whole pipeline ended."""


    def _step5(self):
        text = skill_text()
        return text.split("# Step 5 —", 1)[1].split("# Step 6 —", 1)[0]

    def test_synthesis_done_is_recorded_after_verify_verdict(self):
        step5 = self._step5()
        assert "verify_verdict.py" in step5
        assert "synthesis done" in step5
        assert step5.index("verify_verdict.py") < step5.index("synthesis done")


class TestStep6Item2RevisesOnSubstantiveMajors:
    """A PASS with a MAJOR finding used to go straight to Step 7 even though
    reality-check.md says a MAJOR must be fixed before publication. Item 2
    now branches on gate_policy.py majors: zero substantive MAJORs still
    goes straight through, but any MAJOR that survives wording-only
    filtering earns one cheap revision, verified the same way item 5 verifies
    a pass-2 revision."""


    def _step6(self):
        text = skill_text()
        return text.split("# Step 6 —", 1)[1].split("# Step 7 —", 1)[0]

    def _item2(self):
        step6 = self._step6()
        return step6.split("2. **PASS", 1)[1].split("3. **REJECT", 1)[0]

    def test_item2_branches_on_gate_policy_majors(self):
        item2 = self._item2()
        assert "gate_policy.py majors $D" in item2

    def test_the_zero_majors_path_still_goes_straight_to_step_7(self):
        item2 = self._item2()
        assert "style-notes" in item2
        assert "gate done" in item2
        assert "Step 7" in item2

    def test_the_revision_path_never_instructs_a_verdict(self):
        item2 = self._item2()
        assert "SendMessage" in item2
        assert "never instructing a verdict" in item2

    def test_the_revision_is_verified_and_decided_like_a_pass_2_revision(self):
        item2 = self._item2()
        assert "verify_verdict.py" in item2
        assert "jev_findings.py" in item2
        assert "gate_policy.py decide" in item2
        assert "PREMIUM_PASS_2" in item2
        assert "PASS_BY_VERIFICATION" in item2

    def test_the_two_paths_are_unambiguous(self):
        item2 = self._item2()
        assert "&&" in item2 and "||" in item2


class TestGatePolicyMajorsSubcommand:
    """scripts/gate_policy.py gains a `majors DIR` subcommand for Step 6
    item 2's branch."""

    SCRIPT = os.path.join(_ROOT, "scripts", "gate_policy.py")

    def test_majors_is_documented_and_wired_into_the_cli(self):
        text = open(self.SCRIPT, encoding="utf-8").read()
        assert "majors" in text
        assert '"majors"' in text


class TestStep3cIsASonnetSubagent:
    """BF-B, 2026-09-20: the orchestrator's own context peaked at 234K tokens,
    re-sent on ~64 turns, because Step 3c had it read ~30K tokens of dossier
    material and write the refined dossier itself. Moving that write into a
    backgroundless Sonnet subagent keeps the carrying off the orchestrator
    while the judgment work (Step 3.4's neutrality pass) stays in this
    session, on the text the subagent reports back."""


    def _step3(self):
        text = skill_text()
        return text.split("# Step 3 — Refine Dossier", 1)[1].split("### Step 3.4:", 1)[0]

    def test_3c_launches_one_sonnet_subagent(self):
        step3 = self._step3()
        threec = step3.split("**3c", 1)[1]
        assert 'model: "sonnet"' in threec
        assert "run_in_background: false" in threec or "run_in_background: False" in threec

    def test_3c_no_longer_has_the_orchestrator_write_the_dossier_in_this_session(self):
        step3 = self._step3()
        threec = step3.split("**3c", 1)[1]
        assert "Claude, this session" not in threec

    def test_3c_tells_the_subagent_which_files_to_read_and_write(self):
        step3 = self._step3()
        threec = step3.split("**3c", 1)[1]
        assert "refine-dossier.md" in threec
        assert "dossier_blocks.md" in threec
        assert "narrative_brief.md" in threec
        assert "dossier_narrative.md" in threec
        assert "forensic_brief.md" in threec
        assert "raw_forensic.txt" in threec
        assert "refined_dossier.md" in threec

    def test_3c_still_strips_the_verdict_label_and_keeps_the_net_income_cross_check(self):
        step3 = self._step3()
        threec = step3.split("**3c", 1)[1]
        assert "📝 VERDICT:" in threec
        assert "net-income cross-check" in threec or "net income cross-check" in threec

    def test_3c_reports_back_only_the_byte_count_and_the_moat_types_line(self):
        step3 = self._step3()
        threec = step3.split("**3c", 1)[1]
        assert "byte count" in threec
        assert "MOAT TYPES:" in threec

    def test_step_3_4_keeps_the_acn_registry_needle_intact(self):
        text = skill_text()
        step34 = text.split("### Step 3.4:", 1)[1].split("# Step 3.5 —", 1)[0]
        assert 'On ACN the dossier said *"the current data favours the bull"*' in step34
class TestSubagentsRunInTheForeground:
    """BF-B: subagents launched with run_in_background: true never report their
    own token usage back to the orchestrator, so the metrics the dashboard
    needs are never captured, and in a headless run a turn that ends while a
    background task is outstanding ends the whole session."""


    def test_the_skill_contains_no_backgrounded_subagent_launch(self):
        text = skill_text()
        assert "run_in_background: true" not in text

    def test_step_4_group_b_runs_in_the_foreground(self):
        text = skill_text()
        step4 = text.split("# Step 4 —", 1)[1].split("# Step 5 —", 1)[0]
        group_b = step4.split("**Group B", 1)[1]
        assert "run_in_background: false" in group_b.split("\n\n", 1)[0]

    def test_step_4_explains_why_foreground_calls_matter(self):
        text = skill_text()
        step4 = text.split("# Step 4 —", 1)[1].split("# Step 5 —", 1)[0]
        assert "usage in the tool result" in step4
        assert "ends a headless session" in step4

    def test_step_5_munger_runs_in_the_foreground(self):
        text = skill_text()
        step5 = text.split("# Step 5 —", 1)[1].split("# Step 6 —", 1)[0]
        assert "run_in_background: false" in step5

    def test_step_7_claude_leg_runs_in_the_foreground(self):
        text = skill_text()
        step7 = text.split("# Step 7 — Investor Memo", 1)[1].split("### Step 7b:", 1)[0]
        assert "run_in_background: false" in step7

    def test_step_7b_explainers_run_in_the_foreground(self):
        text = skill_text()
        step7b = text.split("### Step 7b:", 1)[1].split("# Step 8 —", 1)[0]
        assert "run_in_background: false" in step7b


class TestTheSkillIsAnIndexPlusOneFilePerStep:
    """BF-B, 2026-09-20: the whole 73KB skill was loaded at invocation and
    carried on every one of ~64 turns. The index stays resident; each step
    file is Read only when the orchestrator reaches that step."""

    INDEX = os.path.join(_ROOT, "skills", "analyze-company.md")

    def test_the_resident_index_fits_in_twelve_kilobytes(self):
        assert os.path.getsize(self.INDEX) <= 12 * 1024

    @pytest.mark.parametrize("name", _STEP_FILES)
    def test_each_step_file_exists_and_opens_with_its_step_heading(self, name):
        path = os.path.join(_STEP_DIR, name)
        assert os.path.exists(path), path
        assert open(path, encoding="utf-8").read().startswith("# Step "), name

    @pytest.mark.parametrize("name", _STEP_FILES)
    def test_the_index_pipeline_table_names_every_step_file(self, name):
        assert name in open(self.INDEX, encoding="utf-8").read()

    def test_the_step_directory_holds_nothing_the_index_does_not_name(self):
        found = sorted(os.path.basename(p) for p in glob.glob(os.path.join(_STEP_DIR, "*.md")))
        assert found == _STEP_FILES

    def test_the_index_tells_the_orchestrator_to_read_a_step_file_when_it_reaches_it(self):
        text = open(self.INDEX, encoding="utf-8").read()
        assert "Read the step file with the Read tool when you reach it" in text
        assert "never read ahead" in text


class TestLongCodexCallsStayInTheForeground:
    """DSY.PA and NVO, 2026-09-23: the orchestrator ran the Codex memo with a
    300s Bash timeout, the tool moved it to the background, the turn ended,
    and the headless process exited — a resume and a context reload each run."""

    def _rules(self):
        return open(os.path.join(_ROOT, "skills", "analyze-company.md"), encoding="utf-8").read() \
            .split("## RULES FOR EVERY STEP", 1)[1].split("### Step 0", 1)[0]

    def test_every_codex_call_gets_the_ten_minute_bash_timeout(self):
        assert "`timeout` of 600000" in self._rules()

    def test_a_backgrounded_call_is_waited_for_before_the_turn_ends(self):
        rules = self._rules()
        assert "moved to the background" in rules and "never end your turn" in rules


class TestCodexSolIsTheSixGeneration:
    """Codex 0.155 (2026-09-23) lists gpt-5.6-sol as "Older coding model";
    gpt-6-sol became the workhorse; since 2026-10-06 the experts run on
    gpt-6.1-sol and the memo on gpt-6-astra."""

    def test_no_step_pins_the_old_sol(self):
        assert "gpt-5.6-sol" not in skill_text()

    def test_the_condense_steps_stay_on_luna(self):
        """Measured 2026-09-23 on NVO's analysis (same prompt, 60KB): luna kept
        281 source numbers, gpt-6-sol 195 at low effort and 211 at medium —
        it writes tighter, and a condense step exists to keep every number.
        2026-10-03, IBKR's forensic dump, two samples each: gpt-6-luna kept
        89 and 93 of 201 source numbers, gpt-5.6-luna (now listed "older")
        exactly the same — so the current luna, before the old one retires."""
        assert skill_text().count("-m gpt-6-luna -c model_reasoning_effort=low") == 3
        assert "gpt-5.6-luna" not in skill_text()

    def test_the_preflight_checks_the_model_the_run_uses(self):
        src = open(os.path.join(_SCRIPTS, "codex_preflight.py"), encoding="utf-8").read()
        assert '"gpt-6.1-sol"' in src and '"gpt-6-sol"' not in src and "gpt-5.6-luna" not in src

    def test_the_experts_run_on_gpt_6_1_sol(self):
        """Pre-registered A/B, RMS.PA, 2026-10-06, Buffett/Burry/Psychologist,
        two samples per model: format passed 5/6 on both, 0 unsourced numbers
        on both, blind mean rank 2.0 for gpt-6.1-sol vs 3.0 for gpt-6-sol, at
        1.30x the median latency. Low confidence: one dossier, and 6.1's 44%
        longer output may have swayed the ranking."""
        assert "-m gpt-6.1-sol -c model_reasoning_effort=high" in skill_text()
        assert "-m gpt-6-sol" not in skill_text()

    def test_both_memo_drafts_run_on_astra_with_the_brief_last(self):
        """IBKR, 2026-10-03, same inputs: gpt-6-sol ran 110–153 words over the
        1,500 ceiling in all three drafts, with the brief or without; gpt-6-astra
        passed. Two calls a run fit Plus's astra allowance, and an exhausted
        allowance leaves an empty file, which the Claude leg already catches."""
        memo = open(os.path.join(_ROOT, "skills", "analyze-company", "08-memo.md"), encoding="utf-8").read()
        assert memo.count("-m gpt-6-astra") == 2 and "-sol" not in memo
        assert memo.count("validate_memo.py --brief") == 2


class TestTheContaminationGuardReadsTheSubjectNotPeers:
    """RMS.PA, 2026-10-06: 2 of 12 expert calls, on both gpt-6-sol and
    gpt-6.1-sol, returned only "ERROR: Dossier contamination — expected RMS.PA,
    found Kering." The dossier quoted Kering as a peer. The guard must fire on
    a dossier whose subject is another company, never on a named peer."""

    def _guard(self):
        return skill_text().split("GUARD:", 1)[1].split("\n\n", 1)[0]

    def test_the_guard_fires_only_when_the_subject_is_another_company(self):
        guard = self._guard()
        assert "SUBJECT" in guard and "header, ticker or company-name line" in guard
        assert "contains data for a different company" not in guard

    def test_peers_never_trigger_it(self):
        guard = self._guard()
        assert "Peers, competitors, acquirers or comparables" in guard and "never contamination" in guard
        assert "A peer comparison naming Kering in a Hermès dossier is not contamination." in guard


class TestTheFranchiseBandReadsReturnsNotOnlyMargins:
    """CSU.TO 2026-09-24: a serial acquirer with organisational switching costs
    and recurring maintenance revenue was held to the 18x Quality band because
    its operating margin is 15%, not 35%. Pricing power can show in returns on
    capital instead — but only if acquired goodwill is in the denominator."""

    def _criterion(self):
        text = open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()
        section = text.split("## FRANCHISE PREMIUM TESTS", 1)[1].split("\n## ", 1)[0]
        return section.split("\n2. ", 1)[1].split("\n3. ", 1)[0]

    def test_a_high_return_on_capital_can_stand_in_for_a_high_margin(self):
        criterion = self._criterion()
        assert "35%" in criterion and "OR" in criterion and "ROIC" in criterion

    def test_the_return_on_capital_counts_acquired_goodwill(self):
        assert "goodwill" in self._criterion().lower()


class TestTheFranchiseTestsHaveBrandAndFranchisorRoutes:
    """RMS.PA 2026-10-06: Hermès passed 1 of 4 franchise-premium tests and its
    band (Quality 10-18x owner EPS = €357-643) sat below its hurdle zone
    (€911-1,076). Tests 3 and 4 described software platforms only, so a luxury
    house, a consumer brand or a franchisor could never pass them (LVMH 1 of 4;
    Ferrari, the case that started the band, would fail both). Each test now has
    routes; the platform route is unchanged, and a route without a sourced
    figure is UNPROVEN, which fails."""

    def _section(self):
        text = open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()
        return text.split("## FRANCHISE PREMIUM TESTS", 1)[1].split("\n## ", 1)[0]

    def _test(self, n):
        return self._section().split(f"\n{n}. ", 1)[1].split(f"\n{n + 1}. ", 1)[0]

    def test_the_heading_no_longer_limits_the_tests_to_platform_monopolies(self):
        text = open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()
        assert "PLATFORM MONOPOLIES" not in text

    def test_the_margin_route_is_the_route_for_a_markup_moat(self):
        two = self._test(2)
        assert "markup moat" in two and "luxury" in two
        assert "ROIC" in two and "goodwill" in two and "CSU.TO" in two

    def test_recurring_revenue_counts_franchise_royalties_and_rents_as_contracts(self):
        three = self._test(3)
        assert ">75%" in three and "subscriptions, contracts" in three
        assert "royalties and rents under multi-year franchise agreements count as contracts" in three

    def test_brand_demand_exceeding_supply_needs_two_years_of_sourced_scarcity(self):
        three = self._test(3)
        assert "demand exceeding supply" in three
        assert "waitlists, allocation, order books or sold-out production" in three and "2+ years" in three

    def test_repeat_demand_needs_three_years_of_retention_data(self):
        three = self._test(3)
        assert "repeat demand" in three and "retention or repeat-purchase" in three and "3+ years" in three

    def test_organizational_switching_costs_remain_a_route(self):
        assert "organizational (multi-month migration)" in self._test(4)

    def test_price_led_growth_without_a_price_volume_split_is_unproven(self):
        four = self._test(4)
        assert "price/mix increases at or above local inflation for 3+ years" in four
        assert "volumes flat or growing" in four
        assert "Without a price versus volume split" in four and "UNPROVEN" in four

    def test_a_network_or_density_moat_needs_a_figure_in_the_economics(self):
        four = self._test(4)
        assert "network or density moat" in four and "sourced figure" in four

    def test_each_result_names_its_route_and_unproven_fails(self):
        section = self._section()
        assert "name the route and cite the figure, or write UNPROVEN" in section
        assert "UNPROVEN counts as a fail" in section

    def test_the_ledger_example_lists_each_test_with_its_route(self):
        text = open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()
        band = json.loads(text.split("```json model_ledger\n", 1)[1].split("```", 1)[0])["zones"]["band"]
        tests = band["premium_tests"]
        assert [t["test"] for t in tests] == [1, 2, 3, 4]
        assert all(t["result"] in ("pass", "fail", "unproven") and t["route"] and t["evidence"] for t in tests)
        assert band["premium_tests_passed"] == sum(t["result"] == "pass" for t in tests)

    def test_reality_check_grades_a_route_used_for_the_wrong_business(self):
        text = open(os.path.join(_ROOT, "skills", "reality-check.md"), encoding="utf-8").read()
        assert "A franchise-premium route used for the wrong business type" in text
        assert "the ROIC route for a markup moat" in text
        assert "is MAJOR; FATAL if it flips which zone governs" in text


class TestFranchiseTestTwoHasABrandRoute:
    """RACE 2026-10-06: Ferrari's EBIT is about 28% and its gross margin about
    52%, so it can never clear the 35% operating-margin bar, which is a software
    number. Under the strict test its hurdle ceiling ($230) governs; with all four
    tests passed the band ceiling would be about $338. The brand route reads the
    markup in gross margin: operating >=25% AND gross >=50%, both sourced, 3+
    years. The >35% margin route and the ROIC route are unchanged."""

    def _two(self):
        text = open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()
        section = text.split("## FRANCHISE PREMIUM TESTS", 1)[1].split("\n## ", 1)[0]
        return section.split("\n2. ", 1)[1].split("\n3. ", 1)[0]

    def test_the_brand_route_reads_three_year_averages_with_floors(self):
        """RACE 2026-10-08: filed gross 51.7/50.1/49.8 — an each-year >=50% bar
        failed a strengthening brand by 0.2 points. The route reads the 3-year
        average, and a per-year floor stops one good year hiding a bad one."""
        two = self._two()
        assert "brand route" in two
        assert ("over the latest 3 fiscal years, the **average** gross margin is ≥50% and no single year "
                "is below 48%, **AND** the **average** operating margin is ≥25% and no single year is below 23%") in two
        assert "both sustained 3+ years" not in two

    def test_munger_prints_the_three_years_and_both_averages(self):
        assert "print the three years of both margins and both averages" in self._two()

    def test_the_average_rule_cites_the_ferrari_incident(self):
        assert ("RACE, 2026-10-08: gross 51.7/50.1/49.8 — an each-year bar failed a strengthening brand by "
                "0.2 points; the average reads the franchise, the floor stops one good year hiding a bad one.") in self._two()

    def test_the_brand_route_is_for_physical_markup_moats(self):
        two = self._two()
        assert "luxury, autos and branded consumer goods" in two

    def test_the_brand_route_reads_only_sourced_figures(self):
        two = self._two()
        assert "filing or [CALC] from filed numbers; not media" in two

    def test_missing_years_on_the_brand_route_are_unproven_and_fail(self):
        two = self._two()
        assert "Fewer than 3 sourced years is UNPROVEN, and UNPROVEN fails" in two
        assert "All three years must be sourced" in two

    def test_the_incident_is_cited(self):
        assert ("RACE, 2026-10-06: EBIT ~28%, gross ~52%; the 35% bar is a software number — "
                "the brand route reads the markup in gross margin.") in self._two()

    def test_the_margin_and_roic_routes_are_unchanged(self):
        two = self._two()
        assert "operating margins >35%" in two
        assert "ROIC >20% with acquired goodwill and intangibles in invested capital" in two
        assert "a markup moat on the ROIC route is a misuse" in two

    def test_reality_check_grades_a_misused_brand_route(self):
        text = open(os.path.join(_ROOT, "skills", "reality-check.md"), encoding="utf-8").read()
        assert ("The test-2 brand route used for a software or capital-light business is MAJOR; FATAL if it "
                "flips which zone governs. Re-check the brand route's 3-year averages (gross ≥50%, operating ≥25%) "
                "and floors (no year below 48% gross or 23% operating) against the dossier: a missing sourced year "
                "or a floor breach is MAJOR; FATAL if it flips which zone governs.") in text


class TestAFinishedRunIsNeverResumed:
    """YUMC 2026-09-26: the dashboard re-queued a ticker whose manifest was
    complete. The headless session judged a rerun not worth it, asked the user
    whether to reuse the old analysis, and exited in three minutes; the job
    was marked done with the previous day's verdict."""

    def _rule(self):
        return skill_text().split("**Resume or clean slate.**", 1)[1].split("Every step below records itself twice", 1)[0]

    def test_a_manifest_with_assemble_done_starts_a_clean_slate(self):
        rule = self._rule()
        assert "`assemble`" in rule and "clean slate" in rule

    def test_the_skill_never_stops_to_ask_whether_to_rerun(self):
        assert "never ask" in self._rule().lower()


class TestAMovedZoneIsExplained:
    """MC.PA 2026-10-04: a re-run's buy zone can move a long way on a changed
    hurdle alone (the EUR risk-free fix moves LVMH's), and a reader comparing
    runs cannot tell a new fact from a new method unless the memo names which
    one moved it."""

    def _text(self):
        return open(os.path.join(_ROOT, "skills", "munger-synthesis.md"), encoding="utf-8").read()

    def test_a_ceiling_move_beyond_twenty_percent_requires_a_why_paragraph(self):
        text = self._text()
        assert "PRIOR COUNCIL RUN" in text and "20%" in text
        assert "Why the zone moved" in text

    def test_the_paragraph_names_a_changed_fact_or_a_changed_method(self):
        text = self._text()
        assert "FACT" in text and "METHOD" in text and "defect" in text


class TestTheLocalHurdleStartsFromTheLocalRate:
    """MC.PA 2026-10-04: a EUR valuation discounted at a USD risk-free rate."""

    def test_refine_dossier_builds_a_non_usd_hurdle_on_the_local_ten_year(self):
        text = open(os.path.join(_ROOT, "skills", "refine-dossier.md"), encoding="utf-8").read()
        section = text.split("### LOCAL COST OF EQUITY", 1)[1].split("\n### ", 1)[0]
        assert "LOCAL ({CUR}) COST OF EQUITY" in section
        assert "never the US 10-year" in section


class TestPerpetualGrowthIsCappedInTheHurdlesCurrency:
    """NESN.SW 2026-10-05: a CHF cost of equity of 4.70% against a USD-ish 3%
    perpetual growth leaves a 1.7-point spread, ~59x cash. Growth must be in the
    hurdle's currency and no faster than that currency's risk-free rate."""

    def _read(self, name):
        return open(os.path.join(_ROOT, "skills", name), encoding="utf-8").read()

    def test_munger_and_refine_cap_g_at_the_local_rate_in_the_hurdles_currency(self):
        for name in ("munger-synthesis.md", "refine-dossier.md"):
            text = self._read(name)
            assert "PERPETUAL GROWTH CAP" in text, name
            assert "same currency as the hurdle" in text, name
            assert "4.70%" in text, name

    def test_reality_check_grades_a_currency_or_cap_breach_major(self):
        text = self._read("reality-check.md")
        assert "hurdle and perpetual growth in different currencies, or g above the local cap" in text


# --- two buy zones, one governs ----------------------------------------------

HURDLE_ZONE = {"floor": 175.0, "ceiling": 282.0, "central_value": 313.0}
QUALITY_BAND = {"floor": 186.20, "ceiling": 335.16, "multiple_low": 10, "multiple_high": 18, "premium_tests_passed": 3}
FRANCHISE_BAND = {"floor": 260.68, "ceiling": 465.50, "multiple_low": 14, "multiple_high": 25, "premium_tests_passed": 4}
RF_DOSSIER = DOSSIER + PASSTHROUGH_BLOCKS + "    US 10-year: 4.20% [LIVE: ^TNX]\n"


def _band_return(**over):
    base = {"buy_at": 465.50, "eps_cagr": 0.08, "eps_cagr_source": "JUDGMENT — central scenario, see §4",
            "exit_multiple": 25, "horizon_years": 5, "annual_return": 0.08}
    base.update(over)
    return base


def _hurdle_governs(**over):
    return _ledger(governing="hurdle", zones={"hurdle": dict(HURDLE_ZONE), "band": dict(QUALITY_BAND)}, **over)


def _band_governs(**over):
    base = dict(governing="band", zones={"hurdle": dict(HURDLE_ZONE), "band": dict(FRANCHISE_BAND)},
                central_value=465.50, ceiling=465.50, floor=260.68, margin_of_safety=0,
                verdict="BUY", position_pct=3, sizing_basis={"conviction": "Moderate", "unresolved": [], "cap_pct": 3},
                band_ceiling_implied_return=_band_return(),
                risk_free=0.042, risk_free_source="[CALC] COST OF EQUITY INPUTS: US 10-year 4.20%")
    base.update(over)
    return _ledger(**base)


class TestPregateTwoZonesOneGoverns:
    """RACE, 2026-10-05: April's 18–25× band gave $290–400, the October hurdle
    $170–230; MC.PA's ceiling went from €395 at 18x to €330 on the EUR hurdle.
    The user's decision: both methods, visible. The band may govern only when
    all four franchise-premium tests pass and buying at its ceiling still earns
    the local risk-free rate; the ledger's ceiling/floor are the governing zone's."""

    def test_a_ledger_without_zones_is_checked_exactly_as_before(self, tmp_path):
        status, _ = _run(tmp_path, _ledger(), dossier=RF_DOSSIER)
        assert not any(n.startswith(("zones", "governing", "band_", "risk_free")) for n in status)

    def test_the_hurdle_governing_with_both_zones_consistent_passes(self, tmp_path):
        status, _ = _run(tmp_path, _hurdle_governs(), dossier=RF_DOSSIER)
        assert "FAIL" not in status.values(), status
        assert status["zones"] == "OK" and status["governing"] == "OK"

    def test_zones_without_a_governing_word_fail(self, tmp_path):
        led = _hurdle_governs()
        del led["governing"]
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["zones"] == "FAIL"

    def test_a_ledger_ceiling_that_is_not_the_governing_zones_fails(self, tmp_path):
        led = _hurdle_governs()
        led["zones"]["hurdle"]["ceiling"] = 290.0
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["zones"] == "FAIL"

    def test_the_band_zone_is_owner_eps_times_its_multiples(self, tmp_path):
        led = _hurdle_governs()
        led["zones"]["band"]["ceiling"] = 372.40   # 20x, not the 18x it declares
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_zone"] == "FAIL"

    def test_the_band_governing_without_all_four_premium_tests_fails(self, tmp_path):
        led = _band_governs()
        led["zones"]["band"]["premium_tests_passed"] = 3
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["governing"] == "FAIL"

    def test_the_band_governing_with_all_four_tests_and_a_return_above_risk_free_passes(self, tmp_path):
        status, results = _run(tmp_path, _band_governs(), dossier=RF_DOSSIER)
        assert status["governing"] == "OK" and status["band_return"] == "OK", results
        assert status["geometry"] == "OK" and status["zones"] == "OK" and status["risk_free_source"] == "OK"

    def test_a_band_ceiling_returning_less_than_the_risk_free_rate_cannot_govern(self, tmp_path):
        led = _band_governs(band_ceiling_implied_return=_band_return(eps_cagr=0.05, exit_multiple=20, annual_return=0.0042))
        status, results = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_return"] == "OK", results
        assert status["governing"] == "FAIL"

    def test_the_implied_return_is_recomputed(self, tmp_path):
        led = _band_governs(band_ceiling_implied_return=_band_return(exit_multiple=20, annual_return=0.08))  # 3.3%, not 8%
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_return"] == "FAIL"

    def test_the_implied_return_buys_at_the_band_ceiling(self, tmp_path):
        r = (25 * 18.62 * 1.08 ** 5 / 400.0) ** 0.2 - 1
        led = _band_governs(band_ceiling_implied_return=_band_return(buy_at=400.0, annual_return=round(r, 4)))
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_return"] == "FAIL"

    def test_the_implied_return_may_not_exit_above_the_band(self, tmp_path):
        r = (30 / 25) ** 0.2 * 1.08 - 1
        led = _band_governs(band_ceiling_implied_return=_band_return(exit_multiple=30, annual_return=round(r, 4)))
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_return"] == "FAIL"

    def test_all_four_tests_passing_requires_the_implied_return_and_the_risk_free_rate(self, tmp_path):
        led = _band_governs()
        del led["band_ceiling_implied_return"], led["risk_free"]
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["band_return"] == "FAIL"

    def test_the_risk_free_rate_is_sourced_like_an_input(self, tmp_path):
        led = _band_governs(risk_free=0.031, risk_free_source="[CALC] COST OF EQUITY INPUTS: US 10-year 3.10%")
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["risk_free_source"] == "FAIL"


def _premium_tests(*results):
    return [{"test": i + 1, "result": r, "route": "operating margin", "evidence": "41% op margin 2022-2025 [SEC]"}
            for i, r in enumerate(results)]


class TestPregatePremiumTestsAddUp:
    """RMS.PA 2026-10-06: Hermès passed 1 of 4 franchise-premium tests and its
    band (€357-643) sat below its hurdle (€911-1,076). The tests now carry
    routes, and an UNPROVEN route fails. When the ledger lists the four tests,
    the count Munger typed must be the number that passed, so the band cannot
    govern on a count the list does not support. Old ledgers pass unchanged."""

    def test_a_count_matching_the_listed_passes_is_ok(self, tmp_path):
        led = _band_governs()
        led["zones"]["band"]["premium_tests"] = _premium_tests("pass", "pass", "pass", "pass")
        status, results = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["premium_tests"] == "OK" and status["governing"] == "OK", results

    def test_an_unproven_route_does_not_count_as_a_pass(self, tmp_path):
        led = _band_governs()
        led["zones"]["band"]["premium_tests"] = _premium_tests("pass", "pass", "pass", "unproven")
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["premium_tests"] == "FAIL"

    def test_the_list_must_hold_the_four_tests(self, tmp_path):
        led = _hurdle_governs()
        led["zones"]["band"]["premium_tests"] = _premium_tests("pass", "pass", "pass")
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["premium_tests"] == "FAIL"

    def test_a_result_must_be_pass_fail_or_unproven(self, tmp_path):
        led = _hurdle_governs()
        led["zones"]["band"]["premium_tests"] = _premium_tests("pass", "pass", "pass", "partial")
        status, _ = _run(tmp_path, led, dossier=RF_DOSSIER)
        assert status["premium_tests"] == "FAIL"

    def test_a_ledger_without_the_list_is_checked_as_before(self, tmp_path):
        status, _ = _run(tmp_path, _hurdle_governs(), dossier=RF_DOSSIER)
        assert "premium_tests" not in status and "FAIL" not in status.values()


class TestValidateMemoTwoZones:
    """RACE, 2026-10-05: the hurdle zone and the April band zone differ by
    $170 at the ceiling. The reader sees both and which one governs."""

    def _memo_with_zones(self, band_ceiling="$335.16", govern="The hurdle zone governs."):
        table = (f"\n| Zone | Floor | Ceiling |\n|---|---|---|\n| Hurdle | $175.00 | $282.00 |\n"
                 f"| Band (10–18x) | $186.20 | {band_ceiling} |\n\n{govern}\n")
        return _memo().replace("## Valuation: the bet behind the price\n",
                               "## Valuation: the bet behind the price\n" + table, 1)

    def test_a_memo_with_both_zones_and_the_governing_one_named_passes(self, tmp_path):
        assert _memo_run(tmp_path, self._memo_with_zones(), _hurdle_governs()) == []

    def test_the_other_zones_ceiling_must_appear(self, tmp_path):
        problems = _memo_run(tmp_path, self._memo_with_zones(band_ceiling="$340.00"), _hurdle_governs())
        assert any("band" in p and "335.16" in p for p in problems), problems

    def test_the_valuation_section_names_the_governing_zone(self, tmp_path):
        problems = _memo_run(tmp_path, self._memo_with_zones(govern="Both are shown."), _hurdle_governs())
        assert any("govern" in p for p in problems), problems

    def test_without_zones_the_memo_is_checked_as_before(self, tmp_path):
        assert _memo_run(tmp_path, _memo(), _ledger()) == []

    def test_the_brief_lists_both_zones_and_the_governing_one(self, tmp_path):
        (tmp_path / "verdict.md").write_text(f"```json model_ledger\n{json.dumps(_hurdle_governs())}\n```\n")
        r = subprocess.run([sys.executable, os.path.join(_SCRIPTS, "validate_memo.py"), "--brief",
                            str(tmp_path / "verdict.md")], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert "335.16" in r.stdout and "282.00" in r.stdout
        assert "hurdle zone governs" in r.stdout


class TestTwoBuyZonesOneGoverns:
    """RACE, 2026-10-05: April's 18–25× band gave $290–400, the October hurdle
    $170–230. MC.PA went from €395 (18x) to €330 on the EUR hurdle. The user
    chose both methods, visible: two prices for one business, one governs."""

    def _read(self, name):
        return open(os.path.join(_ROOT, "skills", name), encoding="utf-8").read()

    def test_munger_states_the_governing_rule(self):
        text = self._read("munger-synthesis.md")
        assert "The band zone may govern only if all four franchise-premium tests pass." in text
        assert "A band ceiling implying less than the local risk-free rate cannot govern; the hurdle zone governs." in text
        assert "Otherwise the hurdle zone governs." in text

    def test_munger_says_the_zones_are_not_witnesses_for_each_other(self):
        text = self._read("munger-synthesis.md")
        assert "two prices for one business under two stated philosophies" in text
        assert "not independent witnesses" in text

    def test_the_band_is_one_table_not_scattered_rules(self):
        text = self._read("munger-synthesis.md")
        assert text.count("15x-18x") == 1 and text.count("18x-25x") == 1

    def test_the_ledger_example_carries_both_zones(self):
        text = self._read("munger-synthesis.md")
        ledger = json.loads(text.split("```json model_ledger\n", 1)[1].split("```", 1)[0])
        assert ledger["governing"] == "hurdle"
        assert set(ledger["zones"]) == {"hurdle", "band"}
        assert ledger["ceiling"] == ledger["zones"]["hurdle"]["ceiling"]

    def test_the_reality_check_grades_a_wrong_governing_choice(self):
        text = self._read("reality-check.md")
        assert ("band governing without all four franchise-premium tests, or with a ceiling return below "
                "the local risk-free rate, is MAJOR; FATAL if it decides the verdict") in text
        assert "two zones presented as corroborating each other" in text

    def test_the_memo_prints_both_zones_and_names_the_governing_one(self):
        text = self._read("investor-memo.md")
        assert "Zone | Floor | Ceiling" in text and "governs" in text

    def test_step_9_reports_both_zones(self):
        step9 = skill_text().split("### Step 9: Report to User", 1)[1]
        assert "both zones" in step9 and "governs" in step9
