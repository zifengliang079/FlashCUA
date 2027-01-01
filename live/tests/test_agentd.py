"""python3 -m unittest live/tests/test_agentd.py   (what agentd reports when a run needs a person)"""
import json
import os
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
        o = agentd.outcome(None, "", False, acted=8, last=["noop"], closed=True)
        self.assertEqual(o["status"], "needs_human")
        self.assertIn("stuck: the connection to the model closed after 8 actions", o["text"])
        self.assertEqual(agentd.outcome(None, "", False, acted=0, closed=True)["status"], "failed")      # nothing was done yet: it is tried again

    def test_no_result_without_actions_is_a_failure(self):
        self.assertEqual(agentd.outcome(None, "", False, tail="could not connect")["status"], "failed")

    def test_stop_wins(self):
        self.assertEqual(agentd.outcome("fail", "human: x", True)["status"], "stopped")

    def test_reasons(self):
        for text, want in [("a reCAPTCHA", "captcha"), ("needs a login", "login"), ("two-factor code", "login"), ("I do not understand this screen", "confusing"), ("invalid format", "format"), ("whatever", "other")]:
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
        base = agentd.build_instruction({**self.step, "context": {"name": "Ana"}, "sources": ["bing.com"]}).count("x")    # (the x of the other words)
        self.assertLess(text.count("x") - base, agentd.HISTORY_LIMIT + 1)

    def test_every_instruction_holds_the_answer_format(self):
        self.assertIn("exactly ONE command", agentd.build_instruction(self.step))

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

    @mock.patch.object(agentd, "FULL_CONTEXT", True)                 # the whole profile, resume and letters in the prompt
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

    @mock.patch.object(agentd, "FULL_CONTEXT", True)                 # the whole profile, resume and letters in the prompt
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

    @mock.patch.object(agentd, "FULL_CONTEXT", True)                 # the whole profile, resume and letters in the prompt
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

    def test_by_default_the_model_gets_a_cheat_sheet_and_not_the_profile_or_the_resume_text(self):
        folder = Path(tempfile.mkdtemp())

        class Api(FakeApi):
            def download(self, path, limit, timeout=30):
                return b"%PDF"

        profile = {"id": "7", "name": "Jane Doe", "email": "jane@x.com",
                   "contact": {"fullName": "Jane Doe", "phone": "555 0100", "phoneCountryCode": "+1", "location": "Austin, TX", "links": {"linkedin": "linkedin.com/in/jane"}},
                   "experience": [{"title": "Backend Engineer", "company": "Acme", "current": True}, {"title": "Intern", "company": "Old"}],
                   "education": [{"degree": "BSc", "school": "UT"}], "skills": ["Go", "SQL"], "notes": "x" * 3000}
        answer = {"found": "one", "candidate": profile, "markdown": "# Jane\n" + "work history " * 500,
                  "resume": {"text": "RESUME BODY " * 400, "filename": "j.pdf", "url": "/agent/files/a.b"},
                  "coverLetter": {"text": "LETTER BODY", "filename": "l.pdf", "url": "/agent/files/c.d", "for": "Dev at Acme"},
                  "search": {"yearsOfExperience": 6, "needsSponsorship": "no", "roles": ["Backend Engineer"], "willingToRelocate": "no"}}
        a = agentd.Agent(Api(answer=answer), Path("live"), "1280x736")
        with mock.patch.object(agentd, "CANDIDATE_DIR", folder):
            step, _ = a.with_candidate({"id": "s1", "instruction": "Fill the form at https://jobs.ashbyhq.com/x", "candidate": "7"})
        self.assertEqual(step["context"]["phone"], "+1 555 0100")
        self.assertEqual(step["context"]["current job"], "Backend Engineer at Acme")
        self.assertEqual(step["context"]["education"], "BSc, UT")
        self.assertEqual(step["context"]["needs visa sponsorship"], "no")
        self.assertEqual(step["resume"], "")
        self.assertEqual(step["coverLetters"], "")
        text = agentd.build_instruction(step, guide=False, device=False)
        self.assertNotIn("RESUME BODY", text)
        self.assertNotIn("work history", text)
        self.assertNotIn("Search conditions", text)         # not a job search
        self.assertLess(len(text), 1700)
        self.assertTrue(Path(step["resumeFile"]).is_file())  # the file for the upload button is still downloaded and offered
        self.assertIn("resume " + step["resumeFile"], text)

    def test_one_candidate_can_ask_for_more_several_and_full_mode_cannot(self):
        answer = {"found": "one", "candidate": {"id": "7", "name": "Jane"}, "markdown": MARKDOWN, "resume": {"text": "Resume body", "filename": "j.pdf"}}
        a = agentd.Agent(FakeApi(answer=answer), Path("live"), "1280x736")
        step, _ = a.with_candidate({"id": "s1", "instruction": "x", "candidate": "7"})
        assert a.more is not None
        self.assertIn("experience 2", step["moreIndex"])
        self.assertNotIn("Resume body", json.dumps(step))          # the text stays out of the step, which is also what the panel's last-step file is made from
        self.assertNotIn("built APIs", json.dumps(step))
        with mock.patch.object(agentd, "FULL_CONTEXT", True):
            step, _ = a.with_candidate({"id": "s1", "instruction": "x", "candidate": "7"})
            self.assertIsNone(a.more)
            self.assertEqual(step["moreIndex"], "")
        two = agentd.Agent(FakeApi(answers={"a": answer, "b": {**answer, "candidate": {"id": "8", "name": "Max"}}}), Path("live"), "1280x736")
        step, _ = two.with_candidate({"id": "s1", "instruction": "x", "candidate": ["a", "b"]})
        self.assertIsNone(two.more)                                # several candidates: the cheat sheets only

    def test_cheat_sheet_leaves_out_what_is_not_on_file_and_stays_short(self):
        self.assertEqual(agentd.cheat_sheet({"name": "Ana"}), {"name": "Ana"})
        self.assertEqual(agentd.cheat_sheet({}), {})
        big = agentd.cheat_sheet({"name": "A" * 900, "skills": ["x" * 900] * 15, "contact": {"location": "L" * 900}}, {"roles": ["r" * 900]})
        self.assertLessEqual(len(json.dumps(big)), agentd.CHEAT_CHARS)
        self.assertTrue(all(len(v) <= agentd.CHEAT_LINE for v in big.values()))

    def test_eeo_answers_are_facts_and_pronouns_follow_only_from_the_gender_given(self):
        md = "## Voluntary Self-Identification (EEO)\n\n- **Gender:** I don't wish to answer\n- **Veteran status:** No\n"
        self.assertEqual(agentd.eeo_facts(md), {"gender": "I don't wish to answer", "veteran status": "No", "preferred pronouns": "declined"})
        self.assertEqual(agentd.eeo_facts("- **Gender:** Female")["preferred pronouns"], "she/her")
        self.assertEqual(agentd.eeo_facts("- **Gender:** Male")["preferred pronouns"], "he/him")
        self.assertNotIn("preferred pronouns", agentd.eeo_facts("- **Gender:** Non-binary"))     # nothing to go by: reported as empty, not guessed
        self.assertEqual(agentd.eeo_facts(None), {})
        sheet = agentd.cheat_sheet({"name": "Ana"}, None, eeo=agentd.eeo_facts(md))
        self.assertEqual(sheet["preferred pronouns"], "declined")

    def test_a_long_profile_never_costs_the_self_identification_answers(self):
        md = "- **Gender:** I don't wish to answer\n- **Race / ethnicity:** I don't wish to answer\n- **Veteran status:** I don't wish to answer\n- **Disability status:** I don't wish to answer\n"
        eeo = agentd.eeo_facts(md)
        profile = {"name": "Joshua", "contact": {"location": "L" * 900}, "skills": ["x" * 900] * 15}
        for limit in (agentd.CHEAT_CHARS, 700, 500):
            sheet = agentd.cheat_sheet(profile, {"roles": ["r" * 900], "workArrangement": "w" * 900}, limit, eeo)
            self.assertTrue(set(eeo) <= set(sheet), (limit, sorted(sheet)))
            self.assertEqual(sheet["name"], "Joshua")
        self.assertNotIn("veteran status", agentd.cheat_sheet({"name": "Ana"}, None, eeo=agentd.eeo_facts("- **Gender:** Male")))

    def test_the_options_of_a_long_select_are_reported_whole(self):
        states = ", ".join(["Alabama", "Alaska", "Arizona", "New Hampshire", "New Jersey", "New Mexico", "New York", "Ohio", "Texas", "Utah", "Wyoming"] * 5 + ["Outside of United States"])
        fields = agentd.form_fields([f"State [select: {states}]"], [])
        self.assertEqual(fields[0]["detail"], states)
        self.assertGreater(len(states), 300)

    def test_a_form_asks_for_optional_fields_left_empty_to_be_named(self):
        text = agentd.build_instruction({"instruction": "Fill the form", "context": {"name": "Ana"}})
        self.assertIn("| OPTIONAL: <label> [<kind>]", text)
        self.assertIn("pick the decline option the form itself offers", text)
        self.assertIn('"Declined to identify"', text)

    def test_a_form_on_a_job_board_is_not_a_job_search(self):
        for text in ("Navigate to https://jobs.ashbyhq.com/candidhealth/23e8 and then fill the form of this application but do not submit",
                     "Open jobs.lever.co/acme/123 and apply", "Fill in the job application form"):
            self.assertFalse(agentd.looks_for_jobs(text), text)
        for text in ("Find 5 jobs for them", "do a job search", "Search LinkedIn for software engineer roles", "look for openings in Berlin"):
            self.assertTrue(agentd.looks_for_jobs(text), text)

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

    @mock.patch.object(agentd, "FULL_CONTEXT", True)                 # the whole profile, resume and letters in the prompt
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


