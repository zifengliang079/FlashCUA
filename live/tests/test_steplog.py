"""python3 -m unittest live/tests/test_steplog.py   (AH-601: the lines of a step go to the backend in one post when it ends, for any reason)"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentd  # noqa: E402


class Api:
    name = "mini"

    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def send(self, path, body):
        if self.fail:
            raise self.fail
        self.sent.append((path, body))
        return {"success": True}

    def call(self, path, body, timeout=30):
        return {}


def agent(api, folder):
    a = agentd.Agent(api, Path("live"), "1280x736")
    a.outbox = agentd.Outbox(folder)
    return a


class StepLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        agentd.STEP_LOG.take()                                  # nothing left over from another test

    def tearDown(self):
        agentd.STEP_LOG.take()
        self.tmp.cleanup()

    def test_only_the_lines_of_the_claimed_step_are_kept(self):
        with mock.patch.object(agentd, "_print"):
            agentd.print("before any step")
            agentd.STEP_LOG.start("7")
            agentd.print("claimed step 7")
            agentd.print("  live: 2113  1 Action: «key!cmd,l»")
            step, text, count, dropped = agentd.STEP_LOG.take()
            agentd.print("after the step")
        self.assertEqual((step, count, dropped), ("7", 2, 0))
        self.assertIn("claimed step 7", text)
        self.assertIn("«key!cmd,l»", text)
        self.assertNotIn("before any step", text)
        self.assertNotIn("after the step", text)
        self.assertIsNone(agentd.STEP_LOG.take())               # a step is taken once

    def test_a_long_log_keeps_the_start_and_the_end(self):
        log = agentd.StepLog()
        with mock.patch.object(agentd, "STEP_LOG_HEAD", 50), mock.patch.object(agentd, "STEP_LOG_TAIL", 100):
            log.start("8")
            for i in range(200):
                log.add(f"line {i:03d}")
            step, text, count, dropped = log.take()
        lines = text.split("\n")
        self.assertEqual(lines[0], "line 000")
        self.assertEqual(lines[-1], "line 199")
        self.assertGreater(dropped, 0)
        self.assertTrue(any(l == f"... {dropped} lines left out ..." for l in lines))
        self.assertLessEqual(sum(len(l) + 1 for l in lines[:-1]), 50 + 100 + 60)

    def test_one_line_is_cut(self):
        log = agentd.StepLog()
        log.start("9")
        log.add("x" * 5000)
        self.assertEqual(len(log.take()[1]), agentd.STEP_LOG_LINE)

    def test_the_step_end_sends_one_post_with_the_reason(self):
        api = Api()
        a = agent(api, self.tmp.name)
        agentd.STEP_LOG.start("11")
        agentd.STEP_LOG.add("a line")
        a.send_step_log("needs_human: unhealthy")
        a.send_step_log("again")                                # nothing more to send
        self.assertEqual(len(api.sent), 1)
        path, body = api.sent[0]
        self.assertEqual(path, "/agent/steps/11/log")
        self.assertEqual((body["reason"], body["agent"], body["lineCount"], body["truncated"]), ("needs_human: unhealthy", "mini", 1, 0))
        self.assertIn("a line", body["lines"])

    def test_a_backend_that_is_away_keeps_the_log_in_the_outbox(self):
        api = Api(fail=OSError("down"))
        a = agent(api, self.tmp.name)
        agentd.STEP_LOG.start("12")
        agentd.STEP_LOG.add("kept")
        with mock.patch.object(agentd, "_print"):
            a.send_step_log("stopped")
        kept = [json.loads(f.read_text()) for f in a.outbox.files()]
        self.assertEqual([k["path"] for k in kept], ["/agent/steps/12/log"])
        self.assertIn("kept", kept[0]["body"]["lines"])

    def test_a_stop_writes_to_disk_and_makes_no_network_call(self):
        api = Api()
        a = agent(api, self.tmp.name)
        agentd.STEP_LOG.start("13")
        agentd.STEP_LOG.add("still running")
        a.send_step_log("the agent was stopped", offline=True)
        self.assertEqual(api.sent, [])
        self.assertEqual(len(a.outbox.files()), 1)
        self.assertEqual(json.loads(a.outbox.files()[0].read_text())["body"]["reason"], "the agent was stopped")

    def test_nothing_is_sent_when_no_step_is_kept(self):
        api = Api()
        a = agent(api, self.tmp.name)
        a.send_step_log("done")
        self.assertEqual((api.sent, a.outbox.files()), ([], []))


if __name__ == "__main__":
    unittest.main()
