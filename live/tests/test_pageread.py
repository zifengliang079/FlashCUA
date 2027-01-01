"""python3 live/tests/test_pageread.py   (a page read by its link with no model: AppleScript and the clipboard are faked)"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pageread  # noqa: E402
import work  # noqa: E402

BODY = "Senior Front End Developer. " + "You will build and own the user interface of our product. " * 12


class Mac:
    """A fake osascript: answers by what the script asks for, and remembers every script."""

    def __init__(self, title="HCLTech job", js=(True, BODY), loading=("false",), copy_ok=True, open_ok=True):
        self.scripts, self.title, self.js, self.loading, self.copy_ok, self.open_ok = [], title, js, list(loading), copy_ok, open_ok

    def __call__(self, script, timeout=30):
        self.scripts.append(script)
        if "make new tab" in script:
            return self.open_ok, "" if self.open_ok else "no browser"
        if "loading of active tab" in script:
            return True, self.loading.pop(0) if len(self.loading) > 1 else self.loading[0]
        if "title of active tab" in script:
            return True, self.title
        if "execute active tab" in script:
            return self.js
        if "keystroke" in script:
            return self.copy_ok, ""
        return True, ""                                     # close the tab


def read(mac, url="https://hiringcafe.com/job/x", **kw):
    return pageread.read_page(url, osa=mac, sleep=lambda s: None, clip_read=kw.pop("clip_read", lambda: BODY), **kw)


class PageRead(unittest.TestCase):
    def test_script_text_is_returned_and_the_tab_is_closed(self):
        mac = Mac()
        out = read(mac)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith("Senior Front End Developer"))
        self.assertIn("close active tab", mac.scripts[-1])

    def test_the_switch_off_falls_back_to_copy_and_the_clipboard(self):
        mac = Mac(js=(False, "Executing JavaScript through AppleScript is turned off. Allow JavaScript from Apple Events"))
        out = read(mac)
        self.assertEqual(out["status"], "done")
        self.assertTrue(any("keystroke" in s for s in mac.scripts))

    def test_a_challenge_page_is_blocked_not_a_page(self):
        out = read(Mac(title="Just a moment...", js=(True, "Just a moment... Enable JavaScript and cookies to continue")))
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out.get("reason"), "blocked")

    def test_an_empty_shell_and_a_bad_link_fail_with_a_reason(self):
        self.assertIn("only", read(Mac(js=(True, "Loading...")))["text"])
        self.assertEqual(pageread.read_page("javascript:alert(1)", osa=Mac())["status"], "failed")
        self.assertEqual(pageread.read_page("file:///etc/passwd", osa=Mac())["status"], "failed")
        self.assertIn("Google Chrome", pageread.read_page("https://a.com/j", browser="Safari", osa=Mac())["text"])

    def test_the_browser_that_cannot_open_is_a_failure_and_still_never_raises(self):
        self.assertEqual(read(Mac(open_ok=False))["status"], "failed")

    def test_the_text_is_capped_and_the_url_is_quoted_in_the_script(self):
        mac = Mac(js=(True, "word " * 30000))
        out = read(mac, url='https://a.com/j?q="x"')
        self.assertEqual(len(out["text"]), pageread.PAGE_CHARS)
        self.assertIn('\\"x\\"', mac.scripts[0])


class LinksAndGap(unittest.TestCase):
    RESULTS = "Search results for a query. " * 12 + "\n" + pageread.LINKS_MARK + "\nAcme jobs\thttps://jobs.ashbyhq.com/acme/123\nOther\thttps://boards.greenhouse.io/other/jobs/9"

    def test_links_ride_after_the_text_when_the_script_works(self):
        mac = Mac(js=(True, self.RESULTS))
        out = read(mac, links=True)
        self.assertEqual(out["status"], "done")
        self.assertIn(pageread.LINKS_MARK + "\nAcme jobs\thttps://jobs.ashbyhq.com/acme/123", out["text"])
        asked = [s for s in mac.scripts if "execute active tab" in s][0]
        self.assertIn("a[href]", asked)
        self.assertNotIn("\\", asked.replace('\\"', ""))            # no backslash travels inside the script except the quoting

    def test_without_the_switch_the_source_is_copied_from_a_view_source_tab(self):
        mac = Mac(js=(False, "Allow JavaScript from Apple Events"))
        html = "<html><body>" + '<a href="https://jobs.lever.co/acme/1">x</a>' * 20 + "</body></html>"
        out = read(mac, links=True, clip_read=lambda: html)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith(pageread.SOURCE_MARK))
        self.assertTrue(any("view-source:https://hiringcafe.com/job/x" in s for s in mac.scripts))
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 2)         # both tabs are closed

    def test_a_link_page_may_be_far_longer_than_a_job_page(self):
        out = read(Mac(js=(True, "w " * 300000)), links=True)
        self.assertEqual(len(out["text"]), pageread.LINK_CHARS)

    def test_the_gap_before_a_search_is_random_inside_the_range_and_capped(self):
        slept = []
        pageread.read_page("https://www.google.com/search?q=x", osa=Mac(), sleep=slept.append, clip_read=lambda: BODY, gap=[1, 5], rand=lambda a, b: (a + b) / 2)
        self.assertEqual(slept[0], 3.0)
        slept.clear()
        pageread.read_page("https://www.google.com/search?q=x", osa=Mac(), sleep=slept.append, clip_read=lambda: BODY, gap=[1, 500], rand=lambda a, b: b)
        self.assertEqual(slept[0], pageread.GAP_MAX_SECONDS)
        slept.clear()
        pageread.read_page("https://a.com/j", osa=Mac(), sleep=slept.append, clip_read=lambda: BODY)
        self.assertNotIn(pageread.GAP_MAX_SECONDS, slept)                           # no gap asked: no gap


class DataRead(unittest.TestCase):
    REQ = {"list": "props.pageProps.ssrHits", "fields": ["objectID", "job_information.title", "v5_processed_job_data.company_name"]}

    def test_rows_come_back_after_the_mark_and_the_tab_is_closed(self):
        rows = [["a1", "Backend Engineer", "Acme"], ["a2", "Front End Developer", None]]
        mac = Mac(js=(True, json.dumps({"rows": rows})))
        out = read(mac, data=self.REQ)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith(pageread.DATA_MARK))
        self.assertEqual(json.loads(out["text"][len(pageread.DATA_MARK):]), {"rows": rows})
        self.assertIn("close active tab", mac.scripts[-1])
        script = next(x for x in mac.scripts if "execute active tab" in x)
        self.assertIn("__NEXT_DATA__", script); self.assertIn("job_information.title", script); self.assertNotIn("\\", script.replace('\\"', ""))     # (no backslash but the quote escapes of AppleScript)

    def test_no_data_no_list_and_a_broken_answer_fail_with_the_reason(self):
        for js, why in ((json.dumps({"error": "no __NEXT_DATA__ on the page"}), "no __NEXT_DATA__"), (json.dumps({"error": "no list at props.pageProps.ssrHits"}), "no list at"), ("not json", "not JSON"), (json.dumps({"rows": "x"}), "no rows")):
            out = read(Mac(js=(True, js)), data=self.REQ)
            self.assertEqual(out["status"], "failed"); self.assertIn(why, out["text"])

    def test_the_switch_off_is_a_failure_that_says_so(self):
        out = read(Mac(js=(False, "Executing JavaScript through AppleScript is turned off.")), data=self.REQ)
        self.assertEqual(out["status"], "failed"); self.assertIn("Allow JavaScript from Apple Events", out["text"])

    def test_an_answer_over_the_limit_fails_and_is_never_cut(self):
        big = json.dumps({"rows": [["x" * 100] for _ in range(700)]})
        out = read(Mac(js=(True, big)), data=self.REQ)
        self.assertEqual(out["status"], "failed"); self.assertIn("over the limit", out["text"])

    def test_a_challenge_page_is_blocked(self):
        out = read(Mac(title="Just a moment..."), data=self.REQ)
        self.assertEqual((out["status"], out.get("reason")), ("failed", "blocked"))

    def test_names_that_are_not_safe_are_refused_before_a_script_is_built(self):
        for bad in ({"list": "a'b", "fields": ["x"]}, {"list": "a", "fields": ["x y"]}, {"list": "a", "fields": []}, {"list": "a", "fields": ["x"] * 21}, {"list": "a"}, {}, "x"):
            mac = Mac()
            out = read(mac, data=bad)
            self.assertEqual((out["status"], out["text"]), ("failed", "not a usable data request"))
            self.assertFalse(any("make new tab" in x for x in mac.scripts))


class PageUnits(unittest.TestCase):
    def test_a_page_unit_needs_an_http_link_and_keeps_its_kind(self):
        got = work.clean_units([{"id": "p1", "kind": "page", "url": "https://a.com/j/1", "maxSeconds": 90}, {"id": "p2", "kind": "page", "url": "javascript:x"},
                                {"id": "p3", "kind": "page"}, {"id": "u1", "instruction": "read it"}])
        self.assertEqual([u["id"] for u in got], ["p1", "u1"])
        self.assertEqual(got[0]["kind"], "page")

    def test_data_is_kept_on_a_page_unit_and_checked_by_pageread(self):
        req = {"list": "props.pageProps.ssrHits", "fields": ["objectID"]}
        unit = work.clean_units([{"id": "b1", "kind": "page", "url": "https://hiringcafe.com/?x=1", "data": req, "maxSeconds": 90}])[0]
        self.assertEqual(unit["data"], req)
        self.assertEqual(work.clean_units([{"id": "b2", "kind": "page", "url": "https://hiringcafe.com/", "data": "x"}])[0]["data"], {})
        self.assertNotIn("data", work.clean_units([{"id": "b3", "kind": "page", "url": "https://hiringcafe.com/"}])[0])

    def test_links_and_gap_are_kept_only_when_valid(self):
        got = work.clean_units([{"id": "g1", "kind": "page", "url": "https://www.google.com/search?q=a", "links": True, "gap": [1, 5]},
                                {"id": "g2", "kind": "page", "url": "https://www.google.com/search?q=b", "links": "yes", "gap": [1, 50]}])
        self.assertEqual((got[0]["links"], got[0]["gap"]), (True, [1, 5]))
        self.assertNotIn("links", got[1])
        self.assertNotIn("gap", got[1])

    def test_a_page_result_keeps_far_more_text_than_a_model_result(self):
        with tempfile.TemporaryDirectory() as root:
            store = work.WorkStore("w1", root)
            units = work.clean_units([{"id": "p1", "kind": "page", "url": "https://a.com/j/1"}, {"id": "u1", "instruction": "read it"}])
            work.run_units(units, {"retries": 0}, store, lambda u: {"status": "done", "text": "x" * 20000}, lambda: False, lambda t: None)
            have = store.results()
            self.assertEqual(len(have["p1"]["text"]), 20000)
            self.assertEqual(len(have["u1"]["text"]), work.UNIT_TEXT)


if __name__ == "__main__":
    unittest.main()
