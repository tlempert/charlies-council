"""One analysis at a time, as a headless `claude` process nobody is watching.

Two decisions are load-bearing. The command goes through `zsh -lic` (interactive login) so the
`.zshrc` environment the pipeline depends on — TAVILY_API_KEY, the claude path —
is present; launchd starts with none of it and a plain `-lc` skips `.zshrc`. And the child starts its
own session, so cancelling can take down the whole tree of subagents and codex
calls rather than orphaning them.
"""
import json
import os
import shlex
import signal
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from . import events, metrics, progress, store as store_mod, updates

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT_BASE = "https://tlempert.github.io/investor-reports"
DEFAULT_MAX_TURNS = 400
DEFAULT_RESUME_LIMIT = 4
STDERR_TAIL = 4000

#: A run spends most of a five-hour usage window (BF-B: 16% to refused in 55
#: minutes). Past this share, a new run waits for the window to reset rather
#: than dying mid-gate and paying to re-read its context on the resume.
HEADROOM = 0.5
#: Seconds past the advertised reset before starting or resuming.
LIMIT_GRACE = 120
#: The five-hour window is waited out; a weekly limit is not.
MAX_LIMIT_WAIT = 6 * 3600
#: Seconds of SIGTERM before SIGKILL. launchd allows 20 between its SIGTERM and its own SIGKILL.
KILL_AFTER = 5

#: Nothing the pipeline runs is an MCP tool or needs a plugin hook, and an
#: unwatched session carries them on every turn (79 tools and 4 hooks, ~5K
#: tokens, measured 2026-09-23).
LEAN_SESSION = ["--strict-mcp-config", "--settings", json.dumps({"disableAllHooks": True})]

#: What to say to a session that stopped before the pipeline finished. KNSL,
#: 2026-09-16: the turn ended while the Codex batch was still out, the process
#: exited 0 after six task notifications, and nothing after Step 4 ever ran.
RESUME_PROMPT = (
    "The headless run ended before the pipeline finished. Read "
    "/tmp/silicon_council/{TICKER}/manifest.json (scripts/council_manifest.py status {TICKER}). "
    "Continue /analyze-company {TICKER} from the first step that is not marked done, without "
    "redoing done steps. For the experts step, validate every expert file with "
    "scripts/validate_worker.sh and re-dispatch only the pending keys down the ladder before "
    "moving on. Do not end your turn while any background task is still running; wait for it in "
    "the foreground.")


