"""python3 -m unittest live/tests/test_agentd.py   (what agentd reports when a run needs a person)"""
import json
import sys
import tempfile
import unittest
from unittest import mock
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

    def __init__(self, answer=None, error=None, answers=None):
        self.answer, self.error, self.answers, self.calls = answer, error, answers or {}, []

    def call(self, path, body, timeout=30):
        self.calls.append((path, body))
        if self.error:
            raise self.error
        return self.answers.get(body.get("ref"), self.answer)


class Candidate(unittest.TestCase):
    step = {"id": "s1", "kind": "task", "instruction": "Find jobs for candidate:c_42"}

    def agent(self, **kw):
        return agentd.Agent(FakeApi(**kw), Path("live"), "1280x736")

    def test_reference_from_the_field_or_the_text(self):
        self.assertEqual(agentd.candidate_refs({"instruction": "x", "candidate": "Ana Souza"}), ["Ana Souza"])
        self.assertEqual(agentd.candidate_refs({"instruction": "x", "candidate": {"id": "c_1", "name": "Ana"}}), ["c_1"])
        self.assertEqual(agentd.candidate_refs(self.step), ["c_42"])
        self.assertEqual(agentd.candidate_refs({"instruction": "Open the news"}), [])

    def test_a_list_names_every_candidate_once(self):
        step = {"instruction": "Find jobs for candidate:c_1 and candidate:c_2 and candidate:c_1", "candidate": ["c_2", {"id": "c_3"}]}
        self.assertEqual(agentd.candidate_refs(step), ["c_2", "c_3", "c_1"])

    def test_several_candidates_are_all_fetched_and_all_given_to_the_model(self):
        a = self.agent(answers={
            "Jane Doe": {"found": "one", "candidate": {"id": "7", "name": "Jane Doe", "skills": ["go"]}, "resume": {"text": "Jane built APIs"}},
            "max@x.com": {"found": "one", "candidate": {"id": "9", "name": "Max Roe", "email": "max@x.com"}, "resume": {"text": "Max ran ops"}},
        })
        step, early = a.with_candidate({"id": "s1", "kind": "task", "instruction": "Apply to the job", "candidate": ["Jane Doe", "max@x.com"]})
        self.assertIsNone(early)
        self.assertEqual([c[1]["ref"] for c in a.api.calls], ["Jane Doe", "max@x.com"])
        self.assertEqual(list(step["context"]), ["Jane Doe", "Max Roe"])
        self.assertEqual(step["candidateKey"], "7,9")
        self.assertEqual(step["resumeFile"], "")
        text = agentd.build_instruction(step, guide=False, device=False)
        self.assertIn("2 candidates", text)
        self.assertLess(text.index("2 candidates"), text.index("Facts you may use"))
        self.assertIn("[Jane Doe]\nJane built APIs", text)
        self.assertIn("[Max Roe]\nMax ran ops", text)

    def test_several_candidates_share_the_room_and_a_repeated_name_is_told_apart_by_id(self):
        big = {"id": "1", "name": "Ana", "notes": "x" * 790, "more": "y" * 790, "extra": "z" * 790, "tail": "w" * 790}
        a = self.agent(answers={"a": {"found": "one", "candidate": big, "resume": {"text": "r" * 5000}},
                                "b": {"found": "one", "candidate": {**big, "id": "2"}, "resume": {"text": "s" * 5000}}})
        step, _ = a.with_candidate({"id": "s1", "instruction": "x", "candidate": ["a", "b"]})
        self.assertEqual(list(step["context"]), ["Ana", "Ana (2)"])
        for facts in step["context"].values():
            self.assertLessEqual(len(facts), agentd.FACTS_CHARS // 2)
        self.assertLessEqual(len(step["resume"]), agentd.RESUME_CHARS + 100)

    def test_one_candidate_that_cannot_be_found_stops_the_whole_step(self):
        a = self.agent(answers={"Jane Doe": {"found": "one", "candidate": {"id": "7", "name": "Jane Doe"}},
                                "Nobody": {"found": "none"},
                                "Ana": {"found": "many", "matches": [{"id": "1", "name": "Ana Souza", "email": "a@x.com"}, {"id": "2", "name": "Ana Sousa"}]}})
        step, early = a.with_candidate({"id": "s1", "instruction": "x", "candidate": ["Jane Doe", "Nobody", "Ana"]})
        assert early is not None
        self.assertEqual((early["status"], early["reason"]), ("needs_human", "candidate"))
        self.assertIn("No candidate matches 'Nobody'", early["text"])
        self.assertIn("Ana Souza (a@x.com)", early["text"])
        self.assertNotIn("Jane Doe", early["text"])
        self.assertNotIn("context", step)

    def test_files_are_downloaded_through_the_backend_and_the_search_conditions_reach_the_model(self):
        folder = Path(tempfile.mkdtemp())
        downloaded = []

        class Api(FakeApi):
            def download(self, path, limit, timeout=30):
                downloaded.append(path)
                return b"%PDF-1.7 " + path.encode()

        answers = {
            "Jane Doe": {"found": "one", "candidate": {"id": "7", "name": "Jane Doe"}, "markdown": "# Jane Doe\nSkills: Go",
                         "resume": {"text": "Jane built APIs", "filename": "jane.pdf", "url": "/agent/files/r7.sig"},
                         "coverLetter": {"text": "Dear Acme", "filename": "letter.pdf", "url": "/agent/files/c7.sig", "for": "Backend Engineer at Acme"},
                         "search": {"roles": ["Backend Engineer"], "seniority": "senior", "locations": ["Remote"], "skills": ["Go"], "yearsOfExperience": 6, "needsSponsorship": "no"}},
            "Max": {"found": "one", "candidate": {"id": "9", "name": "Max Roe"}, "resume": {"text": "Max ran ops", "filename": "max.pdf", "url": "/agent/files/r9.sig"}},
        }
        a = agentd.Agent(Api(answers=answers), Path("live"), "1280x736")
        with mock.patch.object(agentd, "CANDIDATE_DIR", folder):
            step, early = a.with_candidate({"id": "s1", "kind": "task", "instruction": "Find jobs for them", "candidate": ["Jane Doe", "Max"]})
        self.assertIsNone(early)
        self.assertEqual(sorted(downloaded), ["/agent/files/c7.sig", "/agent/files/r7.sig", "/agent/files/r9.sig"])
        jane, max_ = step["files"]
        self.assertEqual(Path(jane["resume"]).read_bytes(), b"%PDF-1.7 /agent/files/r7.sig")
        self.assertEqual(jane["coverLetterFor"], "Backend Engineer at Acme")
        self.assertNotIn("coverLetter", max_)
        self.assertNotEqual(Path(jane["resume"]).parent, Path(max_["resume"]).parent)
        text = agentd.build_instruction(step, guide=False, device=False)
        self.assertIn("Search conditions for Jane Doe: roles: Backend Engineer; level: senior; places: Remote; skills: Go; about 6 years of experience; needs visa sponsorship: no.", text)
        self.assertNotIn("Search conditions for Max", text)
        self.assertIn("cover letter " + jane["coverLetter"] + " (written for Backend Engineer at Acme)", text)
        self.assertIn("[Jane Doe, written for Backend Engineer at Acme]\nDear Acme", text)
        self.assertIn("Match:", text)                      # a task that looks for jobs is told how to report them, per candidate
        self.assertIn("Gap:", text)
        self.assertNotIn("Match:", agentd.build_instruction({**step, "instruction": "Fill in the form"}, guide=False, device=False))

    def test_a_single_candidate_with_a_resume_file_is_still_offered_it(self):
        folder = Path(tempfile.mkdtemp())

        class Api(FakeApi):
            def download(self, path, limit, timeout=30):
                return b"bytes"

        a = agentd.Agent(Api(answer={"found": "one", "candidate": {"id": "7", "name": "Jane"}, "resume": {"text": "t", "filename": "j.pdf", "url": "/agent/files/x.y"}}), Path("live"), "1280x736")
        with mock.patch.object(agentd, "CANDIDATE_DIR", folder):
            step, _ = a.with_candidate({"id": "s1", "instruction": "x", "candidate": "7"})
        self.assertTrue(Path(step["resumeFile"]).is_file())
        self.assertIn("Cmd+Shift+G", agentd.build_instruction(step, guide=False, device=False))

    def test_save_file_takes_a_backend_path_or_https_and_nothing_else(self):
        folder = Path(tempfile.mkdtemp())

        class Backend:
            def download(self, path, limit):
                return b"x" * (limit if path == "/big" else 5)

        saved = agentd.save_file("/agent/files/a.b", folder, "my resume (1).pdf", Backend())
        assert saved is not None
        self.assertEqual(saved.read_bytes(), b"xxxxx")
        self.assertEqual(saved.name, "my_resume__1_.pdf")
        self.assertIsNone(agentd.save_file("/big", folder, "r.pdf", Backend()))             # over the size limit
        self.assertIsNone(agentd.save_file("/agent/files/a.b", folder, "r.pdf"))            # a path needs the backend
        self.assertIsNone(agentd.save_file("file:///etc/passwd", folder, "r.pdf", Backend()))

    def test_a_grouped_answer_over_several_lines_is_read_whole(self):
        lines = ['6012 <think>ok</think>done!"Jane Doe', 'Searched: Backend Engineer, Remote', '1. Acme: Go dev - Match: Go - Gap: none"', "tail"]
        kind, text = agentd.parse_end(lines)
        self.assertEqual(kind, "done")
        self.assertIn("Jane Doe\nSearched", text)
        self.assertTrue(text.endswith("Gap: none"))

    def test_a_backend_error_on_any_candidate_fails_the_step(self):
        early = self.agent(error=OSError("down")).with_candidate({"id": "s1", "instruction": "x", "candidate": ["a", "b"]})[1]
        assert early is not None
        self.assertEqual(early["status"], "failed")

    def test_the_step_knows_which_candidate_it_is_for(self):
        a = self.agent(answer={"found": "one", "candidate": {"id": "c_42", "name": "Ana"}})
        self.assertEqual(a.with_candidate(self.step)[0]["candidateKey"], "c_42")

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


class LastTurns(unittest.TestCase):
    lines = ["12:00:01 connected in 1500 ms", "4132  1 <think>Clicking a tilted tile changes its rotation by 90°. The top-middle tile is now sideways,",
             "so I will rotate it again toward the upright position.</think>{", '"action": "Click the tile",', '"coordinate": [527, 38]', "}",
             "4501  2 <think>Rotating the next tile.</think>{", '"action": "Click"', "}"]

    def test_a_turn_is_everything_the_model_said_not_its_first_line(self):
        turns = agentd.last_turns(self.lines)
        self.assertEqual(turns[0], "Clicking a tilted tile changes its rotation by 90°. The top-middle tile is now sideways, so I will rotate it again toward the upright position.")
        self.assertEqual(turns[1], "Rotating the next tile.")

    def test_only_the_last_turns_and_cut_with_a_mark(self):
        many = [f"{i}  {i} <think>turn {i}</think>" for i in range(1, 9)]
        self.assertEqual(agentd.last_turns(many, 3), ["turn 6", "turn 7", "turn 8"])
        long = ["1  1 <think>" + "word " * 400 + "</think>"]
        self.assertTrue(agentd.last_turns(long)[0].endswith("…"))
        self.assertLessEqual(len(agentd.last_turns(long)[0]), agentd.ACTION_CLIP)

    def test_no_turns(self):
        self.assertEqual(agentd.last_turns(["Live did not start"]), [])


class Circling(unittest.TestCase):
    def turns(self, texts):
        return [f"{i}  {i} <think>{text}</think>" for i, text in enumerate(texts, 1)]

    def circling(self, turns):
        return getattr(agentd, "circling")(turns)

    def test_too_few_turns_is_never_a_loop(self):
        self.assertIsNone(self.circling(self.turns(["a CAPTCHA again"] * 5)))

    def test_turns_that_keep_talking_about_a_human_check(self):
        texts = [f"The page asks me to verify that I am human, attempt {i}" if i % 2 else f"Another CAPTCHA tile to handle {i}" for i in range(10)]
        self.assertEqual(self.circling(self.turns(texts)), "captcha")

    def test_the_same_thing_again_and_again_is_a_loop(self):
        self.assertEqual(self.circling(self.turns(["Clicking the top-middle tile changes its rotation so I will click it again"] * 10)), "loop")

    def test_work_that_moves_on_is_not_a_loop(self):
        steps = ["open the browser", "type the address of the shop", "press return and wait for the page", "scroll down to the price list", "click the second product",
                 "read the description of the product", "add the product to the cart", "open the cart page", "enter the postal code", "press the order button"]
        self.assertIsNone(self.circling(self.turns(steps)))

    def test_outcome_for_a_run_ended_by_circling(self):
        o = agentd.outcome(None, "", False, acted=40, last=["rotate the tile"], blocked="captcha")
        self.assertEqual((o["status"], o["reason"]), ("needs_human", "captcha"))
        self.assertIn("after 40 actions", o["text"])
        self.assertEqual(agentd.outcome(None, "", False, acted=40, blocked="loop")["reason"], "stuck")
        self.assertEqual(agentd.outcome("done", "ok", False, acted=40, blocked="captcha")["status"], "done")


if __name__ == "__main__":
    unittest.main()