MARKDOWN = """# Jane Doe
Location: Austin, TX

## Skills
Go, SQL

## Experience
### Backend Engineer - Acme
Austin - 2019-01 - Present
- built APIs

### Intern - Old Co
2017 - 2018
- fixed bugs

## Education
BSc UT
"""


class MoreText(unittest.TestCase):
    def test_a_short_text_stays_whole_and_a_long_one_is_cut_at_paragraph_ends(self):
        self.assertEqual(agentd.split_text(""), [])
        self.assertEqual(agentd.split_text("a" * 2400), ["a" * 2400])           # a record up to the hard limit stays whole
        paras = ["p%d " % i + "x" * 700 for i in range(6)]
        parts = agentd.split_text("\n\n".join(paras))
        self.assertGreater(len(parts), 1)
        self.assertEqual("\n\n".join(parts), "\n\n".join(paras))                # nothing lost, nothing cut inside a paragraph
        self.assertTrue(all(len(p) <= agentd.CHUNK_HARD for p in parts))
        lines = agentd.split_text("\n".join("line %d " % i + "y" * 90 for i in range(60)))   # one paragraph over the hard limit: cut at line breaks
        self.assertTrue(all(len(p) <= agentd.CHUNK_HARD for p in lines))
        self.assertGreater(len(lines), 1)

    def test_sections_are_the_headings_each_role_and_the_resume(self):
        sections, hints = agentd.sections_of(MARKDOWN, "Resume body")
        self.assertEqual(list(sections), ["skills", "experience 1", "experience 2", "education", "resume text"])
        self.assertIn("built APIs", sections["experience 1"])
        self.assertNotIn("built APIs", sections["experience 2"])
        self.assertEqual(hints["experience 1"], "Backend Engineer - Acme")
        self.assertEqual(agentd.sections_of("", "")[0], {})

    def test_the_index_names_what_can_be_asked_for_and_the_parts(self):
        more = agentd.More({"education": "BSc", "resume text": "\n\n".join("z" * 1200 for _ in range(4))}, {"education": "UT"})
        self.assertEqual(more.index(), "More on request: education (UT), resume text (4 parts).")
        self.assertEqual(agentd.More({}).index(), "")

    def test_a_request_gets_one_part_with_a_marker_and_uses_the_budget(self):
        long = "\n\n".join("z" * 1200 for _ in range(4))
        more = agentd.More({"education": "BSc UT", "resume text": long})
        self.assertEqual(more.ask("education"), "")
        self.assertIn("[end of education]", more.got[0])
        self.assertEqual(more.ask('"resume text"'), "")
        self.assertIn('[part 1 of 4 - more: ask "resume text, part 2"]', more.got[1])
        self.assertEqual(more.ask("Resume text, part 2"), "")
        self.assertIn("resume text, part 2:", more.got[2])
        self.assertEqual(more.left, 0)
        self.assertEqual(more.ask("education"), agentd.NO_MORE)                  # the budget is used up
        self.assertEqual(len(more.got), 3)
        self.assertIn(agentd.NO_MORE, more.fields()["moreGot"])
        self.assertEqual(more.fields()["moreIndex"], "")                          # nothing left to ask for: no index

    def test_an_unknown_name_a_missing_part_and_everything_get_no_text_but_use_a_request(self):
        more = agentd.More({"education": "BSc"})
        reply = more.ask("everything")
        self.assertIn("leave that field out", reply)
        self.assertIn("education", reply)
        self.assertIn("no part 2 of education", more.ask("education, part 2"))
        self.assertEqual(more.left, 1)
        self.assertEqual(more.got, [])

    def test_the_character_budget_stops_a_request_that_would_go_over_it(self):
        more = agentd.More({"a": "x" * 2000, "b": "y" * 2000, "c": "z" * 2000}, chars=4000)
        self.assertEqual((more.ask("a"), more.ask("b")), ("", ""))
        self.assertEqual(more.ask("c"), agentd.NO_MORE)
        self.assertEqual(len(more.got), 2)

    def test_a_stalled_run_has_no_result_even_if_a_done_was_quoted_in_its_thinking(self):
        result = agentd.outcome("done", "need: skills", False, acted=2, last=["asked the user"], stalled=True)
        self.assertEqual(result["status"], "needs_human")
        self.assertIn("stuck: no new action", result["text"])
        self.assertIsNone(agentd.need_of(result))

    def test_a_question_nobody_can_answer_ends_the_run_as_needing_a_person(self):
        result = agentd.outcome(None, "", False, acted=1, last=["«answer!»"], blocked="asked")
        self.assertEqual(result["status"], "needs_human")
        self.assertIn("asked a question that nobody can answer", result["text"])
        self.assertEqual(result["reason"], "stuck")

    def test_the_closing_words_do_not_use_the_word_the_model_answers_with(self):
        text = agentd.build_instruction({"instruction": "Fill the form", "context": {"name": "Jane"}, "moreIndex": "More on request: education.", "moreGot": "x"}, guide=False, device=False)
        self.assertNotIn("answer", text.lower())

    def test_the_fields_left_empty_are_reported_with_required_or_optional_and_their_kind(self):
        said = 'Filled in: name. | NEEDS HUMAN: Why us? [long text: max 500]; Phone type [select: mobile/home]; log in to the portal | OPTIONAL: Website [text]; Referral'
        kind, text = agentd.parse_end(['done!"' + said + '"'])
        result = agentd.outcome(kind, text, False)
        self.assertEqual(result["status"], "needs_human")
        self.assertEqual(result["fields"], [
            {"label": "Why us?", "required": True, "kind": "long text", "detail": "max 500"},
            {"label": "Phone type", "required": True, "kind": "select", "detail": "mobile/home"},
            {"label": "Website", "required": False, "kind": "text"},
            {"label": "Referral", "required": False}])
        self.assertIn("log in to the portal", result["deferred"])            # something a person must do, not a form field: only in the plain list

    def test_a_form_with_only_optional_fields_left_is_done_and_still_lists_them(self):
        kind, text = agentd.parse_end(['done!"Filled in: name. | OPTIONAL: Website [text]"'])
        result = agentd.outcome(kind, text, False)
        self.assertEqual((result["status"], result["fields"]), ("done", [{"label": "Website", "required": False, "kind": "text"}]))
        self.assertNotIn("deferred", result)
        self.assertEqual(agentd.split_tails("a | OPTIONAL: x"), ("a", [], []))        # the old two-tail shape is unchanged

    def test_fields_are_capped_and_scrubbed_before_they_are_reported(self):
        many = agentd.form_fields([f"F{i} [text]" for i in range(60)], [])
        self.assertEqual(len(many), agentd.FIELD_LIMIT)
        self.assertEqual(agentd.scrubbed({"fields": [{"label": "key SECRET here"}]}, lambda t: t.replace("SECRET", "***")), {"fields": [{"label": "key *** here"}]})

    def test_a_form_task_is_told_to_say_what_it_filled_and_what_it_left_out(self):
        facts = {"instruction": "Fill the form at https://jobs.ashbyhq.com/x", "context": {"name": "Jane"}}
        text = agentd.build_instruction(facts, guide=False, device=False)
        self.assertIn("never wait for anyone", text)
        self.assertIn("All fields filled in.", text)
        self.assertIn("NEEDS HUMAN: <label> [<kind>: <options or limit>]", text)
        self.assertNotIn("never wait for anyone", agentd.build_instruction({"instruction": "Open the news"}, guide=False, device=False))
        self.assertNotIn("never wait for anyone", agentd.build_instruction({**facts, "instruction": "Find jobs for them"}, guide=False, device=False))
        kind, said = agentd.parse_end(['«done!"Filled in: name, email. | NEEDS HUMAN: preferred pronouns: not on file; cover letter: none"»'])
        result = agentd.outcome(kind, said, False)
        self.assertEqual((result["status"], result["deferred"]), ("needs_human", ["preferred pronouns: not on file", "cover letter: none"]))

    def test_a_done_with_no_words_in_a_candidate_step_says_so(self):
        a, step, prompts, finished = AskForMore().agent([{"status": "done", "text": ""}], None)
        a.run_step({**step, "context": {"name": "Jane"}})
        self.assertIn("did not say which fields", finished[0][1]["text"])

    def test_only_done_with_need_is_a_request(self):
        self.assertEqual(agentd.need_of({"status": "done", "text": 'need: experience 2'}), "experience 2")
        self.assertEqual(agentd.need_of({"status": "done", "text": " Need:education, part 2"}), "education, part 2")
        self.assertIsNone(agentd.need_of({"status": "done", "text": "I filled the form"}))
        self.assertIsNone(agentd.need_of({"status": "failed", "text": "need: experience 1"}))

    def test_the_prompt_tells_the_model_how_to_ask_and_what_it_got(self):
        more = agentd.More(agentd.sections_of(MARKDOWN)[0])
        first = agentd.build_instruction({"instruction": "Fill the form", "moreIndex": more.index()}, guide=False, device=False)
        self.assertIn("More on request: skills, experience 1", first)
        self.assertIn('done!"need: skills"', first)
        self.assertNotIn("3 requests", first)                                      # no number up front
        more.ask("education")
        again = agentd.build_instruction({"instruction": "Fill the form", **more.fields()}, guide=False, device=False)
        self.assertIn("BSc UT", again)
        self.assertIn("[end of education]", again)
        self.assertIn("2 requests left.", again)
        self.assertIn("carry on", again)


