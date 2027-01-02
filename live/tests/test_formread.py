"""python3 -m unittest live/tests/test_formread.py   (AH-600-3: read a filled form back out of the browser; what counts as a site's confirmation)"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import formread  # noqa: E402


class FormRead(unittest.TestCase):
    def test_parse_keeps_clean_rows_and_drops_the_rest(self):
        rows = json.dumps([{"label": " Email *", "value": "a@b.co", "kind": "text", "page": "/apply"}, {"label": "", "value": "x"}, {"label": "Note", "value": "v" * 9000}])
        out = formread.parse_observed(rows)
        self.assertEqual(out[0], {"label": "Email *", "value": "a@b.co", "kind": "text", "page": "/apply"})
        self.assertEqual(len(out), 2)
        self.assertEqual(len(out[1]["value"]), formread.READ_LIMIT)

    def test_parse_says_none_when_the_read_failed(self):
        for bad in (None, "", "not json", '{"a": 1}'):
            self.assertIsNone(formread.parse_observed(bad))

    def test_read_form_uses_the_page_script_and_never_raises_when_the_browser_refuses(self):
        seen = {}

        def ok(browser, js):
            seen["js"] = js
            return json.dumps([{"label": "Phone", "value": "+1 555 0100"}])

        self.assertEqual(formread.read_form("Safari", ok), [{"label": "Phone", "value": "+1 555 0100"}])
        self.assertEqual(seen["js"], formread.OBSERVE_JS)
        self.assertIsNone(formread.read_form("Safari", lambda b, j: None))

    def test_the_read_script_changes_nothing_on_the_page(self):
        for forbidden in (".click(", ".submit(", ".checked =", "dispatchEvent", "innerHTML", "el.value ="):
            self.assertNotIn(forbidden, formread.OBSERVE_JS)

    def test_confirmation_needs_the_sites_own_words(self):
        self.assertIn("Thank you for applying", formread.confirmation_in("Header\n\nThank you for applying to Acme!\nWe will be in touch."))
        self.assertIsNotNone(formread.confirmation_in("Your application has been submitted."))
        self.assertIsNone(formread.confirmation_in("Review your application, then press Submit application"))
        self.assertIsNone(formread.confirmation_in(""))

    def test_applescript_quotes_the_script_for_each_browser(self):
        script = formread.applescript_for("Safari", 'return "a\\b"')
        self.assertTrue(script.startswith('tell application "Safari" to do JavaScript "return \\"a\\\\b\\""'))
        self.assertIn("execute front window's active tab javascript", formread.applescript_for("Google Chrome", "1"))



class Stage3Report(unittest.TestCase):
    def setUp(self):
        import agentd
        self.report = agentd.stage3_report

    class Reader:
        def __init__(self, form=None, confirmation=None):
            self.form, self.confirmation = form, confirmation

        def read_form(self, browser):
            return self.form

        def read_confirmation(self, browser):
            return self.confirmation

        def session_lost(self, browser):
            return False

    def test_a_fill_reports_the_fields_the_page_holds(self):
        out = self.report({"observe": True, "front": "Safari"}, {"status": "done", "text": "ok"}, self.Reader(form=[{"label": "A", "value": "1"}]))
        self.assertEqual(out["observed"], [{"label": "A", "value": "1"}])
        self.assertEqual(out["status"], "done")

    def test_a_form_that_cannot_be_read_is_never_reported_as_filled(self):
        for form in (None, []):
            out = self.report({"observe": True}, {"status": "done", "text": "I filled it"}, self.Reader(form=form))
            self.assertEqual(out["status"], "needs_human")
            self.assertNotIn("observed", out)

    def test_a_submit_counts_only_with_the_sites_confirmation(self):
        out = self.report({"submitOnly": True}, {"status": "done"}, self.Reader(confirmation="Thank you for applying"))
        self.assertEqual((out["status"], out["submitted"], out["confirmation"]), ("done", True, "Thank you for applying"))
        none = self.report({"submitOnly": True}, {"status": "done", "text": "submitted!"}, self.Reader())
        self.assertEqual(none["status"], "needs_human")
        self.assertNotIn("submitted", none)

    def test_other_steps_and_unfinished_steps_are_left_alone(self):
        result = {"status": "done", "text": "x"}
        self.assertIs(self.report({}, result, self.Reader()), result)
        failed = {"status": "failed"}
        self.assertIs(self.report({"observe": True}, failed, self.Reader()), failed)


if __name__ == "__main__":
    unittest.main()


class ApplicationFiles(unittest.TestCase):
    def test_the_applications_own_files_are_saved_and_listed_for_the_file_dialog(self):
        import agentd
        calls = []

        def saver(url, folder, name, backend):
            calls.append((url, folder.name, name))
            return folder / name

        step = {"id": 1, "applicationFiles": {"resume": {"url": "/agent/files/a", "filename": "Ana CV.pdf"}, "coverLetter": {"url": "/agent/files/b", "filename": "Ana Letter.pdf"}}}
        out = agentd.application_files(step, Path("/tmp/x"), saver)
        self.assertEqual(calls, [("/agent/files/a", "resume", "Ana CV.pdf"), ("/agent/files/b", "coverLetter", "Ana Letter.pdf")])
        self.assertEqual(out["files"][0]["resume"], "/tmp/x/resume/Ana CV.pdf")
        self.assertEqual(out["files"][0]["label"], "This application")

    def test_a_step_without_files_or_with_files_that_cannot_be_fetched_is_left_alone(self):
        import agentd
        plain = {"id": 1}
        self.assertIs(agentd.application_files(plain, Path("/tmp/x")), plain)
        step = {"id": 1, "applicationFiles": {"resume": {"url": "/agent/files/a", "filename": "x.pdf"}}}
        self.assertEqual(agentd.application_files(step, Path("/tmp/x"), lambda *a: None), step)


class StepPictures(unittest.TestCase):
    class Reader:
        def __init__(self, picture=b"\xff\xd8jpg", confirmation="Thank you for applying"):
            self.picture, self.confirmation = picture, confirmation

        def read_form(self, browser):
            return [{"label": "A", "value": "1"}]

        def read_confirmation(self, browser):
            return self.confirmation

        def take_picture(self):
            return self.picture

    def test_a_fill_and_a_submit_each_send_their_picture(self):
        import agentd
        sent = []
        send = lambda kind, body: sent.append((kind, body["kind"], bool(body["jpegBase64"])))
        agentd.stage3_report({"observe": True}, {"status": "done"}, self.Reader(), send)
        agentd.stage3_report({"submitOnly": True}, {"status": "done"}, self.Reader(), send)
        self.assertEqual(sent, [("filled", "filled", True), ("submitted", "submitted", True)])

    def test_a_missing_picture_changes_nothing(self):
        import agentd
        sent = []
        out = agentd.stage3_report({"observe": True}, {"status": "done"}, self.Reader(picture=None), lambda k, b: sent.append(k))
        self.assertEqual(sent, [])
        self.assertEqual(out["status"], "done")

    def test_take_picture_reads_the_file_the_tools_wrote_and_drops_a_too_big_one(self):
        import formread

        def runner(cmd, **kw):
            if cmd[0].endswith("screencapture"):
                open(cmd[-1], "wb").write(b"\xff\xd8" + b"x" * 10)
        self.assertEqual(formread.take_picture(runner)[:2], b"\xff\xd8")
        self.assertIsNone(formread.take_picture(runner, max_bytes=5))
        def boom(cmd, **kw):
            raise OSError("no screencapture")
        self.assertIsNone(formread.take_picture(boom))


class SessionProbe(unittest.TestCase):
    class Reader:
        def __init__(self, captcha=False, lost=False, form=None, reloaded=True, confirmation=None):
            self.captcha, self.lost, self.form, self.reloaded, self.confirmation = captcha, lost, form, reloaded, confirmation
            self.reloads = 0

        def captcha_present(self, browser):
            return self.captcha

        def reload_page(self, browser):
            self.reloads += 1
            return self.reloaded

        def session_lost(self, browser):
            return self.lost

        def read_form(self, browser):
            return self.form

        def read_confirmation(self, browser):
            return self.confirmation

        def take_picture(self):
            return None

    def run_probe(self, reader):
        import agentd
        return agentd.stage3_report({"observe": True, "probe": True}, {"status": "done"}, reader, None, sleep=lambda s: None)

    def test_a_probe_reloads_the_page_and_reports_what_it_still_holds(self):
        reader = self.Reader(form=[{"label": "A", "value": "1"}])
        out = self.run_probe(reader)
        self.assertEqual(reader.reloads, 1)
        self.assertEqual(out["observed"], [{"label": "A", "value": "1"}])
        self.assertEqual(out["status"], "done")

    def test_a_reload_that_empties_the_form_is_reported_as_empty_not_as_a_failure(self):
        out = self.run_probe(self.Reader(form=None))
        self.assertEqual(out["observed"], [])
        self.assertEqual(out["status"], "done")

    def test_a_captcha_on_the_page_means_no_reload_at_all(self):
        reader = self.Reader(captcha=True, form=[{"label": "A", "value": "1"}])
        out = self.run_probe(reader)
        self.assertEqual(reader.reloads, 0)
        self.assertEqual((out["status"], out["reason"]), ("needs_human", "captcha"))

    def test_a_sign_in_page_after_the_reload_is_a_lost_session(self):
        out = self.run_probe(self.Reader(lost=True))
        self.assertEqual((out["status"], out["reason"]), ("needs_human", "session"))

    def test_a_submit_that_shows_no_confirmation_and_a_sign_in_page_is_a_lost_session(self):
        import agentd
        out = agentd.stage3_report({"submitOnly": True}, {"status": "done"}, self.Reader(lost=True))
        self.assertEqual((out["status"], out["reason"]), ("needs_human", "session"))
        out = agentd.stage3_report({"submitOnly": True}, {"status": "done"}, self.Reader(lost=False))
        self.assertEqual(out["reason"], "other")


class FormTooOld(unittest.TestCase):
    def test_only_a_submit_with_both_fields_and_an_old_time_is_too_old(self):
        import agentd, datetime
        now = datetime.datetime(2027, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
        step = lambda **k: {"filledAt": "2027-01-01T11:30:00Z", "maxAgeMinutes": 20, **k}
        self.assertTrue(agentd.form_too_old(step(), now))
        self.assertFalse(agentd.form_too_old(step(maxAgeMinutes=45), now))
        self.assertFalse(agentd.form_too_old({"filledAt": "2027-01-01T11:30:00Z"}, now))
        self.assertFalse(agentd.form_too_old(step(filledAt="not a time"), now))
