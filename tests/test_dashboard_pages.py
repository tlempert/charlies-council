"""The pages themselves, over real HTTP: what a phone actually receives.

Everything here is plain HTML and one five-second poll. These tests exist
because the templates are the one part of the dashboard with no other reader —
a broken f-string in a page shows up nowhere else.
"""
import json
import os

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
        assert "stopped at experts" in client.get("/")[1]

    def test_the_runs_table_still_shows_the_verdict_of_a_finished_run(
            self, client, store, council_root, stopped):
        finish_the_pipeline(council_root)
        store.save_metrics(stopped, {"verdict": "WAIT"})
        body = client.get("/")[1]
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
        table = client.get("/")[1]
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


class TestMetricsPages:
    @pytest.fixture
    def measured(self, store):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        store.finish(job_id, "done")
        store.save_metrics(job_id, {"wall_seconds": 1500, "cost_usd": 11.25, "num_turns": 288,
                                    "gate_passes": 2, "verdict": "WAIT",
                                    "fallbacks": [{"key": "lynch", "pool": "codex:luna", "status": "ok"}]})
        return job_id

    def test_the_metrics_page_shows_a_row_per_run(self, client, measured):
        body = client.get("/metrics")[1]
        assert "ADBE" in body and "WAIT" in body and "$11.25" in body

    def test_metrics_jsonl_is_one_json_object_per_run(self, client, measured):
        status, body = client.get("/metrics.jsonl")
        rows = [json.loads(line) for line in body.splitlines()]
        assert status == 200
        assert rows[0]["ticker"] == "ADBE"
        assert rows[0]["fallbacks"][0]["key"] == "lynch"

    def test_the_metrics_page_counts_resumes_and_names_the_step_a_run_died_on(self, client, store):
        job_id = store.enqueue("KNSL")
        store.save_metrics(job_id, {"resumes": 2, "stopped_at": "experts"})
        body = client.get("/metrics")[1]
        assert "<th>Resumes" in body and "<th>Stopped" in body
        assert "experts" in body

    def test_an_unmeasured_install_still_renders_the_page(self, client):
        assert "No runs measured yet" in client.get("/metrics")[1]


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


class TestTheAnalyzedList:
    """The corpus index, read-only, folded away until asked for."""

    def test_the_section_is_collapsed_and_says_how_much_corpus_there_is(self, client):
        body = client.get("/")[1]
        assert "<details id=analyzed>" in body and "</details>" in body
        assert "5 tickers, updated 2026-09-05" in body

    def test_every_analyzed_ticker_is_listed_with_its_verdict(self, client):
        body = client.get("/")[1]
        for ticker in ("FLO", "TCEHY", "ACN", "INTC", "DNP.WA"):
            assert ticker in body
        assert "$145–$193" in body

    def test_a_ticker_links_to_its_published_report(self, client):
        assert "https://tlempert.github.io/investor-reports/FLO.html" in client.get("/")[1]

    def test_a_ticker_with_a_published_memo_links_to_it_too(self, client, published_memo):
        published_memo("ACN")
        body = client.get("/")[1]
        assert "https://tlempert.github.io/investor-reports/ACN_memo.html" in body
        assert "FLO_memo.html" not in body

    def test_the_default_order_is_the_newest_analysis_first(self, client):
        body = client.get("/")[1]
        assert body.index("ACN.html") < body.index("INTC.html") < body.index("FLO.html")

    def test_the_verdict_is_the_one_coloured_thing_in_a_row(self, client):
        body = client.get("/")[1]
        assert "<span class=d-buy>BUY</span>" in body
        assert "<span class=d-wait>WAIT</span>" in body

    def test_a_strong_buy_has_its_own_colour(self):
        assert app_mod.verdict("STRONG BUY") == "<span class=d-strong>STRONG BUY</span>"

    def test_holdings_and_staleness_are_marked_without_emoji(self, client):
        body = client.get("/")[1]
        assert "⚠️" not in body and "✅" not in body
        assert 'title="Held in portfolio"' in body
        assert "stale" in body

    def test_a_row_offers_a_re_run_that_queues_the_ticker(self, client, store):
        assert "Re-run" in client.get("/")[1]
        client.post("/jobs", {"ticker": "FLO"})
        assert store.list_jobs()[0]["ticker"] == "FLO"

    def test_a_missing_vault_leaves_the_page_standing(self, client, store, tmp_path):
        client.config["corpus_index"] = str(tmp_path / "gone.md")
        body = client.get("/")[1]
        assert "corpus index not found" in body
        assert "Silicon Council" in body