class Runner(threading.Thread):
    def __init__(self, store, config=None, home=None, poll_seconds=2.0, cancel_poll=1.0):
        super().__init__(daemon=True, name="council-runner")
        config = config or {}
        self.store = store
        self.config = config
        self.claude_bin = config.get("claude_bin") or "claude"
        self.repo_root = Path(config.get("repo_root") or REPO_ROOT)
        self.max_turns = config.get("max_turns") or DEFAULT_MAX_TURNS
        self.resume_limit = config.get("resume_limit") or DEFAULT_RESUME_LIMIT
        self.home = Path(home) if home else store_mod.home()
        self.poll_seconds = poll_seconds
        self.cancel_poll = cancel_poll
        self._stopping = threading.Event()         # `_stop` is a Thread internal: join() calls it
        self._process = None

    # --- lifecycle ------------------------------------------------------------

    def recover(self):
        """A job left running did not settle, so settle it now, and record how
        far it got while the manifest is still its own: Continue depends on it."""
        interrupted = self.store.running_jobs()
        count = self.store.reset_running_jobs()
        for job in interrupted:
            self._measure(job, None)
        return count

    def run(self):
        self.recover()
        while not self._stopping.is_set():
            if self.run_next() is None:
                self._stopping.wait(self.poll_seconds)

    def stop(self):
        """Stop taking work and end the run in flight. Its process tree started
        its own session, so nothing else would: it would outlive this process."""
        self._stopping.set()
        process = self._process
        if process is not None:
            _signal_group(process, signal.SIGTERM)

    def job_dir(self, job_id):
        path = self.home / "jobs" / job_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    # --- one job --------------------------------------------------------------

    def command(self, job, session_id):
        """The shell line handed to `zsh -lic`."""
        parts = self._sonnet_alias() + [self.claude_bin, "-p", _prompt(job, self.config),
                 "--session-id", session_id,
                 "--output-format", "stream-json", "--verbose",
                 "--permission-mode", "bypassPermissions",
                 "--max-turns", str(self.max_turns)] + LEAN_SESSION + self._model_flag(job)
        return " ".join(shlex.quote(part) for part in parts)

    def resume_command(self, job, session_id):
        """The same run, asked to carry on in the session it already opened."""
        parts = self._sonnet_alias() + [self.claude_bin, "-p", "--resume", session_id,
                 "--output-format", "stream-json", "--verbose",
                 "--permission-mode", "bypassPermissions",
                 "--max-turns", str(self.max_turns)] + LEAN_SESSION + self._model_flag(job) + [
                 RESUME_PROMPT.replace("{TICKER}", job["ticker"])]
        return " ".join(shlex.quote(part) for part in parts)

    def _sonnet_alias(self):
        """Remap the `sonnet` alias for the whole session — the only way to move
        the Sonnet subagents, since the Agent tool takes aliases, not model ids."""
        model = self.config.get("sonnet_model")
        return [f"ANTHROPIC_DEFAULT_SONNET_MODEL={model}"] if model else []

    def _model_flag(self, job):
        """Pin the orchestrator's model and the session's effort — which its
        subagents inherit — or leave the account defaults alone when unset.
        An update is a short re-check, so it runs on Sonnet whatever an analysis uses."""
        model = "sonnet" if job.get("kind") == "update" else self.config.get("orchestrator_model")
        effort = self.config.get("effort")
        return (["--model", model] if model else []) + (["--effort", effort] if effort else [])

    def run_next(self):
        """Run the oldest queued job to completion. Returns its id, or None."""
        job = self.store.next_queued()
        if job is None:
            return None
        carrying_on = bool(job.get("resume_requested") and job.get("session_id"))
        if not carrying_on and not self._await_headroom(job):
            return job["id"] if self.store.cancel_requested(job["id"]) else None
        session_id = job["session_id"] if carrying_on else str(uuid.uuid4())
        self.store.mark_running(job["id"], session_id)
        self.store.clear_resume_request(job["id"])
        try:
            exit_code, result_event, resumes = self._pursue(job, session_id, carrying_on)
        except Exception as exc:                   # a broken runner must not silently stall the queue
            self._settle(job, "failed", None, None, f"runner error: {exc}")
            return job["id"]
        self._settle(job, self._verdict_state(job, exit_code, result_event),
                     exit_code, result_event, self._error_text(job, exit_code, result_event, resumes))
        return job["id"]

    def _pursue(self, job, session_id, carrying_on):
        """Run the job, then keep asking the session to carry on for as long as
        its own manifest says the pipeline stopped short of the end.

        A resume that leaves the manifest exactly as it found it made no
        progress, and a session that changes nothing will change nothing next
        time either — so that resume is the last one, even under the limit. A
        resume refused at a usage limit never had the chance, so it does not count."""
        exit_code, result_event, resumes = 0, None, 0
        if not carrying_on:
            exit_code, result_event = self._execute(job, self.command(job, session_id))
        if job.get("kind") == "update":            # no manifest to carry on from: an update that ends is ended
            return exit_code, result_event, resumes
        while resumes < self.resume_limit and not self._stopping.is_set():
            reset = self._usage_limit_reset(job, result_event)
            if reset is None and not self._stopped_short(job, exit_code, result_event):
                break
            if reset is not None and not self._wait_until(job["id"], reset + LIMIT_GRACE):
                break
            before = self._manifest_snapshot(job["ticker"])
            resumes += 1
            self.store.record_resume(job["id"])
            exit_code, event = self._execute(job, self.resume_command(job, session_id), append=True)
            result_event = event or result_event
            if (self._manifest_snapshot(job["ticker"]) == before
                    and self._usage_limit_reset(job, result_event) is None):
                break
        return exit_code, result_event, resumes

    def _usage_limit_reset(self, job, result_event):
        """When the run was refused at a usage limit worth waiting out: the
        epoch the window reopens. None for any other ending."""
        if not (result_event or {}).get("is_error") or self.store.cancel_requested(job["id"]):
            return None
        info = _last_rate_limit(self.job_dir(job["id"]) / "events.jsonl")
        reset = info.get("resetsAt") if info.get("status") == "rejected" else None
        return reset if reset and reset - time.time() <= MAX_LIMIT_WAIT else None

    def _await_headroom(self, job):
        """Hold a new run until the five-hour window the last run left behind
        has room for it. False if the job was cancelled or the runner stopped
        while it waited."""
        window = ((_last_rate_limit(self._latest_stream()).get("unifiedWindows") or {})
                  .get("five_hour") or {})
        reset = window.get("resetsAt") or 0
        if (window.get("utilization") or 0) < HEADROOM or \
                not 0 < reset - time.time() <= MAX_LIMIT_WAIT:
            return True
        return self._wait_until(job["id"], reset + LIMIT_GRACE)

    def _latest_stream(self):
        streams = list((self.home / "jobs").glob("*/events.jsonl"))
        return max(streams, key=lambda p: p.stat().st_mtime) if streams else None

    def _wait_until(self, job_id, when):
        """Sleep until `when`, waking to honour a cancel or a runner stop."""
        while time.time() < when:
            if self._stopping.is_set() or self.store.cancel_requested(job_id):
                return False
            self._stopping.wait(min(self.cancel_poll * 10, when - time.time()))
        return not self.store.cancel_requested(job_id)

    @staticmethod
    def _manifest_snapshot(ticker):
        """Every recorded step's status and every worker's pool and status,
        ignoring timing — a stable fingerprint of how far the manifest has
        gotten, gate passes and recovered workers included."""
        manifest = progress.read_manifest(ticker) or {}
        recorded = sorted((manifest.get("steps") or {}).items())
        workers = sorted((manifest.get("workers") or {}).items())
        return ([(name, progress.entry_status(entry)) for name, entry in recorded],
                [(key, worker.get("pool"), worker.get("status")) for key, worker in workers])

    def _stopped_short(self, job, exit_code, result_event):
        """An analysis that ended on its own terms but never reached `assemble`.
        A scan or an update writes no manifest, so it is finished when the process is."""
        if job.get("kind") in ("discover", "update") or self.store.cancel_requested(job["id"]):
            return False
        if exit_code != 0 or (result_event or {}).get("is_error"):
            return False
        # Fetched afresh: run_next took `job` before it was marked running.
        since = store_mod.first_start(self.store.get_job(job["id"]) or job)
        return not progress.finished_since(progress.read_manifest(job["ticker"]), since)

    def _execute(self, job, command, append=False):
        folder = self.job_dir(job["id"])
        mode = "a" if append else "w"
        result_event = None
        with open(folder / "events.jsonl", mode, encoding="utf-8") as stream, \
                open(folder / "stdout.log", mode, encoding="utf-8") as raw, \
                open(folder / "stderr.log", mode, encoding="utf-8") as errors:
            process = subprocess.Popen(
                ["zsh", "-lic", command], cwd=str(self.repo_root),
                stdout=subprocess.PIPE, stderr=errors, text=True, bufsize=1,
                start_new_session=True)
            self._process = process
            stream.write(json.dumps(events.PROCESS_START) + "\n")
            watchdog = self._watch_for_cancel(job["id"], process)
            try:
                for line in process.stdout:
                    raw.write(line)
                    raw.flush()
                    event = events.parse(line)
                    if event is None:
                        continue
                    stream.write(json.dumps(event) + "\n")
                    stream.flush()
                    if events.is_result(event):
                        result_event = event
                exit_code = process.wait()
            finally:
                watchdog.set()
                self._process = None
        if result_event is not None:
            (folder / "result.json").write_text(json.dumps(result_event, indent=1), encoding="utf-8")
        return exit_code, result_event

    def _watch_for_cancel(self, job_id, process):
        """Cancel, or the runner stopping, kills the whole process group: the
        subagents and codex calls the analysis spawned are the expensive part, not
        the parent. It keeps asking, then insists: an interactive zsh ignores
        SIGTERM while it reads its startup files, so one signal can simply be lost."""
        done = threading.Event()

        def watch():
            first_asked = None
            while not done.wait(self.cancel_poll):
                if self._stopping.is_set() or self.store.cancel_requested(job_id):
                    first_asked = first_asked or time.time()
                    late = time.time() - first_asked > KILL_AFTER
                    _signal_group(process, signal.SIGKILL if late else signal.SIGTERM)

        threading.Thread(target=watch, daemon=True).start()
        return done

    # --- outcome --------------------------------------------------------------

    def _verdict_state(self, job, exit_code, result_event):
        if self.store.cancel_requested(job["id"]):
            return "cancelled"
        if exit_code != 0 or (result_event or {}).get("is_error"):
            return "failed"
        if self._stopped_short(job, exit_code, result_event) or self._no_update_verdict(job):
            return "failed"
        return "done"

    def _no_update_verdict(self, job):
        """An update that exited cleanly but left no readable verdict note of its own."""
        return job.get("kind") == "update" and self._update_verdict(job) is None

    def _update_verdict(self, job):
        since = store_mod.first_start(self.store.get_job(job["id"]) or job)
        return updates.latest(job["ticker"], since, self.config.get("reports_dir"))

    def _error_text(self, job, exit_code, result_event, resumes):
        if self.store.cancel_requested(job["id"]):
            return None
        if exit_code != 0 and self._stopping.is_set():
            return "runner restarted"
        if self._stopped_short(job, exit_code, result_event):
            step = progress.stopped_at(progress.read_manifest(job["ticker"]))
            where = f"stopped at {step}" if step else "ended without recording a step of its own"
            return f"pipeline {where} after {resumes} resume{'s' if resumes != 1 else ''}"
        if exit_code == 0 and not (result_event or {}).get("is_error"):
            return "no update verdict" if self._no_update_verdict(job) else None
        reported = (result_event or {}).get("result")
        return reported or self._stderr_tail(job["id"]) or f"claude exited {exit_code}"

    def _stderr_tail(self, job_id):
        try:
            return (self.job_dir(job_id) / "stderr.log").read_text(
                encoding="utf-8", errors="replace")[-STDERR_TAIL:].strip()
        except OSError:
            return ""

    def _settle(self, job, state, exit_code, result_event, error):
        since = store_mod.first_start(self.store.get_job(job["id"]) or job)
        report_url = self._report_url(job["ticker"], since) \
            if state == "done" and job.get("kind") not in ("discover", "update") else None
        self.store.finish(job["id"], state, exit_code=exit_code, error=error, report_url=report_url)
        if state == "done" and job.get("kind") == "update":
            self._follow_update(job)
        self._measure(job, result_event)

    def _follow_update(self, job):
        """A re-run verdict says the report cannot be patched: queue the full
        analysis, or point at the one already queued or running."""
        if (self._update_verdict(job) or {}).get("outcome") != "rerun":
            return
        try:
            analysis_id = self.store.enqueue(job["ticker"])
        except ValueError:
            analysis_id = (self.store.active_job(job["ticker"]) or {}).get("id")
        self.store.set_followed_by(job["id"], analysis_id)

    def _measure(self, job, result_event):
        self.store.save_metrics(job["id"], metrics.compute(
            job["ticker"], self.store.get_job(job["id"]), result_event,
            events_path=self.job_dir(job["id"]) / "events.jsonl"))

    def _report_url(self, ticker, since):
        return f"{REPORT_BASE}/{ticker}.html" \
            if _published_since(self.repo_root / "investor-reports" / f"{ticker}.html", since) else None


