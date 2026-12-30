"""python3 -m unittest live/tests/test_stop.py   (AH-601-11: a stop ends Live within a second, lets go of keys, and is seen before every start)"""
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentd  # noqa: E402


class FakeLive:
    """A Live process. `exits_after`: seconds after terminate() until it is gone (None: ignores terminate); kill() always ends it unless `unkillable`."""
    def __init__(self, exits_after=0.1, unkillable=False):
        self.exits_after, self.unkillable = exits_after, unkillable
        self.terminated_at, self.killed, self.terminate_calls = None, False, 0

    def terminate(self):
        self.terminate_calls += 1
        self.terminated_at = self.terminated_at or time.time()

    def kill(self):
        self.killed = True

    def poll(self):
        if self.killed and not self.unkillable:
            return -9
        if self.terminated_at and self.exits_after is not None and time.time() - self.terminated_at >= self.exits_after:
            return 0
        return None


class FakeBackend:
    name = "mini"

    def __init__(self):
        self.last_ok, self.calls, self.answer = time.time(), [], {"stop": False}

    def call(self, path, body, timeout=30):
        self.calls.append((path, body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def agent(**kw):
    a = agentd.Agent(FakeBackend(), Path("/nowhere/Live"), "1280x736", sync=False, launch="direct", browser=None)
    a.release_blind = mock.Mock()
    return a


STEP = {"id": 7, "runId": 1, "kind": "browser", "instruction": "do it", "maxSeconds": 60, "relay": "r:1", "key": "k"}


class StopNow(unittest.TestCase):
    def test_live_that_exits_at_once_is_gone_within_the_second_and_nothing_is_killed(self):
        a = agent(); a.begin(STEP); live = FakeLive(0.1); a.proc = live
        a.stop_now("admin")
        self.assertTrue(a.stopped and a.live_gone and a.stop_done.is_set())
        self.assertFalse(live.killed)
        self.assertLess(a.stop_seconds, 1.0)
        a.release_blind.assert_not_called()                    # Live let go of the keys itself on the signal

    def test_live_that_ignores_the_signal_is_killed_after_one_second_and_the_keys_are_let_go_blindly(self):
        a = agent(); a.begin(STEP); live = FakeLive(None); a.proc = live
        began = time.time(); a.stop_now("admin")
        self.assertTrue(live.killed and a.live_gone)
        self.assertGreaterEqual(time.time() - began, agentd.STOP_GRACE_SECONDS)
        self.assertLess(time.time() - began, 2.0)
        a.release_blind.assert_called_once()

    def test_a_live_that_cannot_be_killed_is_reported_as_not_gone_never_as_stopped_cleanly(self):
        a = agent(); a.begin(STEP); a.proc = FakeLive(None, unkillable=True)
        a.stop_now("admin")
        self.assertFalse(a.live_gone)
        self.assertEqual(a.stop_fields()["liveGone"], False)

    def test_no_live_yet_sets_the_flag_alone_and_there_is_nothing_to_kill(self):
        a = agent(); a.begin(STEP)
        a.stop_now("admin")
        self.assertTrue(a.stopped and a.stop_done.is_set())
        self.assertEqual(a.stop_fields(), {"stoppedBy": "admin", "secondsToStop": 0.0, "liveGone": True})

    def test_two_threads_asking_at_once_stop_it_once(self):
        a = agent(); a.begin(STEP); live = FakeLive(0.3); a.proc = live
        ts = [threading.Thread(target=a.stop_now, args=("admin",)) for _ in range(4)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(live.terminate_calls, 1)

    def test_a_stop_with_no_step_does_nothing(self):
        a = agent(); a.stop_now("admin")
        self.assertFalse(a.stopped)


class BeforeEveryStart(unittest.TestCase):
    def run_it(self, a, step=STEP):
        a.finish = mock.Mock()
        a.run_step(step)
        return a.finish

    def test_a_stop_during_preparation_means_live_never_starts(self):
        a = agent(); a.begin(STEP)
        a.show = lambda step: (a.stop_now("admin"), step)[1]     # the stop arrives while the browser is being opened
        a.run_live = mock.Mock()
        finish = self.run_it(a)
        a.run_live.assert_not_called()
        self.assertEqual(finish.call_args[0][1]["status"], "stopped")
        self.assertEqual(finish.call_args[0][1]["stoppedBy"], "admin")

    def test_a_stop_before_the_step_even_starts_means_nothing_runs(self):
        a = agent(); a.begin(STEP); a.stop_now("admin")
        a.run_live = mock.Mock(); a.with_candidate = mock.Mock()
        finish = self.run_it(a)
        a.run_live.assert_not_called(); a.with_candidate.assert_not_called()
        self.assertEqual(finish.call_args[0][1]["status"], "stopped")

    def test_a_stop_during_a_run_ends_the_step_without_a_restart(self):
        a = agent(); a.begin(STEP)
        calls = []

        def run_live(step):
            calls.append(1)
            a.stop_now("admin")
            return {"status": "stopped", "text": "Stopped on request.", **a.stop_fields()}, (lambda t: t)
        a.run_live = run_live
        finish = self.run_it(a)
        self.assertEqual(len(calls), 1)
        self.assertEqual(finish.call_args[0][1]["status"], "stopped")

    def test_run_live_itself_refuses_to_start_after_a_stop(self):
        a = agent(); a.begin(STEP); a.stop_now("admin")
        with mock.patch.object(agentd.subprocess, "Popen") as popen:
            result, _ = a.run_live({**STEP, "relay": "r:1", "key": "k"})
        popen.assert_not_called()
        self.assertEqual(result["status"], "stopped")


class WatchesAndSilence(unittest.TestCase):
    def test_the_open_request_stops_the_step_as_soon_as_the_backend_answers_stop(self):
        a = agent(); a.begin(STEP); a.proc = FakeLive(0.05); a.api.answer = {"stop": True}
        self.assertTrue(a.stop_poll())
        self.assertTrue(a.stopped)
        self.assertEqual(a.api.calls[0][0], "/agent/stop-wait")
        self.assertEqual(a.api.calls[0][1], {"name": "mini", "stepId": 7})

    def test_no_stop_means_no_change_and_no_step_means_no_request(self):
        a = agent(); self.assertIsNone(a.stop_poll()); self.assertEqual(a.api.calls, [])
        a.begin(STEP); a.api.answer = {"stop": False}
        self.assertFalse(a.stop_poll()); self.assertFalse(a.stopped)

    def test_a_backend_that_is_away_does_not_stop_the_poll_loop_or_the_step(self):
        a = agent(); a.begin(STEP); a.api.answer = urllib.error.URLError("down")
        self.assertFalse(a.stop_poll()); self.assertFalse(a.stopped)

    def test_silence_of_45_seconds_changes_nothing_61_seconds_stops_the_step_the_same_way(self):
        a = agent(); a.begin(STEP); a.proc = FakeLive(0.05)
        t0 = a.api.last_ok
        self.assertFalse(a.silence_check(now=t0 + 45)); self.assertFalse(a.stopped)
        self.assertTrue(a.silence_check(now=t0 + 61)); self.assertTrue(a.stopped)
        self.assertEqual(a.stop_fields()["stoppedBy"], "backend silent")
        self.assertIn("no answer from the backend", a.stop_result()["text"])

    def test_silence_with_no_step_running_stops_nothing(self):
        a = agent()
        self.assertFalse(a.silence_check(now=a.api.last_ok + 600))

    def test_any_answer_from_the_backend_counts_even_an_error_page(self):
        b = agentd.Backend("https://x.example/api/live", "k", "mini"); b.last_ok = 0
        with mock.patch.object(agentd.urllib.request, "urlopen", side_effect=urllib.error.HTTPError("u", 503, "busy", {}, None)):
            with self.assertRaises(urllib.error.HTTPError):
                b.call("/agent/heartbeat", {})
        self.assertGreater(b.last_ok, 0)
        b.last_ok = 0
        with mock.patch.object(agentd.urllib.request, "urlopen", side_effect=urllib.error.URLError("no route")):
            with self.assertRaises(urllib.error.URLError):
                b.call("/agent/heartbeat", {})
        self.assertEqual(b.last_ok, 0)                         # no answer: the clock keeps running


if __name__ == "__main__":
    unittest.main()