class TestSortingAndFilteringTheAnalyzedList:
    """Sixty rows on a phone: the header links and the chips are the whole interface."""

    def test_a_column_heading_links_to_itself_carrying_the_current_filter(self, client):
        body = client.get("/?decision=BUY")[1]
        assert 'href="/?sort=ticker&amp;dir=asc&amp;decision=BUY#analyzed"' in body

    def test_the_column_being_sorted_says_which_way_and_offers_the_flip(self, client):
        body = client.get("/?sort=runs&dir=desc")[1]
        assert "Runs ▼" in body
        assert 'href="/?sort=runs&amp;dir=asc#analyzed"' in body

    def test_sorting_by_ticker_reorders_the_rows_alphabetically(self, client):
        body = client.get("/?sort=ticker&dir=asc")[1]
        assert body.index("ACN.html") < body.index("FLO.html") < body.index("TCEHY.html")

    def test_a_column_nobody_has_is_the_default_order_rather_than_an_error(self, client):
        status, body = client.get("/?sort=colour&dir=sideways")
        assert status == 200
        assert body.index("ACN.html") < body.index("FLO.html")

    def test_the_chips_count_the_whole_corpus_not_the_filtered_view(self, client):
        body = client.get("/?decision=BUY")[1]
        assert "All (5)" in body and "BUY (3)" in body and "WAIT (2)" in body

    def test_a_verdict_no_row_carries_gets_no_chip(self, client):
        assert "HOLD (" not in client.get("/")[1]

    def test_the_chip_in_force_is_shown_but_not_offered_again(self, client):
        body = client.get("/?decision=BUY")[1]
        assert "<span class=on>BUY (3)</span>" in body
        assert "decision=WAIT" in body

    def test_filtering_to_one_verdict_drops_the_other_rows(self, client):
        body = client.get("/?decision=BUY")[1]
        assert "ACN.html" in body and "INTC.html" not in body

    def test_a_verdict_the_council_does_not_use_shows_the_whole_corpus(self, client):
        body = client.get("/?decision=SOON")[1]
        assert "INTC.html" in body and "ACN.html" in body

    def test_the_section_is_folded_away_until_something_is_asked_of_it(self, client):
        assert "<details id=analyzed>" in client.get("/")[1]
        assert "<details id=analyzed open>" in client.get("/?sort=ticker")[1]
        assert "<details id=analyzed open>" in client.get("/?decision=BUY")[1]


