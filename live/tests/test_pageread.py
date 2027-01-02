"""python3 live/tests/test_pageread.py   (a page read by its link with no model and no JavaScript: AppleScript and the clipboard are faked)"""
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

    def __init__(self, title="HCLTech job", loading=("false",), copy_ok=True, open_ok=True):
        self.scripts, self.title, self.loading, self.copy_ok, self.open_ok = [], title, list(loading), copy_ok, open_ok

    def __call__(self, script, timeout=30):
        self.scripts.append(script)
        if "make new tab" in script:
            return self.open_ok, "" if self.open_ok else "no browser"
        if "loading of active tab" in script:
            return True, self.loading.pop(0) if len(self.loading) > 1 else self.loading[0]
        if "title of active tab" in script:
            return True, self.title
        if "keystroke" in script:
            return self.copy_ok, ""
        return True, ""                                     # clear the clipboard, close the tab

    def ran_javascript(self):
        return any("javascript" in s.lower() for s in self.scripts)


def read(mac, url="https://hiringcafe.com/job/x", **kw):
    return pageread.read_page(url, osa=mac, sleep=lambda s: None, clip_read=kw.pop("clip_read", lambda: BODY), **kw)


def next_data(hits):
    return '<html><head><script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"ssrHits": hits}}}) + "</script></head><body>" + "x" * 300 + "</body></html>"


class PageRead(unittest.TestCase):
    def test_the_copied_text_is_returned_the_tab_is_closed_and_no_javascript_runs(self):
        mac = Mac()
        out = read(mac)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith("Senior Front End Developer"))
        self.assertIn("close active tab", mac.scripts[-1])
        self.assertTrue(any("keystroke" in s for s in mac.scripts))
        self.assertFalse(mac.ran_javascript())

    def test_the_clipboard_is_cleared_before_the_copy(self):
        mac = Mac()
        read(mac)
        at = [i for i, s in enumerate(mac.scripts) if "set the clipboard" in s]
        self.assertTrue(at and at[0] < [i for i, s in enumerate(mac.scripts) if "keystroke" in s][0])

    def test_a_copy_that_cannot_be_made_says_why(self):
        out = read(Mac(copy_ok=False))
        self.assertEqual(out["status"], "failed")
        self.assertIn("Accessibility", out["text"])

    def test_a_challenge_page_is_blocked_not_a_page(self):
        out = read(Mac(title="Just a moment..."), clip_read=lambda: "Just a moment... Enable JavaScript and cookies to continue")
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out.get("reason"), "blocked")

    def test_a_challenge_text_on_a_page_with_an_ordinary_title_is_blocked(self):
        out = read(Mac(), clip_read=lambda: "Verify you are human to continue")
        self.assertEqual(out.get("reason"), "blocked")

    def test_an_empty_shell_and_a_bad_link_fail_with_a_reason(self):
        self.assertIn("only", read(Mac(), clip_read=lambda: "Loading...")["text"])
        self.assertEqual(pageread.read_page("javascript:alert(1)", osa=Mac())["status"], "failed")
        self.assertEqual(pageread.read_page("file:///etc/passwd", osa=Mac())["status"], "failed")
        self.assertIn("Google Chrome", pageread.read_page("https://a.com/j", browser="Safari", osa=Mac())["text"])

    def test_the_browser_that_cannot_open_is_a_failure_and_still_never_raises(self):
        self.assertEqual(read(Mac(open_ok=False))["status"], "failed")

    def test_the_text_is_capped_and_the_url_is_quoted_in_the_script(self):
        mac = Mac()
        out = read(mac, url='https://a.com/j?q="x"', clip_read=lambda: "word " * 30000)
        self.assertEqual(len(out["text"]), pageread.PAGE_CHARS)
        self.assertIn('\\"x\\"', mac.scripts[0])


