"""What the running analysis has finished so far, read from its own manifest.

`scripts/council_manifest.py` is the writer; this is a reader that must never
raise. The manifest is rewritten in place by the pipeline, so a read can land
mid-write and simply has to say "nothing yet".
"""
import json
import os
import time
from pathlib import Path

#: The eleven steps of skills/analyze-company.md, in the order it runs them.
STEPS = [
    ("dossier", "Dossier"),
    ("forensic", "Forensic search"),
    ("condense", "Condense"),
    ("refine", "Refine dossier"),
    ("threats", "Moat threats"),
    ("experts", "Expert council"),
    ("synthesis", "Munger synthesis"),
    ("gate", "Reality Check gate"),
    ("memo", "Investor memo"),
    ("reports", "Reports (optional)"),
    ("assemble", "Assemble & save"),
]
STEP_NAMES = [name for name, _ in STEPS]

#: The council's seating order, so the worker table does not reshuffle on reload.
EXPERTS = ["jeff_bezos", "warren_buffett", "michael_burry", "tim_cook", "steve_jobs",
           "psychologist", "sherlock", "futurist", "biologist", "historian",
           "anthropologist", "lynch"]


def root():
    return Path(os.environ.get("COUNCIL_ROOT") or "/tmp/silicon_council")


def update_root():
    return Path(os.environ.get("COUNCIL_UPDATE_ROOT") or "/tmp/council_update")


def update_steps(ticker, since, now=None):
    """The six steps of an update, read off the files skills/update-company leaves.

    A step is done once its file exists; once one is, the first step not done is
    in flight, timed from the previous step's file. The folder is reused per ticker, so a
    file older than `since` (the job's first start) is an earlier update's."""
    folder = update_root() / ticker.upper()
    now = time.time() if now is None else now

    def mark(name):
        try:
            mtime = (folder / name).stat().st_mtime
        except OSError:
            return None
        return mtime if since is not None and mtime >= since else None

    path = None
    if mark("meta.json") is not None:
        try:
            path = json.loads((folder / "meta.json").read_text(encoding="utf-8")).get("path")
        except (OSError, ValueError, AttributeError):
            pass
    triage = path == "triage"
    plan = [("report", "Report found", "meta.json"),
            ("dossier", "Dossier built", "dossier.txt"),
            ("changed", "What changed", "facts.md"),
            ("rescore", "Triaged" if triage else "Re-scored",
             "verdict_t.json" if triage else "inputs.json"),
            ("crosscheck", "Cross-check", None if triage else "crosscheck.json"),
            ("note", "Note written", "block.md")]
    out, previous, current = [], None, False
    for name, label, filename in plan:
        if filename is None:
            out.append({"name": name, "label": label, "status": "skipped", "elapsed": None})
            continue
        done = mark(filename)
        if done is not None:
            status, elapsed = "done", done - (previous or since)
            previous = done
        elif previous is not None and not current:      # nothing on disk yet: all pending
            current = True
            status, elapsed = "started", now - previous
        else:
            status, elapsed = "pending", None
        out.append({"name": name, "label": label, "status": status, "elapsed": elapsed})
    return out