def memo_url(ticker, since=None):
    """The published memo page, if there is one at least as new as `since`: a job
    links the memo it deployed or a later run's, never a run's before it."""
    if _published_since(REPO_ROOT / "investor-reports" / f"{ticker}_memo.html", since):
        return f"{REPORT_BASE}/{urllib.parse.quote(ticker)}_memo.html"
    return None


def _published_since(page, since):
    """A deploy leaves the mtime of the file the run's assemble step just wrote
    (shutil.copy2 keeps it), so a page older than the run is an earlier run's.
    Whole seconds, like the manifest's clock."""
    try:
        return page.stat().st_mtime >= int(since or 0)
    except OSError:
        return False


def _signal_group(process, signum):
    """Signal a child's process group, which its pid names: it leads its own session."""
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def _last_rate_limit(events_path):
    """The rate-limit info of the last rate_limit_event in a stream, or {}."""
    info = {}
    try:
        with open(events_path, encoding="utf-8") as lines:
            for event in events.parse_stream(lines):
                if event.get("type") == "rate_limit_event":
                    info = event.get("rate_limit_info") or {}
    except (OSError, TypeError):
        pass
    return info


def _prompt(job, config=None):
    """Which skill this job is: an analysis of a ticker, a re-check of its
    latest report, or a scan for names."""
    if job.get("kind") == "update":
        return f"/update-company {job['ticker']}"
    if job.get("kind") != "discover":
        flag = " --explainers" if (config or {}).get("explainers") else ""
        return f"/analyze-company {job['ticker']}{flag}"
    theme = job["ticker"]
    return "/find-candidates" if theme == store_mod.BROAD_SCAN else f"/find-candidates {theme}"
