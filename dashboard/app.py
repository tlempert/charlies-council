"""The web face of the council: one password, one queue, plain HTML.

Reachable from a phone through Tailscale Funnel, which terminates TLS and
forwards with no client identity, so the password and a signed cookie are the
entire security model and the rate limit is process-wide.
"""
import datetime
import hashlib
import hmac
import html
import http.cookies
import json
import re
import secrets
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pathlib import Path

from . import corpus, prices, progress, runner, store as store_mod, updates

DEFAULT_PORT = 8787
COOKIE_NAME = "council"
COOKIE_MAX_AGE = 30 * 86400
PBKDF2_ROUNDS = 200_000
RATE_LIMIT = 5
RATE_WINDOW = 600

_JOB_RE = re.compile(r"^/jobs/([0-9a-f]{1,32})(/[a-z.]*)?$")
_CANDIDATE_RE = re.compile(r"^/candidates/([A-Za-z0-9.\-]{1,10})/(analyze|remove)$")


# --- password, cookie, rate limit ---------------------------------------------

def hash_password(password, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                               bytes.fromhex(salt_hex), PBKDF2_ROUNDS).hex()


def make_config(password, port=DEFAULT_PORT):
    """A fresh install's config.json: no plaintext, a per-install cookie secret."""
    salt = secrets.token_hex(16)
    return {"salt": salt, "password_hash": hash_password(password, salt),
            "cookie_secret": secrets.token_hex(32), "port": port,
            "explainers": False, "orchestrator_model": "sonnet"}


def check_password(config, password):
    if password is None:
        return False
    return hmac.compare_digest(hash_password(password, config["salt"]), config["password_hash"])


def sign_cookie(config, max_age=COOKIE_MAX_AGE):
    expiry = str(int(time.time() + max_age))
    return f"{expiry}.{_cookie_signature(config, expiry)}"


def verify_cookie(config, value):
    try:
        expiry, signature = (value or "").split(".", 1)
        expires_at = int(expiry)
    except (ValueError, AttributeError):
        return False
    if not hmac.compare_digest(signature, _cookie_signature(config, expiry)):
        return False
    return expires_at > time.time()


def _cookie_signature(config, expiry):
    return hmac.new(config["cookie_secret"].encode("utf-8"), expiry.encode("utf-8"),
                    hashlib.sha256).hexdigest()


class RateLimiter:
    """Process-wide, because Funnel gives us nobody to count per-client."""

    def __init__(self, limit=RATE_LIMIT, window=RATE_WINDOW):
        self.limit, self.window = limit, window
        self.failures = []

    def blocked(self):
        cutoff = time.time() - self.window
        self.failures = [t for t in self.failures if t > cutoff]
        return len(self.failures) >= self.limit

    def record_failure(self):
        self.failures.append(time.time())

    def record_success(self):
        self.failures.clear()


# --- config on disk -----------------------------------------------------------

def config_path():
    return store_mod.home() / "config.json"


def load_config():
    with open(config_path(), encoding="utf-8") as f:
        return json.load(f)


# --- HTML ---------------------------------------------------------------------

CSS = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { font: 16px/1.5 -apple-system, system-ui, sans-serif; margin: 0; padding: 1rem;
       max-width: 52rem; margin-inline: auto; }
h1 { font-size: 1.25rem; margin: 0 0 .25rem; }
h2 { font-size: 1rem; margin: 1.5rem 0 .5rem; font-weight: 600; opacity: .65; }
a { color: inherit; }
nav { display: flex; gap: 1rem; font-size: .85rem; margin-bottom: 1rem; }
nav a { opacity: .7; text-decoration: none; }
nav a[aria-current] { opacity: 1; font-weight: 700; }
footer { margin: 2rem 0 .5rem; font-size: .8rem; opacity: .6; }
footer button { border: none; padding: 0; background: none; font: inherit; }
form.row { display: flex; gap: .5rem; margin: .5rem 0 1rem; }
input, textarea, button { font: inherit; padding: .6rem .7rem; border-radius: .4rem;
                          border: 1px solid rgba(128,128,128,.45); background: transparent;
                          color: inherit; }
input[type=text], input[type=password] { flex: 1; min-width: 0; }
textarea { width: 100%; }
button { cursor: pointer; font-weight: 600; }
table { width: 100%; border-collapse: collapse; font-size: .9rem; }
th, td { text-align: left; padding: .55rem .5rem; border-bottom: 1px solid rgba(128,128,128,.25);
         vertical-align: top; }
th { font-weight: 600; font-size: .8rem; opacity: .65; }
th a { text-decoration: none; }
td { font-variant-numeric: tabular-nums; }
td.nw, th.nw { white-space: nowrap; }
tr:hover td { background: rgba(128,128,128,.06); }
ol.track { list-style: none; display: flex; padding: 0; margin: .6rem 0 1.2rem; }
ol.track li { flex: 1; min-width: 0; position: relative; display: flex; flex-direction: column;
              align-items: center; text-align: center; }
ol.track li::before { content: ""; position: absolute; top: .4rem; left: 0; width: 100%;
                      height: 2px; background: rgba(128,128,128,.28); }
ol.track li:first-child::before { left: 50%; width: 50%; }
ol.track li:last-child::before { width: 50%; }
ol.track li i { position: relative; width: .9rem; height: .9rem; border-radius: 50%;
                background: Canvas; border: 2px solid rgba(128,128,128,.35); }