class LinksAndGap(unittest.TestCase):
    def test_links_come_from_the_source_in_a_view_source_tab_and_both_tabs_close(self):
        mac = Mac()
        html = "<html><body>" + '<a href="https://jobs.lever.co/acme/1">x</a>' * 20 + "</body></html>"
        out = read(mac, links=True, clip_read=lambda: html)
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith(pageread.SOURCE_MARK))
        self.assertTrue(any("view-source:https://hiringcafe.com/job/x" in s for s in mac.scripts))
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 2)
        self.assertFalse(mac.ran_javascript())

    def test_a_view_source_tab_that_did_not_open_is_not_closed_as_if_it_had(self):
        class Half(Mac):
            def __call__(self, script, timeout=30):
                if "view-source" in script:
                    self.scripts.append(script)
                    return False, "no"
                return super().__call__(script, timeout)
        mac = Half()
        read(mac, links=True, clip_read=lambda: "<html>" + "a" * 300)
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 1)

    def test_a_link_page_may_be_far_longer_than_a_job_page(self):
        out = read(Mac(), links=True, clip_read=lambda: "w " * 300000)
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
    HITS = [{"objectID": "a1", "job_information": {"title": "Backend Engineer"}, "v5_processed_job_data": {"company_name": "Acme"}, "viewedByUsers": ["u9"]},
            {"objectID": "a2", "job_information": {"title": "Front End Developer"}}]

    def test_rows_come_back_from_the_source_and_nothing_else_leaves(self):
        mac = Mac()
        out = read(mac, data=self.REQ, clip_read=lambda: next_data(self.HITS))
        self.assertEqual(out["status"], "done")
        self.assertTrue(out["text"].startswith(pageread.DATA_MARK))
        self.assertEqual(json.loads(out["text"][len(pageread.DATA_MARK):]), {"rows": [["a1", "Backend Engineer", "Acme"], ["a2", "Front End Developer", None]]})
        self.assertNotIn("u9", out["text"])
        self.assertTrue(any("view-source:" in s for s in mac.scripts))
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 2)
        self.assertFalse(mac.ran_javascript())

    def test_no_script_no_list_and_a_broken_script_fail_with_the_reason(self):
        broken = '<script id="__NEXT_DATA__" type="application/json">{not json</script>'
        for page, why in (("<html>" + "x" * 300 + "</html>", "no __NEXT_DATA__"), (broken, "not JSON"),
                          ('<script id="__NEXT_DATA__">{"props": {}}</script>', "no list at props.pageProps.ssrHits")):
            out = read(Mac(), data=self.REQ, clip_read=lambda page=page: page)
            self.assertEqual(out["status"], "failed"); self.assertIn(why, out["text"])

    def test_a_big_page_still_reaching_the_clipboard_is_read_once_more(self):
        answers = iter(["<html>" + "x" * 300 + "</html>", next_data(self.HITS)])
        out = read(Mac(), data=self.REQ, clip_read=lambda: next(answers))
        self.assertEqual(out["status"], "done")

    def test_nothing_copied_says_so(self):
        out = read(Mac(copy_ok=False), data=self.REQ)
        self.assertEqual(out["status"], "failed"); self.assertIn("Accessibility", out["text"])

    def test_an_answer_over_the_limit_fails_and_is_never_cut(self):
        hits = [{"objectID": "x" * 100} for _ in range(700)]
        out = read(Mac(), data=self.REQ, clip_read=lambda: next_data(hits))
        self.assertEqual(out["status"], "failed"); self.assertIn("over the limit", out["text"])

    def test_a_challenge_page_is_blocked(self):
        out = read(Mac(title="Just a moment..."), data=self.REQ)
        self.assertEqual((out["status"], out.get("reason")), ("failed", "blocked"))
        out = read(Mac(), data=self.REQ, clip_read=lambda: "Verify you are human")
        self.assertEqual((out["status"], out.get("reason")), ("failed", "blocked"))

    def test_names_that_are_not_safe_are_refused_before_a_tab_is_opened(self):
        for bad in ({"list": "a'b", "fields": ["x"]}, {"list": "a", "fields": ["x y"]}, {"list": "a", "fields": []}, {"list": "a", "fields": ["x"] * 21}, {"list": "a"}, {}, "x"):
            mac = Mac()
            out = read(mac, data=bad)
            self.assertEqual((out["status"], out["text"]), ("failed", "not a usable data request"))
            self.assertFalse(any("make new tab" in x for x in mac.scripts))


MARK = 'window.mosaic.providerData["mosaic-provider-jobcards"]='


def indeed_source(results, wrapper=("metaData", "mosaicProviderJobCardsModel", "results")):
    """A page source shaped like Indeed's: other providers are assigned before the job cards, a list without the key comes first."""
    doc = {"banners": [{"id": 1}, {"id": 2}], wrapper[0]: {}}
    cur = doc[wrapper[0]]
    for name in wrapper[1:-1]:
        cur = cur.setdefault(name, {})
    cur[wrapper[-1]] = results
    return ('<script>window.mosaic.providerData["mosaic-provider-reportcontent"]={"jobCountry":""};\n' + MARK + json.dumps(doc) + ";</script>" + "x" * 300)