class AskForMore(unittest.TestCase):
    """run_step: a done!"need: ..." starts another Live run with that text added; anything else ends the step."""
    def agent(self, results, more):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736")
        a.more = more
        prompts, finished = [], []
        step = {"id": "s1", "kind": "task", "instruction": "Fill the form", "maxSeconds": 300, "key": "k", "relay": "r", "moreIndex": more.index() if more else ""}
        a.with_candidate = lambda st: (st, None)                  # type: ignore[method-assign]

        def run_live(st):
            prompts.append(agentd.build_instruction(st, guide=False, device=False))
            return results.pop(0), lambda t: t
        a.run_live = run_live                                     # type: ignore[method-assign]
        a.finish = lambda st, res, scrub=None: finished.append((st, res))     # type: ignore[method-assign]
        a.post = lambda *args, **kw: None                         # type: ignore[method-assign]
        return a, step, prompts, finished

    def test_a_request_starts_another_run_with_the_text_and_the_final_result_is_reported(self):
        more = agentd.More(agentd.sections_of(MARKDOWN)[0])
        a, step, prompts, finished = self.agent([{"status": "done", "text": "need: education"}, {"status": "done", "text": "Filled in."}], more)
        a.run_step(step)
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("BSc UT", prompts[0])
        self.assertIn("BSc UT", prompts[1])
        self.assertEqual(len(finished), 1)                       # the request is never reported as a result
        self.assertEqual(finished[0][1]["text"], "Filled in.")

    def test_more_requests_than_the_budget_end_with_no_more_and_the_run_goes_on_without_them(self):
        more = agentd.More({"education": "BSc UT"}, requests=1)
        a, step, prompts, finished = self.agent([{"status": "done", "text": "need: education"}, {"status": "done", "text": "need: education"}, {"status": "done", "text": "Done without."}], more)
        a.run_step(step)
        self.assertIn(agentd.NO_MORE, prompts[2])
        self.assertNotIn("More on request", prompts[2])
        self.assertEqual(finished[0][1]["text"], "Done without.")

    def test_a_field_with_nothing_on_file_is_reported_as_left_empty_whatever_the_model_says_last(self):
        more = agentd.More({"education": "BSc UT"})
        a, step, prompts, finished = self.agent([{"status": "done", "text": "need: preferred pronouns"}, {"status": "done", "text": "preferred pronouns"}], more)
        a.run_step(step)
        result = finished[0][1]
        self.assertEqual(result["status"], "needs_human")
        self.assertEqual(result["deferred"], ["preferred pronouns: not on file for this candidate"])
        self.assertEqual(result["text"], "preferred pronouns | NEEDS HUMAN: preferred pronouns: not on file for this candidate")
        self.assertIn("Nothing called 'preferred pronouns' is on file", prompts[1])

    def test_with_missing_leaves_a_failed_or_complete_result_alone(self):
        self.assertEqual(agentd.with_missing({"status": "failed", "text": "x"}, ["pronouns"]), {"status": "failed", "text": "x"})
        self.assertEqual(agentd.with_missing({"status": "done", "text": "ok"}, []), {"status": "done", "text": "ok"})
        both = agentd.with_missing({"status": "needs_human", "text": "a | NEEDS HUMAN: captcha", "deferred": ["captcha"]}, ["pronouns", "pronouns"])
        self.assertEqual(both["deferred"], ["captcha", "pronouns: not on file for this candidate"])

    def test_a_step_without_candidate_text_never_loops(self):
        a, step, prompts, finished = self.agent([{"status": "done", "text": "need: education"}], None)
        a.run_step(step)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(finished[0][1]["text"], "need: education")

    def test_not_enough_time_left_fails_the_step(self):
        more = agentd.More({"education": "BSc"})
        a, step, prompts, finished = self.agent([{"status": "done", "text": "need: education"}], more)
        a.run_step({**step, "maxSeconds": 10})
        self.assertEqual(finished[0][1]["status"], "failed")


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

    def test_waiting_with_noop_is_not_a_loop(self):
        # run 46: four noops, a click, then six more noops looked "the same" and a model that was only waiting for the page was ended
        lines = [f"{i}  {i} «noop!»" for i in range(1, 5)] + ["5  5 «click!824,157»"] + [f"{i}  {i} «noop!»" for i in range(6, 12)]
        self.assertIsNone(self.circling(lines))

    def test_waiting_turns_are_left_out_but_real_repeats_among_them_still_count(self):
        clicks = [f"{i}  {i} <think>Clicking the top-middle tile changes its rotation so I will click it again</think>" for i in range(1, 11)]
        mixed = [x for pair in zip(clicks, [f"{i + 100}  {i + 100} «noop!»" for i in range(10)]) for x in pair]
        self.assertEqual(self.circling(mixed), "loop")

    def test_only_waiting_for_a_very_long_time_is_a_loop(self):
        self.assertIsNone(self.circling([f"{i}  {i} «noop!»" for i in range(1, agentd.NOOP_STALL)]))
        self.assertEqual(self.circling([f"{i}  {i} «noop!»" for i in range(1, agentd.NOOP_STALL + 1)]), "loop")

    def test_clicks_at_different_places_are_not_a_loop(self):
        # run 47: scroll, then clicks at 650,270 and 650,457 and so on shared most of their words, but every one did something else on the page
        spots = [(650, 270), (650, 457), (400, 300), (900, 512), (650, 150), (300, 600), (800, 200), (500, 700), (650, 380), (250, 450), (700, 600)]
        lines = [f"{i}  {i} «click!{x},{y}»" if i % 3 else f"{i}  {i} «scroll!25,600,500»" for i, (x, y) in enumerate(spots, 1)]
        self.assertIsNone(self.circling(lines))

    def test_the_same_click_at_the_same_spot_again_and_again_is_a_loop(self):
        self.assertEqual(self.circling([f"{i}  {i} «click!650,{457 + i % 3}»" for i in range(1, 12)]), "loop")

    def test_scrolling_a_long_page_the_same_way_is_not_a_loop(self):
        self.assertIsNone(self.circling([f"{i}  {i} «scroll!25,600,500»" for i in range(1, 15)]))

    def test_outcome_for_a_run_ended_by_circling(self):
        o = agentd.outcome(None, "", False, acted=40, last=["rotate the tile"], blocked="captcha")
        self.assertEqual((o["status"], o["reason"]), ("needs_human", "captcha"))
        self.assertIn("after 40 actions", o["text"])
        self.assertEqual(agentd.outcome(None, "", False, acted=40, blocked="loop")["reason"], "stuck")
        self.assertEqual(agentd.outcome("done", "ok", False, acted=40, blocked="captcha")["status"], "done")


