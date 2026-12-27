"""python3 -m unittest live/tests/test_agentd.py   (what agentd reports when a run needs a person)"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentd  # noqa: E402


class SplitTails(unittest.TestCase):
    def test_both_tails(self):
        self.assertEqual(agentd.split_tails("Filled 25 fields | NEEDS HUMAN: tax ID; maiden name | WARNINGS: Google blocked; used Bing"),
                         ("Filled 25 fields", ["tax ID", "maiden name"], ["Google blocked", "used Bing"]))

    def test_no_tails(self):
        self.assertEqual(agentd.split_tails("Berlin is the largest."), ("Berlin is the largest.", [], []))


class Outcome(unittest.TestCase):
    def test_done(self):
        self.assertEqual(agentd.outcome("done", "Paris", False), {"status": "done", "text": "Paris"})

    def test_human_fail_is_needs_human_with_a_reason(self):
        o = agentd.outcome("fail", 'human: a CAPTCHA blocks the form; open it and solve it. Done so far: name and email filled', False, last=["click 1 2"])
        self.assertEqual((o["status"], o["reason"], o["partial"], o["lastActions"]), ("needs_human", "captcha", False, ["click 1 2"]))
        self.assertTrue(o["text"].startswith("a CAPTCHA blocks"))

    def test_plain_fail_stays_failed(self):
        self.assertEqual(agentd.outcome("fail", "the page does not exist", False)["status"], "failed")

    def test_done_with_deferred_items_is_partial(self):
        o = agentd.outcome("done", "Filled 25 of 30 fields | NEEDS HUMAN: tax ID; maiden name", False)
        self.assertEqual((o["status"], o["text"], o["partial"], o["deferred"]), ("needs_human", "Filled 25 of 30 fields", True, ["tax ID", "maiden name"]))

    def test_done_with_warnings_stays_done(self):
        o = agentd.outcome("done", "5 roles found | WARNINGS: Google blocked by a CAPTCHA; used Bing", False)
        self.assertEqual((o["status"], o["text"], o["warnings"]), ("done", "5 roles found", ["Google blocked by a CAPTCHA", "used Bing"]))
        self.assertNotIn("reason", o)

    def test_no_result_after_actions_is_stuck(self):
        o = agentd.outcome(None, "", False, acted=5, last=["click 10 10"])
        self.assertEqual((o["status"], o["reason"]), ("needs_human", "stuck"))
        self.assertIn("click 10 10", o["text"])

    def test_stalled_is_stuck(self):
        self.assertEqual(agentd.outcome(None, "", False, acted=1, stalled=True)["status"], "needs_human")

    def test_no_result_without_actions_is_a_failure(self):
        self.assertEqual(agentd.outcome(None, "", False, tail="could not connect")["status"], "failed")

    def test_stop_wins(self):
        self.assertEqual(agentd.outcome("fail", "human: x", True)["status"], "stopped")

    def test_reasons(self):
        for text, want in [("a reCAPTCHA", "captcha"), ("needs a login", "login"), ("two-factor code", "login"), ("I do not understand this screen", "confusing"), ("whatever", "other")]:
            self.assertEqual(agentd.reason_of(text), want, text)


class Instruction(unittest.TestCase):
    step = {"id": "s1", "instruction": "Fill in the form"}

    def test_plain_step_gets_the_stop_guide(self):
        text = agentd.build_instruction(self.step)
        self.assertTrue(text.startswith("Fill in the form "))
        self.assertIn('fail!"human:', text)
        self.assertNotIn("NEEDS HUMAN", text)

    def test_defer_mode_adds_the_defer_words(self):
        self.assertIn("NEEDS HUMAN", agentd.build_instruction({**self.step, "mode": "defer"}))

    def test_context_sources_and_history(self):
        text = agentd.build_instruction({**self.step, "context": {"name": "Ana"}, "sources": ["bing.com"], "previous": "x" * 5000})
        self.assertIn("name: Ana", text)
        self.assertIn("bing.com", text)
        self.assertLess(text.count("x"), agentd.HISTORY_LIMIT + 1)

    def test_guide_can_be_left_out(self):
        self.assertEqual(agentd.build_instruction(self.step, guide=False, device=False), "Fill in the form")

    def test_the_model_is_told_it_is_on_a_mac(self):
        text = agentd.build_instruction(self.step, guide=False, browser="Google Chrome")
        self.assertIn("cmd, never ctrl", text)
        self.assertIn("Google Chrome is already open", text)
        self.assertNotIn("is already open", agentd.build_instruction(self.step, guide=False))


class LastStep(unittest.TestCase):
    def test_written_for_needs_human_and_cleared_otherwise(self):
        path = Path(tempfile.mkdtemp()) / "sub" / "last_step.json"
        step = {"id": "s1", "runId": "r1", "instruction": "Fill in the form"}
        agentd.note_last_step(step, {"status": "needs_human", "text": "captcha", "reason": "captcha"}, path)
        saved = json.loads(path.read_text())
        self.assertEqual((saved["stepId"], saved["instruction"], saved["reason"]), ("s1", "Fill in the form", "captcha"))
        agentd.note_last_step(step, {"status": "done", "text": "ok"}, path)
        self.assertFalse(path.exists())


class FakeApi:
    name = "mini"

    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def call(self, path, body, timeout=30):
        self.calls.append((path, body))
        if self.error:
            raise self.error
        return self.answer


class Candidate(unittest.TestCase):
    step = {"id": "s1", "kind": "task", "instruction": "Find jobs for candidate:c_42"}

    def agent(self, **kw):
        return agentd.Agent(FakeApi(**kw), Path("live"), "1280x736")

    def test_reference_from_the_field_or_the_text(self):
        self.assertEqual(agentd.candidate_ref({"instruction": "x", "candidate": "Ana Souza"}), "Ana Souza")
        self.assertEqual(agentd.candidate_ref({"instruction": "x", "candidate": {"id": "c_1", "name": "Ana"}}), "c_1")
        self.assertEqual(agentd.candidate_ref(self.step), "c_42")
        self.assertIsNone(agentd.candidate_ref({"instruction": "Open the news"}))

    def test_no_reference_fetches_nothing(self):
        a = self.agent(answer={})
        step, early = a.with_candidate({"id": "s1", "instruction": "Open the news"})
        self.assertEqual((early, a.api.calls), (None, []))

    def test_backend_facts_are_not_fetched_again(self):
        a = self.agent(answer={})
        self.assertIsNone(a.with_candidate({**self.step, "context": {"name": "Ana"}})[1])
        self.assertEqual(a.api.calls, [])

    def test_found_adds_facts_and_resume(self):
        a = self.agent(answer={"found": "one", "candidate": {"name": "Ana Souza", "skills": ["go", "sql"], "phone": ""}, "resume": {"text": "10 years of backend"}})
        step, early = a.with_candidate(self.step)
        self.assertIsNone(early)
        self.assertEqual(step["context"], {"name": "Ana Souza", "skills": '["go","sql"]'})
        self.assertEqual(a.api.calls[0][0], "/agent/candidate")
        text = agentd.build_instruction(step, guide=False, device=False)
        self.assertIn("name: Ana Souza", text)
        self.assertIn("10 years of backend", text)

    def test_none_ends_the_step_asking_a_person(self):
        early = self.agent(answer={"found": "none"}).with_candidate(self.step)[1]
        assert early is not None
        self.assertEqual((early["status"], early["reason"]), ("needs_human", "candidate"))

    def test_many_lists_the_matches(self):
        early = self.agent(answer={"found": "many", "matches": [{"id": "c_1", "name": "Ana Souza", "email": "a@x.com"}, {"id": "c_2", "name": "Ana Sousa"}]}).with_candidate(self.step)[1]
        assert early is not None
        self.assertEqual(early["status"], "needs_human")
        self.assertIn("Ana Souza (a@x.com)", early["text"])
        self.assertIn("Ana Sousa (c_2)", early["text"])

    def test_backend_error_fails_the_step_instead_of_running_without_the_candidate(self):
        early = self.agent(error=OSError("down")).with_candidate(self.step)[1]
        assert early is not None
        self.assertEqual(early["status"], "failed")

    def test_facts_are_capped_and_empty_fields_dropped(self):
        facts = agentd.candidate_facts({"a": "x" * 3000, "b": "y" * 3000, "c": None, "d": []})
        self.assertNotIn("c", facts)
        self.assertLessEqual(len(json.dumps(facts)), agentd.FACTS_CHARS)

    def test_resume_is_only_fetched_over_https(self):
        self.assertIsNone(agentd.save_resume("file:///etc/passwd", Path(tempfile.mkdtemp()), "resume.pdf"))
        self.assertIsNone(agentd.save_resume("http://example.com/r.pdf", Path(tempfile.mkdtemp()), "resume.pdf"))


if __name__ == "__main__":
    unittest.main()
