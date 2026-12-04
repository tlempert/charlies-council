#!/usr/bin/env python3
"""An independent second opinion on an update, from a model that never saw the draft.

    crosscheck.py DIR

Reads DIR/old_ledger.json, facts.md, move.json and price.json (the live price, a
market fact; never inputs.json or decision.json) and asks one model at a time,
Codex then Gemini then Claude Opus, to recompute per-share owner earnings and say whether the thesis still stands.
The first rung that returns a parseable answer wins. Writes DIR/crosscheck.json
(`{"rung": None}` when every rung is down) and each rung's raw output to
DIR/crosscheck.<rung>.txt. A timeout, a non-zero exit, empty output or
unparseable output all mean "unavailable"; exit codes alone are never trusted.
"""
import json
import math
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

RUNGS = ("codex", "gemini", "claude")
GEMINI_MODEL = "gemini-3.1-pro-preview"   # default; the GEMINI_MODEL env var overrides it at call time
TIMEOUT = 600
OUTCOMES = ("holds", "revised", "rerun")
KEYS = ("owner_eps", "owner_eps_arithmetic", "outcome", "reasons")
INPUTS = (("old_ledger.json", "The council's old ledger"),
          ("facts.md", "Fresh facts, each tagged by source"),
          ("move.json", "How the price has moved since"))

INSTRUCTIONS = """You are an independent analyst checking an update to an investment report. \
You have not seen the updater's draft and must not guess at it.

1. Re-derive the per-share owner earnings yourself, following the formula in the old ledger's \
`owner_eps_source`, using only fresh facts tagged [SEC] or [COMPANY]. Ignore anything else.
2. Judge whether the council's thesis still stands given the facts and the price move.

Answer with exactly one JSON object and nothing after it:
{"owner_eps": number, "owner_eps_arithmetic": string, "outcome": "holds"|"revised"|"rerun", "reasons": [string]}
Choose the outcome by these exact definitions:
- "holds": re-derive owner_eps from the fresh [SEC]/[COMPANY] facts, scale the old zone by new owner_eps \
/ old owner_eps, and the verdict word is unchanged while the ceiling moved within 5%.
- "revised": the scaled ceiling moved more than 5%, or the price crossed the ceiling so the verdict word \
changes by the ceiling rule (BUY at or below the ceiling, WAIT or HOLD above it).
- "rerun": the thesis itself is in question: a top risk the council named has happened, a CEO or CFO change, \
a deal larger than 25% of market cap, a guidance cut, a restatement, or a fact that contradicts a JUDGMENT input.
Price moves alone never make "revised", and neither do price-dependent figures such as yields or \
required-growth tables. The zone moves only with owner_eps."""


def prompt(d):
    parts = [INSTRUCTIONS]
    for name, label in INPUTS:
        path = os.path.join(d, name)
        if os.path.exists(path):
            with open(path) as f:
                parts.append(f"## {label} ({name})\n{f.read()}")
    price = os.path.join(d, "price.json")
    if os.path.exists(price):
        with open(price) as f:
            parts.append(f"## The live price today\n{json.load(f)['price']}")
    return "\n\n".join(parts)


def parse(text):
    """The last JSON object in `text` carrying the answer keys and a valid outcome."""
    decoder, found, i = json.JSONDecoder(), None, text.find("{")
    while i != -1:
        try:
            obj, _ = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if (isinstance(obj, dict) and all(k in obj for k in KEYS) and obj["outcome"] in OUTCOMES
                and isinstance(obj["owner_eps"], (int, float)) and not isinstance(obj["owner_eps"], bool)
                and math.isfinite(obj["owner_eps"])):
            found = obj
        i = text.find("{", i + 1)
    return found


def _exec(cmd, stdin, cwd=None):
    """stdout of the command, or "" when it timed out, is missing or failed."""
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                           timeout=TIMEOUT, cwd=cwd)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def _codex_bin():
    if os.environ.get("CX"):
        return os.environ["CX"]
    try:
        r = subprocess.run(["bash", os.path.join(HERE, "codex_bin.sh")], capture_output=True,
                           text=True, timeout=TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return r.stdout.strip()


def _ask(rung, text, d):
    if rung == "codex":
        binary = _codex_bin()
        if not binary:
            return ""
        out = os.path.join(d, "crosscheck.codex.txt")
        if os.path.exists(out):
            os.remove(out)
        _exec([binary, "exec", "-", "-m", "gpt-6.1-sol", "-c", "model_reasoning_effort=high",
               "--sandbox", "read-only", "--skip-git-repo-check", "--output-last-message", out], text)
        if not os.path.exists(out):
            return ""
        with open(out) as f:
            return f.read()
    with tempfile.TemporaryDirectory() as empty:
        if rung == "gemini":
            cmd = ["gemini", "--skip-trust", "-m", os.environ.get("GEMINI_MODEL", GEMINI_MODEL), "-p",
                   "Follow the instructions in the input on stdin and answer exactly as it asks."]
        else:
            cmd = ["claude", "-p", "--model", "opus", "--strict-mcp-config",
                   "--tools", ""]
            # No --no-session-persistence: on Claude Code 2.1.336 (2026-12) it makes -p print nothing.
        answer = _exec(cmd, text, cwd=empty)
    with open(os.path.join(d, f"crosscheck.{rung}.txt"), "w") as f:
        f.write(answer)
    return answer


def run(d, rungs=RUNGS):
    text, result = prompt(d), {"rung": None}
    for rung in rungs:
        answer = parse(_ask(rung, text, d))
        if answer:
            result = dict(answer, rung=rung)
            break
    with open(os.path.join(d, "crosscheck.json"), "w") as f:
        json.dump(result, f, indent=2)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(json.dumps(run(sys.argv[1])))