if __name__ == "__main__":
    unittest.main()


class DeskClearing(unittest.TestCase):
    """run_step clears the desk only when an admin says so; a step that was left blocked leaves its page for the next one."""
    def agent(self):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736", browser="Google Chrome")
        cleared, finished = [], []
        a.with_candidate = lambda st: (st, None)                  # type: ignore[method-assign]
        a.clear = lambda open_browser: cleared.append(open_browser)     # type: ignore[method-assign]
        a.run_live = lambda st: ({"status": "done", "text": "ok"}, lambda t: t)    # type: ignore[method-assign]
        a.finish = lambda st, res, scrub=None: finished.append(res)    # type: ignore[method-assign]
        a.show = lambda st: st                                    # type: ignore[method-assign]
        return a, cleared, finished

    def step(self, **kw):
        return {"id": "s1", "kind": "task", "instruction": "Fill the form", "maxSeconds": 300, "key": "k", "relay": "r", **kw}

    def test_a_step_after_one_that_needed_a_person_keeps_the_screen(self):
        a, cleared, finished = self.agent()
        a.finish = lambda st, res, scrub=None: finished.append(res)     # type: ignore[method-assign]
        a.run_step(self.step(previous="stuck on the form"))
        a.run_step(self.step(candidateKey="2"))
        self.assertEqual(cleared, [])

    def test_a_step_that_asks_for_a_clear_desk_gets_one_first(self):
        a, cleared, finished = self.agent()
        a.run_step(self.step(clear=True))
        self.assertEqual(cleared, [True])
        self.assertEqual(finished[0]["text"], "ok")

    def test_a_clear_step_clears_the_desk_and_does_not_start_the_model(self):
        a, cleared, finished = self.agent()
        a.run_live = lambda st: self.fail("Live must not run")    # type: ignore[method-assign]
        a.run_step(self.step(kind="clear"))
        self.assertEqual(cleared, [True])
        self.assertEqual(finished[0]["status"], "done")


class SessionFromClaimedStep(unittest.TestCase):
    """The first step of a new model-server session clears the desk before it starts, so the heartbeat thread does not clear it in the middle of the step."""
    def agent(self, browser="Google Chrome"):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736", browser=browser)
        cleared = []
        a.clear = lambda open_browser: cleared.append(open_browser)     # type: ignore[method-assign]
        a.show = lambda st: st                                    # type: ignore[method-assign]
        return a, cleared

    def test_a_new_session_is_cleared_once_before_the_step(self):
        a, cleared = self.agent()
        a.enter_session({"relay": "r1", "key": "k1"})
        a.track_session({"state": "ready", "relay": "r1", "key": "k1"})      # the heartbeat thread, a few seconds later: nothing left to do
        self.assertEqual(cleared, [True])

    def test_the_next_step_of_the_same_session_keeps_the_screen(self):
        a, cleared = self.agent()
        a.enter_session({"relay": "r1", "key": "k1"})
        a.enter_session({"relay": "r1", "key": "k1"})
        self.assertEqual(cleared, [True])

    def test_a_new_key_is_a_new_session(self):
        a, cleared = self.agent()
        a.enter_session({"relay": "r1", "key": "k1"})
        a.enter_session({"relay": "r1", "key": "k2"})
        self.assertEqual(cleared, [True, True])

    def test_nothing_is_cleared_without_a_browser_or_an_address(self):
        a, cleared = self.agent(browser=None)
        a.enter_session({"relay": "r1", "key": "k1"})
        b, cleared_b = self.agent()
        b.enter_session({"kind": "task"})
        self.assertEqual((cleared, cleared_b), ([], []))