ol.track .lbl { font-size: .7rem; line-height: 1.2; margin-top: .3rem; opacity: .75; }
ol.track .t { font-size: .65rem; opacity: .5; }
ol.track li.done i { background: #1a8f4c; border-color: #1a8f4c; }
ol.track li.started i, ol.track li.partial i { background: #b8860b; border-color: #b8860b; }
ol.track li.failed i { background: #c0392b; border-color: #c0392b; }
ol.track li.skipped i, ol.track li.skipped .lbl, ol.track li.skipped .t { opacity: .35; }
ol.track li.inferred i, ol.track li.inferred .lbl, ol.track li.inferred .t { opacity: .55; }
.experts { display: grid; grid-template-columns: repeat(6, 1fr); gap: .3rem; font-size: .75rem;
           margin: 0 0 1rem; }
.experts span { padding: .25rem .1rem; border-radius: .3rem; text-align: center;
                background: rgba(128,128,128,.1); opacity: .55; }
.experts span.ok { color: #1a8f4c; opacity: 1; }
.experts span.failed { color: #c0392b; opacity: 1; }
.experts i { font-style: normal; margin-left: .25em; opacity: .5; }
.bar { display: inline-flex; gap: 2px; margin-right: .45rem; vertical-align: middle; }
.bar i { width: .9rem; height: .35rem; border-radius: 1px; background: rgba(128,128,128,.25); }
.bar i.done { background: #1a8f4c; }
.bar i.running { background: #b8860b; }
.bar i.failed { background: #c0392b; }
.report { white-space: pre-wrap; }
.ok { color: #1a8f4c; opacity: 1; }
.fail { color: #c0392b; opacity: 1; }
.running, td.started, td.partial { color: #b8860b; opacity: 1; }
.err { white-space: pre-wrap; font-family: ui-monospace, monospace; font-size: .8rem;
       background: rgba(192,57,43,.12); padding: .6rem; border-radius: .4rem; }
.qa { border-left: 3px solid rgba(128,128,128,.3); padding-left: .8rem; margin: .8rem 0; }
.qa p { margin: .25rem 0; }
.qa .a { white-space: pre-wrap; }
.muted { opacity: .6; font-size: .85rem; }
details { margin: .25rem 0 1rem; }
summary { cursor: pointer; font-size: .85rem; opacity: .7; padding: .3rem 0; }
details:has(> summary > h2) { margin: 1.25rem 0 .5rem; }
summary:has(> h2) { opacity: 1; font-size: 1rem; padding: .4rem 0; }
summary > h2 { display: inline; margin: 0; }
form.inline { display: inline; margin: 0; }
form.inline button { padding: .2rem .5rem; font-size: .75rem; font-weight: 500;
                     white-space: nowrap; border-color: rgba(128,128,128,.3); }
.d-buy, td.done, a.done { color: #2e9e5b; }
.d-strong { color: #1f7a45; font-weight: 700; }
.d-wait, td.running, a.running { color: #b8860b; }
.d-hold { color: #6b7f99; }
.d-pass, .d-sell, td.failed, a.failed { color: #c0392b; }
td.queued, a.queued, td.cancelled, a.cancelled, td.skipped, td.inferred { opacity: .6; }
.held::before { content: ""; display: inline-block; width: .45em; height: .45em;
                border-radius: 50%; background: #2e9e5b; margin-right: .4em;
                vertical-align: .12em; }
td.stale { opacity: .5; }
.chips { display: flex; flex-wrap: wrap; gap: .4rem; margin: .6rem 0; font-size: .85rem; }
.chips a, .chips span { display: inline-flex; align-items: center; min-height: 44px;
                        padding: 0 .8rem; border-radius: 1.4rem; text-decoration: none;
                        border: 1px solid rgba(128,128,128,.3); opacity: .75; }
.chips span.on { background: rgba(128,128,128,.18); border-color: transparent; opacity: 1; }
.strip { margin: .25rem 0 1rem; font-size: .9rem; }
.strip p { margin: .2rem 0; }
.grow { flex: 1; min-width: 0; }
.wl { padding: .6rem 0; border-bottom: 1px solid rgba(128,128,128,.25); }
.wl .l1, .wl .l2 { display: flex; align-items: center; gap: .5rem; }
.wl .l2 { font-size: .78rem; margin-top: .15rem; }
.wl .l2 .grow { opacity: .6; }
.wl .l2.note { display: block; font-size: .85rem; opacity: .85; margin-top: .3rem; }
details.more { margin: 0; }
details.more > summary { list-style: none; font-size: inherit; opacity: 1; padding: 0; }
details.more > summary::-webkit-details-marker { display: none; }
details.more[open] > summary { display: none; }
.dist { white-space: nowrap; font-size: .8rem; font-variant-numeric: tabular-nums;
        padding: .1rem .55rem; border-radius: 1rem; }
.dist.in { background: rgba(46,158,91,.16); color: #2e9e5b; font-weight: 600; }
.dist.below { color: #1f7a45; font-weight: 700; }
.dist.near { color: #2e9e5b; }
.dist.mid { color: #b8860b; }
.dist.far { opacity: .5; }
.vote { display: inline-flex; gap: 1px; flex: none; }
.vote i { width: .35rem; height: .7rem; border-radius: 1px; }
.v-buy { background: #2e9e5b; }
.v-wait { background: #b8860b; }
.v-hold { background: #6b7f99; }
.v-pass { background: #d9776b; }
.v-sell { background: #c0392b; }
.card { border: 1px solid rgba(128,128,128,.3); border-radius: .6rem; padding: .9rem 1rem;
        margin: .6rem 0 1rem; }
.card p { margin: 0; }
.card .big { font-size: 1.6rem; font-weight: 700; }
.card .big .muted { font-weight: 400; }
.card .cells { display: grid; grid-template-columns: repeat(3, 1fr); gap: .5rem; margin: .8rem 0;
               font-variant-numeric: tabular-nums; }
.card small { display: block; font-size: .7rem; opacity: .6; }
.card .tally { font-size: .85rem; display: flex; align-items: center; gap: .5rem; }
.actions { display: flex; gap: .5rem; margin-top: .9rem !important; }
.btn { flex: 1; display: inline-flex; align-items: center; justify-content: center; min-height: 44px;
       border-radius: .4rem; border: 1px solid rgba(128,128,128,.45); text-decoration: none;
       font-weight: 600; }
@media (prefers-color-scheme: dark) {
  .d-buy, td.done, a.done { color: #5ad08a; }
  .d-strong { color: #7ee2a4; }
  .d-wait, td.running, a.running { color: #e0b341; }
  .d-hold { color: #9fb0c7; }
  .d-pass, .d-sell, td.failed, a.failed { color: #ef6a5c; }
  .held::before { background: #5ad08a; }
  ol.track li.done i, .bar i.done { background: #5ad08a; border-color: #5ad08a; }
  ol.track li.started i, ol.track li.partial i,
  .bar i.running { background: #e0b341; border-color: #e0b341; }
  ol.track li.failed i, .bar i.failed { background: #ef6a5c; border-color: #ef6a5c; }
  .ok, .experts span.ok { color: #5ad08a; }
  .fail, .experts span.failed { color: #ef6a5c; }
  .running, td.started, td.partial { color: #e0b341; }
  .dist.in { background: rgba(90,208,138,.16); color: #5ad08a; }
  .dist.below { color: #7ee2a4; }
  .dist.near { color: #5ad08a; }
  .dist.mid { color: #e0b341; }
  .v-buy { background: #5ad08a; }
  .v-wait { background: #e0b341; }
  .v-hold { background: #9fb0c7; }
  .v-pass { background: #f0968b; }
  .v-sell { background: #ef6a5c; }
}
.scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
@media (max-width: 520px) {
  body { padding: .75rem; }
  table { font-size: .82rem; }
  th, td { padding: .45rem .3rem; }
  .sm-hide { display: none; }
  ol.track { flex-wrap: wrap; }
  ol.track li { flex: 0 0 20%; }
  .experts { grid-template-columns: repeat(3, 1fr); }
  .card .cells { font-size: .85rem; }
}
"""

TABS = (("/", "Watchlist"), ("/ideas", "Ideas"), ("/runs", "Runs"))
FOOTER = ('<footer><form method="post" action="/logout" style="margin:0">'
          "<button>Log out</button></form></footer>")


# Every section folds; the browser remembers how the reader left each, across pages and
# reloads. Only a tap is remembered: `toggle` also fires for a <details open> as it is
# parsed, which would record every server default as a choice.
FOLD_JS = """
<script>
var FOLD_KEY = 'fold2:';
document.querySelectorAll('details[id]').forEach(function (d) {
  try {
    var saved = localStorage.getItem(FOLD_KEY + d.id);
    if (saved !== null) d.open = saved === '1';
  } catch (e) {}
  var summary = d.querySelector(':scope > summary');
  if (summary) summary.addEventListener('click', function () {
    // A tap lands before the section flips, so what it becomes is the opposite of now.
    try { localStorage.setItem(FOLD_KEY + d.id, d.open ? '0' : '1'); } catch (e) {}
  });
});
</script>
"""


def page(title, body, tab=None, nav=True):
    """`tab` is the path of the tab this page belongs to; the nav marks it."""
    tabs = "<nav>" + "".join(
        f'<a href="{href}"{" aria-current=page" if href == tab else ""}>{label}</a>'
        for href, label in TABS) + "</nav>"
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>"
            f"{tabs if nav else ''}{body}{FOOTER if nav else ''}{FOLD_JS}</body></html>")


def section(section_id, title, body, opened=True, note=""):
    """A heading that folds what is under it. `note` says what is folded when it is shut."""
    aside = f" <span class=muted>{e(note)}</span>" if note else ""
    return (f"<details id={section_id}{' open' if opened else ''}>"
            f"<summary><h2>{e(title)}</h2>{aside}</summary>{body}</details>")


def e(value):
    return html.escape("" if value is None else str(value))


def _ago(seconds):
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def _day(timestamp):
    return time.strftime("%Y-%m-%d", time.localtime(timestamp)) if timestamp else "—"


def elapsed_of(job):
    if not job.get("started_at"):
        return None
    return (job.get("finished_at") or time.time()) - job["started_at"]


# --- pages --------------------------------------------------------------------

def login_page(message=""):
    note = f"<p class=muted>{e(message)}</p>" if message else ""
    return page("Council — log in",
                "<h1>Silicon Council</h1>" + note +
                '<form class=row method="post" action="/login">'
                '<input type=password name=password placeholder="password" autofocus '
                'autocomplete="current-password"><button>Enter</button></form>', nav=False)


_DECISION_CLASS = {"STRONG BUY": "d-strong", "BUY": "d-buy", "WAIT": "d-wait", "HOLD": "d-hold",
                   "PASS": "d-pass", "SELL": "d-sell"}


def verdict(value):
    """The one loud thing on the page. Anything that is not a verdict stays quiet."""
    css = _DECISION_CLASS.get(value)
    return f"<span class={css}>{e(value)}</span>" if css else e(value or "—")


DISCOVER_FORM = ('<form class=row method="post" action="/discover">'
                 '<input type=text name=theme placeholder="theme, optional">'
                 "<button>Find candidates</button></form>")

_BAR_CLASS = {"done": "done", "failed": "failed", "started": "running", "partial": "running"}


ANALYZE_FORM = ('<form class=row method="post" action="/jobs">'
                '<input type=text name=ticker placeholder="TICKER" autocapitalize=characters '
                'autocorrect=off spellcheck=false><button>Analyze</button></form>')


def index_page(store, corpus_path, message="", params=None):
    """What the phone is opened for: what is running, then what is worth buying."""
    note = f"<p class=err>{e(message)}</p>" if message else ""
    return page("Silicon Council",
                "<h1>Silicon Council</h1>" + note + ANALYZE_FORM + _running_strip(store.list_jobs(50)) +
                watchlist_section(corpus_path, params) + KEEP_SCROLL_JS, tab="/")


def ideas_page(store, message=""):
    """What could be run next: the names waiting, and a scan for more."""
    note = f"<p class=err>{e(message)}</p>" if message else ""
    candidates = store.list_candidates()
    return page("Council — ideas",
                "<h1>Ideas</h1>" + note +
                section("candidates", "Candidates", candidates_section(candidates),
                        note=f"{len(candidates)} waiting") +
                section("discover", "Find candidates", DISCOVER_FORM), tab="/ideas")


def runs_page(store):
    """Every run, newest first, with what it cost: what is in flight above the history."""
    jobs = store.list_jobs(50)
    rows = "".join(_run_row(store, job) for job in jobs)
    failed = sum(1 for job in jobs if job["state"] == "failed")
    history = (f"<p class=muted>{len(jobs)}{'+' if len(jobs) == 50 else ''} runs · {failed} failed</p>"
               "<div class=scroll><table><tr><th>Ticker<th>State<th>Verdict<th class=nw>Wall<th>Cost"
               "<th class=sm-hide>Turns<th class=sm-hide>Fallbacks</tr>"
               + rows + "</table></div>") if rows else "<p class=muted>Nothing has run yet.</p>"
    return page("Council — runs",
                "<h1>Runs</h1>" + (_running_strip(jobs) or "<p class=muted>Nothing running.</p>") +
                history +
                '<p class=muted><a href="/metrics.jsonl">metrics.jsonl</a> — one row per run.</p>',
                tab="/runs")


def _running_strip(jobs):
    """One line per run in flight; nothing at all when the council is idle."""
    lines = []
    for job in jobs:
        if job["state"] not in ("running", "queued"):
            continue
        label = _job_label(job)
        if job["state"] == "queued":
            status = "<span class=muted>queued</span>"
        elif not _is_analysis(job):
            status = f"running <span class=muted>{_ago(elapsed_of(job))}</span>"
        else:
            bar, step = _live_bar(job["ticker"])
            on = f" · {e(_STEP_LABELS.get(step, step))}" if step else ""
            status = f"{bar}running{on} <span class=muted>{_ago(elapsed_of(job))}</span>"
        lines.append(f'<p><a href="/jobs/{e(job["id"])}"><b>{e(label)}</b></a> {status}</p>')
    return f"<div class=strip>{''.join(lines)}</div>" if lines else ""


def _run_row(store, job):
    """One line per run: a scan says what it is hunting, an analysis says where it is,
    and a measured run what it took."""
    label = _job_label(job)
    cell = "" if job["kind"] == "discover" else " class=nw"
    m = store.get_metrics(job["id"]) or {}
    cost = "" if m.get("cost_usd") is None else "$%.2f" % m["cost_usd"]
    fallbacks = len(m.get("fallbacks") or []) if m else ""
    return (f"<tr><td{cell}><a href=\"/jobs/{e(job['id'])}\"><b>{e(label)}</b></a></td>"
            f"<td class={e(job['state'])}>{e(job['state'])}</td><td>{_run_progress(store, job)}</td>"
            f"<td class=nw>{_ago(m.get('wall_seconds') or elapsed_of(job))}</td>"
            f"<td class=nw>{cost}</td><td class=sm-hide>{e(m.get('num_turns') or '')}</td>"
            f"<td class=sm-hide>{fallbacks}</td></tr>")


_STEP_LABELS = dict(progress.STEPS)


def _is_analysis(job):
    """Only an analysis has a pipeline; the ticker's manifest is never a scan's or an update's."""
    return job["kind"] not in ("discover", "update")


def _job_label(job):
    if job["kind"] == "discover":
        return f"Find candidates: {job['ticker']}"
    return f"{job['ticker']} update" if job["kind"] == "update" else job["ticker"]


def _live_bar(ticker):
    """The eleven segments of a run in flight, and the step it is on."""
    manifest = progress.read_manifest(ticker)
    segments = "".join(f"<i class={_BAR_CLASS.get(s['status'], 'pending')}></i>"
                       for s in progress.steps(manifest))
    return f"<span class=bar>{segments}</span>", progress.current_step(manifest)


def _run_progress(store, job):
    """A live analysis shows its eleven segments; a finished one shows its verdict."""
    if not _is_analysis(job):
        return ""
    if job["state"] not in ("running", "queued"):
        stopped = stopped_step(store, job)
        if job["state"] == "done" and stopped:
            return f"stopped at {e(stopped)}"
        return verdict((store.get_metrics(job["id"]) or {}).get("verdict"))
    bar, step = _live_bar(job["ticker"])
    return bar + e(_STEP_LABELS.get(step, step or ""))


def candidates_section(candidates):
    """Names waiting for a run: what proposed them, why, and how their run is going.

    Two lines each, like the watchlist: on a phone a note squeezed into a table
    column showed ten characters, and the note is the reason the name is here."""
    items = []
    for c in candidates:
        state = c["job_state"] or ""
        if state and c["job_id"]:
            state = (f"<a href=\"/jobs/{e(c['job_id'])}\" class={e(state)}>{e(state)}</a>")
        path = "/candidates/" + urllib.parse.quote(c["ticker"])
        items.append(f"<div class=wl><div class=l1><span class=grow><b>{e(c['ticker'])}</b> "
                     f"<span class=muted>{e(c['source'] or '—')} · {_day(c['added_at'])}</span> {state}</span>"
                     f'<form class=inline method="post" action="{e(path)}/analyze">'
                     "<button>Analyze</button></form>"
                     f'<form class=inline method="post" action="{e(path)}/remove">'
                     "<button>Remove</button></form></div>"
                     + (f'<div class="l2 note">{_note(c["note"])}</div>' if c["note"] else "")
                     + "</div>")
    table = "".join(items) or \
        "<p class=muted>Nothing is waiting. Ideas land here from find-candidates and scan-vic.</p>"
    return ('<form class=row method="post" action="/candidates">'
            '<input type=text name=ticker placeholder="TICKER" autocapitalize=characters '
            'autocorrect=off spellcheck=false style="flex:0 0 7rem">'
            '<input type=text name=note placeholder="why it is worth a run">'
            "<button>Add</button></form>" + table)


NOTE_PREVIEW = 140


def _note(text):
    """A short note whole; a long one by its start, the rest one tap away."""
    if len(text) <= NOTE_PREVIEW:
        return e(text)
    start = text[:NOTE_PREVIEW].rsplit(" ", 1)[0]
    return f"<details class=more><summary>{e(start)} …</summary>{e(text)}</details>"


# --- the watchlist ------------------------------------------------------------

#: Views that order or narrow the list; a verdict is a view too.
_VIEWS = ("best", "closest", "inzone", "newest", "held", "az")
_STATE_RANK = {"in": 0, "below": 1, "above": 2, None: 3}
#: Verdicts that say no: in their zone or not, they are not something to buy.
_NO = ("PASS", "SELL", "PASS/SELL")
_DECISION_RANK = {"STRONG BUY": 0, "BUY": 1, "WAIT": 2, "HOLD": 3, "TOO UNCERTAIN": 4}
BEST_NOTE = ("Best: fresh verdicts first, then buyable now (in zone or ≤10% above), "
             "then verdict, then conviction.")
#: An old verdict at a good price is worth a re-run; at most this many are offered.
_REFRESH_DECISIONS = ("STRONG BUY", "BUY", "WAIT")
_REFRESH_LIMIT = 5
_TRIAGED_NO_DAYS = 60   # a "not worth a run" answer goes stale like a verdict does (the index's 60-day flag)


def _buyable_in_zone(r, far):
    return far[r["ticker"]]["state"] == "in" and r["decision"] not in _NO


def watchlist_section(corpus_path, params=None):
    """The corpus as a buying list, best first; above it, old verdicts at a good price."""
    view = (params or {}).get("view")
    if view not in _VIEWS + corpus.DECISIONS:
        view = "best"
    everything = corpus.load(corpus_path)
    cached = prices.load()
    far = {r["ticker"]: corpus.distance(r, cached["prices"].get(r["ticker"])) for r in everything}
    items = "".join(_watch_item(r, far[r["ticker"]]) for r in _watch_view(everything, far, view)) \
        or "<p class=muted>No analyses to show.</p>"
    return _refresh_section(everything, far) + section("analyzed", "Watchlist",
                   _chips(everything, far, view) +
                   (f"<p class=muted>{e(BEST_NOTE)}</p>" if view == "best" else "") + items +
                   f"<p class=muted>{e(corpus.status(corpus_path))}</p>",
                   opened=True, note=f"{len(everything)} · {_prices_note(cached['fetched_at'])}")


def _prices_note(fetched_at):
    if not fetched_at:
        return "prices not fetched yet"
    stamp = "%H:%M" if _day(fetched_at) == _day(time.time()) else "%m-%d %H:%M"
    return "prices " + time.strftime(stamp, time.localtime(fetched_at))


def _refresh_section(rows, far):
    """Old verdicts that would be bought today: the ones a fresh run could change most."""
    due = [r for r in rows if r["stale"] and r["decision"] in _REFRESH_DECISIONS
           and _price_band(far[r["ticker"]]) == 0 and not _recently_triaged_no(r["updated"])]
    if not due:
        return ""
    items = "".join(_refresh_item(r, far[r["ticker"]])
                    for r in sorted(due, key=lambda r: _best_key(r, far[r["ticker"]]))[:_REFRESH_LIMIT])
    return section("refresh", "Worth a fresh look", items, note="old verdicts at a good price")


def _recently_triaged_no(updated):
    day, _, outcome = updated.partition(" ")
    if outcome != "triaged_no":
        return False
    try:
        return (datetime.date.today() - datetime.date.fromisoformat(day)).days <= _TRIAGED_NO_DAYS
    except ValueError:
        return True


def _refresh_item(r, far):
    conviction = f' <span class=muted>{e(r["conviction"])}</span>' if r["conviction"] not in ("", "—") else ""
    try:
        age = f" · {(datetime.date.today() - datetime.date.fromisoformat(r['date'])).days} days old"
    except ValueError:
        age = ""
    return ("<div class=wl><div class=l1><span class=grow>"
            f'<a href="{e(runner.REPORT_BASE)}/{e(urllib.parse.quote(r["ticker"]))}.html">'
            f"<b>{e(r['ticker'])}</b></a> {verdict(r['decision'])}{conviction}</span>"
            f"{_distance_badge(far)}</div>"
            f"<div class=l2><span class=grow>{e(r['date'])}{age}{_updated_fact(r, ' · ')}</span>"
            f"{_rerun_form(r['ticker'])} {_update_form(r['ticker'])}</div></div>")


def _rerun_form(ticker):
    return (f'<form class=inline method="post" action="/jobs">'
            f'<input type=hidden name=ticker value="{e(ticker)}"><button>Re-run</button></form>')


def _update_form(ticker):
    """A re-check of the latest report: cheaper than a re-run, and it says when one is needed."""
    return (f'<form class=inline method="post" action="/updates">'
            f'<input type=hidden name=ticker value="{e(ticker)}"><button>Update</button></form>')


def _updated_fact(r, prefix=""):
    """`updated 2026-11-30 (holds)` for a row an update has re-checked; nothing otherwise."""
    if not r["updated"]:
        return ""
    day, _, outcome = r["updated"].partition(" ")
    return f"{prefix}updated {e(day)}" + (f" ({e(outcome)})" if outcome else "")


def _best_key(r, d):
    """No last; then fresh before stale; then buyable now, verdict, conviction, distance."""
    return (r["decision"] in _NO, r["stale"], _price_band(d), _DECISION_RANK.get(r["decision"], 5),
            corpus.conviction_rank(r["conviction"]), d["pct"] is None, d["pct"] or 0,
            r["ticker"].lower())


def _price_band(d):
    """0: buyable now (in zone, below it, or within 10% above); 1: within 25%; 2: the rest."""
    if d["state"] in ("in", "below") or (d["state"] == "above" and d["pct"] <= .10):
        return 0
    return 1 if d["state"] == "above" and d["pct"] <= .25 else 2


def _watch_view(rows, far, view):
    def closest(r):
        d = far[r["ticker"]]
        return r["decision"] in _NO, _STATE_RANK[d["state"]], d["pct"] or 0, r["ticker"].lower()

    def best(r):
        return _best_key(r, far[r["ticker"]])
    if view == "newest":
        return sorted(sorted(rows, key=lambda r: r["ticker"].lower()), key=lambda r: r["date"], reverse=True)
    if view == "az":
        return sorted(rows, key=lambda r: r["ticker"].lower())
    if view == "inzone":
        rows = [r for r in rows if _buyable_in_zone(r, far)]
    elif view == "held":
        rows = [r for r in rows if r["held"]]
    elif view in corpus.DECISIONS:
        rows = corpus.filter_rows(rows, view)
    return sorted(rows, key=closest if view == "closest" else best)


def _chips(rows, far, active):
    """How much of the corpus says each thing, and one tap to see only that."""
    counts = {d: sum(1 for r in rows if r["decision"] == d) for d in corpus.DECISIONS}
    in_zone = sum(1 for r in rows if _buyable_in_zone(r, far))
    chips = ([("best", "Best"), ("closest", "Closest"), ("inzone", f"In zone ({in_zone})")] +
             [(d, f"{d} ({counts[d]})") for d in corpus.DECISIONS if counts[d]] +
             [("newest", "Newest"), ("held", "Held"), ("az", "A–Z")])
    return "<p class=chips>" + "".join(
        f"<span class=on>{e(label)}</span>" if view == active
        else (f'<a data-keep-scroll href="/?{e(urllib.parse.urlencode({"view": view}))}#analyzed">'
              f"{e(label)}</a>")
        for view, label in chips) + "</p>"


def _watch_item(r, far):
    """Two lines: what the council said and how far the price is; then the evidence."""
    held = '<span class=held title="Held in portfolio"></span>' if r["held"] else ""
    conviction = f' <span class=muted>{e(r["conviction"])}</span>' if r["conviction"] not in ("", "—") else ""
    stale = " stale" if r["stale"] else ""
    facts = [f"zone {e(r['buy_zone'])}", _price_fact(r, far), e(r["date"]) + stale, _updated_fact(r)]
    return ("<div class=wl><div class=l1><span class=grow>" + held +
            f'<a href="{e(runner.REPORT_BASE)}/{e(urllib.parse.quote(r["ticker"]))}.html">'
            f"<b>{e(r['ticker'])}</b></a>{_memo_link(r['ticker'])} {verdict(r['decision'])}{conviction}"
            f"</span>{_distance_badge(far, quiet=r['decision'] in _NO)}</div>"
            f"<div class=l2><span class=grow>{' · '.join(f for f in facts if f)}</span>"
            f"{_vote_bar(r['vote'])}{_rerun_form(r['ticker'])}</div></div>")


def _price_fact(r, far):
    if far["live"]:
        return "now " + e(_money(r["price"], far["price"]))
    return f"{e(r['price'])} at run" if far["price"] else ""


def _money(template, value):
    """A live number written the way the run wrote its price: "$181.35", "PLN 29.22"."""
    amount = f"{value:,.2f}"
    written = re.sub(r"\d[\d,]*(?:\.\d+)?", amount, template or "", count=1)
    return written if written != (template or "") else amount


def _distance_badge(far, quiet=False):
    """Loud only where it is a reason to act: a PASS in its zone is still a no."""
    if far["state"] == "in":
        tone, text = "in", "in zone"
    elif far["state"] == "below":
        tone, text = "below", f"−{-far['pct'] * 100:.0f}% below"
    elif far["state"] == "above":
        pct = far["pct"] * 100
        tone, text = "near" if pct <= 10 else "mid" if pct <= 25 else "far", f"+{pct:.0f}%"
    else:
        return ""
    return f'<span class="dist {"far" if quiet else tone}">{text}</span>'


def _vote_bar(vote):
    """One cell per seat, coloured by how it voted; the words are on hover."""
    cells = "".join(f"<i class=v-{label.lower()}></i>" * n for label, n in corpus.vote_counts(vote))
    return f'<span class=vote title="{e(vote)}">{cells}</span>' if cells else ""


def _memo_link(ticker):
    memo = runner.memo_url(ticker)
    return f' <a class=muted href="{e(memo)}">memo</a>' if memo else ""


# A chip reloads the page; put the reader back where they were, not at the top.
KEEP_SCROLL_JS = """
<script>
addEventListener('click', function (ev) {
  if (ev.target.closest('a[data-keep-scroll]')) {
    try { sessionStorage.setItem('keepScroll', String(scrollY)); } catch (e) {}
  }
});
addEventListener('load', function () {
  try {
    var y = sessionStorage.getItem('keepScroll');
    if (y !== null) { sessionStorage.removeItem('keepScroll'); scrollTo(0, +y); }
  } catch (e) {}
});
</script>
"""

POLL_JS = """
<script>
function set(id, text) { var el = document.getElementById(id); if (el) el.textContent = text; }
setInterval(function () {
  fetch('status.json').then(function (r) { return r.json(); }).then(function (s) {
    if (s.state !== '@STATE@') { location.reload(); return; }
    set('elapsed', s.elapsed);
    set('fallbacks', s.fallbacks);
    s.steps.forEach(function (st) {
      var li = document.getElementById('step-' + st.name);
      if (li) {
        li.className = st.status; li.lastElementChild.textContent = st.text;
        li.querySelector('.lbl').textContent = st.label;
      }
    });
    s.workers.forEach(function (w) {
      var cell = document.getElementById('exp-' + w.key);
      if (!cell) return;
      cell.className = w.status;
      var pool = w.pool || '';
      cell.lastElementChild.textContent =
        pool.indexOf('claude:') === 0 ? 'C' : pool.indexOf('codex:') === 0 ? 'X' : '';
    });
  }).catch(function () {});
}, 5000);
</script>
"""

#: The council's seats as they fit on a phone, in the order Step 4 launches them.
EXPERT_SHORT = {"jeff_bezos": "Bezos", "warren_buffett": "Buffett", "michael_burry": "Burry",
                "tim_cook": "Cook", "steve_jobs": "Jobs", "psychologist": "Psych",
                "sherlock": "Sherlock", "futurist": "Futurist", "biologist": "Biologist",
                "historian": "Historian", "anthropologist": "Anthro", "lynch": "Lynch"}


def stopped_step(store, job):
    """Where an analysis that is over got to, if its pipeline never finished.

    An exit code says the process ended; the manifest said whether the pipeline
    did, and what it said was recorded when the job settled. The manifest itself
    is no evidence by now: /tmp gets cleaned, and a later run of the ticker
    replaces it. A run that stopped short has no report to show."""
    if not _is_analysis(job) or job["state"] not in ("done", "failed") or not job["session_id"]:
        return None
    return (store.get_metrics(job["id"]) or {}).get("stopped_at")


def can_continue(store, job):
    """A run that stopped short can be carried on if it still owns the ticker's
    folder and the manifest the resume prompt reads is still there."""
    return (stopped_step(store, job) is not None and store.can_resume(job["id"])
            and progress.read_manifest(job["ticker"]) is not None)


def job_page(store, job, corpus_path=None, reports_dir=None):
    if job["kind"] == "update":
        return _update_page(store, job, reports_dir)
    discover = job["kind"] == "discover"
    # A later run of the ticker has replaced the manifest: none of it is this job's.
    snapshot = None if discover or store.superseded(job["id"]) else progress.snapshot(job["ticker"])
    stopped = stopped_step(store, job)
    active = job["state"] in ("running", "queued")
    label = f"Find candidates: {job['ticker']}" if discover else job["ticker"]

    meta = f"<p class=muted>elapsed <span id=elapsed>{_ago(elapsed_of(job))}</span> · "
    if snapshot:
        meta += f"fallbacks <span id=fallbacks>{_fallback_count(snapshot['workers'])}</span> · "
    meta += f"session {e(job['session_id'] or '—')}"
    if job["resumes"]:
        meta += f" · resumed {e(job['resumes'])}×"
    meta += "</p>"

    thread = "".join(
        f"<div class=qa><p><b>{e(q['question'])}</b></p>"
        f"<p class='a{'' if q['answer'] else ' muted'}'>{e(q['answer'] or 'waiting for the session…')}</p></div>"
        for q in store.questions_for(job["id"]))
    ask = (f'<form method="post" action="/jobs/{e(job["id"])}/questions">'
           '<textarea name=question rows=3 placeholder="Ask this run a question — '
           'why WAIT? what fell over? re-run synthesis assuming X."></textarea>'
           "<p><button>Ask</button></p></form>")
    if active:
        ask = "<p class=muted>Questions can be asked once the run releases its session.</p>" + ask
    questions = section("questions", "Questions", thread + ask)

    card = None
    if not discover and job["state"] == "done" and not stopped:
        card = _verdict_card(store, job, corpus_path)
    if card:
        # Finished: the answer first, the machinery folded away under it.
        head = (f"<h1>{e(label)} <span class=muted>finished {_day(job['finished_at'])} · "
                f"{_ago(elapsed_of(job))}</span></h1>" + card)
        if job["error"]:
            head += f"<div class=err>{e(job['error'])}</div>"
        pipeline = _pipeline_body(snapshot, active, timings=False) if snapshot else ""
        details = section("details", "Run details",
                          meta + (_timings(snapshot["steps"], snapshot["gate_passes"]) if snapshot else ""),
                          opened=False)
        return page(f"{label} — council", head + pipeline + questions + details, tab="/runs")

    body = _discovery_body(store, job) if discover else _pipeline_body(snapshot, active) if snapshot else ""
    head = f"<h1>{e(label)} <span class=muted>{e(job['state'])}</span></h1>" + meta
    if stopped:
        head += f"<p class=muted>Pipeline stopped at {e(stopped)}.</p>"
        if can_continue(store, job):
            head += (f'<form method="post" action="/jobs/{e(job["id"])}/resume" style="margin:.5rem 0">'
                     "<button>Continue run</button></form>")
    elif job["report_url"]:
        memo = runner.memo_url(job["ticker"], since=store_mod.first_start(job))
        head += (f'<p><a href="{e(job["report_url"])}"><b>Report →</b></a>'
                 + (f' · <a href="{e(memo)}"><b>Memo →</b></a>' if memo else "") + "</p>")
    elif job["state"] == "done" and not discover:
        head += f'<p><a href="/jobs/{e(job["id"])}/verdict"><b>Verdict →</b></a></p>'
    if job["error"]:
        head += f"<div class=err>{e(job['error'])}</div>"
    if active:
        head += (f'<form method="post" action="/jobs/{e(job["id"])}/cancel" style="margin:.5rem 0">'
                 "<button>Cancel run</button></form>")

    return page(f"{label} — council",
                head + body + questions +
                (POLL_JS.replace("@STATE@", job["state"]) if active else ""), tab="/runs")


def _verdict_card(store, job, corpus_path):
    """What the council said, where the price is now, and the way to the reasons.

    The corpus row is this run's only if it is dated no earlier than the run
    started; an older row is an earlier run's, so only the run's own verdict shows."""
    started = _day(store_mod.first_start(job))
    row = next((r for r in (corpus.load(corpus_path) if corpus_path else [])
                if r["ticker"] == job["ticker"] and r["date"] >= started), None)
    decision = row["decision"] if row else (store.get_metrics(job["id"]) or {}).get("verdict")
    if not (job["report_url"] or decision):
        return None
    card = f"<div class=card><p class=big>{verdict(decision)}"
    if row and row["conviction"] not in ("", "—"):
        card += f' <span class=muted>{e(row["conviction"])} conviction</span>'
    card += "</p>"
    if row:
        far = corpus.distance(row, prices.load()["prices"].get(row["ticker"]))
        price = (f"<small>Price now</small>{e(_money(row['price'], far['price']))}"
                 f"<small>{e(row['price'])} at run</small>") if far["live"] \
            else f"<small>Price at run</small>{e(row['price'])}"
        card += (f"<div class=cells><div><small>Buy zone</small>{e(row['buy_zone'])}</div>"
                 f"<div>{price}</div>"
                 f"<div><small>Distance</small>{_distance_badge(far) or '—'}</div></div>")
        counts = corpus.vote_counts(row["vote"])
        if counts:
            card += (f"<p class=tally>{_vote_bar(row['vote'])} "
                     + " · ".join(f"{n} {label}" for label, n in counts) + "</p>")
    if job["report_url"]:
        memo = runner.memo_url(job["ticker"], since=store_mod.first_start(job))
        card += (f'<div class=actions><a class=btn href="{e(job["report_url"])}">Report</a>'
                 + (f'<a class=btn href="{e(memo)}">Memo</a>' if memo else ""))
    else:
        card += f'<div class=actions><a class=btn href="/jobs/{e(job["id"])}/verdict">Verdict</a>'
    # A div, not a p: a form may not sit inside a paragraph.
    return card + _update_form(job["ticker"]) + "</div></div>"


#: What each update outcome says, as the card's headline.
_UPDATE_HEADLINES = {"holds": "holds", "revised": "revised", "rerun": "Full run needed",
                     "triaged_no": "Not worth a run now",
                     "unverified": "Unverified — the report stands"}


def _update_page(store, job, reports_dir=None):
    """A re-check answers with its outcome; it has no pipeline, seats or session to show."""
    label = _job_label(job)
    active = job["state"] in ("running", "queued")
    found = updates.latest(job["ticker"], store_mod.first_start(job), reports_dir) \
        if job["state"] == "done" else None
    if found:
        head = (f"<h1>{e(label)} <span class=muted>finished {_day(job['finished_at'])} · "
                f"{_ago(elapsed_of(job))}</span></h1>" + _update_card(job, found))
    else:
        head = (f"<h1>{e(label)} <span class=muted>{e(job['state'])}</span></h1>"
                f"<p class=muted>elapsed <span id=elapsed>{_ago(elapsed_of(job))}</span></p>")
    if job["error"]:
        head += f"<div class=err>{e(job['error'])}</div>"
    if job["state"] == "running":
        head += section("progress", "Progress", _track(_update_steps(job)))
    if active:
        head += (f'<form method="post" action="/jobs/{e(job["id"])}/cancel" style="margin:.5rem 0">'
                 "<button>Cancel run</button></form>")
    return page(f"{label} — council",
                head + (POLL_JS.replace("@STATE@", job["state"]) if active else ""), tab="/runs")


def _update_steps(job):
    return progress.update_steps(job["ticker"], store_mod.first_start(job))


def _update_card(job, found):
    outcome = found.get("outcome")
    decision, zone = found.get("decision"), found.get("buy_zone")
    headline = e(_UPDATE_HEADLINES.get(outcome, outcome))
    card = "<div class=card><p class=big>" + (
        f"{verdict(decision)} <span class=muted>{headline}</span>" if decision else headline) + "</p>"
    if outcome == "holds":
        card += "<p class=muted>verdict and zone hold</p>"
    elif outcome == "revised":
        card += (f"<p>{verdict(found.get('prior_decision'))} → {verdict(decision)}</p>")
    if decision or found.get("price"):
        if outcome == "revised" and found.get("prior_buy_zone"):
            zone = f"{found['prior_buy_zone']} → {zone or '—'}"
        check = f"cross-checked by {found['cross_check']}" if found.get("cross_check") \
            else "not cross-checked"
        card += (f"<div class=cells><div><small>Buy zone</small>{e(zone or '—')}</div>"
                 f"<div><small>Price</small>{e(found.get('price') or '—')}</div>"
                 f"<div><small>Check</small>{e(check)}</div></div>")
    elif outcome == "unverified":
        card += "<p class=muted>not cross-checked</p>"
    reasons = [r for r in (found.get("reasons") or []) if isinstance(r, str)]
    if reasons:
        card += "<ul>" + "".join(f"<li>{e(r)}</li>" for r in reasons) + "</ul>"
    card += f'<p class=actions><a class=btn href="/jobs/{e(job["id"])}/update">Update note</a>'
    if job.get("followed_by"):
        card += f'<a class=btn href="/jobs/{e(job["followed_by"])}">Full run queued →</a>'
    return card + "</p></div>"


def _update_note_text(job, reports_dir=None):
    """The note an update left, as plain text; a line saying so when there is none."""
    found = updates.latest(job["ticker"], store_mod.first_start(job), reports_dir)
    if not found:
        return f"No update note for {job['ticker']} from this run."
    try:
        folder = Path(reports_dir or corpus.index_script().REPORTS_DIR)
        return (folder / found["note_file"]).read_text(encoding="utf-8", errors="replace")
    except (OSError, AttributeError):
        return f"The update note {found['note_file']} could not be read."


def _pipeline_body(snapshot, active, timings=True):
    """Eleven checkpoints on one track, then the twelve seats, then the raw clock.
    Open while the run is live; once it has settled, the outcome is said elsewhere."""
    gate = snapshot["gate_passes"]
    gone = not active and all(s["status"] == "pending" for s in snapshot["steps"])
    return section("pipeline", "Pipeline", _track(snapshot["steps"], gate)
                   + _experts_grid(snapshot) + (_timings(snapshot["steps"], gate) if timings else ""),
                   opened=active, note="step record no longer on disk" if gone else "")


def _track(steps, gate_passes=0):
    return "<ol class=track>" + "".join(
        f'<li id="step-{e(s["name"])}" class="{_step_class(s)}"{_step_title(s)}><i></i>'
        f'<span class=lbl>{e(s["label"])}</span>'
        f'<span class=t>{e(_step_time(s, gate_passes))}</span></li>' for s in steps) + "</ol>"


def _step_class(step):
    """A step the orchestrator never marked done, but a later step proves
    finished, still says `done` — `inferred` renders it subtly."""
    return e(step["status"]) + (" inferred" if step.get("inferred") else "")


def _step_title(step):
    return ' title="finished inferred from the next step"' if step.get("inferred") else ""


def _step_time(step, gate_passes):
    """How long a checkpoint has had; the gate also says how many passes it took."""
    text = "" if step["elapsed"] is None else _ago(step["elapsed"])
    if step["name"] == "gate" and gate_passes:
        text += f" · {gate_passes} pass" + ("es" if gate_passes > 1 else "")
    return text.lstrip(" ·")


def _experts_grid(snapshot):
    """The council's seats, lit as each one reports. Empty until Step 4 opens."""
    experts = [s for s in snapshot["steps"] if s["name"] == "experts"][0]
    if experts["status"] == "pending":
        return ""
    recorded = {w["key"]: w for w in snapshot["workers"]}
    return "<div class=experts>" + "".join(
        _expert_cell(key, recorded.get(key) or {}) for key in progress.EXPERTS) + "</div>"


def _expert_cell(key, worker):
    pool = worker.get("pool") or ""
    initial = "C" if pool.startswith("claude:") else "X" if pool.startswith("codex:") else ""
    return (f'<span id="exp-{e(key)}" class="{e(worker.get("status") or "pending")}" '
            f'title="{e(pool or "—")}">{e(EXPERT_SHORT[key])}<i>{initial}</i></span>')


def _timings(steps, gate_passes):
    rows = "".join(
        f'<tr><td>{e(s["label"])}</td><td class="{_step_class(s)}"{_step_title(s)}>{e(s["status"])}</td>'
        f"<td class=nw>{_clock(s['started'])}</td><td class=nw>{e(_step_time(s, gate_passes))}</td></tr>"
        for s in steps)
    return ("<details id=timings><summary>Timings</summary>"
            "<div class=scroll><table><tr><th>Step<th>Status<th class=nw>Started<th>Elapsed</tr>"
            + rows + "</table></div></details>")


def _clock(timestamp):
    return time.strftime("%H:%M", time.localtime(timestamp)) if timestamp else "—"


def _discovery_body(store, job):
    """What the scan said, and which names it parked while saying it."""
    result = _discovery_result(job["id"])
    body = section("result", "Result", f"<div class=report>{e(result)}</div>") if result else ""
    added = store.candidates_added_since(job["started_at"], "find-candidates") \
        if job["started_at"] else []
    if added:
        body += section("added", "Added to candidates", "<p class=chips>" + "".join(
            f'<a href="/ideas">{e(c["ticker"])}</a>' for c in added) + "</p>")
    return body


def _discovery_result(job_id):
    """The scan's own last word, as the runner saved it."""
    try:
        with open(store_mod.home() / "jobs" / job_id / "result.json", encoding="utf-8") as f:
            return json.load(f).get("result") or ""
    except (OSError, ValueError, AttributeError):
        return ""


def _fallback_count(workers):
    return sum(1 for w in workers
               if w["status"] != "ok" or (w["first_pool"] and w["pool"] != w["first_pool"]))


# --- server -------------------------------------------------------------------

def create_server(store, config, host="127.0.0.1", port=None, limiter=None):
    class Handler(_Handler):
        pass
    Handler.store = store
    Handler.config = config
    Handler.limiter = limiter or RateLimiter()
    listen_port = config.get("port", DEFAULT_PORT) if port is None else port
    return ThreadingHTTPServer((host, listen_port), Handler)


class _Handler(BaseHTTPRequestHandler):
    store = None
    config = None
    limiter = None
    protocol_version = "HTTP/1.1"

    # --- plumbing ---

    def _send(self, status, body, content_type="text/html; charset=utf-8", headers=()):
        payload = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location, headers=()):
        self._send(303, "", headers=(("Location", location), *headers))

    def _json(self, payload, status=200):
        self._send(status, json.dumps(payload), "application/json")

    def _form(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def _corpus_path(self):
        return self.config.get("corpus_index") or corpus.default_path()

    def _authed(self):
        jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        morsel = jar.get(COOKIE_NAME)
        return bool(morsel) and verify_cookie(self.config, morsel.value)

    # --- routes ---

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/login":
            return self._send(200, login_page(params.get("message", "")))
        if not self._authed():
            return self._redirect("/login")
        if path == "/":
            return self._send(200, index_page(self.store, self._corpus_path(),
                                              params.get("error", ""), params))
        if path == "/ideas":
            return self._send(200, ideas_page(self.store, params.get("error", "")))
        if path == "/runs":
            return self._send(200, runs_page(self.store))
        if path == "/metrics":
            return self._redirect("/runs")
        if path == "/metrics.jsonl":
            lines = "".join(json.dumps(m, default=str) + "\n" for m in self.store.all_metrics())
            return self._send(200, lines, "application/x-ndjson")
        match = _JOB_RE.match(path)
        if match:
            return self._job_get(match.group(1), (match.group(2) or "").lstrip("/"))
        return self._send(404, page("Not found", "<h1>404</h1>"))

    def _job_get(self, job_id, tail):
        job = self.store.get_job(job_id)
        if job is None:
            return self._send(404, page("Not found", "<h1>No such job</h1>"))
        if tail == "":
            return self._send(200, job_page(self.store, job, self._corpus_path(),
                                            self.config.get("reports_dir")))
        if tail == "status.json":
            return self._json(status_of(self.store, job))
        if tail == "verdict":
            return self._send(200, _verdict_text(job["ticker"]), "text/plain; charset=utf-8")
        if tail == "update" and job["kind"] == "update":
            return self._send(200, _update_note_text(job, self.config.get("reports_dir")),
                              "text/plain; charset=utf-8")
        return self._send(404, page("Not found", "<h1>404</h1>"))

    def do_POST(self):
        path = self.path.partition("?")[0]
        form = self._form()
        if path == "/login":
            return self._login(form)
        if path == "/logout":
            return self._redirect("/login", headers=((
                "Set-Cookie", f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"),))
        if not self._authed():
            return self._redirect("/login")
        if path == "/jobs":
            return self._enqueue(form)
        if path == "/updates":
            return self._enqueue_update(form)
        if path == "/discover":
            return self._redirect("/jobs/" + self.store.enqueue_discovery(form.get("theme", "")))
        if path == "/candidates":
            return self._add_candidate(form)
        match = _JOB_RE.match(path)
        if match:
            return self._job_post(match.group(1), (match.group(2) or "").lstrip("/"), form)
        match = _CANDIDATE_RE.match(path)
        if match:
            return self._candidate_post(match.group(1), match.group(2))
        return self._send(404, page("Not found", "<h1>404</h1>"))

    def _login(self, form):
        if self.limiter.blocked():
            return self._send(429, login_page("Too many attempts. Wait ten minutes."))
        if not check_password(self.config, form.get("password")):
            self.limiter.record_failure()
            return self._send(401, login_page("Password incorrect."))
        self.limiter.record_success()
        cookie = sign_cookie(self.config)
        return self._redirect("/", headers=((
            "Set-Cookie",
            f"{COOKIE_NAME}={cookie}; Path=/; Max-Age={COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax; Secure"),))

    def _enqueue(self, form):
        ticker = form.get("ticker", "")
        try:
            job_id = self.store.enqueue(ticker)
        except ValueError as exc:
            return self._redirect("/?error=" + urllib.parse.quote(str(exc)))
        self.store.link_candidate_job(ticker, job_id)
        return self._redirect(f"/jobs/{job_id}")

    def _enqueue_update(self, form):
        try:
            job_id = self.store.enqueue_update(form.get("ticker", ""))
        except ValueError as exc:
            return self._redirect("/?error=" + urllib.parse.quote(str(exc)))
        return self._redirect(f"/jobs/{job_id}")

    def _add_candidate(self, form):
        try:
            self.store.add_candidate(form.get("ticker", ""), form.get("source") or "manual",
                                     (form.get("note") or "").strip())
        except ValueError as exc:
            return self._redirect("/ideas?error=" + urllib.parse.quote(str(exc)))
        return self._redirect("/ideas")

    def _candidate_post(self, ticker, action):
        if action == "remove":
            self.store.remove_candidate(ticker)
            return self._redirect("/ideas")
        try:
            job_id = self.store.enqueue(ticker)
        except ValueError:
            # Already queued or running: that run is the answer, not an error.
            active = self.store.active_job(ticker)
            if active is None:
                return self._redirect("/ideas")
            job_id = active["id"]
        self.store.link_candidate_job(ticker, job_id)
        return self._redirect(f"/jobs/{job_id}")

    def _job_post(self, job_id, tail, form):
        job = self.store.get_job(job_id)
        if job is None:
            return self._send(404, page("Not found", "<h1>No such job</h1>"))
        if tail == "cancel":
            self.store.request_cancel(job_id)
        elif tail == "resume":
            if can_continue(self.store, job):          # the page may be older than the state
                self.store.requeue_for_resume(job_id)
        elif tail == "questions":
            question = (form.get("question") or "").strip()
            if question:
                self.store.add_question(job_id, question)
        else:
            return self._send(404, page("Not found", "<h1>404</h1>"))
        return self._redirect(f"/jobs/{job_id}")


def status_of(store, job):
    """What the job page polls for every five seconds while a run is live.
    An analysis reads the ticker's manifest; a running update reads its own folder."""
    snapshot = progress.snapshot(job["ticker"]) if _is_analysis(job) else \
        {"current": None, "gate_passes": 0, "workers": [],
         "steps": _update_steps(job) if job["kind"] == "update" and job["state"] == "running" else []}
    return {
        "id": job["id"], "ticker": job["ticker"], "kind": job["kind"], "state": job["state"],
        "current": snapshot["current"], "gate_passes": snapshot["gate_passes"],
        "steps": [dict(s, text=_step_time(s, snapshot["gate_passes"])) for s in snapshot["steps"]],
        "workers": snapshot["workers"],
        "fallbacks": _fallback_count(snapshot["workers"]),
        "elapsed": _ago(elapsed_of(job)), "report_url": job["report_url"], "error": job["error"],
        "questions": store.questions_for(job["id"]),
    }


def _verdict_text(ticker):
    try:
        return (progress.root() / ticker / "verdict.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"No verdict.md under {progress.root() / ticker}."
