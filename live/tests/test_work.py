"""python3 live/tests/test_work.py   (a work step: many small browser units, saved here as they finish, uploaded once)"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentd  # noqa: E402
import work  # noqa: E402


def units(n, **kw):
    return [{"id": f"u{i}", "instruction": f"find the careers page of company {i}", "maxSeconds": 120, **kw} for i in range(1, n + 1)]


class Api:
    name = "mini"

    def __init__(self, fail_upload=False):
        self.calls, self.fail_upload = [], fail_upload

    def call(self, path, body, timeout=30):
        self.calls.append((path, body))
        if self.fail_upload and path.endswith("/work"):
            raise OSError("no network")
        return {"accepted": True}


class Loop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = work.WorkStore("run7", root=self.tmp.name)

    def go(self, us, run_unit, rules=None, stopped=lambda: False, clock=None, flush=None):
        notes = []
        why = work.run_units(us, rules or {}, self.store, run_unit, stopped, notes.append, **({"clock": clock} if clock else {}), **({"flush": flush} if flush else {}))
        return why, notes

    def test_every_unit_is_saved_as_it_finishes_and_a_restart_skips_the_saved_ones(self):
        seen = []
        why, _ = self.go(units(3), lambda u: seen.append(u["id"]) or {"status": "done", "text": "{}"})
        self.assertEqual((why, seen), ("finished", ["u1", "u2", "u3"]))
        seen.clear()
        again = work.WorkStore("run7", root=self.tmp.name)               # the agent was restarted: a new store on the same folder
        work.run_units(units(5), {}, again, lambda u: seen.append(u["id"]) or {"status": "done", "text": ""}, lambda: False, lambda t: None)
        self.assertEqual(seen, ["u4", "u5"])
        self.assertEqual(len(again.results()), 5)

    def test_units_in_a_row_that_the_model_stalled_on_end_the_work_as_unhealthy(self):
        stall = {"status": "needs_human", "text": "stuck: no new action for 90 s after 8 actions. Last: «noop!» closed"}
        seen = []
        why, notes = self.go(units(6), lambda u: seen.append(u["id"]) or stall, rules={"stopAfterStuck": 2})
        self.assertEqual((why, seen), ("unhealthy", ["u1", "u2"]))
        self.assertEqual(len(self.store.results()), 2)                       # both are kept and uploaded; the other four are left for the next run
        self.assertTrue(any("model looks stuck" in n for n in notes))

    def test_a_closed_model_connection_counts_as_a_stall(self):
        shut = {"status": "needs_human", "text": "stuck: the connection to the model closed after 8 actions. Last: «noop!»"}
        why, _ = self.go(units(5), lambda u: shut, rules={"stopAfterStuck": 2})
        self.assertEqual(why, "unhealthy")

    def test_a_good_unit_between_stalls_resets_the_count_and_a_hard_page_is_not_a_stall(self):
        stall = {"status": "needs_human", "text": "stuck: no new action for 90 s after 8 actions."}
        hard = {"status": "needs_human", "text": "stuck: repeating the same attempts, after 9 actions."}
        replies = iter([stall, {"status": "done", "text": "{}"}, stall, hard, hard, hard])
        why, _ = self.go(units(6), lambda u: next(replies), rules={"stopAfterStuck": 2})
        self.assertEqual(why, "finished")
        why, _ = self.go(units(3), lambda u: stall, rules={})                 # no rule, no breaker
        self.assertEqual(why, "finished")

    def test_a_failed_unit_runs_once_more_and_a_unit_that_needs_a_person_is_kept_and_passed_over(self):
        tries = {"u1": 0}

        def run(u):
            if u["id"] == "u1":
                tries["u1"] += 1
                return {"status": "failed", "text": "no page"}
            return {"status": "needs_human", "text": "a CAPTCHA", "reason": "captcha"}
        self.go(units(2), run)
        have = self.store.results()
        self.assertEqual((tries["u1"], have["u1"]["status"], have["u1"]["attempts"]), (2, "failed", 2))
        self.assertEqual((have["u2"]["status"], have["u2"]["attempts"], have["u2"]["reason"]), ("needs_human", 1, "captcha"))

    def test_a_stop_ends_the_list_and_a_unit_stopped_half_way_is_not_saved(self):
        flag = {"stop": False}

        def run(u):
            if u["id"] == "u2":
                flag["stop"] = True
                return {"status": "stopped", "text": ""}
            return {"status": "done", "text": "x"}
        why, _ = self.go(units(4), run, stopped=lambda: flag["stop"])
        self.assertEqual(why, "stopped")
        self.assertEqual(sorted(self.store.results()), ["u1"])

    def test_the_time_limit_stops_before_the_next_unit(self):
        now = {"t": 1000.0}

        def run(u):
            now["t"] += 100
            return {"status": "done", "text": ""}
        why, _ = self.go(units(5), run, rules={"stopAfterSeconds": 250}, clock=lambda: now["t"])
        self.assertEqual((why, len(self.store.results())), ("time", 3))

    def test_a_batch_is_flushed_every_n_units_finished_and_never_when_the_backend_did_not_ask(self):
        flushed = []
        why, _ = self.go(units(12), lambda u: {"status": "done", "text": ""}, rules={"uploadEvery": 5}, flush=lambda: flushed.append(len(self.store.results())))
        self.assertEqual((why, flushed), ("finished", [5, 10]))               # 12 units: batches at 5 and 10, the last 2 go in the last upload
        flushed.clear()
        self.go(units(4), lambda u: {"status": "done", "text": ""}, rules={}, flush=lambda: flushed.append(1))
        self.assertEqual(flushed, [])
        self.assertEqual([work.upload_every({"uploadEvery": n}) for n in (0, 1, 5, 99, "5", True, None)], [0, 1, 5, 20, 0, 0, 0])

    def test_a_data_unit_keeps_its_whole_text_up_to_200000_and_a_plain_page_is_cut_at_60000(self):
        big = "x" * 150000
        page = [{"id": "u1", "kind": "page", "url": "https://a.com/x", "instruction": "", "maxSeconds": 90}]
        self.go(page, lambda u: {"status": "done", "text": big})
        self.assertEqual(len(self.store.results()["u1"]["text"]), 60000)
        store = work.WorkStore("run8", root=self.tmp.name)
        work.run_units([{**page[0], "data": {"list": "a.b"}}], {}, store, lambda u: {"status": "done", "text": big}, lambda: False, lambda t: None)
        self.assertEqual(len(store.results()["u1"]["text"]), 150000)

    def test_a_flush_that_raises_never_stops_the_reading(self):
        def boom():
            raise RuntimeError("no network")
        why, _ = self.go(units(6), lambda u: {"status": "done", "text": ""}, rules={"uploadEvery": 2}, flush=boom)
        self.assertEqual((why, len(self.store.results())), ("finished", 6))

    def test_a_stop_after_a_batch_keeps_the_batch_and_the_upload_skips_what_was_sent(self):
        calls = {"n": 0}
        def stopped():
            calls["n"] += 1
            return calls["n"] > 3                                              # stop before the 4th unit
        why, _ = self.go(units(6), lambda u: {"status": "done", "text": ""}, rules={"uploadEvery": 2}, stopped=stopped, flush=lambda: None)
        self.assertEqual(why, "stopped")
        body = work.upload_body("run7", units(6), self.store, "stopped", skip={"u1", "u2"})
        self.assertEqual([r["id"] for r in body["results"]], ["u3"])

    def test_progress_is_reported_every_five_units(self):
        _, notes = self.go(units(11), lambda u: {"status": "done", "text": ""})
        self.assertEqual(notes, ["progress: 5/11 units", "progress: 10/11 units"])

    def test_a_half_written_last_line_is_dropped_and_that_unit_runs_again(self):
        self.go(units(2), lambda u: {"status": "done", "text": "ok"})
        with open(self.store.file, "a", encoding="utf-8") as f:
            f.write('{"id": "u3", "status": "do')
        self.assertEqual(sorted(self.store.results()), ["u1", "u2"])

    def test_the_upload_has_the_saved_results_in_the_order_of_the_units_and_nothing_else(self):
        self.go(units(3)[:2], lambda u: {"status": "done", "text": "t"})
        body = work.upload_body("run7", units(3), self.store, "stopped")
        self.assertEqual((body["workId"], body["reason"], [r["id"] for r in body["results"]]), ("run7", "stopped", ["u1", "u2"]))

    def test_a_pace_is_kept_on_a_model_unit_only_when_it_is_a_valid_range(self):
        raw = [{"id": "a", "instruction": "x", "pace": [0.5, 3]}, {"id": "b", "instruction": "x", "pace": [3, 0.5]}, {"id": "c", "instruction": "x", "pace": [0, 11]},
               {"id": "d", "instruction": "x", "pace": "slow"}, {"id": "e", "instruction": "x", "pace": [True, 2]}, {"id": "f", "instruction": "x"}]
        got = work.clean_units(raw)
        self.assertEqual(got[0]["pace"], [0.5, 3])
        for unit in got[1:]:
            self.assertNotIn("pace", unit)

    def test_units_the_backend_sends_are_checked_and_bounded(self):
        raw = [{"id": 1, "instruction": "  a  "}, {"id": "", "instruction": "x"}, {"id": 3, "instruction": ""}, "junk", {"id": 5, "instruction": "y" * 5000, "maxSeconds": 99999}]
        got = work.clean_units(raw)
        self.assertEqual([u["id"] for u in got], ["1", "5"])
        self.assertEqual((got[0]["instruction"], got[0]["maxSeconds"], len(got[1]["instruction"]), got[1]["maxSeconds"]), ("a", 300, work.MAX_INSTRUCTION, 300))
        self.assertEqual(len(work.clean_units([{"id": i, "instruction": "x"} for i in range(500)])), work.MAX_UNITS)
        self.assertEqual(work.clean_units(None), [])


class Prune(unittest.TestCase):
    def test_a_work_folder_nobody_touched_for_two_days_is_deleted_and_a_fresh_one_is_kept(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            old, fresh = work.WorkStore("old", root=tmp), work.WorkStore("fresh", root=tmp)
            old.add({"id": "u1", "status": "done"})
            fresh.add({"id": "u1", "status": "done"})
            then = work.time.time() - work.KEEP_SECONDS - 60
            for path in (old.file, old.dir):
                os.utime(path, (then, then))
            self.assertEqual(work.prune(tmp), 1)
            self.assertFalse(old.dir.exists())
            self.assertTrue(fresh.dir.exists())
            self.assertEqual(work.prune(Path(tmp) / "missing"), 0)


class WorkStep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(work, "WORK_DIR", Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def agent(self, api):
        a = agentd.Agent(api, Path("live"), "1280x736")
        a.show = lambda st: st                                           # type: ignore[method-assign]
        self.done = []
        a.finish = lambda st, result, scrub=None: self.done.append(result)    # type: ignore[method-assign]
        a.run_live = lambda st: ({"status": "done", "text": '{"careers_url": "https://x.com/careers"}'}, lambda t: t)   # type: ignore[method-assign]
        return a

    step = {"id": 9, "runId": 4, "kind": "work", "instruction": "work", "maxSeconds": 3600, "relay": "r", "key": "k",
            "work": {"workId": "4", "units": units(3), "rules": {"retries": 1}}}

    def test_the_work_is_run_uploaded_once_and_only_then_deleted(self):
        api = Api()
        a = self.agent(api)
        a.run_step(dict(self.step))
        uploads = [c for c in api.calls if c[0] == "/agent/steps/9/work"]
        self.assertEqual(len(uploads), 1)
        self.assertEqual((uploads[0][1]["workId"], uploads[0][1]["reason"], len(uploads[0][1]["results"])), ("4", "finished", 3))
        self.assertEqual(self.done[0]["status"], "done")
        self.assertFalse(work.folder_of("4").exists())

    def test_a_failed_upload_keeps_the_results_and_says_so(self):
        a = self.agent(Api(fail_upload=True))
        a.post = lambda path, body, retries=1: None if path.endswith("/work") else {}    # type: ignore[method-assign]
        a.run_step(dict(self.step))
        self.assertEqual(self.done[0]["status"], "failed")
        self.assertEqual(len(work.WorkStore("4").results()), 3)

    def test_the_same_work_sent_again_runs_only_the_units_without_a_result(self):
        api = Api()
        a = self.agent(api)
        work.WorkStore("4").add({"id": "u1", "status": "done", "text": "old", "seconds": 1, "attempts": 1})
        ran = []
        a.run_live = lambda st: (ran.append(st["instruction"]) or {"status": "done", "text": "{}"}, lambda t: t)    # type: ignore[method-assign]
        a.run_step(dict(self.step))
        self.assertEqual(len(ran), 2)
        sent = [c for c in api.calls if c[0].endswith("/work")][0][1]["results"]
        self.assertEqual([r["id"] for r in sent], ["u1", "u2", "u3"])
        self.assertEqual(sent[0]["text"], "old")

    def batch_step(self, n, every=5):
        return {**self.step, "work": {"workId": "4", "units": units(n), "rules": {"retries": 1, **({"uploadEvery": every} if every else {})}}}

    def test_the_pages_go_in_batches_as_they_are_read_and_the_last_upload_carries_the_rest(self):
        api = Api()
        a = self.agent(api)
        a.run_step(self.batch_step(12))
        posts = [c[1] for c in api.calls if c[0] == "/agent/steps/9/work"]
        self.assertEqual([(b["reason"], [r["id"] for r in b["results"]]) for b in posts],
                         [("partial", ["u1", "u2", "u3", "u4", "u5"]), ("partial", ["u6", "u7", "u8", "u9", "u10"]), ("finished", ["u11", "u12"])])
        self.assertEqual(self.done[0]["status"], "done")
        self.assertFalse(work.folder_of("4").exists())

    def test_a_batch_that_cannot_be_sent_switches_batches_off_and_the_last_upload_carries_everything_not_sent(self):
        api, sent = Api(), []
        a = self.agent(api)
        def post(path, body, retries=1):
            sent.append((body.get("reason"), [r["id"] for r in body.get("results", [])]))
            return None if body.get("reason") == "partial" and sum(1 for x in sent if x[0] == "partial") == 2 else {}      # the 2nd batch fails
        a.post = post                                                          # type: ignore[method-assign]
        a.run_step(self.batch_step(12))
        posts = [x for x in sent if x[0]]
        self.assertEqual(posts[0], ("partial", ["u1", "u2", "u3", "u4", "u5"]))
        self.assertEqual(posts[1], ("partial", ["u6", "u7", "u8", "u9", "u10"]))          # tried once, failed
        self.assertEqual(posts[2], ("finished", ["u6", "u7", "u8", "u9", "u10", "u11", "u12"]))   # no third batch: the last upload has all that was not sent
        self.assertEqual(len(posts), 3)
        self.assertEqual(self.done[0]["status"], "done")

    def test_without_the_backends_rule_there_is_one_upload_at_the_end(self):
        api = Api()
        a = self.agent(api)
        a.run_step(self.batch_step(12, every=0))
        posts = [c[1] for c in api.calls if c[0] == "/agent/steps/9/work"]
        self.assertEqual([(b["reason"], len(b["results"])) for b in posts], [("finished", 12)])

    def test_a_work_step_with_no_usable_unit_fails_at_once(self):
        a = self.agent(Api())
        a.run_step({**self.step, "work": {"workId": "4", "units": [{"id": "", "instruction": ""}]}})
        self.assertEqual(self.done[0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
