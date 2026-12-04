"""What an /update-company run concluded, read out of the note it left.

The note is the only thing the run hands back: a `{TICKER}_Update_{date}.md` in
the reports folder, carrying the fenced `update_verdict` block the corpus index
also reads. The runner asks here while settling a job, so nothing raises.
"""
import re
from pathlib import Path

from . import corpus

_NOTE = re.compile(r"^(?P<ticker>[A-Z0-9.\-]+)_Update_(?P<date>\d{4}-\d{2}-\d{2})\.md$")


def latest(ticker, since, reports_dir=None):
    """The block of the newest Update note for `ticker` at least as new as
    `since` (whole seconds, like a published page), with its `note_file`; None
    when the run left no such note or the newest one is unreadable."""
    try:
        script = corpus.index_script()
        folder = Path(reports_dir or script.REPORTS_DIR)
        notes = []
        for path in folder.glob(f"{ticker}_Update_*.md"):
            match = _NOTE.match(path.name)
            mtime = path.stat().st_mtime
            if match and match["ticker"] == ticker and mtime >= int(since or 0):
                notes.append((mtime, path.name, match["date"], path))
        if not notes:
            return None
        _, name, date, path = max(notes)
        block = script.parse_update(path.read_text(encoding="utf-8"), date)
        return dict(block, note_file=name) if block else None
    except Exception:
        return None