def read_manifest(ticker):
    try:
        with open(root() / ticker / "manifest.json", encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def steps(manifest, now=None):
    """Every step with its clock: when it began, when it ended, how long it has had.

    A step still running is timed against `now`, so the stepper on the job page
    counts up while the run is in it. The orchestrator often records `started`
    for a step and forgets `done` once it moves on — a later step's own
    `started` (or `ts`) is proof the earlier one finished, so a `started` step
    followed by any recorded activity on a later step is reported as `done`,
    `inferred: True`, finished at that later mark."""
    recorded = (manifest or {}).get("steps") or {}
    now = time.time() if now is None else now
    out = []
    for name, label in STEPS:
        entry = recorded.get(name)
        if isinstance(entry, str):                 # older run: status only, no clock
            entry = {"status": entry}
        entry = entry or {}
        status = entry.get("status", "pending")
        if (name == "reports" and name not in recorded
                and entry_status(recorded.get("assemble")) == "done"):
            status = "skipped"                     # Step 7b only runs with --explainers
        started, ts = entry.get("started"), entry.get("ts")
        finished = ts if status in ("done", "failed") else None
        out.append({
            "name": name,
            "label": label,
            "status": status,
            "started": started,
            "finished": finished,
            "ts": ts,
            "elapsed": _elapsed(status, started, finished, now),
        })
    _infer_completion(out, recorded)
    return out


def _infer_completion(out, recorded):
    """A step recorded `started` with no `done` is reported `done` once any
    later step shows recorded activity of its own — never the last step."""
    for i, step in enumerate(out[:-1]):
        if step["status"] != "started":
            continue
        for later in out[i + 1:]:
            later_entry = recorded.get(later["name"])
            if isinstance(later_entry, str):
                later_entry = {"status": later_entry}
            later_entry = later_entry or {}
            mark = later_entry.get("started") or later_entry.get("ts")
            if mark is not None:
                step["status"] = "done"
                step["finished"] = mark
                step["ts"] = mark
                step["elapsed"] = mark - step["started"] if step["started"] else None
                step["inferred"] = True
                break


def entry_status(entry):
    """The recorded status of a raw manifest entry, in either shape (plain
    string from an older run, or the `{"status": ...}` dict a newer one uses)."""
    if isinstance(entry, str):
        return entry
    return (entry or {}).get("status")


def _elapsed(status, started, finished, now):
    if started and finished:
        return finished - started
    if started and status in ("started", "partial"):
        return now - started
    return None


def current_step(manifest):
    """Where the run stands: the step that says it is in flight, else the first
    one that has not finished. None once the pipeline is complete."""
    if manifest is None:
        return None
    listed = steps(manifest)
    for step in listed:
        if step["status"] in ("started", "partial"):
            return step["name"]
    for step in listed:
        if step["status"] != "done" and not _unrecorded_reports(step, manifest):
            return step["name"]
    return None


def _unrecorded_reports(step, manifest):
    """Step 7b only runs with --explainers, so a manifest that never mentions
    `reports` is not waiting on it."""
    return step["name"] == "reports" and "reports" not in (manifest.get("steps") or {})


def is_complete(manifest):
    """Did the pipeline actually finish? Only the last step can say so.

    A headless run can exit 0 having stopped anywhere — a turn that ends while a
    background task is outstanding ends the session — so the process's exit code
    is no evidence at all. `assemble` is the step that saves the report."""
    for step in steps(manifest):
        if step["name"] == "assemble":
            return step["status"] == "done"
    return False


def finished_since(manifest, since):
    """Did the pipeline finish at or after `since`? A finished manifest may be a
    previous run's. Its clock is whole seconds, the job's is not, and a mark with
    no clock at all comes from a run older than any job now starting."""
    entry = ((manifest or {}).get("steps") or {}).get("assemble")
    return (is_complete(manifest) and isinstance(entry, dict)
            and (entry.get("ts") or 0) >= int(since or 0))


def stopped_at(manifest):
    """The step a run that did not finish never got past. None once complete,
    and None with no manifest, which says nothing about how far a run got.

    The skill continues past a failed memo, so only a run with nothing after it
    stopped there."""
    if manifest is None or is_complete(manifest):
        return None
    listed = steps(manifest)
    for i, step in enumerate(listed):
        if step["status"] == "done" or _unrecorded_reports(step, manifest):
            continue
        if (step["name"] == "memo" and step["status"] == "failed"
                and any(later["status"] != "pending" for later in listed[i + 1:])):
            continue
        return step["name"]
    return None


def gate_passes(folder):
    """How many Reality Check reviews the run made.

    The manifest's count is written while the files still exist; Step 8 deletes
    them, so counting files is only the fallback for runs that predate it."""
    folder = Path(folder)
    try:
        with open(folder / "manifest.json", encoding="utf-8") as f:
            recorded = json.load(f).get("gate_passes")
    except (OSError, json.JSONDecodeError, AttributeError):
        recorded = None
    try:
        seen = len(list(folder.glob("reality_check*.md")))
    except OSError:
        seen = 0
    return max(recorded or 0, seen)


def workers(manifest):
    recorded = (manifest or {}).get("workers") or {}
    keys = [k for k in EXPERTS if k in recorded] + [k for k in recorded if k not in EXPERTS]
    return [{
        "key": key,
        "pool": recorded[key].get("pool"),
        "first_pool": recorded[key].get("first_pool"),
        "status": recorded[key].get("status", "pending"),
        "reason": recorded[key].get("reason"),
        "next": recorded[key].get("next"),
    } for key in keys]


def snapshot(ticker):
    manifest = read_manifest(ticker)
    return {"steps": steps(manifest), "workers": workers(manifest),
            "current": current_step(manifest), "gate_passes": gate_passes(root() / ticker)}