class MarkerRead(unittest.TestCase):
    REQ = {"marker": MARK, "key": "jobkey", "fields": ["jobkey", "title", "company", "formattedLocation", "createDate", "extractedSalary.min"]}
    JOBS = [{"jobkey": "4bc80fa4b1704634", "title": "Forward Deployed Engineer", "company": "AWS", "formattedLocation": "East Palo Alto, CA", "createDate": 1798789960857, "extractedSalary": {"min": 143700, "max": 223600},
             "link": "/rc/clk?jk=4bc80fa4b1704634&bb=long"}, {"jobkey": "6cdb3595d388c6da", "title": "Software Engineer Level 5", "company": "Base-2"}]

    def test_the_jobs_are_found_by_their_key_wherever_the_list_sits_and_the_id_is_exact(self):
        for wrapper in (("metaData", "mosaicProviderJobCardsModel", "results"), ("data", "jobs")):
            out = read(Mac(), data=self.REQ, clip_read=lambda w=wrapper: indeed_source(self.JOBS, w))
            self.assertEqual(out["status"], "done")
            rows = json.loads(out["text"][len(pageread.DATA_MARK):])["rows"]
            self.assertEqual([r[0] for r in rows], ["4bc80fa4b1704634", "6cdb3595d388c6da"])            # the full ids, as the page holds them
            self.assertEqual(rows[0][5], 143700); self.assertIsNone(rows[1][5])
            self.assertNotIn("/rc/clk", out["text"])                                                    # only the named fields leave the Mac

    def test_a_page_without_the_marker_or_with_bad_json_or_no_job_list_fails_with_the_reason(self):
        for page, why in (("<html>" + "x" * 300 + "</html>", "no data marker"), (MARK + "{not json" + "x" * 300, "not JSON"),
                          (MARK + json.dumps({"a": [{"id": 1}], "b": []}) + "x" * 300, "no list of objects with jobkey")):
            out = read(Mac(), data=self.REQ, clip_read=lambda page=page: page)
            self.assertEqual(out["status"], "failed"); self.assertIn(why, out["text"])

    def test_a_marker_that_is_not_safe_or_a_request_with_no_list_and_no_key_is_refused(self):
        base = {"fields": ["jobkey"], "key": "jobkey"}
        for bad in ({**base, "marker": ""}, {**base, "marker": "x" * 121}, {**base, "marker": "a\nb"}, {**base, "marker": 5}, {**base, "key": "a b"}, {"fields": ["jobkey"]}, {"fields": ["jobkey"], "marker": MARK}):
            mac = Mac()
            self.assertEqual(read(mac, data=bad)["text"], "not a usable data request")
            self.assertFalse(any("make new tab" in x for x in mac.scripts))
        self.assertIsNotNone(pageread.data_request({"fields": ["a"], "list": "x.y", "marker": MARK}))        # a path and a marker may go together


