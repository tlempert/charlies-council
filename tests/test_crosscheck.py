"""The cross-check ladder, with fake codex/gemini/claude scripts standing in.

No real model is called: each rung is a shell script on PATH (codex via CX)
that prints a canned answer. What is exercised for real is the subprocess
plumbing, the parsing, and the fall-through order.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import crosscheck  # noqa: E402

GOOD = {"owner_eps": 12.5, "owner_eps_arithmetic": "10 + 2.5", "outcome": "holds", "reasons": ["ok"]}
SENTINEL = "DRAFT-SENTINEL-7731"


def fake(path, stdout="", exit_code=0):
    path.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf '%s' '{stdout}'\nexit {exit_code}\n")
    path.chmod(0o755)
    return str(path)


def fake_codex(path, answer, exit_code=0):
    """Codex writes its answer to the --output-last-message file, not stdout."""
    path.write_text(
        "#!/bin/sh\nOUT=\n"
        'while [ $# -gt 0 ]; do [ "$1" = "--output-last-message" ] && OUT="$2"; shift; done\n'
        f"cat >/dev/null\nprintf '%s' '{answer}' > \"$OUT\"\nexit {exit_code}\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    d = tmp_path / "update"
    d.mkdir()
    (d / "old_ledger.json").write_text(json.dumps({"owner_eps": 10, "owner_eps_source": "FCF / shares"}))
    (d / "facts.md").write_text("[SEC] revenue 100")
    (d / "move.json").write_text("{}")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("CX", raising=False)
    return bindir, d, monkeypatch


def test_first_rung_that_answers_wins(env):
    bindir, d, mp = env
    mp.setenv("CX", fake_codex(bindir / "codex", ""))
    fake(bindir / "gemini", json.dumps(GOOD))
    got = crosscheck.run(str(d))
    assert got["rung"] == "gemini" and got["owner_eps"] == 12.5
    assert json.loads((d / "crosscheck.json").read_text())["rung"] == "gemini"
    assert (d / "crosscheck.gemini.txt").exists()


def test_codex_answer_comes_from_the_output_file(env):
    bindir, d, mp = env
    mp.setenv("CX", fake_codex(bindir / "codex", json.dumps(GOOD)))
    assert crosscheck.run(str(d))["rung"] == "codex"


def test_prose_answer_falls_through(env):
    bindir, d, mp = env
    mp.setenv("CX", fake_codex(bindir / "codex", "I think the thesis holds."))
    fake(bindir / "gemini", "", exit_code=1)
    fake(bindir / "claude", json.dumps(GOOD))
    assert crosscheck.run(str(d))["rung"] == "claude"


def test_all_down_is_rung_none(env):
    bindir, d, mp = env
    mp.setenv("CX", str(bindir / "missing"))
    fake(bindir / "gemini", "", exit_code=1)
    fake(bindir / "claude", "no json here")
    assert crosscheck.run(str(d)) == {"rung": None}
    assert json.loads((d / "crosscheck.json").read_text()) == {"rung": None}


def test_prompt_is_blind_to_the_draft(env):
    _, d, _ = env
    (d / "inputs.json").write_text(json.dumps({"note": SENTINEL}))
    (d / "decision.json").write_text(json.dumps({"note": SENTINEL}))
    text = crosscheck.prompt(str(d))
    assert SENTINEL not in text
    assert "FCF / shares" in text and "[SEC] revenue 100" in text


def test_prompt_leaves_out_missing_files(env):
    _, d, _ = env
    (d / "move.json").unlink()
    assert "move.json" not in crosscheck.prompt(str(d))


def test_parse_takes_last_json_object():
    first = dict(GOOD, outcome="rerun")
    text = f"draft {json.dumps(first)} then final:\n```json\n{json.dumps(GOOD)}\n```"
    assert crosscheck.parse(text)["outcome"] == "holds"


def test_parse_rejects_bad_outcome_or_missing_keys():
    assert crosscheck.parse(json.dumps(dict(GOOD, outcome="maybe"))) is None
    assert crosscheck.parse('{"owner_eps": 1}') is None
    assert crosscheck.parse("") is None


def test_timeout_counts_as_unavailable(env):
    bindir, d, mp = env
    mp.setenv("CX", str(bindir / "missing"))
    (bindir / "gemini").write_text("#!/bin/sh\nexec sleep 60\n")
    (bindir / "gemini").chmod(0o755)
    fake(bindir / "claude", json.dumps(GOOD))
    mp.setattr(crosscheck, "TIMEOUT", 1.5)
    assert crosscheck.run(str(d))["rung"] == "claude"


def argv_spy(path, dump, answer, codex=False):
    """Fake that records argv and stdin, then answers."""
    body = f'#!/bin/sh\nprintf "%s\\n" "$@" > "{dump}.argv"\ncat > "{dump}.stdin"\n'
    if codex:
        body = ('#!/bin/sh\nOUT=\nfor a in "$@"; do [ "$P" = "--output-last-message" ] && OUT="$a"; P="$a"; done\n'
                f'printf "%s\\n" "$@" > "{dump}.argv"\ncat > "{dump}.stdin"\n'
                f"printf '%s' '{answer}' > \"$OUT\"\n")
    else:
        body += f"printf '%s' '{answer}'\n"
    path.write_text(body)
    path.chmod(0o755)
    return str(path)


def test_each_rung_gets_its_exact_argv_and_the_prompt_on_stdin(env, tmp_path):
    bindir, d, mp = env
    mp.setenv("GEMINI_MODEL", "g-test")
    bad = "nope"
    mp.setenv("CX", argv_spy(bindir / "codex", tmp_path / "cx", bad, codex=True))
    argv_spy(bindir / "gemini", tmp_path / "gm", bad)
    argv_spy(bindir / "claude", tmp_path / "cl", json.dumps(GOOD))
    assert crosscheck.run(str(d))["rung"] == "claude"
    out = str(d / "crosscheck.codex.txt")
    assert (tmp_path / "cx.argv").read_text().split("\n")[:-1] == [
        "exec", "-", "-m", "gpt-6.1-sol", "-c", "model_reasoning_effort=high", "--sandbox",
        "read-only", "--skip-git-repo-check", "--output-last-message", out]
    gm = (tmp_path / "gm.argv").read_text().split("\n")[:-1]
    assert gm[:4] == ["--skip-trust", "-m", "g-test", "-p"] and len(gm) == 5
    assert (tmp_path / "cl.argv").read_text().split("\n")[:-1] == [
        "-p", "--model", "opus", "--strict-mcp-config", "--tools", ""]
    want = crosscheck.prompt(str(d))
    for k in ("cx", "gm", "cl"):
        assert (tmp_path / f"{k}.stdin").read_text() == want


@pytest.mark.parametrize("eps", ["12.5", None, True, [1]])
def test_parse_needs_a_real_number_for_owner_eps(eps):
    assert crosscheck.parse(json.dumps(dict(GOOD, owner_eps=eps))) is None


def test_parse_accepts_a_negative_owner_eps():
    assert crosscheck.parse(json.dumps(dict(GOOD, owner_eps=-2.0)))["owner_eps"] == -2.0


def test_prompt_states_the_decision_rules_the_consumer_uses(env):
    _, d, _ = env
    text = crosscheck.prompt(str(d))
    assert "within 5%" in text and "more than 5%" in text
    assert "Price moves alone never make \"revised\"" in text
    assert "required-growth" in text and "moves only with owner_eps" in text
    assert "guidance cut" in text and "restatement" in text


@pytest.mark.parametrize("eps", ["NaN", "Infinity", "-Infinity"])
def test_parse_rejects_a_non_finite_owner_eps(eps):
    text = json.dumps(dict(GOOD, owner_eps=0)).replace('"owner_eps": 0', f'"owner_eps": {eps}')
    assert eps in text and crosscheck.parse(text) is None


def test_a_non_finite_answer_falls_through_to_the_next_rung(env):
    bindir, d, monkeypatch = env
    nan = json.dumps(dict(GOOD, owner_eps=0)).replace('"owner_eps": 0', '"owner_eps": NaN')
    monkeypatch.setenv("CX", fake_codex(bindir / "codex", nan))
    fake(bindir / "gemini", json.dumps(GOOD))
    assert crosscheck.run(str(d))["rung"] == "gemini"


def test_prompt_carries_the_live_price_when_price_json_exists(env):
    _, d, _ = env
    (d / "price.json").write_text(json.dumps({"price": 301.12}))
    assert "301.12" in crosscheck.prompt(str(d))


def test_prompt_works_without_price_json(env):
    _, d, _ = env
    text = crosscheck.prompt(str(d))
    assert "price.json" not in text and "FCF / shares" in text