class TrailOfSteps(unittest.TestCase):
    def trail(self):
        t = agentd.Trail()
        t.add("task A", "done", "Opened the page. Then more words.", ["a1"], warnings=["Google blocked"])    # becomes 4 steps ago
        t.add("task B", "done", "Typed the name.", ["b1"])
        t.add("task C", "needs_human", "stuck on the captcha", ["c1", "c2"], deferred=["solve the captcha"])
        t.add("task D", "done", "Submitted. Confirmation 42.", ["d1", "d2", "d3", "d4"])
        return t

    def test_each_part_of_a_step_lives_its_own_number_of_steps(self):
        lines = self.trail().text().split("\n")
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], "1 step ago - task 'task D', done: Submitted. Confirmation 42. [last actions: d2; d3; d4]")
        self.assertEqual(lines[1], "2 steps ago - task 'task C', needs_human: stuck on the captcha [needs a person: solve the captcha]")      # actions gone after 1
        self.assertEqual(lines[2], "3 steps ago - done: Typed the name.")                                      # task and result gone after 2
        self.assertEqual(lines[3], "4 steps ago - done: Opened the page.")                                     # only the status and the one line are left; flags went after 3

    def test_the_fifth_step_is_forgotten_and_dropped_parts_leave_memory(self):
        t = self.trail()
        t.add("task E", "done", "Next.")
        self.assertEqual(len(t.steps), 4)
        self.assertNotIn("task A", t.text())
        self.assertNotIn("a1", json.dumps(t.steps))
        self.assertEqual(set(t.steps[3]), {"status", "outcome"})

    def test_a_long_result_is_capped_and_a_step_without_text_is_just_its_status(self):
        t = agentd.Trail()
        t.add("t", "failed", "x" * 5000)
        self.assertLessEqual(len(t.steps[0]["result"]), agentd.TRAIL_RESULT)
        t.add("t", "stopped", "")
        self.assertTrue(t.text().split("\n")[0].endswith("stopped"))

    def test_the_next_step_is_given_the_trail_and_a_clear_desk_forgets_it(self):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736", browser="Google Chrome")
        a.show = lambda st: st                                    # type: ignore[method-assign]
        seen = []
        a.with_candidate = lambda st: (st, None)                  # type: ignore[method-assign]
        a.run_live = lambda st: (seen.append(st["trail"]) or {"status": "done", "text": "filled the form"}, lambda t: t)    # type: ignore[method-assign]
        a.finish = lambda *args, **kw: None                       # type: ignore[method-assign]
        step = {"id": "s1", "kind": "task", "instruction": "Open the job page", "maxSeconds": 300, "key": "k", "relay": "r"}
        a.run_step(step)
        a.run_step({**step, "instruction": "Fill the form"})
        self.assertEqual(seen[0], "")
        self.assertIn("Open the job page", seen[1])
        self.assertIn("1 step ago", agentd.build_instruction({**step, "trail": seen[1]}, guide=False, device=False))
        self.assertNotIn("Steps before", agentd.build_instruction(step, guide=False, device=False))
        with mock.patch.object(agentd, "clear_desk"):             # (the real one quits the browser)
            a.clear(True)
        self.assertEqual(a.trail.text(), "")


class FakeBoard:
    """A clipboard that remembers what was put on it and whether it was cleared."""
    def __init__(self, works=True):
        self.text, self.history, self.cleared, self.works = "", [], 0, works

    def set(self, text):
        if self.works:
            self.text = text
            self.history.append(text)
        return self.works

    def clear(self):
        self.text, self.cleared = "", self.cleared + 1


LONG_A, LONG_B = "First long essay. " * 40, "Second long essay. " * 40