class TestThePageOnAPhone:
    """A 375px screen: the page stays its own width, and re-sorting keeps your place."""

    def test_every_table_scrolls_sideways_inside_its_own_box(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        store.enqueue("ADBE")
        body = client.get("/")[1]
        assert body.count("<table") == body.count("<div class=scroll><table") > 0

    def test_low_value_columns_fold_away_on_a_narrow_screen(self, client):
        body = client.get("/")[1]
        assert "sm-hide" in body
        assert "@media (max-width: 520px)" in body and ".sm-hide { display: none; }" in body

    def test_a_sort_or_filter_link_lands_back_on_the_analyzed_list(self, client):
        body = client.get("/")[1]
        assert "<details id=analyzed" in body
        assert "sort=date&amp;dir=asc#analyzed" in body
        assert "decision=WAIT#analyzed" in body

    def test_re_sorting_restores_the_scroll_position(self, client):
        body = client.get("/")[1]
        assert "data-keep-scroll" in body and "sessionStorage" in body


class TestTheCandidateList:
    def test_an_empty_queue_says_so_rather_than_showing_an_empty_table(self, client):
        assert "Nothing is waiting" in client.get("/")[1]

    def test_adding_a_candidate_puts_it_on_the_page_with_its_note(self, client, store):
        assert client.post("/candidates", {"ticker": "adbe", "note": "subscription cash"})[0] == 303
        body = client.get("/")[1]
        assert "ADBE" in body and "subscription cash" in body and "manual" in body

    def test_a_candidate_that_is_not_a_ticker_comes_back_with_the_reason(self, client, store):
        client.post("/candidates", {"ticker": "not a ticker"})
        assert store.list_candidates() == []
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
        body = client.get("/")[1]
        assert "queued" in body
        assert f'/jobs/{store.list_candidates()[0]["job_id"]}' in body

    def test_a_candidate_whose_run_finished_leaves_the_list(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        client.post("/candidates/ADBE/analyze", {})
        store.finish(store.list_jobs()[0]["id"], "done")
        assert "Nothing is waiting" in client.get("/")[1]

    def test_removing_a_candidate_takes_it_off_the_page(self, client, store):
        store.add_candidate("ADBE", "manual", "")
        assert client.post("/candidates/ADBE/remove", {})[0] == 303
        assert store.list_candidates() == []

    def test_html_in_a_note_is_escaped_not_rendered(self, client, store):
        store.add_candidate("ADBE", "manual", "<script>alert(1)</script>")
        body = client.get("/")[1]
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

    def test_the_home_page_offers_a_scan_with_an_optional_theme(self, client):
        body = client.get("/")[1]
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
        body = client.get("/")[1]
        assert "Find candidates: UK consumer" in body
        assert "class=bar" not in body

    def test_a_live_analysis_shows_eleven_segments_and_the_step_it_is_on(self, client, store, council_root):
        job_id = store.enqueue("ADBE")
        store.mark_running(job_id, "sess-1")
        body = client.get("/")[1]
        bar = body[body.index("<span class=bar>"):body.index("</span>", body.index("<span class=bar>"))]
        assert bar.count("<i class=") == 11
        assert "<i class=done>" in bar and "<i class=failed>" in bar and "<i class=pending>" in bar
        assert "forensic" in body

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
    start = body.find(f"<details id={section_id}")
    if start < 0:
        return None
    opening = body[start:body.index(">", start) + 1]
    summary = body[body.index("<summary>", start):body.index("</summary>", start)]
    assert f"<h2>{title}</h2>" in summary, summary
    return " open" in opening


class TestEverySectionFolds:
    """On a phone every section is a tap to fold, and stays the way it was left."""

    def test_the_home_page_folds_each_section_and_keeps_the_corpus_closed(self, client, store):
        store.add_candidate("FLO", "manual", "a note")
        store.enqueue("ADBE")
        body = client.get("/")[1]
        assert folded(body, "analyze", "Analyze") is True
        assert folded(body, "runs", "Runs") is True
        assert folded(body, "candidates", "Candidates") is True
        assert folded(body, "discover", "Find candidates") is True
        assert folded(body, "analyzed", "Analyzed") is False
        assert "5 tickers, updated 2026-09-05" in body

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

    def test_the_metrics_page_folds_its_table(self, client):
        assert folded(client.get("/metrics")[1], "metrics", "Runs") is True

    def test_every_page_remembers_what_was_folded_and_survives_a_browser_that_refuses(self, client, store):
        job_id = store.enqueue("ADBE")
        for path in ("/", "/metrics", f"/jobs/{job_id}"):
            body = client.get(path)[1]
            script = body[body.index("FOLD_KEY"):]
            assert "localStorage" in script and "try {" in script and "'toggle'" in script
