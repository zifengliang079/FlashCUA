"""python3 -m unittest live/tests/test_page_route.py   (AH-601: a `page` unit of a work step goes to pageread and never to Live; run 135: the branch sat in the wrong function and a model read the job pages)"""
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agentd  # noqa: E402
import work  # noqa: E402

_Real = work.WorkStore
UNITS = [{"id": "job-55", "url": "https://hiringcafe.com/job/a", "kind": "page", "maxSeconds": 90},
         {"id": "job-56", "url": "https://hiringcafe.com/job/b", "kind": "page", "maxSeconds": 90}]


class PageRoute(unittest.TestCase):
    def test_page_units_never_reach_live(self):
        tmp, live_calls, posted, finished = tempfile.mkdtemp(), [], [], []
        me = SimpleNamespace(stopped=False, api=SimpleNamespace(name="mini"), show=lambda step: step, stop_fields=lambda: {},
                             post=lambda path, body, retries=1: posted.append((path, body)) or {"ok": True},
                             finish=lambda step, result, *a: finished.append(result),
                             run_live=lambda step: live_calls.append(step) or ({"status": "done", "text": "Screen shows ..."}, lambda t: t))
        read = mock.Mock(side_effect=lambda url, **kw: {"status": "done", "text": f"PAGE {url}"})
        step = {"id": 160, "runId": 135, "kind": "work", "relay": "r", "key": "k", "work": {"workId": "135-pages", "units": UNITS, "rules": {}}}
        with mock.patch.object(agentd.pageread, "read_page", read), mock.patch.object(work, "WorkStore", lambda wid: _Real(wid, root=tmp)):
            agentd.Agent.run_work(me, step)
        self.assertEqual(live_calls, [], "a page unit was given to the model")
        self.assertEqual([c.args[0] for c in read.call_args_list], ["https://hiringcafe.com/job/a", "https://hiringcafe.com/job/b"])
        uploaded = [b for p, b in posted if p.endswith("/work")][0]
        self.assertEqual([r["text"] for r in uploaded["results"]], ["PAGE https://hiringcafe.com/job/a", "PAGE https://hiringcafe.com/job/b"])

    def test_a_data_unit_reaches_pageread_with_its_data(self):
        req = {"list": "props.pageProps.ssrHits", "fields": ["objectID"]}
        tmp, live_calls, posted = tempfile.mkdtemp(), [], []
        me = SimpleNamespace(stopped=False, api=SimpleNamespace(name="mini"), show=lambda step: step, stop_fields=lambda: {},
                             post=lambda path, body, retries=1: posted.append((path, body)) or {"ok": True}, finish=lambda step, result, *a: None,
                             run_live=lambda step: live_calls.append(step) or ({"status": "done", "text": "x"}, lambda t: t))
        read = mock.Mock(return_value={"status": "done", "text": "---DATA---{\"rows\":[[\"a1\"]]}"})
        step = {"id": 161, "runId": 140, "kind": "work", "relay": "r", "key": "k", "work": {"workId": "140-jobs", "units": [{"id": "board-7", "kind": "page", "url": "https://hiringcafe.com/?searchState=x", "data": req, "maxSeconds": 90}], "rules": {}}}
        with mock.patch.object(agentd.pageread, "read_page", read), mock.patch.object(work, "WorkStore", lambda wid: _Real(wid, root=tmp)):
            agentd.Agent.run_work(me, step)
        self.assertEqual(live_calls, [])
        self.assertEqual(read.call_args.kwargs["data"], req)
        self.assertEqual([r["text"] for r in [b for p, b in posted if p.endswith("/work")][0]["results"]], ['---DATA---{"rows":[["a1"]]}'])

    def test_a_link_request_reaches_pageread_and_the_link_is_uploaded(self):
        req = {"url": "https://www.indeed.com/applystart?jk=dac0cd741dbb51bc", "leave": ["indeed.com"]}
        posted = []
        me = SimpleNamespace(stopped=False, api=SimpleNamespace(name="mini"), show=lambda step: step, stop_fields=lambda: {},
                             post=lambda path, body, retries=1: posted.append((path, body)) or {"ok": True}, finish=lambda step, result, *a: None, run_live=None)
        read = mock.Mock(return_value={"status": "done", "text": "PAGE", "link": "https://acme.com/jobs/1"})
        step = {"id": 162, "runId": 150, "kind": "work", "relay": "r", "key": "k", "work": {"workId": "150-pages", "units": [{"id": "job-9", "kind": "page", "url": "https://www.indeed.com/viewjob?jk=dac0cd741dbb51bc", "link": req}], "rules": {"uploadEvery": 3}}}
        tmp = tempfile.mkdtemp()
        with mock.patch.object(agentd.pageread, "read_page", read), mock.patch.object(work, "WorkStore", lambda wid: _Real(wid, root=tmp)):
            agentd.Agent.run_work(me, step)
        self.assertEqual(read.call_args.kwargs["link"], req)
        self.assertEqual([r["link"] for p, b in posted if p.endswith("/work") for r in b["results"]], ["https://acme.com/jobs/1"])

    def test_agentd_compiles_without_warnings(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(Path(agentd.__file__).read_text(encoding="utf-8"), "agentd.py", "exec")          # ("return in a finally block" was the sign of the misplaced branch)


if __name__ == "__main__":
    unittest.main()