class EmployerLink(unittest.TestCase):
    """The employer's own address of a job found on a board. The shapes are the real ones: a HiringCafe job page (captured Sept 2026) holds it at props.pageProps.job.apply_url, an Indeed row only has an applystart address that redirects."""
    CAFE = {"path": "props.pageProps.job.apply_url"}
    START = "https://www.indeed.com/applystart?jk=dac0cd741dbb51bc"
    INDEED = {"url": START, "leave": ["indeed.com"]}
    EMPLOYER = "https://secure2.entertimeonline.com/ta/7612.careers?ShowJob=872606803"

    @staticmethod
    def job_page(apply_url):
        job = {"id": "saashr___7612___872606803", "board_token": "7612", "source": "saashr", "apply_url": apply_url, "job_information": {"title": "Engineer"}}
        return '<html><head><script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"job": job}}}) + "</script></head><body>" + "x" * 300 + "</body></html>"

    def cafe(self, source, **kw):
        clips, mac = [BODY] + ([source] if isinstance(source, str) else list(source)), Mac()
        return read(mac, link=self.CAFE, clip_read=lambda: clips.pop(0) if len(clips) > 1 else clips[0], **kw), mac

    def indeed(self, stops):
        """`stops` = the addresses the tab shows, one a second (the last one stays)."""
        class Moving(Mac):
            def __call__(self, script, timeout=30):
                if "return URL of active tab" in script:
                    self.scripts.append(script)
                    return True, stops.pop(0) if len(stops) > 1 else stops[0]
                return super().__call__(script, timeout)
        mac, now = Moving(), [0.0]
        def sleep(s): now[0] += s
        return pageread.read_page("https://www.indeed.com/viewjob?jk=dac0cd741dbb51bc", osa=mac, sleep=sleep, clock=lambda: now[0], clip_read=lambda: BODY, link=self.INDEED), mac

    def test_hiringcafe_the_address_comes_from_the_job_pages_own_data(self):
        out, mac = self.cafe(self.job_page(self.EMPLOYER))
        self.assertEqual((out["status"], out["link"]), ("done", self.EMPLOYER))
        self.assertTrue(out["text"].startswith("Senior Front End Developer"))       # the text is still the page's, not its source
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 2)
        self.assertFalse(mac.ran_javascript())

    def test_hiringcafe_a_late_copy_is_read_once_more(self):
        out, _ = self.cafe(["<html>still copying", self.job_page(self.EMPLOYER)])
        self.assertEqual(out["link"], self.EMPLOYER)

    def test_a_page_without_its_link_is_still_a_page_and_says_why(self):
        for source, why in ((self.job_page("/applyclick/abc"), "no web address"), (self.job_page(None), "nothing at props"), ("<html>" + "x" * 300, "no __NEXT_DATA__"),
                            ('<script id="__NEXT_DATA__">{bad</script>', "not JSON")):
            out, _ = self.cafe(source)
            self.assertEqual(out["status"], "done"); self.assertNotIn("link", out); self.assertIn(why, out["linkError"])

    def test_indeed_the_address_is_where_the_redirect_ends_not_a_tracker_on_the_way(self):
        out, mac = self.indeed([self.START, "https://click.tracker.example.com/r?x=1", "https://acme.wd5.myworkdayjobs.com/job/1", "https://acme.wd5.myworkdayjobs.com/job/1"])
        self.assertEqual(out["link"], "https://acme.wd5.myworkdayjobs.com/job/1")
        self.assertTrue(any(self.START in s for s in mac.scripts))
        self.assertEqual(sum("close active tab" in s for s in mac.scripts), 2)
        self.assertEqual(sum("keystroke" in s for s in mac.scripts), 1)              # only the copy of the job page: nothing is typed or clicked on the employer's page

    def test_indeed_a_link_that_stays_on_the_board_gives_none_in_the_time_allowed(self):
        for stay in (self.START, "https://smartapply.indeed.com/beta/indeedapply/form", "https://secure.indeed.com/auth"):
            out, mac = self.indeed([stay])
            self.assertEqual(out["status"], "done"); self.assertNotIn("link", out); self.assertIn("did not lead to another site", out["linkError"])
            self.assertLessEqual(sum("return URL" in s for s in mac.scripts), pageread.LINK_SECONDS + 1)
        out, _ = self.indeed([""])
        self.assertIn("could not be read", out["linkError"])

    def test_a_host_that_only_looks_like_the_board_is_another_site(self):
        self.assertFalse(pageread._on_host("https://notindeed.com/x", ["indeed.com"]))
        self.assertTrue(pageread._on_host("https://uk.indeed.com/x", ["indeed.com"]))

    def test_a_blocked_page_never_goes_on_to_the_link_and_a_bad_request_opens_nothing(self):
        mac = Mac(title="Just a moment...")
        out = read(mac, link=self.INDEED, clip_read=lambda: "Just a moment...")
        self.assertEqual(out.get("reason"), "blocked"); self.assertFalse(any("applystart" in s for s in mac.scripts))
        for bad in ({}, {"path": "a b"}, {"url": "javascript:x", "leave": ["indeed.com"]}, {"url": self.START}, {"url": self.START, "leave": []}, {"url": self.START, "leave": ["x y"]}):
            mac = Mac()
            self.assertEqual(read(mac, link=bad)["linkError"], "not a usable link request")
            self.assertEqual(sum("make new tab" in s for s in mac.scripts), 1)

    def test_a_page_read_with_no_link_request_is_as_before(self):
        self.assertEqual(set(read(Mac())), {"status", "text"})

    def test_the_link_travels_from_the_unit_to_the_upload(self):
        units = work.clean_units([{"id": "job-1", "kind": "page", "url": "https://hiringcafe.com/job/x", "link": self.CAFE}, {"id": "job-2", "kind": "page", "url": "https://a.com/2", "link": "x"}, {"id": "job-3", "kind": "page", "url": "https://a.com/3"}])
        self.assertEqual((units[0]["link"], units[1]["link"]), (self.CAFE, {})); self.assertNotIn("link", units[2])
        replies = {"job-1": {"status": "done", "text": "t", "link": self.EMPLOYER}, "job-2": {"status": "done", "text": "t", "linkError": "y" * 300}, "job-3": {"status": "done", "text": "t"}}
        with tempfile.TemporaryDirectory() as root:
            store = work.WorkStore("w2", root)
            work.run_units(units, {"retries": 0}, store, lambda u: replies[u["id"]], lambda: False, lambda t: None)
            sent = {r["id"]: r for r in work.upload_body("w2", units, store, "finished")["results"]}
        self.assertEqual(sent["job-1"]["link"], self.EMPLOYER)
        self.assertEqual(len(sent["job-2"]["linkError"]), 120)
        self.assertFalse({"link", "linkError"} & set(sent["job-3"]))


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
