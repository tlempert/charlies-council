"""The pages themselves, over real HTTP: what a phone actually receives.

Everything here is plain HTML and one five-second poll. These tests exist
because the templates are the one part of the dashboard with no other reader —
a broken f-string in a page shows up nowhere else.
"""
import datetime
import json
import os
import re
import time

import pytest

from dashboard import app as app_mod
from dashboard import progress
from dashboard import runner as runner_mod
from dashboard import store as store_mod
from tests.test_dashboard_auth import PASSWORD, _Client

MANIFEST = {
    "ticker": "ADBE",
    "steps": {"dossier": {"status": "done", "started": 100, "ts": 160},
              "forensic": {"status": "failed", "started": 160, "ts": 200}},
    "workers": {"lynch": {"pool": "codex:luna", "first_pool": "codex:sol", "status": "ok"},
                "sherlock": {"pool": "codex:sol", "first_pool": "codex:sol",
                             "status": "failed", "reason": "empty", "next": "codex:luna"}},
}


def open_the_council(root):
    """Rewrite ADBE's manifest as a run that has reached Step 4."""
    manifest = dict(MANIFEST, steps=dict(MANIFEST["steps"],
                                         experts={"status": "started", "started": 200, "ts": 200}))
    (root / "ADBE" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


STOPPED_AT_EXPERTS = {
    "ticker": "ADBE",
    "steps": dict({n: {"status": "done"} for n in
                   ("dossier", "forensic", "condense", "refine", "threats")},
                  experts={"status": "started", "started": 200, "ts": 200}),
}


def stop_at_the_experts(root):
    """The KNSL shape: five steps done, the council still out, nothing after."""
    (root / "ADBE" / "manifest.json").write_text(json.dumps(STOPPED_AT_EXPERTS), encoding="utf-8")


def finish_the_pipeline(root):
    (root / "ADBE" / "manifest.json").write_text(json.dumps(
        {"ticker": "ADBE", "steps": {n: {"status": "done"} for n in progress.STEP_NAMES}}),
        encoding="utf-8")


@pytest.fixture
def council_root(tmp_path, monkeypatch):
    root = tmp_path / "silicon_council"
    (root / "ADBE").mkdir(parents=True)
    (root / "ADBE" / "manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    monkeypatch.setenv("COUNCIL_ROOT", str(root))
    return root


@pytest.fixture
def published_memo(tmp_path, monkeypatch):
    """A repo whose investor-reports folder holds one memo page — the named ticker's."""
    monkeypatch.setattr(runner_mod, "REPO_ROOT", tmp_path)
    (tmp_path / "investor-reports").mkdir()

    def publish(ticker):
        (tmp_path / "investor-reports" / f"{ticker}_memo.html").write_text("<p>memo</p>")
    return publish


@pytest.fixture
def store(tmp_path):
    return store_mod.Store(tmp_path / "council.db")


CORPUS_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "corpus_index.md")


@pytest.fixture
def client(store):
    config = app_mod.make_config(PASSWORD, port=0)
    config["corpus_index"] = CORPUS_FIXTURE  # never the real vault
    server = app_mod.create_server(store, config, port=0)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    session = _Client(server.server_address[1])
    session.config = config
    session.post("/login", {"password": PASSWORD})
    yield session
    server.shutdown()
    server.server_close()


class TestEnqueuing:
    def test_submitting_a_ticker_lands_on_its_job_page(self, client, store):
        assert client.post("/jobs", {"ticker": "adbe"})[0] == 303
        assert store.list_jobs()[0]["ticker"] == "ADBE"

    def test_a_ticker_that_is_not_one_comes_back_with_the_reason(self, client, store):
        client.post("/jobs", {"ticker": "not a ticker"})
        assert store.list_jobs() == []
        assert "not a ticker" in client.get(client.location)[1]

    def test_the_same_ticker_cannot_be_queued_twice(self, client, store):
        client.post("/jobs", {"ticker": "ADBE"})
        client.post("/jobs", {"ticker": "ADBE"})
        assert len(store.list_jobs()) == 1
        assert "already queued or running" in client.get(client.location)[1]

    def test_the_job_list_shows_the_ticker_and_its_state(self, client, store):
        client.post("/jobs", {"ticker": "ADBE"})
        body = client.get("/")[1]
        assert "ADBE" in body and "queued" in body


class TestTheJobPage:
    @pytest.fixture
    def job_id(self, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        return job_id

    def test_all_eleven_steps_are_listed_with_the_status_the_pipeline_recorded(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        for label in ("Dossier", "Forensic search", "Assemble &amp; save"):
            assert label in body
        assert 'id="step-forensic" class="failed"' in body

    def test_the_eleven_checkpoints_are_drawn_as_one_track(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        track = body[body.index("<ol class=track>"):body.index("</ol>")]
        assert track.count("<li id=\"step-") == 11
        assert track.count("<i></i>") == 11

    def test_a_step_that_is_still_running_shows_a_clock_and_a_finished_one_its_total(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        assert '<span class=t>1m 00s</span>' in body          # dossier: 100 -> 160

    def test_the_twelve_seats_are_shown_once_the_council_has_opened(self, client, job_id, council_root):
        open_the_council(council_root)
        body = client.get(f"/jobs/{job_id}")[1]
        grid = body[body.index("<div class=experts>"):body.index("</div>")]
        assert grid.count("<span id=") == 12
        for short in ("Bezos", "Buffett", "Burry", "Cook", "Jobs", "Psych",
                      "Sherlock", "Futurist", "Biologist", "Historian", "Anthro", "Lynch"):
            assert short in grid
        assert '<span id="exp-sherlock" class="failed" title="codex:sol">Sherlock<i>X</i></span>' in grid
        assert '<span id="exp-lynch" class="ok" title="codex:luna">Lynch<i>X</i></span>' in grid

    def test_the_seats_stay_shut_until_the_experts_step_starts(self, client, job_id):
        assert "class=experts" not in client.get(f"/jobs/{job_id}")[1]

    def test_a_finished_run_with_no_reports_step_shows_it_skipped_and_muted(
            self, client, job_id, council_root):
        (council_root / "ADBE" / "manifest.json").write_text(json.dumps(
            {"ticker": "ADBE", "steps": {n: {"status": "done"} for n in progress.STEP_NAMES
                                         if n != "reports"}}), encoding="utf-8")
        body = client.get(f"/jobs/{job_id}")[1]
        assert 'id="step-reports" class="skipped"' in body
        assert "Reports (optional)" in body
        assert "ol.track li.skipped" in body

    def test_an_inferred_step_is_marked_subtly_and_a_recorded_one_is_not(
            self, client, job_id, council_root):
        (council_root / "ADBE" / "manifest.json").write_text(json.dumps(
            {"ticker": "ADBE",
             "steps": {"dossier": {"status": "done", "started": 90, "ts": 100},
                       "forensic": {"status": "started", "started": 100, "ts": 100},
                       "condense": {"status": "started", "started": 200, "ts": 200}}}),
            encoding="utf-8")
        body = client.get(f"/jobs/{job_id}")[1]
        assert 'id="step-forensic" class="done inferred" title="finished inferred from the next step"' in body
        assert 'id="step-dossier" class="done"' in body
        assert "ol.track li.inferred" in body

    def test_the_timings_are_kept_but_folded_away(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        assert "<summary>Timings</summary>" in body
        assert "<th>Step<th>Status<th class=nw>Started<th>Elapsed" in body

    def test_the_gate_says_how_many_review_passes_it_took(self, client, store, council_root):
        (council_root / "ADBE" / "reality_check.md").write_text("pass 1", encoding="utf-8")
        (council_root / "ADBE" / "reality_check_pass2.md").write_text("pass 2", encoding="utf-8")
        job_id = store.enqueue("ADBE")
        assert "2 passes" in client.get(f"/jobs/{job_id}")[1]

    def test_a_running_job_offers_cancel_and_polls_itself(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        assert "Cancel run" in body
        assert "status.json" in body and "5000" in body

    def test_a_finished_job_neither_polls_nor_offers_cancel(self, client, store, job_id):
        store.finish(job_id, "done")
        body = client.get(f"/jobs/{job_id}")[1]
        assert "Cancel run" not in body
        assert "setInterval" not in body

    def test_a_failed_job_shows_what_went_wrong(self, client, store, job_id):
        store.finish(job_id, "failed", exit_code=1, error="permission prompt, no tty")
        assert "permission prompt, no tty" in client.get(f"/jobs/{job_id}")[1]

    def test_the_report_is_linked_once_there_is_one(self, client, store, job_id, council_root):
        finish_the_pipeline(council_root)
        store.finish(job_id, "done", report_url="https://example.test/ADBE.html")
        assert "https://example.test/ADBE.html" in client.get(f"/jobs/{job_id}")[1]

    def test_the_memo_is_linked_beside_the_report_once_it_is_published(
            self, client, store, job_id, council_root, published_memo):
        finish_the_pipeline(council_root)
        store.finish(job_id, "done", report_url="https://example.test/ADBE.html")
        published_memo("ADBE")
        assert "https://tlempert.github.io/investor-reports/ADBE_memo.html" in client.get(f"/jobs/{job_id}")[1]

    def test_a_run_without_a_memo_page_offers_no_memo_link(
            self, client, store, job_id, council_root, published_memo):
        finish_the_pipeline(council_root)
        store.finish(job_id, "done", report_url="https://example.test/ADBE.html")
        assert "_memo.html" not in client.get(f"/jobs/{job_id}")[1]

    def test_a_job_that_never_existed_is_a_404(self, client):
        assert client.get("/jobs/deadbeef")[0] == 404

    def test_html_in_a_question_is_escaped_not_rendered(self, client, store, job_id):
        store.add_question(job_id, "<script>alert(1)</script>")
        body = client.get(f"/jobs/{job_id}")[1]
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body


class TestContinuingARunThatStoppedShort:
    """KNSL, 2026-09-16: a job marked done with no report, because the headless
    process exited 0 while the manifest was still on `experts`."""

    @pytest.fixture
    def stopped(self, store, council_root):
        stop_at_the_experts(council_root)
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        store.save_metrics(job_id, {"stopped_at": "experts"})
        return job_id

    def test_the_page_says_where_the_pipeline_stopped_and_offers_to_carry_on(self, client, stopped):
        body = client.get(f"/jobs/{stopped}")[1]
        assert "Pipeline stopped at experts." in body
        assert "Continue run" in body
        assert f'action="/jobs/{stopped}/resume"' in body

    def test_a_run_that_finished_its_pipeline_is_offered_nothing(
            self, client, store, council_root, stopped):
        finish_the_pipeline(council_root)
        store.save_metrics(stopped, {"stopped_at": None})
        body = client.get(f"/jobs/{stopped}")[1]
        assert "Continue run" not in body
        assert "Pipeline stopped" not in body

    def test_a_failed_run_can_be_carried_on_too(self, client, store, stopped):
        store.finish(stopped, "failed", exit_code=0,
                     error="pipeline stopped at experts after 4 resumes")
        assert "Continue run" in client.get(f"/jobs/{stopped}")[1]

    def test_a_run_still_going_is_offered_nothing_because_it_has_not_stopped(
            self, client, store, council_root):
        stop_at_the_experts(council_root)
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        assert "Continue run" not in client.get(f"/jobs/{job_id}")[1]

    def test_a_scan_is_never_offered_a_continue(self, client, store):
        job_id = store.enqueue_discovery("UK consumer")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        assert "Continue run" not in client.get(f"/jobs/{job_id}")[1]

    def test_a_run_that_stopped_short_is_not_given_a_report_to_link(self, client, store, stopped):
        store.finish(stopped, "done", report_url="https://example.test/ADBE.html")
        body = client.get(f"/jobs/{stopped}")[1]
        assert "https://example.test/ADBE.html" not in body
        assert "Verdict &rarr;" not in body and "/verdict\"><b>Verdict" not in body

    def test_pressing_continue_puts_the_job_back_on_the_queue(self, client, store, stopped):
        status, _ = client.post(f"/jobs/{stopped}/resume", {})
        assert (status, client.location) == (303, f"/jobs/{stopped}")
        job = store.get_job(stopped)
        assert (job["state"], job["resume_requested"]) == ("queued", 1)

    def test_the_header_says_how_many_times_the_run_was_resumed(self, client, store, stopped):
        store.record_resume(stopped)
        store.record_resume(stopped)
        assert "resumed 2" in client.get(f"/jobs/{stopped}")[1]

    def test_a_run_that_was_never_resumed_says_nothing_about_resumes(self, client, stopped):
        assert "resumed" not in client.get(f"/jobs/{stopped}")[1]

    def test_the_runs_table_says_where_a_run_that_stopped_short_got_to(
            self, client, store, stopped):
        assert "stopped at experts" in client.get("/runs")[1]

    def test_the_runs_table_still_shows_the_verdict_of_a_finished_run(
            self, client, store, council_root, stopped):
        finish_the_pipeline(council_root)
        store.save_metrics(stopped, {"verdict": "WAIT"})
        body = client.get("/runs")[1]
        assert "stopped at" not in body
        assert "<span class=d-wait>WAIT</span>" in body


class TestASettledJobKeepsTheOutcomeItSettledWith:
    """Live, 2026-11: 50 of 50 finished jobs read "stopped at dossier", with the
    report link hidden and Continue offered, because the page read a /tmp manifest
    that had since been cleaned up or replaced by a later run of the ticker."""

    @pytest.fixture
    def finished(self, store, council_root):
        finish_the_pipeline(council_root)
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done", report_url="https://example.test/ADBE.html")
        store.save_metrics(job_id, {"stopped_at": None, "verdict": "WAIT"})
        return job_id

    def assert_renders_finished(self, client, job_id):
        body = client.get(f"/jobs/{job_id}")[1]
        assert "https://example.test/ADBE.html" in body
        assert "Pipeline stopped" not in body
        assert "Continue run" not in body
        table = client.get("/runs")[1]
        assert "stopped at" not in table
        assert "<span class=d-wait>WAIT</span>" in table

    def test_a_finished_job_with_its_manifest_is_finished(self, client, finished):
        self.assert_renders_finished(client, finished)

    def test_a_finished_job_whose_manifest_was_cleaned_up_is_still_finished(
            self, client, council_root, finished):
        (council_root / "ADBE" / "manifest.json").unlink()
        self.assert_renders_finished(client, finished)

    def test_a_finished_job_whose_manifest_now_stops_short_is_still_finished(
            self, client, council_root, finished):
        stop_at_the_experts(council_root)
        self.assert_renders_finished(client, finished)

    def test_a_later_run_in_progress_does_not_show_on_the_older_jobs_page(
            self, client, store, council_root, finished):
        stop_at_the_experts(council_root)
        store.mark_running(store.enqueue("ADBE"), "sess-2")
        body = client.get(f"/jobs/{finished}")[1]
        assert "https://example.test/ADBE.html" in body
        assert 'id="step-experts"' not in body
        assert "Pipeline stopped" not in body

    def test_a_job_that_stopped_short_keeps_saying_where_when_a_later_run_moves_on(
            self, client, store, council_root):
        stop_at_the_experts(council_root)
        old = store.enqueue("ADBE")
        store.mark_running(old, "sess-1")
        store.finish(old, "failed", exit_code=1)
        store.save_metrics(old, {"stopped_at": "experts"})
        finish_the_pipeline(council_root)
        store.mark_running(store.enqueue("ADBE"), "sess-2")
        assert "Pipeline stopped at experts." in client.get(f"/jobs/{old}")[1]

    def test_a_job_with_a_stopping_place_but_no_manifest_says_so_without_the_button(
            self, client, store, council_root):
        (council_root / "ADBE" / "manifest.json").unlink()
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "failed", exit_code=1)
        store.save_metrics(job_id, {"stopped_at": "experts"})
        body = client.get(f"/jobs/{job_id}")[1]
        assert "Pipeline stopped at experts." in body
        assert "Continue run" not in body

    def test_pressing_a_stale_continue_with_no_manifest_changes_nothing(
            self, client, store, council_root):
        (council_root / "ADBE" / "manifest.json").unlink()
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "failed", exit_code=1)
        store.save_metrics(job_id, {"stopped_at": "experts"})
        assert client.post(f"/jobs/{job_id}/resume", {})[0] == 303
        assert store.get_job(job_id)["state"] == "failed"

    def test_a_job_cut_off_by_a_restart_can_be_carried_on(
            self, client, store, council_root, tmp_path):
        stop_at_the_experts(council_root)
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        runner_mod.Runner(store, {}, home=tmp_path / "home").recover()
        body = client.get(f"/jobs/{job_id}")[1]
        assert "Pipeline stopped at experts." in body
        assert "Continue run" in body


class TestContinueIsOnlyOfferedForTheNewestRun:
    @pytest.fixture
    def stopped_twice(self, store, council_root):
        stop_at_the_experts(council_root)
        jobs = []
        for session in ("sess-1", "sess-2"):
            job_id = store.enqueue("ADBE")
            store.mark_running(job_id, session)
            store.finish(job_id, "failed", exit_code=1)
            store.save_metrics(job_id, {"stopped_at": "experts"})
            jobs.append(job_id)
        return jobs

    def test_an_older_run_says_where_it_stopped_but_offers_no_button(self, client, stopped_twice):
        old, new = stopped_twice
        body = client.get(f"/jobs/{old}")[1]
        assert "Pipeline stopped at experts." in body
        assert "Continue run" not in body
        assert "Continue run" in client.get(f"/jobs/{new}")[1]

    def test_pressing_a_stale_continue_on_an_older_run_changes_nothing(self, client, store, stopped_twice):
        old, _ = stopped_twice
        client.post(f"/jobs/{old}/resume", {})
        assert store.get_job(old)["state"] == "failed"

    def test_the_newest_run_offers_no_button_while_it_is_back_on_the_queue(
            self, client, store, stopped_twice):
        _, new = stopped_twice
        store.requeue_for_resume(new)
        assert "Continue run" not in client.get(f"/jobs/{new}")[1]


class TestAQueuedJobsPage:
    @pytest.fixture
    def queued(self, store, council_root):
        return store.enqueue("ADBE")

    def test_it_can_be_cancelled(self, client, queued):
        body = client.get(f"/jobs/{queued}")[1]
        assert "Cancel run" in body
        assert f'action="/jobs/{queued}/cancel"' in body

    def test_it_reloads_when_the_run_starts(self, client, queued):
        body = client.get(f"/jobs/{queued}")[1]
        assert "setInterval" in body
        assert "s.state !== 'queued'" in body

    def test_a_running_page_reloads_when_the_run_ends(self, client, store, queued):
        store.mark_running(queued, "sess-1")
        assert "s.state !== 'running'" in client.get(f"/jobs/{queued}")[1]

    def test_it_says_questions_wait_for_the_session(self, client, queued):
        assert "once the run releases its session" in client.get(f"/jobs/{queued}")[1]

    def test_cancelling_it_settles_it(self, client, store, queued):
        client.post(f"/jobs/{queued}/cancel", {})
        assert store.get_job(queued)["state"] == "cancelled"


class TestAPublishedMemoBelongsToTheRunThatMadeIt:
    @pytest.fixture
    def finished(self, store, council_root):
        finish_the_pipeline(council_root)
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done", report_url="https://example.test/ADBE.html")
        return job_id

    def memo_at(self, tmp_path, published_memo, mtime):
        published_memo("ADBE")
        os.utime(tmp_path / "investor-reports" / "ADBE_memo.html", (mtime, mtime))

    def test_a_memo_older_than_the_job_is_not_linked(
            self, client, store, finished, tmp_path, published_memo):
        self.memo_at(tmp_path, published_memo, store.get_job(finished)["started_at"] - 86400)
        body = client.get(f"/jobs/{finished}")[1]
        assert "_memo.html" not in body
        assert "https://example.test/ADBE.html" in body

    def test_a_memo_from_a_later_run_of_the_ticker_is_linked(
            self, client, store, finished, tmp_path, published_memo):
        self.memo_at(tmp_path, published_memo, store.get_job(finished)["started_at"] + 86400)
        assert "ADBE_memo.html" in client.get(f"/jobs/{finished}")[1]

    def test_a_memo_the_run_published_before_a_continue_is_still_linked(
            self, client, store, finished, tmp_path, published_memo):
        first = store.get_job(finished)["started_at"]
        self.memo_at(tmp_path, published_memo, first + 1)
        store.requeue_for_resume(finished)
        store.mark_running(finished, "ignored")
        store.db.execute("UPDATE jobs SET started_at = ? WHERE id = ?", (first + 100, finished))
        store.finish(finished, "done", report_url="https://example.test/ADBE.html")
        assert "ADBE_memo.html" in client.get(f"/jobs/{finished}")[1]

    def test_the_analyzed_list_links_a_memo_whatever_its_age(self, tmp_path, published_memo):
        self.memo_at(tmp_path, published_memo, 1000)
        assert runner_mod.memo_url("ADBE") is not None


class TestPolling:
    def test_status_json_reports_the_step_the_run_is_on(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        status, body = client.get(f"/jobs/{job_id}/status.json")
        payload = json.loads(body)
        assert status == 200
        assert payload["state"] == "running"
        assert payload["current"] == "forensic"
        assert payload["fallbacks"] == 2
        assert len(payload["steps"]) == 11
        assert payload["gate_passes"] == 0

    def test_status_json_carries_the_clock_each_checkpoint_shows(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        steps = {s["name"]: s for s in json.loads(client.get(f"/jobs/{job_id}/status.json")[1])["steps"]}
        assert steps["dossier"]["elapsed"] == 60
        assert steps["dossier"]["text"] == "1m 00s"
        assert steps["assemble"]["text"] == ""


class TestCancelAndQuestions:
    def test_the_cancel_button_asks_the_runner_to_stop(self, client, store):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        assert client.post(f"/jobs/{job_id}/cancel", {})[0] == 303
        assert store.cancel_requested(job_id) is True

    def test_asking_a_question_adds_it_to_the_thread(self, client, store):
        job_id = store.enqueue("ADBE")
        client.post(f"/jobs/{job_id}/questions", {"question": "why WAIT?"})
        assert store.questions_for(job_id)[0]["question"] == "why WAIT?"
        assert "why WAIT?" in client.get(f"/jobs/{job_id}")[1]

    def test_an_empty_question_is_not_a_question(self, client, store):
        job_id = store.enqueue("ADBE")
        client.post(f"/jobs/{job_id}/questions", {"question": "   "})
        assert store.questions_for(job_id) == []


class TestTheRunsPageCarriesTheMetrics:
    @pytest.fixture
    def measured(self, store):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        store.save_metrics(job_id, {"wall_seconds": 1500, "cost_usd": 11.25, "num_turns": 288,
                                    "gate_passes": 2, "verdict": "WAIT",
                                    "fallbacks": [{"key": "lynch", "pool": "codex:luna", "status": "ok"}]})
        return job_id

    def test_the_runs_page_shows_a_row_per_run_with_its_cost(self, client, measured):
        body = client.get("/runs")[1]
        assert "ADBE" in body and "<span class=d-wait>WAIT</span>" in body and "$11.25" in body

    def test_the_old_metrics_address_lands_on_the_runs_page(self, client, measured):
        assert client.get("/metrics")[0] == 303
        assert client.location == "/runs"

    def test_metrics_jsonl_is_one_json_object_per_run(self, client, measured):
        status, body = client.get("/metrics.jsonl")
        rows = [json.loads(line) for line in body.splitlines()]
        assert status == 200
        assert rows[0]["ticker"] == "ADBE"
        assert rows[0]["fallbacks"][0]["key"] == "lynch"

    def test_the_runs_page_names_the_step_a_run_died_on(self, client, store):
        job_id = store.enqueue("KNSL")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        store.save_metrics(job_id, {"resumes": 2, "stopped_at": "experts"})
        assert "stopped at experts" in client.get("/runs")[1]

    def test_an_empty_install_still_renders_the_page(self, client):
        assert "Nothing has run yet" in client.get("/runs")[1]


class TestTheLocalVerdict:
    def test_the_memo_is_served_as_text_when_no_report_was_published(self, client, store, council_root):
        (council_root / "ADBE" / "verdict.md").write_text("VERDICT: WAIT\n", encoding="utf-8")
        job_id = store.enqueue("ADBE")
        status, body = client.get(f"/jobs/{job_id}/verdict")
        assert status == 200
        assert "VERDICT: WAIT" in body

    def test_a_missing_memo_says_so_rather_than_erroring(self, client, store, council_root):
        job_id = store.enqueue("NOPE")
        status, body = client.get(f"/jobs/{job_id}/verdict")
        assert status == 200
        assert "No verdict.md" in body


def cache_prices(quotes, fetched_at=None):
    """What the background refresher would have left on disk."""
    store_mod.home().mkdir(parents=True, exist_ok=True)
    (store_mod.home() / "prices.json").write_text(json.dumps(
        {"fetched_at": fetched_at or time.time(), "prices": quotes}), encoding="utf-8")


def report_order(body, *tickers):
    return [body.index(f"investor-reports/{t}.html") for t in tickers]


class TestTheWatchlist:
    """The corpus as a buying list: what is in its zone, and how far the rest are."""

    def test_the_section_is_open_and_says_how_much_corpus_there_is(self, client):
        body = client.get("/")[1]
        assert folded(body, "analyzed", "Watchlist") is True
        assert "5 tickers, updated 2026-09-05" in body

    def test_it_is_a_list_of_two_line_items_not_a_table(self, client):
        body = client.get("/")[1]
        watchlist = body[body.index("<details id=analyzed"):body.index("</details>", body.index("<details id=analyzed"))]
        assert "<table" not in watchlist
        assert watchlist.count("<div class=wl>") == 5

    def test_every_analyzed_ticker_is_listed_with_its_verdict(self, client):
        body = client.get("/")[1]
        for ticker in ("FLO", "TCEHY", "ACN", "INTC", "DNP.WA"):
            assert ticker in body
        assert "zone $145–$193" in body

    def test_a_ticker_links_to_its_published_report(self, client):
        assert "https://tlempert.github.io/investor-reports/FLO.html" in client.get("/")[1]

    def test_a_ticker_with_a_published_memo_links_to_it_too(self, client, published_memo):
        published_memo("ACN")
        body = client.get("/")[1]
        assert "https://tlempert.github.io/investor-reports/ACN_memo.html" in body
        assert "FLO_memo.html" not in body

    def test_closest_is_in_zone_then_above_then_unknown(self, client):
        body = client.get("/?view=closest")[1]
        a, d, i, f, t = report_order(body, "ACN", "DNP.WA", "INTC", "FLO", "TCEHY")
        assert a < d < i < f < t

    def test_below_the_zone_comes_before_above_it(self, client):
        cache_prices({"INTC": 40.0, "ACN": 200.0})
        body = client.get("/?view=closest")[1]
        body = body[body.index("<details id=analyzed"):]      # INTC is also in the fresh-look box
        d, i, a, f = report_order(body, "DNP.WA", "INTC", "ACN", "FLO")
        assert d < i < a < f

    def test_the_badge_says_in_zone_or_how_far_away(self, client):
        cache_prices({"INTC": 40.0, "ACN": 200.0})
        body = client.get("/")[1]
        assert '<span class="dist in">in zone</span>' in body          # DNP.WA
        assert '<span class="dist below">−11% below</span>' in body   # INTC 40 vs 45
        assert '<span class="dist near">+4%</span>' in body            # ACN 200 vs 193

    def test_far_above_the_zone_is_muted(self, client):
        assert '<span class="dist far">+37%</span>' in client.get("/")[1]   # INTC 68.50 vs 50

    def test_a_live_price_says_now_and_a_run_day_price_says_at_run(self, client):
        cache_prices({"ACN": 175.0})
        body = client.get("/")[1]
        assert "now $175.00" in body
        assert "$68.50 at run" in body

    def test_a_live_quote_in_other_units_falls_back_to_the_run_day_price(self, client):
        cache_prices({"DNP.WA": 2922.0})
        body = client.get("/")[1]
        assert "PLN 29.22 at run" in body and "2,922" not in body

    def test_the_vote_is_a_bar_of_one_cell_per_seat(self, client):
        body = client.get("/")[1]
        start = body.index('<span class=vote title="8 BUY, 3 HOLD, 1 PASS">')
        bar = body[start:body.index("</span>", start)]
        assert bar.count("<i class=v-buy>") == 8
        assert bar.count("<i class=v-hold>") == 3
        assert bar.count("<i class=v-pass>") == 1

    def test_the_note_says_when_prices_were_fetched(self, client):
        assert "5 · prices not fetched yet" in client.get("/")[1]
        cache_prices({"ACN": 175.0}, fetched_at=time.mktime((2026, 12, 4, 9, 30, 0, 0, 0, -1)))
        assert "5 · prices " in client.get("/")[1]
        assert "09:30" in client.get("/")[1]

    def test_the_verdict_is_the_one_coloured_word_in_a_row(self, client):
        body = client.get("/")[1]
        assert "<span class=d-buy>BUY</span>" in body
        assert "<span class=d-wait>WAIT</span>" in body

    def test_a_strong_buy_has_its_own_colour(self):
        assert app_mod.verdict("STRONG BUY") == "<span class=d-strong>STRONG BUY</span>"

    def test_holdings_and_staleness_are_marked_without_emoji(self, client):
        body = client.get("/")[1]
        assert "⚠️" not in body and "✅" not in body
        assert 'title="Held in portfolio"' in body
        assert "2026-01-11 stale" in body

    def test_a_row_offers_a_re_run_that_queues_the_ticker(self, client, store):
        assert "Re-run" in client.get("/")[1]
        client.post("/jobs", {"ticker": "FLO"})
        assert store.list_jobs()[0]["ticker"] == "FLO"

    def test_a_missing_vault_leaves_the_page_standing(self, client, store, tmp_path):
        client.config["corpus_index"] = str(tmp_path / "gone.md")
        body = client.get("/")[1]
        assert "corpus index not found" in body
        assert "Silicon Council" in body


class TestAPassIsNotABuyingChance:
    """A PASS sitting in its zone is still a no: it must not crowd out the buys."""

    @pytest.fixture
    def passed_in_zone(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(
            "**Last updated:** 2026-12-04\n\n"
            "| Ticker | Held | Decision | Δ vs Prior | Buy Zone | Price @ Analysis | Conv. | Council Vote | Date | Updated | Runs | Stale |\n"
            "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
            "| [CRWV](CRWV_Analysis_2026-04-28.md) |  | **PASS** | NEW | $15–$25 | $15 | High | 12 PASS | 2026-04-28 |  | 1 |  |\n"
            "| [ADBE](ADBE_Analysis_2026-09-13.md) |  | **BUY** | NEW | $181–$268 | $250 | Moderate | 8 BUY, 4 WAIT | 2026-09-13 |  | 1 |  |\n"
            "| [NU](NU_Analysis_2026-11-08.md) |  | **WAIT** | NEW | $5.82–$11.66 | $12.03 | Low | 6 WAIT, 6 PASS | 2026-11-08 |  | 1 |  |\n",
            encoding="utf-8")
        client.config["corpus_index"] = str(index)
        return client

    def test_closest_puts_a_pass_after_every_live_decision(self, passed_in_zone):
        body = passed_in_zone.get("/?view=closest")[1]
        adbe, nu, crwv = report_order(body, "ADBE", "NU", "CRWV")
        assert adbe < nu < crwv

    def test_a_pass_in_its_zone_wears_a_quiet_badge(self, passed_in_zone):
        body = passed_in_zone.get("/")[1]
        assert body.count('<span class="dist in">in zone</span>') == 1          # ADBE only
        assert '<span class="dist far">in zone</span>' in body                   # CRWV

    def test_in_zone_counts_and_lists_only_what_could_be_bought(self, passed_in_zone):
        assert "In zone (1)" in passed_in_zone.get("/")[1]
        body = passed_in_zone.get("/?view=inzone")[1]
        assert "investor-reports/ADBE.html" in body and "investor-reports/CRWV.html" not in body


class TestTheWatchlistChips:
    """Sixty rows on a phone: the chips are the whole interface."""

    def test_best_is_the_chip_in_force_by_default(self, client):
        body = client.get("/")[1]
        assert "<span class=on>Best</span>" in body
        for view in ("closest", "newest", "held", "az", "inzone", "BUY", "WAIT"):
            assert f'href="/?view={view}#analyzed"' in body

    def test_the_chips_count_the_whole_corpus_not_the_filtered_view(self, client):
        body = client.get("/?view=BUY")[1]
        assert "In zone (2)" in body and "WAIT (2)" in body
        assert "<span class=on>BUY (3)</span>" in body

    def test_a_verdict_no_row_carries_gets_no_chip(self, client):
        assert "HOLD (" not in client.get("/")[1]

    def test_in_zone_keeps_only_the_rows_inside_their_zone(self, client):
        body = client.get("/?view=inzone")[1]
        assert "ACN.html" in body and "DNP.WA.html" in body and "INTC.html" not in body

    def test_a_verdict_chip_keeps_only_that_verdict(self, client):
        body = client.get("/?view=BUY")[1]
        assert "ACN.html" in body and "INTC.html" not in body

    def test_held_keeps_only_the_portfolio(self, client):
        body = client.get("/?view=held")[1]
        assert "TCEHY.html" in body and "ACN.html" not in body

    def test_newest_puts_the_latest_analysis_first(self, client):
        body = client.get("/?view=newest")[1]
        a, d, i, t, f = report_order(body, "ACN", "DNP.WA", "INTC", "TCEHY", "FLO")
        assert a < d < i < t < f

    def test_a_to_z_sorts_by_ticker(self, client):
        body = client.get("/?view=az")[1]
        a, d, f, i, t = report_order(body, "ACN", "DNP.WA", "FLO", "INTC", "TCEHY")
        assert a < d < f < i < t

    def test_a_view_nobody_has_is_the_default_rather_than_an_error(self, client):
        status, body = client.get("/?view=sideways")
        assert status == 200
        assert "<span class=on>Best</span>" in body


class TestThePageOnAPhone:
    """A 375px screen: the page stays its own width, and a chip keeps your place."""

    def test_every_table_scrolls_sideways_inside_its_own_box(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        store.enqueue("ADBE")
        body = client.get("/runs")[1]
        assert body.count("<table") == body.count("<div class=scroll><table") > 0

    def test_low_value_columns_fold_away_on_a_narrow_screen(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        body = client.get("/runs")[1]
        assert "sm-hide" in body
        assert "@media (max-width: 520px)" in body and ".sm-hide { display: none; }" in body

    def test_a_candidate_is_a_two_line_item_with_its_note_on_a_line_of_its_own(self, client, store):
        store.add_candidate("FLO", "find-candidates", "cheap bakery")
        body = client.get("/ideas")[1]
        assert "<table" not in body
        item = body[body.index("<div class=wl>"):]
        assert item.index("<b>FLO</b>") < item.index("find-candidates") < item.index("cheap bakery")
        assert '<div class="l2 note">cheap bakery</div>' in item

    def test_a_long_note_shows_its_start_and_opens_whole_on_a_tap(self, client, store):
        note = "Intrinsic Value Newsletter 2026-10-25: " + "a long reason that keeps going " * 12 + "THE END"
        store.add_candidate("NFLX", "manual", note)
        body = client.get("/ideas")[1]
        more = body[body.index("<details class=more>"):body.index("</details>", body.index("<details class=more>"))]
        summary = more[more.index("<summary>"):more.index("</summary>")]
        assert "Intrinsic Value Newsletter" in summary and "THE END" not in summary
        assert "THE END" in more[more.index("</summary>"):]
        assert "details.more[open] > summary { display: none; }" in body

    def test_chips_are_big_enough_to_tap(self, client):
        assert "min-height: 44px" in client.get("/")[1]

    def test_a_chip_restores_the_scroll_position(self, client):
        body = client.get("/")[1]
        assert "data-keep-scroll" in body and "sessionStorage" in body


class TestTheRunningStrip:
    def test_an_idle_council_shows_no_strip(self, client, store):
        job_id = store.enqueue("ADBE")
        store.finish(job_id, "done")
        assert "class=strip" not in client.get("/")[1]

    def test_a_running_analysis_says_which_step_it_is_on(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        body = client.get("/")[1]
        strip = body[body.index("<div class=strip>"):]
        strip = strip[:strip.index("</div>")]
        assert f'href="/jobs/{job_id}"' in strip
        assert "running · Forensic search" in strip
        assert "<span class=bar>" in strip

    def test_a_queued_one_says_queued(self, client, store):
        store.enqueue("ADBE")
        body = client.get("/")[1]
        strip = body[body.index("<div class=strip>"):]
        assert "queued" in strip[:strip.index("</div>")]

    def test_the_strip_sits_above_the_watchlist(self, client, store):
        store.enqueue("ADBE")
        body = client.get("/")[1]
        assert body.index("<div class=strip>") < body.index("<details id=analyzed")


class TestTheCandidateList:
    def test_an_empty_queue_says_so_rather_than_showing_an_empty_table(self, client):
        assert "Nothing is waiting" in client.get("/ideas")[1]

    def test_adding_a_candidate_puts_it_on_the_page_with_its_note(self, client, store):
        assert client.post("/candidates", {"ticker": "adbe", "note": "subscription cash"})[0] == 303
        assert client.location == "/ideas"
        body = client.get("/ideas")[1]
        assert "ADBE" in body and "subscription cash" in body and "manual" in body

    def test_a_candidate_that_is_not_a_ticker_comes_back_with_the_reason(self, client, store):
        client.post("/candidates", {"ticker": "not a ticker"})
        assert store.list_candidates() == []
        assert client.location.startswith("/ideas?error=")
        assert "not a ticker" in client.get(client.location)[1]

    def test_analyzing_a_candidate_queues_it_and_lands_on_the_job(self, client, store):
        store.add_candidate("ADBE", "find-candidates", "")
        status, _ = client.post("/candidates/ADBE/analyze", {})
        job = store.list_jobs()[0]
        assert (status, client.location) == (303, f"/jobs/{job['id']}")
        assert store.list_candidates()[0]["job_id"] == job["id"]

    def test_analyzing_a_ticker_already_running_links_that_run_instead_of_erroring(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        client.post("/candidates/ADBE/analyze", {})
        assert client.location == f"/jobs/{job_id}"
        assert len(store.list_jobs()) == 1
        assert store.list_candidates()[0]["job_id"] == job_id

    def test_a_queued_candidate_shows_its_state_and_links_to_the_run(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        client.post("/candidates/ADBE/analyze", {})
        body = client.get("/ideas")[1]
        assert "queued" in body
        assert f'/jobs/{store.list_candidates()[0]["job_id"]}' in body

    def test_a_candidate_whose_run_finished_leaves_the_list(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        client.post("/candidates/ADBE/analyze", {})
        store.finish(store.list_jobs()[0]["id"], "done")
        assert "Nothing is waiting" in client.get("/ideas")[1]

    def test_removing_a_candidate_takes_it_off_the_page(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        assert client.post("/candidates/ADBE/remove", {})[0] == 303
        assert client.location == "/ideas"
        assert store.list_candidates() == []

    def test_html_in_a_note_is_escaped_not_rendered(self, client, store):
        store.add_candidate("ADBE", "manual", "<script>alert(1)</script>")
        body = client.get("/ideas")[1]
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body

    def test_running_a_ticker_from_the_plain_box_links_the_candidate_that_named_it(self, client, store):
        store.add_candidate("ADBE", "find-candidates", "")
        client.post("/jobs", {"ticker": "adbe"})
        assert store.list_candidates()[0]["job_id"] == store.list_jobs()[0]["id"]

    def test_candidate_routes_need_the_password(self, store):
        config = app_mod.make_config(PASSWORD, port=0)
        config["corpus_index"] = CORPUS_FIXTURE
        server = app_mod.create_server(store, config, port=0)
        import threading
        threading.Thread(target=server.serve_forever, daemon=True).start()
        anonymous = _Client(server.server_address[1])
        try:
            assert anonymous.post("/candidates", {"ticker": "ADBE"})[0] == 303
            assert anonymous.location == "/login"
            assert store.list_candidates() == []
        finally:
            server.shutdown()
            server.server_close()


class TestFindingCandidatesFromThePage:
    """The scan the dashboard can start for itself, and what it leaves behind."""

    def test_the_ideas_page_offers_a_scan_with_an_optional_theme(self, client):
        body = client.get("/ideas")[1]
        assert 'action="/discover"' in body
        assert 'name=theme placeholder="theme, optional"' in body
        assert "<button>Find candidates</button>" in body

    def test_starting_a_scan_lands_on_its_job_page(self, client, store):
        status, _ = client.post("/discover", {"theme": "UK consumer"})
        job = store.list_jobs()[0]
        assert (status, client.location) == (303, f"/jobs/{job['id']}")
        assert (job["kind"], job["ticker"]) == ("discover", "UK consumer")

    def test_a_second_scan_goes_to_the_one_already_running(self, client, store):
        client.post("/discover", {"theme": ""})
        first = client.location
        client.post("/discover", {"theme": "European industrials"})
        assert client.location == first
        assert len(store.list_jobs()) == 1

    def test_the_runs_table_names_a_scan_by_what_it_is_hunting(self, client, store):
        store.enqueue_discovery("UK consumer")
        body = client.get("/runs")[1]
        assert "Find candidates: UK consumer" in body
        assert "class=bar" not in body

    def test_a_live_analysis_shows_eleven_segments_and_the_step_it_is_on(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        body = client.get("/")[1]
        bar = body[body.index("<span class=bar>"):body.index("</span>", body.index("<span class=bar>"))]
        assert bar.count("<i class=") == 11
        assert "<i class=done>" in bar and "<i class=failed>" in bar and "<i class=pending>" in bar
        assert "Forensic search" in body

    def test_a_finished_scan_shows_what_it_said_and_what_it_parked(self, client, store, tmp_path):
        job_id = store.enqueue_discovery("UK consumer")
        store.mark_running(job_id, "sess-1")
        folder = store_mod.home() / "jobs" / job_id
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(
            json.dumps({"result": "Three names survived.\n  1. GRG.L"}), encoding="utf-8")
        store.finish(job_id, "done")
        store.add_candidate("GRG.L", "find-candidates", "bakery")
        store.add_candidate("OTHER", "manual", "not from the scan")
        body = client.get(f"/jobs/{job_id}")[1]
        assert '<div class=report>Three names survived.\n  1. GRG.L</div>' in body
        assert "Added to candidates" in body
        assert "GRG.L" in body and "OTHER" not in body
        assert "ol class=track" not in body

    def test_a_scan_can_still_be_asked_a_question(self, client, store):
        job_id = store.enqueue_discovery("")
        client.post(f"/jobs/{job_id}/questions", {"question": "why those three?"})
        assert "why those three?" in client.get(f"/jobs/{job_id}")[1]


def folded(body, section_id, title):
    """The heading a section folds under, read the way a browser would see it."""
    match = re.search(rf"<details id={re.escape(section_id)}[ >]", body)
    if match is None:
        return None
    start = match.start()
    opening = body[start:body.index(">", start) + 1]
    summary = body[body.index("<summary>", start):body.index("</summary>", start)]
    assert f"<h2>{title}</h2>" in summary, summary
    return " open" in opening


class TestEverySectionFolds:
    """On a phone every section is a tap to fold, and stays the way it was left."""

    def test_the_home_page_is_the_watchlist_and_nothing_else(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        store.finish(store.enqueue("ACN"), "done")
        body = client.get("/")[1]
        assert folded(body, "analyze", "Analyze") is None and "name=ticker" in body
        assert folded(body, "analyzed", "Watchlist") is True
        for gone in ("candidates", "runs", "discover"):
            assert folded(body, gone, "") is None
        assert 'action="/discover"' not in body and "Run history" not in body

    def test_the_ideas_page_opens_candidates_then_find_candidates(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        body = client.get("/ideas")[1]
        assert "<h1>Ideas</h1>" in body
        assert folded(body, "candidates", "Candidates") is True
        assert folded(body, "discover", "Find candidates") is True
        assert "1 waiting" in body
        assert body.index("<details id=candidates") < body.index("<details id=discover")

    def test_the_runs_page_counts_the_runs_and_the_failures(self, client, store):
        failed = store.enqueue("ADBE")
        store.finish(failed, "failed", exit_code=1)
        store.finish(store.enqueue("ACN"), "done")
        body = client.get("/runs")[1]
        assert "<h1>Runs</h1>" in body
        assert "2 runs · 1 failed" in body

    def test_a_full_page_of_runs_says_there_are_more(self, client, store):
        for n in range(51):
            store.finish(store.enqueue(f"T{n}"), "done")
        body = client.get("/runs")[1]
        assert "50+ runs" in body
        assert body.count('<tr><td class=nw><a href="/jobs/') == 50

    def test_the_run_history_has_no_separate_open_link(self, client, store):
        store.enqueue("ADBE")
        assert ">open</a>" not in client.get("/runs")[1]

    def test_an_analysis_page_folds_its_pipeline_and_its_questions(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        body = client.get(f"/jobs/{job_id}")[1]
        assert folded(body, "pipeline", "Pipeline") is True
        assert folded(body, "questions", "Questions") is True
        assert "<details id=timings>" in body

    def test_a_scan_page_folds_what_it_said_and_what_it_parked(self, client, store):
        job_id = store.enqueue_discovery("UK consumer")
        store.mark_running(job_id, "sess-1")
        folder = store_mod.home() / "jobs" / job_id
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps({"result": "One name."}), encoding="utf-8")
        store.add_candidate("GRG.L", "find-candidates", "bakery")
        body = client.get(f"/jobs/{job_id}")[1]
        assert folded(body, "result", "Result") is True
        assert folded(body, "added", "Added to candidates") is True

    def test_every_page_remembers_what_was_folded_and_survives_a_browser_that_refuses(self, client, store):
        job_id = store.enqueue("ADBE")
        for path in ("/", "/ideas", "/runs", f"/jobs/{job_id}"):
            body = client.get(path)[1]
            script = body[body.index("FOLD_KEY"):]
            assert "localStorage" in script and "try {" in script

    def test_only_a_tap_is_remembered_not_the_open_a_page_arrives_with(self, client):
        # Browsers fire `toggle` for a <details open> as it is parsed, so a toggle
        # listener records every server default as the reader's choice.
        script = client.get("/")[1]
        script = script[script.index("FOLD_KEY"):]
        assert "'toggle'" not in script and "addEventListener('click'" in script
        assert "'fold2:'" in script          # values the toggle listener saved are ignored


def started_on(store, job_id, day):
    """Backdate a job's start, so the corpus row of that day belongs to it."""
    when = time.mktime(time.strptime(day + " 12:00", "%Y-%m-%d %H:%M"))
    store.db.execute("UPDATE jobs SET started_at = ?, first_started_at = ? WHERE id = ?",
                     (when, when, job_id))


class TestTheVerdictCard:
    """A finished analysis answers the question first: what did the council say."""

    @pytest.fixture
    def acn(self, store):
        job_id = store.enqueue("ACN")
        store.mark_running(job_id, "sess-1")
        started_on(store, job_id, "2026-08-20")
        store.finish(job_id, "done", report_url="https://example.test/ACN.html")
        store.save_metrics(job_id, {"stopped_at": None, "verdict": "BUY"})
        return job_id

    def card(self, body):
        start = body.index("<div class=card>")
        return body[start:body.index("<details id=", start)]

    def test_the_card_carries_the_corpus_row_this_run_wrote(self, client, acn):
        card = self.card(client.get(f"/jobs/{acn}")[1])
        assert "<span class=d-buy>BUY</span>" in card
        assert "Low" in card
        assert "$145–$193" in card
        assert "$181.35" in card
        assert '<span class="dist in">in zone</span>' in card
        assert "8 BUY · 3 HOLD · 1 PASS" in card
        assert card.count("<i class=v-buy>") == 8

    def test_the_card_uses_the_live_price_when_there_is_one(self, client, acn):
        cache_prices({"ACN": 200.0})
        card = self.card(client.get(f"/jobs/{acn}")[1])
        assert "$200.00" in card and '<span class="dist near">+4%</span>' in card

    def test_the_price_cell_says_now_once_and_the_run_price_beneath(self, client, acn):
        cache_prices({"ACN": 200.0})
        card = self.card(client.get(f"/jobs/{acn}")[1])
        assert "<div><small>Price now</small>$200.00<small>$181.35 at run</small></div>" in card
        assert "now $200.00" not in card

    def test_report_and_memo_are_big_buttons(self, client, acn, published_memo):
        published_memo("ACN")
        card = self.card(client.get(f"/jobs/{acn}")[1])
        assert '<a class=btn href="https://example.test/ACN.html">Report</a>' in card
        assert 'class=btn href="https://tlempert.github.io/investor-reports/ACN_memo.html">Memo</a>' in card
        assert ".btn {" in client.get(f"/jobs/{acn}")[1]

    def test_the_heading_says_when_it_finished(self, client, acn):
        body = client.get(f"/jobs/{acn}")[1]
        assert f"<h1>ACN <span class=muted>finished {time.strftime('%Y-%m-%d')}" in body

    def test_a_corpus_row_older_than_the_run_is_not_this_runs_card(self, client, store):
        job_id = store.enqueue("INTC")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done", report_url="https://example.test/INTC.html")
        store.save_metrics(job_id, {"stopped_at": None, "verdict": "PASS"})
        card = self.card(client.get(f"/jobs/{job_id}")[1])
        assert "<span class=d-pass>PASS</span>" in card
        assert "$45–$50" not in card and "6 WAIT" not in card

    def test_the_run_details_and_timings_are_folded_away_below_the_questions(
            self, client, acn, council_root):
        finish_the_pipeline(council_root)
        body = client.get(f"/jobs/{acn}")[1]
        assert folded(body, "details", "Run details") is False
        details = body[body.index("<details id=details"):]
        assert "session sess-1" in details and "<summary>Timings</summary>" in details
        assert body.index("<details id=questions") < body.index("<details id=details")

    def test_the_pipeline_is_folded_once_the_run_has_settled(self, client, acn, council_root):
        finish_the_pipeline(council_root)
        assert folded(client.get(f"/jobs/{acn}")[1], "pipeline", "Pipeline") is False

    def test_a_settled_run_whose_steps_are_gone_says_so(self, client, store, acn):
        body = client.get(f"/jobs/{acn}")[1]         # no ACN manifest under COUNCIL_ROOT
        summary = body[body.index("<details id=pipeline"):body.index("</summary>", body.index("<details id=pipeline"))]
        assert "step record no longer on disk" in summary

    def test_a_running_run_has_no_card(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        assert "<div class=card>" not in client.get(f"/jobs/{job_id}")[1]


def nav_of(body):
    return body[body.index("<nav>"):body.index("</nav>")]


class TestTheThreeTabs:
    """A phone gets three tabs: what to buy, what to run next, what has run."""

    def test_the_nav_is_watchlist_ideas_runs(self, client):
        nav = nav_of(client.get("/")[1])
        assert re.findall(r'href="([^"]+)"', nav) == ["/", "/ideas", "/runs"]
        assert ">Watchlist</a>" in nav and ">Ideas</a>" in nav and ">Runs</a>" in nav
        assert "Metrics" not in nav and "Jobs" not in nav

    @pytest.mark.parametrize("path, tab", [("/", "/"), ("/ideas", "/ideas"), ("/runs", "/runs")])
    def test_each_page_marks_its_own_tab(self, client, path, tab):
        nav = nav_of(client.get(path)[1])
        assert re.findall(r'<a href="([^"]+)" aria-current=page>', nav) == [tab]

    def test_a_job_page_counts_as_runs(self, client, store):
        job_id = store.enqueue("ADBE")
        nav = nav_of(client.get(f"/jobs/{job_id}")[1])
        assert re.findall(r'<a href="([^"]+)" aria-current=page>', nav) == ["/runs"]

    def test_the_current_tab_is_bold(self, client):
        assert "nav a[aria-current] {" in client.get("/")[1]

    def test_log_out_is_a_footer_not_a_tab(self, client, store):
        job_id = store.enqueue("ADBE")
        for path in ("/", "/ideas", "/runs", f"/jobs/{job_id}"):
            body = client.get(path)[1]
            assert "logout" not in nav_of(body)
            footer = body[body.index("<footer>"):body.index("</footer>")]
            assert '<form method="post" action="/logout"' in footer and "Log out" in footer

    def test_the_login_page_has_neither(self, client):
        body = client.get("/login")[1]
        assert "<nav>" not in body and "<footer>" not in body


class TestTheRunsPage:
    """Every run on one table, with what it cost: the old metrics page folded in."""

    @pytest.fixture
    def measured(self, store):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        store.save_metrics(job_id, {"wall_seconds": 1500, "cost_usd": 11.25, "num_turns": 288,
                                    "verdict": "BUY",
                                    "fallbacks": [{"key": "lynch"}, {"key": "sherlock"}]})
        return job_id

    def row_of(self, body, job_id):
        start = body.index(f'<a href="/jobs/{job_id}">', body.index("<table"))
        return body[body.rindex("<tr>", 0, start):body.index("</tr>", start)]

    def test_the_columns_and_which_fold_on_a_phone(self, client, measured):
        body = client.get("/runs")[1]
        assert ("<tr><th>Ticker<th>State<th>Verdict<th class=nw>Wall<th>Cost"
                "<th class=sm-hide>Turns<th class=sm-hide>Fallbacks</tr>") in body

    def test_a_measured_run_shows_its_wall_cost_turns_and_fallbacks(self, client, measured):
        row = self.row_of(client.get("/runs")[1], measured)
        assert "<span class=d-buy>BUY</span>" in row
        assert "<td class=nw>25m 00s</td>" in row
        assert "<td class=nw>$11.25</td>" in row
        assert "<td class=sm-hide>288</td>" in row
        assert "<td class=sm-hide>2</td>" in row

    def test_an_unmeasured_run_leaves_the_measures_blank(self, client, store):
        job_id = store.enqueue("ACN")
        row = self.row_of(client.get("/runs")[1], job_id)
        assert "<td class=nw></td><td class=sm-hide></td><td class=sm-hide></td>" in row

    def test_the_jsonl_export_is_linked_below_the_table(self, client, measured):
        body = client.get("/runs")[1]
        assert '<a href="/metrics.jsonl">metrics.jsonl</a>' in body
        assert body.index("</table>") < body.index("/metrics.jsonl")

    def test_an_idle_council_says_nothing_is_running(self, client, measured):
        body = client.get("/runs")[1]
        assert "<p class=muted>Nothing running.</p>" in body
        assert "class=strip" not in body

    def test_a_run_in_flight_is_on_the_strip_above_the_table(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        body = client.get("/runs")[1]
        assert "Nothing running." not in body
        assert body.index("<div class=strip>") < body.index("<table")
        assert "running · Forensic search" in body


class TestTheIdeasPage:
    def test_an_error_is_shown_on_the_ideas_page(self, client):
        body = client.get("/ideas?error=bad+ticker")[1]
        assert "<p class=err>bad ticker</p>" in body

    def test_a_ticker_box_error_still_comes_back_home(self, client):
        client.post("/jobs", {"ticker": "not a ticker"})
        assert client.location.startswith("/?error=")


BEST_CORPUS = (
    "**Last updated:** 2026-12-04\n\n"
    "| Ticker | Held | Decision | Δ vs Prior | Buy Zone | Price @ Analysis | Conv. | Council Vote | Date | Updated | Runs | Stale |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    "| [HD](HD.md) |  | **WAIT** | NEW | $100–$120 | $110 | High | 12 WAIT | 2026-11-01 |  | 1 |  |\n"
    "| [KO](KO.md) |  | **BUY** | NEW | $100–$120 | $110 | High | 12 BUY | 2026-11-02 |  | 1 |  |\n"
    "| [AAPL](AAPL.md) |  | **WAIT** | NEW | $100–$120 | $95 | High | 12 WAIT | 2026-11-03 |  | 1 |  |\n"
    "| [PEP](PEP.md) |  | **BUY** | NEW | $100–$120 | $125 | Moderate | 12 BUY | 2026-11-04 |  | 1 |  |\n"
    "| [V](V.md) |  | **BUY** | NEW | $100–$120 | $138 | High | 12 BUY | 2026-11-05 |  | 1 |  |\n"
    "| [MA](MA.md) |  | **STRONG BUY** | NEW | $100–$120 | $180 | High | 12 BUY | 2026-11-06 |  | 1 |  |\n"
    "| [FLO](FLO.md) |  | **BUY** | NEW | — | $10 | High | 12 BUY | 2026-11-07 |  | 1 |  |\n"
    "| [CRWV](CRWV.md) |  | **PASS** | NEW | $100–$120 | $110 | High | 12 PASS | 2026-11-08 |  | 1 |  |\n"
    "| [NU](NU.md) |  | **PASS/SELL** | NEW | $100–$120 | $110 | High | 12 PASS | 2026-11-09 |  | 1 |  |\n")


class TestTheBestRanking:
    """Best: what can be bought now first, then the strongest verdict, then conviction.

    Zone $100–$120 throughout: KO in it, PEP +4%, AAPL below, HD in it,
    V +15%, MA +50%, FLO no zone; CRWV and NU say no from inside the zone."""

    @pytest.fixture
    def ranked(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(BEST_CORPUS, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        return client

    def test_best_is_the_default_and_its_order(self, ranked):
        body = ranked.get("/")[1]
        order = report_order(body, "KO", "PEP", "AAPL", "HD", "V", "MA", "FLO", "CRWV", "NU")
        assert order == sorted(order)

    def test_within_buyable_now_verdict_then_conviction(self, ranked):
        ko, pep, hd = report_order(ranked.get("/")[1], "KO", "PEP", "HD")
        assert ko < pep < hd               # BUY High, BUY Moderate, WAIT High

    def test_anything_buyable_now_beats_a_buy_fifteen_percent_above(self, ranked):
        hd, v = report_order(ranked.get("/")[1], "HD", "V")
        assert hd < v

    def test_close_beats_far_even_against_a_strong_buy(self, ranked):
        v, ma, flo = report_order(ranked.get("/")[1], "V", "MA", "FLO")
        assert v < ma < flo

    def test_a_no_goes_last_even_in_its_zone(self, ranked):
        body = ranked.get("/")[1]
        flo, crwv, nu = report_order(body, "FLO", "CRWV", "NU")
        assert flo < crwv and flo < nu
        assert body.count('<span class="dist far">in zone</span>') == 2

    def test_a_live_price_moves_a_row_between_bands(self, ranked):
        cache_prices({"V": 115.0})
        v, pep = report_order(ranked.get("/")[1], "V", "PEP")
        assert v < pep                     # V now in zone, BUY High

    def test_best_says_how_it_ranks(self, ranked):
        body = ranked.get("/")[1]
        assert ("<p class=muted>Best: fresh verdicts first, then buyable now (in zone or ≤10% above), "
                "then verdict, then conviction.</p>") in body
        assert "Best: buyable now" not in ranked.get("/?view=closest")[1]

    def test_best_is_the_first_chip_and_closest_the_second(self, ranked):
        body = ranked.get("/")[1]
        chips = body[body.index("<p class=chips>"):body.index("</p>", body.index("<p class=chips>"))]
        assert chips.index("<span class=on>Best</span>") < chips.index('href="/?view=closest#analyzed">Closest<')
        assert chips.index("Closest") < chips.index("In zone")

    def test_closest_keeps_its_own_order(self, ranked):
        body = ranked.get("/?view=closest")[1]
        assert "<span class=on>Closest</span>" in body
        order = report_order(body, "HD", "KO", "AAPL", "PEP", "V", "MA", "FLO", "CRWV", "NU")
        assert order == sorted(order)

    def test_in_zone_counts_neither_no_and_orders_by_best(self, ranked):
        assert "In zone (2)" in ranked.get("/")[1]
        body = ranked.get("/?view=inzone")[1]
        assert "investor-reports/NU.html" not in body and "investor-reports/CRWV.html" not in body
        ko, hd = report_order(body, "KO", "HD")
        assert ko < hd

    def test_a_decision_view_orders_by_best(self, ranked):
        body = ranked.get("/?view=WAIT")[1]
        aapl, hd = report_order(body, "AAPL", "HD")
        assert aapl < hd                   # both band 0 WAIT High: further below first


STALE_CORPUS = (
    "**Last updated:** 2026-12-04\n\n"
    "| Ticker | Held | Decision | Δ vs Prior | Buy Zone | Price @ Analysis | Conv. | Council Vote | Date | Updated | Runs | Stale |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    "| [OLDW](OLDW.md) |  | **WAIT** | NEW | $100–$120 | $110 | High | 12 WAIT | 2026-06-20 |  | 1 | ⚠️ |\n"
    "| [OLD](OLD.md) |  | **BUY** | NEW | $100–$120 | $110 | High | 12 BUY | 2026-06-21 |  | 1 | ⚠️ |\n"
    "| [WT](WT.md) |  | **WAIT** | NEW | $100–$120 | $138 | Moderate | 12 WAIT | 2026-11-20 |  | 1 |  |\n"
    "| [OLDP](OLDP.md) |  | **PASS** | NEW | $100–$120 | $110 | High | 12 PASS | 2026-06-21 |  | 1 | ⚠️ |\n"
    "| [OLDF](OLDF.md) |  | **BUY** | NEW | $100–$120 | $168 | High | 12 BUY | 2026-06-21 |  | 1 | ⚠️ |\n")


def days_since(day):
    import datetime
    return (datetime.date.today() - datetime.date.fromisoformat(day)).days


class TestStaleVerdicts:
    """An old verdict never tops the list; an old verdict at a good price asks for a re-run."""

    @pytest.fixture
    def aged(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(STALE_CORPUS, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        return client

    def box(self, body):
        start = body.index("<details id=refresh")
        return body[start:body.index("</details>", start)]

    def watchlist(self, body):
        return body[body.index("<details id=analyzed"):]

    def test_a_fresh_wait_fifteen_percent_above_ranks_above_a_stale_buy_in_zone(self, aged):
        wt, old = report_order(self.watchlist(aged.get("/")[1]), "WT", "OLD")
        assert wt < old

    def test_a_no_is_still_last_after_the_stale_rows(self, aged):
        old, oldf, oldp = report_order(self.watchlist(aged.get("/")[1]), "OLD", "OLDF", "OLDP")
        assert old < oldp and oldf < oldp

    def test_the_box_sits_open_between_the_strip_and_the_watchlist(self, aged, store):
        store.enqueue("ADBE")
        body = aged.get("/")[1]
        assert folded(body, "refresh", "Worth a fresh look") is True
        assert "old verdicts at a good price" in body
        assert body.index("<div class=strip>") < body.index("<details id=refresh") \
            < body.index("<details id=analyzed")

    def test_the_box_lists_old_buys_and_waits_buyable_now_best_first(self, aged):
        box = self.box(aged.get("/")[1])
        old, oldw = report_order(box, "OLD", "OLDW")
        assert old < oldw
        assert "<span class=d-buy>BUY</span>" in box and "High" in box
        assert '<span class="dist in">in zone</span>' in box
        assert f"2026-06-21 · {days_since('2026-06-21')} days old" in box
        assert '<input type=hidden name=ticker value="OLD"><button>Re-run</button>' in box

    def test_the_box_leaves_out_a_no_and_one_too_far_above_and_fresh_rows(self, aged):
        box = self.box(aged.get("/")[1])
        for ticker in ("OLDP", "OLDF", "WT"):
            assert f"investor-reports/{ticker}.html" not in box

    def test_the_box_holds_at_most_five(self, client, tmp_path):
        rows = "".join(
            f"| [S{n}](S{n}.md) |  | **BUY** | NEW | $100–$120 | $110 | High | 12 BUY | 2026-06-21 |  | 1 | ⚠️ |\n"
            for n in range(7))
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(STALE_CORPUS.split("| [OLDW]")[0] + rows, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        assert self.box(client.get("/")[1]).count("<div class=wl>") == 5

    def test_nothing_old_and_well_priced_means_no_box(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(BEST_CORPUS, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        body = client.get("/")[1]
        assert folded(body, "refresh", "") is None and "Worth a fresh look" not in body


UPDATED_CORPUS = (
    "**Last updated:** 2026-12-04\n\n"
    "| Ticker | Held | Decision | Δ vs Prior | Buy Zone | Price @ Analysis | Conv. | Council Vote | Date | Updated | Runs | Stale |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    "| [OLD](OLD.md) |  | **BUY** | NEW | $100–$120 | $110 | High | 12 BUY | 2026-06-21 | 2026-11-30 holds | 1 | ⚠️ |\n"
    "| [NOPE](NOPE.md) |  | **BUY** | NEW | $100–$120 | $110 | High | 12 BUY | 2026-06-21 | 2026-12-01 triaged_no | 1 | ⚠️ |\n")


def write_update_note(folder, ticker, block, day=None):
    folder.mkdir(parents=True, exist_ok=True)
    note = folder / f"{ticker}_Update_{day or time.strftime('%Y-%m-%d')}.md"
    note.write_text(f"# {ticker} update\n\nThe zone still holds.\n\n"
                    f"```json update_verdict\n{json.dumps(block)}\n```\n", encoding="utf-8")
    return note


class TestTheUpdateFlow:
    """An Update re-checks a stale report; its page says what it concluded, not how."""

    @pytest.fixture
    def updated(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(UPDATED_CORPUS, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        return client

    @pytest.fixture
    def reports(self, client, tmp_path):
        folder = tmp_path / "reports"
        client.config["reports_dir"] = str(folder)
        return folder

    def finished_update(self, store, ticker="ACN"):
        job_id = store.enqueue_update(ticker)
        store.mark_running(job_id, "sess-u")
        started_on(store, job_id, "2026-01-01")
        store.finish(job_id, "done")
        return job_id

    def box(self, body):
        start = body.index("<details id=refresh")
        return body[start:body.index("</details>", start)]

    def test_fresh_look_offers_update_next_to_rerun(self, client, tmp_path):
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(STALE_CORPUS, encoding="utf-8")
        client.config["corpus_index"] = str(index)
        box = self.box(client.get("/")[1])
        rerun = box.index('<input type=hidden name=ticker value="OLD"><button>Re-run</button>')
        update = box.index('<form class=inline method="post" action="/updates">'
                           '<input type=hidden name=ticker value="OLD"><button>Update</button></form>')
        assert rerun < update

    def test_post_updates_enqueues_and_redirects(self, client, store):
        status, _ = client.post("/updates", {"ticker": "acn"})
        job = store.list_jobs()[0]
        assert status == 303 and client.location == f"/jobs/{job['id']}"
        assert (job["ticker"], job["kind"]) == ("ACN", "update")

    def test_a_bad_ticker_for_update_comes_back_with_the_reason(self, client, store):
        client.post("/updates", {"ticker": "not a ticker"})
        assert store.list_jobs() == []
        assert client.location.startswith("/?error=")

    def test_done_update_page_shows_outcome_and_zone_change(self, client, store, reports):
        job_id = self.finished_update(store)
        write_update_note(reports, "ACN", {
            "outcome": "revised", "decision": "WAIT", "buy_zone": "$130–$170", "price": "$181.35",
            "prior_decision": "BUY", "prior_buy_zone": "$145–$193",
            "reasons": ["owner EPS fell 12%", "rates rose"], "cross_check": "codex-sol", "path": "ledger"})
        body = client.get(f"/jobs/{job_id}")[1]
        card = body[body.index("<div class=card>"):]
        assert "<h1>ACN update" in body
        assert "<span class=d-wait>WAIT</span> <span class=muted>revised</span>" in card
        assert "<span class=d-buy>BUY</span> → <span class=d-wait>WAIT</span>" in card
        assert "$145–$193 → $130–$170" in card and "$181.35" in card
        assert "<li>owner EPS fell 12%</li>" in card and "<li>rates rose</li>" in card
        assert "cross-checked by codex-sol" in card
        assert f'href="/jobs/{job_id}/update">Update note</a>' in card
        assert "Full run queued" not in card
        for machinery in ("<details id=pipeline", "Continue run", "Verdict →", "<details id=questions"):
            assert machinery not in body

    def test_a_holding_update_says_the_verdict_and_zone_hold(self, client, store, reports):
        job_id = self.finished_update(store)
        write_update_note(reports, "ACN", {"outcome": "holds", "decision": "BUY", "buy_zone": "$145–$193",
                                           "price": "$170", "reasons": [], "cross_check": None})
        card = client.get(f"/jobs/{job_id}")[1]
        assert "verdict and zone hold" in card and "<span class=d-buy>BUY</span>" in card
        assert "not cross-checked" in card

    def test_the_update_note_is_served_as_text(self, client, store, reports):
        job_id = self.finished_update(store)
        write_update_note(reports, "ACN", {"outcome": "unverified"})
        status, body = client.get(f"/jobs/{job_id}/update")
        assert status == 200 and "The zone still holds." in body

    def test_rerun_update_links_the_queued_analysis(self, client, store, reports):
        job_id = self.finished_update(store)
        analysis = store.enqueue("ACN")
        store.set_followed_by(job_id, analysis)
        write_update_note(reports, "ACN", {"outcome": "rerun", "reasons": ["the moat thesis broke"],
                                           "cross_check": None, "path": "triage"})
        card = client.get(f"/jobs/{job_id}")[1]
        assert f'href="/jobs/{analysis}">Full run queued →</a>' in card
        assert "<li>the moat thesis broke</li>" in card

    def test_a_done_update_with_no_note_shows_its_error(self, client, store, reports):
        job_id = store.enqueue_update("ACN")
        store.mark_running(job_id, "sess-u")
        store.finish(job_id, "failed", error="no update verdict")
        body = client.get(f"/jobs/{job_id}")[1]
        assert "<div class=err>no update verdict</div>" in body and "<div class=card>" not in body

    def test_a_running_update_shows_no_step_bar_even_with_a_manifest_on_disk(
            self, client, store, council_root):
        job_id = store.enqueue_update("ADBE")
        store.mark_running(job_id, "sess-u")
        page_ = client.get(f"/jobs/{job_id}")[1]
        assert "Forensic search" not in page_ and "Cancel run" in page_ and "status.json" in page_
        for path in ("/", "/runs"):
            body = client.get(path)[1]
            assert "ADBE update" in body and "<span class=bar>" not in body
        status = json.loads(client.get(f"/jobs/{job_id}/status.json")[1])
        assert [s["name"] for s in status["steps"]] == UPDATE_STEP_NAMES and status["workers"] == []

    def test_the_run_history_labels_an_update(self, client, store):
        self.finished_update(store)
        assert "<b>ACN update</b>" in client.get("/runs")[1]

    def test_a_finished_analysis_card_offers_an_update(self, client, store):
        job_id = store.enqueue("ACN")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done", report_url="https://example.test/ACN.html")
        body = client.get(f"/jobs/{job_id}")[1]
        card = body[body.index("<div class=card>"):body.index("</div>", body.index("class=actions"))]
        assert 'action="/updates"><input type=hidden name=ticker value="ACN"><button>Update</button>' in card

    def test_triaged_no_leaves_fresh_look_box(self, updated):
        box = self.box(updated.get("/")[1])
        assert "investor-reports/OLD.html" in box
        assert "investor-reports/NOPE.html" not in box

    @pytest.mark.parametrize("days,shown", [(60, False), (61, True)])
    def test_triaged_no_hides_a_ticker_only_while_it_is_fresh(self, client, tmp_path, days, shown):
        day = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        index = tmp_path / "CORPUS_INDEX.md"
        index.write_text(UPDATED_CORPUS.replace("2026-12-01 triaged_no", f"{day} triaged_no"), encoding="utf-8")
        client.config["corpus_index"] = str(index)
        assert ("investor-reports/NOPE.html" in self.box(client.get("/")[1])) is shown

    def test_watchlist_row_shows_updated_date(self, updated):
        body = updated.get("/")[1]
        watchlist = body[body.index("<details id=analyzed"):]
        assert "updated 2026-11-30 (holds)" in watchlist
        assert "updated 2026-12-01 (triaged_no)" in watchlist
        assert "updated 2026-11-30 (holds)" in self.box(body)


UPDATE_STEP_NAMES = ["report", "dossier", "changed", "rescore", "crosscheck", "note"]


class TestARunningUpdate:
    """While an update runs, its page ticks off the files the skill leaves behind."""

    @pytest.fixture
    def update_root(self, tmp_path, monkeypatch):
        root = tmp_path / "council_update"
        root.mkdir()
        monkeypatch.setenv("COUNCIL_UPDATE_ROOT", str(root))
        return root

    def running(self, store, ticker="ACN"):
        job_id = store.enqueue_update(ticker)
        store.mark_running(job_id, "sess-u")
        return job_id

    def leave(self, root, ticker, files, ago):
        """Write the skill's files, each `ago` seconds old (a dict name -> seconds)."""
        folder = root / ticker
        folder.mkdir(exist_ok=True)
        for name, seconds in ago.items():
            path = folder / name
            path.write_text(files.get(name, "x"), encoding="utf-8")
            when = time.time() - seconds
            os.utime(path, (when, when))

    def steps(self, client, job_id):
        return {s["name"]: s for s in json.loads(client.get(f"/jobs/{job_id}/status.json")[1])["steps"]}

    def test_an_update_with_no_folder_yet_shows_six_pending_steps(self, client, store, update_root):
        job_id = self.running(store)
        body = client.get(f"/jobs/{job_id}")[1]
        track = body[body.index("<ol class=track>"):body.index("</ol>", body.index("<ol class=track>"))]
        assert track.count('class="pending"') == 6
        for label in ("Report found", "Dossier built", "What changed", "Re-scored",
                      "Cross-check", "Note written"):
            assert label in track
        assert [s["status"] for s in self.steps(client, job_id).values()] == ["pending"] * 6

    def test_a_ledger_update_past_what_changed_is_re_scoring(self, client, store, update_root):
        job_id = self.running(store, "RMV.L")
        backdate(store, job_id, 900)
        self.leave(update_root, "RMV.L", {"meta.json": json.dumps({"path": "ledger"})},
                   {"meta.json": 840, "dossier.txt": 600, "facts.md": 300})
        steps = self.steps(client, job_id)
        assert [steps[n]["status"] for n in UPDATE_STEP_NAMES] == \
            ["done", "done", "done", "started", "pending", "pending"]
        assert steps["rescore"]["label"] == "Re-scored"
        assert steps["dossier"]["text"] == "4m 00s"
        assert steps["rescore"]["text"].startswith("5m")
        assert '<li id="step-rescore" class="started">' in client.get(f"/jobs/{job_id}")[1]

    def test_a_cross_check_in_flight_shows_its_own_clock(self, client, store, update_root):
        job_id = self.running(store)
        backdate(store, job_id, 3600)
        self.leave(update_root, "ACN", {"meta.json": json.dumps({"path": "ledger"})},
                   {"meta.json": 3000, "dossier.txt": 2900, "facts.md": 2500, "price.json": 2400,
                    "move.json": 2400, "inputs.json": 1800, "crosscheck.log": 1790})
        steps = self.steps(client, job_id)
        assert steps["rescore"]["status"] == "done"
        assert steps["crosscheck"]["status"] == "started"
        assert steps["crosscheck"]["text"].startswith("30m")

    def test_a_triage_update_says_triaged_and_skips_the_cross_check(self, client, store, update_root):
        job_id = self.running(store)
        backdate(store, job_id, 600)
        self.leave(update_root, "ACN", {"meta.json": json.dumps({"path": "triage"})},
                   {"meta.json": 500, "dossier.txt": 400, "facts.md": 300, "triage.md": 200,
                    "verdict_t.json": 100})
        steps = self.steps(client, job_id)
        assert [steps[n]["status"] for n in UPDATE_STEP_NAMES] == \
            ["done", "done", "done", "done", "skipped", "started"]
        assert steps["rescore"]["label"] == "Triaged"
        body = client.get(f"/jobs/{job_id}")[1]
        assert "Triaged" in body and "Re-scored" not in body

    def test_files_left_by_an_earlier_update_are_not_progress(self, client, store, update_root):
        self.leave(update_root, "ACN", {"meta.json": json.dumps({"path": "ledger"})},
                   {"meta.json": 900, "dossier.txt": 900, "facts.md": 900, "inputs.json": 900,
                    "crosscheck.json": 900, "block.md": 900})
        job_id = self.running(store)
        assert [s["status"] for s in self.steps(client, job_id).values()] == ["pending"] * 6

    def test_a_queued_update_shows_no_checklist(self, client, store, update_root):
        job_id = store.enqueue_update("ACN")
        assert "<ol class=track>" not in client.get(f"/jobs/{job_id}")[1]

    def test_a_finished_update_keeps_its_outcome_card_and_no_checklist(
            self, client, store, update_root, tmp_path):
        reports = tmp_path / "reports"
        client.config["reports_dir"] = str(reports)
        job_id = self.running(store)
        backdate(store, job_id, 600)
        self.leave(update_root, "ACN", {"meta.json": json.dumps({"path": "ledger"})},
                   {"meta.json": 500, "dossier.txt": 400})
        store.finish(job_id, "done")
        write_update_note(reports, "ACN", {"outcome": "holds", "decision": "BUY", "buy_zone": "$1–$2"})
        body = client.get(f"/jobs/{job_id}")[1]
        assert "<div class=card>" in body and "verdict and zone hold" in body
        assert "<ol class=track>" not in body and "Report found" not in body


def backdate(store, job_id, seconds):
    """Move a running job's start `seconds` into the past."""
    when = time.time() - seconds
    store.db.execute("UPDATE jobs SET started_at = ?, first_started_at = ? WHERE id = ?",
                     (when, when, job_id))