class FillStep(unittest.TestCase):
    """The step that types the answers an admin approved: short ones in the prompt, long ones from the clipboard, one at a time."""
    answers = [{"label": "Notice", "kind": "text", "text": "2 weeks"}, {"label": "Why us?", "kind": "long text", "text": LONG_A}, {"label": "Project", "kind": "long text", "text": LONG_B}]

    def agent(self, results, board=None):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736")
        a.board = board or FakeBoard()
        prompts, finished, seen = [], [], []
        step = {"id": "s1", "kind": "task", "instruction": "Continue the form", "maxSeconds": 300, "key": "k", "relay": "r", "answers": self.answers}
        a.with_candidate = lambda st: (st, None)                  # type: ignore[method-assign]

        def run_live(st):
            prompts.append(agentd.build_instruction(st, guide=False, device=False))
            seen.append(a.board.text)
            return results.pop(0), lambda t: t
        a.run_live = run_live                                     # type: ignore[method-assign]
        a.finish = lambda st, res, scrub=None: finished.append(res)     # type: ignore[method-assign]
        a.post = lambda *args, **kw: None                         # type: ignore[method-assign]
        return a, step, prompts, finished, seen

    def test_short_answers_are_in_the_prompt_and_the_long_ones_go_to_the_clipboard_one_at_a_time(self):
        a, step, prompts, finished, seen = self.agent([{"status": "done", "text": "need: next paste"}, {"status": "done", "text": "All fields filled in."}])
        a.run_step(step)
        self.assertEqual(len(prompts), 2)
        self.assertIn('Notice [text]: "2 weeks"', prompts[0])
        self.assertNotIn("First long essay", prompts[0])                       # a long text is never in the prompt
        self.assertIn('The text for the field "Why us?" is on the clipboard', prompts[0])
        self.assertIn('need: next paste', prompts[0])                          # one more is still to come
        self.assertEqual(seen[0], LONG_A)
        self.assertIn('The text for the field "Project" is on the clipboard', prompts[1])
        self.assertNotIn("2 weeks", prompts[1])                                # what was typed is not asked for again
        self.assertNotIn("need: next paste", prompts[1])                       # the last one
        self.assertEqual(seen[1], LONG_B)
        self.assertEqual(finished, [{"status": "done", "text": "All fields filled in."}])

    def test_the_clipboard_is_emptied_when_the_step_ends_and_when_it_breaks(self):
        board = FakeBoard()
        a, step, *_ = self.agent([{"status": "done", "text": "All fields filled in."}], board)
        a.run_step(step)
        self.assertEqual((board.text, board.cleared), ("", 1))
        board2 = FakeBoard()
        a2, step2, *_ = self.agent([], board2)                                  # run_live raises: no result to pop
        with self.assertRaises(IndexError):
            a2.run_step(step2)
        self.assertEqual((board2.text, board2.cleared), ("", 1))

    def test_a_long_text_the_model_never_got_to_is_reported_as_not_pasted(self):
        a, step, prompts, finished, seen = self.agent([{"status": "done", "text": "Filled in."}])
        a.run_step(step)
        self.assertEqual(finished[0]["status"], "needs_human")
        self.assertEqual(finished[0]["deferred"], ["Project: was not pasted"])

    def test_a_clipboard_that_cannot_be_set_makes_the_long_text_a_typed_one(self):
        a, step, prompts, finished, seen = self.agent([{"status": "done", "text": "All fields filled in."}], FakeBoard(works=False))
        a.run_step(step)
        self.assertEqual(len(prompts), 1)
        self.assertIn("First long essay", prompts[0])                          # typed, so it is not lost
        self.assertNotIn("is on the clipboard", prompts[0])

    def test_clips_split_by_length_and_asking_for_the_next_paste_is_told_from_any_other_finish(self):
        clips = agentd.Clips([{"label": "a", "text": "x"}, {"label": "b", "text": "y" * (agentd.CLIP_CHARS + 1)}, {"label": "c"}], FakeBoard())
        self.assertEqual([c["label"] for c in clips.short], ["a"])
        self.assertEqual([c["label"] for c in clips.queue], ["b"])
        self.assertTrue(clips.take())
        self.assertFalse(clips.take())
        self.assertTrue(agentd.wants_next_paste({"status": "done", "text": 'need: next paste'}))
        self.assertTrue(agentd.wants_next_paste({"status": "done", "text": "Need: Next"}))
        self.assertFalse(agentd.wants_next_paste({"status": "done", "text": "need: education"}))
        self.assertFalse(agentd.wants_next_paste({"status": "failed", "text": "need: next paste"}))

    def test_the_real_clipboard_calls_pbcopy_with_the_text_and_never_raises(self):
        with mock.patch.object(agentd.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(agentd.Clipboard().set("secret text"))
            agentd.Clipboard().clear()
        self.assertEqual(run.call_args_list[0].args[0], ["/usr/bin/pbcopy"])
        self.assertEqual(run.call_args_list[0].kwargs["input"], b"secret text")
        self.assertEqual(run.call_args_list[1].kwargs["input"], b"")
        with mock.patch.object(agentd.subprocess, "run", side_effect=OSError):
            self.assertFalse(agentd.Clipboard().set("x"))
            agentd.Clipboard().clear()


class WhichBrowser(unittest.TestCase):
    """A step that fills a form works in the apply browser, every other step in the search browser; the desk reset leaves the apply browser alone."""
    URL = "https://jobs.example.com/apply/1?x=\"y\""

    def agent(self, apply_browser: str | None = "Safari", browser: str | None = "Google Chrome"):
        return agentd.Agent(FakeApi(), Path("live"), "1280x736", browser=browser, apply_browser=apply_browser)  # type: ignore[arg-type]

    def step(self, **kw):
        return {"id": "s1", "kind": "task", "instruction": "Fill the form", "maxSeconds": 300, "key": "k", "relay": "r", **kw}

    def show(self, a, step, installed=True):
        scripts = []
        with mock.patch.object(agentd, "osa", side_effect=lambda script, timeout=20: scripts.append(script) or True), \
                mock.patch.object(agentd, "installed", return_value=installed), mock.patch.object(agentd.time, "sleep"):
            out = a.show(step)
        return out, scripts

    def test_a_form_step_opens_its_link_in_the_apply_browser_and_brings_it_to_the_front(self):
        out, scripts = self.show(self.agent(), self.step(keepWindow=True, jobUrl=self.URL))
        self.assertEqual(out["front"], "Safari")
        self.assertIn("make new document", scripts[0])
        self.assertIn(json.dumps(self.URL), scripts[0])             # the quote in the link is escaped, not part of the script
        self.assertIn('tell application "Safari" to activate', scripts[1])

    def test_any_other_step_brings_the_search_browser_to_the_front(self):
        out, scripts = self.show(self.agent(), self.step())
        self.assertEqual(out["front"], "Google Chrome")
        self.assertEqual(len(scripts), 1)
        self.assertIn('tell application "Google Chrome" to activate', scripts[0])

    def test_without_the_apply_browser_installed_the_form_is_opened_in_chrome(self):
        out, scripts = self.show(self.agent(), self.step(keepWindow=True, jobUrl=self.URL), installed=False)
        self.assertEqual(out["front"], "Google Chrome")
        self.assertIn("make new window", scripts[0])

    def test_a_desk_that_is_left_alone_is_left_alone(self):
        out, scripts = self.show(self.agent(browser=None, apply_browser=None), self.step(keepWindow=True, jobUrl=self.URL))
        self.assertNotIn("front", out)
        self.assertEqual(scripts, [])

    def test_a_link_that_is_not_https_is_not_opened(self):
        _, scripts = self.show(self.agent(), self.step(keepWindow=True, jobUrl="http://x.example/a"))
        self.assertEqual(len(scripts), 1)

    def test_the_reset_neither_quits_nor_minimizes_the_apply_browser(self):
        script = agentd.desk_script(["Google Chrome"], agentd.KEEP_OPEN + ["Safari"])
        self.assertIn('set browsers to {"Google Chrome"}', script)
        self.assertIn('"Safari"', script.split("set keepOpen to")[1].split("\n")[0])

    def test_the_prompt_names_the_browser_that_is_in_front(self):
        text = agentd.build_instruction({**self.step(keepWindow=True), "front": "Safari"}, guide=False, browser="Safari")
        self.assertIn("Safari is already open with the application page loaded in front", text)
        plain = agentd.build_instruction(self.step(), guide=False, browser="Google Chrome")
        self.assertIn("Google Chrome is already open in a fresh window", plain)

    def test_the_scripts(self):
        self.assertIn("bounds of front window", agentd.front_script("Safari"))
        self.assertIn('close every window', agentd.close_script("Safari"))
        self.assertIn("set URL of active tab", agentd.open_script("Google Chrome", "https://a.example/x"))

    def test_a_clear_with_all_also_closes_the_apply_browser(self):
        a = self.agent()
        finished = []
        a.clear = lambda open_browser: None                       # type: ignore[method-assign]
        a.with_candidate = lambda st: (st, None)                  # type: ignore[method-assign]
        a.finish = lambda st, res, scrub=None: finished.append(res)    # type: ignore[method-assign]
        with mock.patch.object(agentd, "osa", return_value=True) as osa:
            a.run_step(self.step(kind="clear", clear=True, all=True))
        self.assertTrue(any("close every window" in c.args[0] for c in osa.call_args_list))
        self.assertIn("Safari were closed", finished[0]["text"])


class Report:
    """A backend that can be switched off: what it took is kept, as the real one would keep it (a turn once per step, session and turn)."""
    name = "mini"

    def __init__(self):
        self.up, self.posts, self.turns, self.stop, self.fail = True, [], {}, False, None

    def send(self, path, body, timeout=10):
        if not self.up:
            raise (self.fail or ConnectionRefusedError("down"))
        self.posts.append((path, body))
        if path.endswith("/turns"):
            for t in body["turns"]:
                key = (path, body["sessionId"], t["turn"])
                self.turns[key] = {**self.turns.get(key, t), "executed": t["executed"], "repeat": t["repeat"]}
            return {"accepted": len(body["turns"]), "stopRequested": self.stop}
        return {"key": "k"}


def rec(n, text="«click!200,300»", **kw):
    return {"n": n, "text": text, "thought": "Open the Apply form", "frame": 300 + n, "got": 1000.0, "p": 990.0, "first": 1090.0, "end": 1160.0, "rtt": 140.2, **kw}


class ReportCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.clock = lambda: self.now[0]
        self.api = Report()
        self.outbox = agentd.Outbox(Path(self.dir.name) / "outbox", self.clock)
        self.stops = []
        self.r = agentd.TurnReporter(self.api, self.outbox, "st1", "live18a3c9d2", "mac-mini", lambda: self.stops.append(1), self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def tick(self, seconds=2.1, **kw):
        self.now[0] += seconds
        self.r.tick(**kw)

    def sent_turns(self):
        return [t for p, b in self.api.posts if p.endswith("/turns") for t in b["turns"]]


class SecretTurns(ReportCase):
    def test_turns_with_a_code_go_out_by_number_and_time_only(self):
        for n, text in [(1, "«click!1,2»"), (2, '«note!"secret:start"»'), (3, "«type!\"123456\"»"), (4, '«note!"secret:end"»'), (5, "«click!3,4»")]:
            self.r.add(rec(n, text, thought="the code is 123456" if n in (2, 3, 4) else "ok"))
        self.tick(final=True)
        sent = {t["turn"]: t for t in self.sent_turns()}
        self.assertEqual(sorted(sent), [1, 2, 3, 4, 5])
        for n in (2, 3, 4):
            t = sent[n]
            self.assertEqual((t["command"], t["thought"], t["rejected"], t.get("secret")), ("", "", [], True))
            self.assertIsNotNone(t["totalMs"])
        self.assertNotIn("123456", json.dumps(self.api.posts))
        self.assertNotIn("secret", sent[1]); self.assertEqual(sent[5]["command"], "«click!3,4»")

    def test_a_picture_of_a_turn_with_a_code_is_deleted_not_sent(self):
        shot = Path(self.dir.name) / "s.jpg"; shot.write_bytes(b"\xff\xd8x\xff\xd9")
        self.r.add(rec(1, '«note!"secret:start"»')); self.r.shot(1, "error", str(shot)); self.tick(final=True)
        self.assertFalse(shot.exists()); self.assertEqual([p for p, _ in self.api.posts if p.endswith("/screenshots")], [])

    def test_the_instruction_tells_the_model_how_to_mark_a_code(self):
        self.assertIn("secret:start", agentd.build_instruction({"instruction": "x"}, True, False))


class TurnReports(ReportCase):
    def test_session_id_is_live_and_eight_hex_characters_and_new_each_time(self):
        a, b = agentd.new_session_id(), agentd.new_session_id()
        self.assertRegex(a, r"^live[0-9a-f]{8}$")
        self.assertNotEqual(a, b)

    def test_the_turn_record_has_the_contract_fields_and_the_times_from_the_picture(self):
        t = agentd.turn_record(rec(42, attempts=2, rejected=[{"attempt": 1, "text": "hello", "why": "no command"}]))
        self.assertEqual((t["turn"], t["attempts"], t["command"], t["thought"], t["frame"]), (42, 2, "«click!200,300»", "Open the Apply form", 342))
        self.assertEqual((t["firstTokenMs"], t["totalMs"], t["roundTripMs"], t["repeat"]), (90, 160, 140, 1))
        self.assertEqual(t["rejected"], [{"attempt": 1, "text": "hello", "why": "no command"}])

    def test_turns_go_in_one_batch_every_two_seconds_with_the_session_and_executed(self):
        self.r.add(rec(1))
        self.r.add(rec(2, "«type!\"hi\"»"))
        self.r.saw_action(1)
        self.tick(0.5)
        self.assertEqual(self.api.posts, [])                         # not yet: two seconds have not passed
        self.tick(2)
        (path, body), = self.api.posts
        self.assertEqual((path, body["sessionId"], body["name"]), ("/agent/steps/st1/turns", "live18a3c9d2", "mac-mini"))
        self.assertEqual([(t["turn"], t["executed"]) for t in body["turns"]], [(1, True), (2, False)])   # turn 2 never showed an action line
        self.assertFalse(any(k.startswith("_") for t in body["turns"] for k in t))

    def test_waiting_turns_in_a_row_are_one_turn_with_a_repeat(self):
        for n in (1, 2, 3, 4, 5):
            self.r.add(rec(n, "«noop!»" if n < 5 else "«key!return»"))
        self.r.add(rec(6, "«noop!»"))
        self.r.add(rec(7, "«noop!»"))
        for n in range(1, 8):
            self.r.saw_action(n)
        self.tick()
        self.assertEqual([(t["turn"], t["command"], t["repeat"]) for t in self.sent_turns()], [(1, "«noop!»", 4), (5, "«key!return»", 1), (6, "«noop!»", 2)])

    def test_a_wait_that_goes_on_after_it_was_sent_is_sent_again_with_the_new_count(self):
        self.r.add(rec(1, "«noop!»"))
        self.r.saw_action(1)
        self.tick()
        self.r.add(rec(2, "«noop!»"))
        self.r.add(rec(3, "«noop!»"))
        self.tick()
        self.assertEqual([t["repeat"] for t in self.sent_turns()], [1, 3])
        self.assertEqual(len(self.api.turns), 1)                     # the backend keeps one row, whose repeat was updated

    def test_a_turn_that_asks_or_ends_the_run_goes_at_once_and_so_does_an_error(self):
        self.r.add(rec(1, "«click!1,2»"))
        self.r.add(rec(2, "«fail!\"human: a CAPTCHA\"»"))
        self.r.saw_action(2)
        self.tick(0.3)
        self.assertEqual([t["turn"] for t in self.sent_turns()], [1, 2])
        self.r.add(rec(3, "«click!5,5»"))
        self.r.error(3)
        self.tick(0.3)
        self.assertEqual([(t["turn"], t["executed"]) for t in self.sent_turns()][-1], (3, False))

    def test_the_end_of_the_run_sends_everything_that_is_left(self):
        for n in range(1, 4):
            self.r.add(rec(n))
        self.r.close()
        self.assertEqual([t["turn"] for t in self.sent_turns()], [1, 2, 3])

    def test_a_stop_in_the_answer_stops_the_run(self):
        self.api.stop = True
        self.r.add(rec(1))
        self.tick()
        self.assertEqual(self.stops, [1])

    def test_a_screenshot_goes_after_its_turn(self):
        shot = Path(self.dir.name) / "turn-5-error.jpg"
        shot.write_bytes(b"\xff\xd8jpeg")
        self.r.add(rec(5))
        self.r.error(5)
        self.r.shot(5, "error", str(shot))
        self.tick(0.3)
        self.assertEqual([p for p, _ in self.api.posts], ["/agent/steps/st1/turns", "/agent/steps/st1/screenshots"])
        body = self.api.posts[1][1]
        self.assertEqual((body["sessionId"], body["turn"], body["kind"], body["jpegBase64"]), ("live18a3c9d2", 5, "error", "/9hqcGVn"))
        self.assertFalse(shot.exists())

    def test_the_round_trip_is_the_middle_of_the_turns_else_the_connections(self):
        self.assertIsNone(self.r.median_rtt())
        self.r.connect_rtt = 33.4
        self.assertEqual(self.r.median_rtt(), 33)
        for n, v in enumerate((100, 300, 120), 1):
            self.r.add(rec(n, rtt=v))
        self.assertEqual(self.r.median_rtt(), 120)

    def test_the_slack_text_carries_the_round_trip_and_the_session(self):
        out = agentd.with_trip({"status": "done", "text": "Filled in.", "roundTripMs": 140, "sessionId": "live18a3c9d2"})
        self.assertEqual(out["text"], "Filled in.\nModel round trip 140 ms, session live18a3c9d2")
        self.assertEqual(agentd.with_trip({"status": "done", "text": "x"}), {"status": "done", "text": "x"})

    def test_request_stop_ends_the_run_in_progress_only(self):
        a = agentd.Agent(FakeApi(), Path("live"), "1280x736")
        a.request_stop()                                            # no step: nothing happens
        self.assertFalse(a.stopped)
        a.step_id, a.proc = "st1", mock.Mock(poll=lambda: None)
        a.request_stop()
        self.assertTrue(a.stopped)
        a.proc.terminate.assert_called_once()


class RunReports(ReportCase):
    def test_a_run_reports_its_turns_under_a_new_session_and_the_result_carries_the_round_trip(self):
        fake = Path(self.dir.name) / "Live"
        turn = lambda n, text: "TURN " + json.dumps(rec(n, text))
        fake.write_text("#!/bin/sh\necho 'options:' \"$@\" | grep -o 'session_id[^}]*' | sed 's/^/ARGS /' >&2\n"
                        "echo 'connected in 80 ms, round trip 33.0 ms'\n"
                        f"echo '{turn(1, '«click!1,2»')}'\necho '    120  1 «click!1,2»'\n"
                        f"echo '{turn(2, '«noop!»')}'\necho '    220  2 «noop!»'\n"
                        f"echo '{turn(3, '«noop!»')}'\necho '    320  3 «noop!»'\n"
                        f"echo '{turn(4, '«done!\"ok\"»')}'\necho '    420  4 «done!\"ok\"»'\n")
        fake.chmod(0o755)
        self.api.call = lambda *a, **k: {}
        agent = agentd.Agent(self.api, fake, "1280x736", launch="direct")
        agent.outbox = self.outbox
        result, _ = agent.run_live({"id": "st1", "relay": "r:1", "key": "SECRETKEY", "maxSeconds": 30, "instruction": "x", "kind": "task"})
        self.assertEqual(result["status"], "done")
        self.assertRegex(result["sessionId"], r"^live[0-9a-f]{8}$")
        self.assertEqual(result["roundTripMs"], 140)                  # the middle of the turns' (140 ms each), not the connection's 33
        turns = [t for p, b in self.api.posts if p.endswith("/turns") for t in b["turns"]]
        self.assertEqual([(t["turn"], t["command"], t["repeat"], t["executed"]) for t in turns][:3], [(1, "«click!1,2»", 1, True), (2, "«noop!»", 2, True), (4, "«done!\"ok\"»", 1, True)])
        self.assertEqual({b["sessionId"] for p, b in self.api.posts}, {result["sessionId"]})
        self.assertEqual(agentd.with_trip(result)["text"], f"ok\nModel round trip 140 ms, session {result['sessionId']}")


class PaceReachesTheModelServer(ReportCase):
    def test_the_pace_of_a_step_goes_into_the_options_and_none_without_one(self):
        out = Path(self.dir.name) / "args.txt"
        fake = Path(self.dir.name) / "Live"
        fake.write_text(f"#!/bin/sh\necho \"$@\" > {out}\necho 'connected in 80 ms, round trip 33.0 ms'\necho '    120  1 «done!\"ok\"»'\n")
        fake.chmod(0o755)
        self.api.call = lambda *a, **k: {}
        agent = agentd.Agent(self.api, fake, "1280x736", launch="direct")
        agent.outbox = self.outbox
        base = {"id": "st1", "relay": "r:1", "key": "SECRETKEY", "maxSeconds": 30, "instruction": "x", "kind": "task"}
        agent.run_live({**base, "pace": [0.5, 3]})
        self.assertIn('"pace": [0.5, 3]', out.read_text())
        agent.run_live(base)
        self.assertNotIn("pace", out.read_text())


class BackendDown(ReportCase):
    def test_turns_are_kept_while_the_backend_is_down_and_sent_once_without_duplicates_when_it_is_back(self):
        self.api.up = False
        self.r.add(rec(1))
        self.r.add(rec(2))
        self.tick()
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.outbox.count(), 1)
        self.r.add(rec(3))
        self.tick(20)                                                # still down
        self.assertEqual(self.outbox.count(), 2)
        self.api.up = True
        self.tick(20)
        self.assertEqual(self.outbox.count(), 0)
        self.assertEqual(sorted(t["turn"] for t in self.sent_turns()), [1, 2, 3])
        self.assertEqual(len(self.api.turns), 3)
        self.tick(20)                                                # nothing is sent a second time
        self.assertEqual(len(self.sent_turns()), 3)

    def test_the_same_batch_sent_twice_does_not_make_two_rows(self):
        self.r.add(rec(1))
        self.r.saw_action(1)
        body = self.r.body(self.r.dirty)
        for _ in range(2):
            self.api.send("/agent/steps/st1/turns", body)
        self.assertEqual(len(self.api.turns), 1)

    def test_kept_reports_survive_a_restart_and_go_in_order_before_new_ones(self):
        self.api.up = False
        self.outbox.deliver(self.api, "/agent/steps/st1/turns", {"sessionId": "s", "turns": [{"turn": 1, "executed": True, "repeat": 1}]})
        self.outbox.deliver(self.api, "/agent/steps/st1/complete", {"status": "done", "text": "ok"})
        again = agentd.Outbox(Path(self.dir.name) / "outbox", self.clock)          # the agent started again
        self.assertEqual(again.count(), 2)
        self.api.up = True
        self.assertTrue(again.deliver(self.api, "/agent/steps/st2/complete", {"status": "done", "text": "next"}))
        self.assertEqual([p for p, _ in self.api.posts], ["/agent/steps/st1/turns", "/agent/steps/st1/complete", "/agent/steps/st2/complete"])
        self.assertEqual(again.count(), 0)

    def test_the_result_of_a_step_is_kept_when_the_backend_is_down(self):
        self.api.up = False
        self.assertFalse(self.outbox.deliver(self.api, "/agent/steps/st1/complete", {"status": "done", "text": "ok"}))
        self.assertEqual(self.outbox.count(), 1)
        self.api.up = True
        self.now[0] += 30
        self.assertEqual(self.outbox.flush(self.api), 1)
        self.assertEqual(self.api.posts[0][1]["text"], "ok")

    def test_a_refusal_that_will_not_change_is_dropped_but_a_busy_server_is_waited_for(self):
        self.api.up, self.api.fail = False, agentd.urllib.error.HTTPError("u", 404, "no", {}, None)
        self.assertFalse(self.outbox.deliver(self.api, "/agent/steps/st1/turns", {"turns": []}))
        self.assertEqual(self.outbox.count(), 0)
        self.api.fail = agentd.urllib.error.HTTPError("u", 503, "busy", {}, None)
        self.outbox.deliver(self.api, "/agent/steps/st1/turns", {"turns": []})
        self.assertEqual(self.outbox.count(), 1)

    def test_what_is_not_sent_yet_is_kept_when_the_agent_is_stopped(self):
        self.r.add(rec(1))
        self.r.spool()
        self.assertEqual(self.outbox.count(), 1)

    def test_old_reports_are_dropped(self):
        self.outbox.put("/agent/steps/st1/complete", {"status": "done"})
        self.now[0] += 4 * 86400
        self.assertEqual(self.outbox.prune(), 1)
        self.assertEqual(self.outbox.count(), 0)

    def test_a_step_keeps_working_with_the_backend_off_for_a_minute(self):
        self.api.up = False
        for second in range(60):
            self.r.add(rec(second + 1, "«noop!»" if second % 2 else "«click!1,1»"))
            self.tick(1)
        self.assertLess(self.outbox.count(), 60)                     # tries slowed down: the batches are not one a second
        self.api.up = True
        self.now[0] += 30
        self.r.close()
        self.assertEqual(sorted({k[2] for k in self.api.turns}), list(range(1, 61)))
        self.assertEqual(self.outbox.count(), 0)


class FailEndsTheRun(unittest.TestCase):
    def test_a_fail_line_is_told_from_the_others(self):
        self.assertTrue(agentd.is_fail('«fail!"human: invalid format"»'))
        self.assertFalse(agentd.is_fail('«click!200,300»'))
        self.assertFalse(agentd.is_fail('«done!"it failed to load, so I used another page"»'))

    def test_a_fail_that_ended_the_run_is_not_reported_as_stuck(self):
        lines = ['   4849  3 «fail!"human: invalid format"»']
        kind, text = agentd.parse_end(lines)
        out = agentd.outcome(kind, text, False, "", 2, ["x"], False, None)
        self.assertEqual((out["status"], out.get("reason")), ("needs_human", "format"))


class InjectedReplies(unittest.TestCase):
    def test_the_file_is_read_once_and_renamed(self):
        import tempfile
        d = Path(tempfile.mkdtemp()); f = d / "inject.json"; f.write_text(json.dumps(["a plain sentence", "«clik!1,2»"]))
        with mock.patch.dict(os.environ, {"LIVE_INJECT": str(f)}):
            self.assertEqual(agentd.test_options(), {"inject_replies": ["a plain sentence", "«clik!1,2»"]})
            self.assertFalse(f.exists()); self.assertTrue((d / "inject.used.json").exists())
            self.assertEqual(agentd.test_options(), {})

    def test_no_file_or_a_bad_file_adds_nothing(self):
        import tempfile
        d = Path(tempfile.mkdtemp()); f = d / "inject.json"
        with mock.patch.dict(os.environ, {"LIVE_INJECT": str(f)}):
            self.assertEqual(agentd.test_options(), {})
            f.write_text("{not json"); self.assertEqual(agentd.test_options(), {})


class ResultWithQuotes(unittest.TestCase):
    def test_a_text_with_an_unescaped_quote_is_kept_whole(self):
        kind, text = agentd.parse_end(['   1234  6 «done!"The page title is "Google" — https://www.google.com loaded."»'])
        self.assertEqual((kind, text), ("done", 'The page title is "Google" — https://www.google.com loaded.'))

    def test_an_escaped_text_and_a_following_line_are_unchanged(self):
        kind, text = agentd.parse_end(['   1234  6 «done!"The page title is \\"Google\\"."»', "live: finished"])
        self.assertEqual((kind, text), ("done", 'The page title is "Google".'))

