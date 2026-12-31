import base64
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import logship

KEY = "secret-key-123"
JPG = base64.b64encode(b"\xff\xd8fakejpeg\xff\xd9").decode()


def turn(n, cmd="«click!1,2»", jpg=JPG, sid="live1", **k):
    return {**dict(session_id=sid, kind="turn", turn=n, thought_full="t", command=cmd, attempts=1, rejected=[], timings={"p": n}, jpg=jpg), **k}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.old = {k: os.environ.get(k) for k in ("LIVE_LOG_URL", "LIVE_LOG_KEY", "LIVE_LOG_DIR")}
        os.environ.update(LIVE_LOG_URL="http://127.0.0.1:1", LIVE_LOG_KEY=KEY, LIVE_LOG_DIR=str(self.root))

    def tearDown(self):
        t = time.time()
        while not logship._q.empty() and time.time() - t < 10: time.sleep(.01)
        time.sleep(.1)
        for k, v in self.old.items(): os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def settle(self, n):                                                   # the writer thread has written n lines
        f = self.root / "live1" / "entries.jsonl"; t = time.time()
        while time.time() - t < 5:
            if f.exists() and len(f.read_text().splitlines()) >= n: return
            time.sleep(.01)
        self.fail("writer did not write")

    def spool(self, entries, sid="live1"):                                 # the spool as the writer leaves it, without the thread
        d = self.root / sid; (d / "screens").mkdir(parents=True, exist_ok=True)
        with open(d / "entries.jsonl", "a") as f:
            for e in entries:
                e = dict(e); e.pop("session_id", None); j = e.pop("jpg", None)
                if e.get("kind") == "turn":
                    e["screenshot"] = None
                    if j and not logship.is_noop(e["command"]): name = "turn-%06d.jpg" % e["turn"]; (d / "screens" / name).write_bytes(base64.b64decode(j)); e["screenshot"] = name
                f.write(json.dumps(e) + "\n")


class Sink:
    def __init__(self, ok=True): self.calls, self.ok = [], ok

    def __call__(self, sid, number, body):
        self.calls.append((sid, number, json.loads(body)))
        return self.ok if not callable(self.ok) else self.ok(number)


class Shipping(Base):
    def test_parts_numbered_from_one(self):
        sink = Sink(); sh = logship.Shipper(self.root, send=sink)
        for i in range(3): self.spool([turn(i)]); sh.pump(flush=True)
        self.assertEqual([c[1] for c in sink.calls], [1, 2, 3])
        self.assertEqual([c[2]["entries"][0]["turn"] for c in sink.calls], [0, 1, 2]); self.assertEqual(list(sink.calls[1][2]["screens"]), ["1"])

    def test_nothing_before_a_minute(self):
        sink = Sink(); sh = logship.Shipper(self.root, send=sink, every=60); self.spool([turn(1)])
        sh.pump(now=0); sh.pump(now=30); self.assertEqual(sink.calls, [])
        sh.pump(now=61); self.assertEqual(len(sink.calls), 1)

    def test_resend_same_number_no_duplicates(self):
        sink = Sink(ok=lambda n: len(sink.calls) > 2); sh = logship.Shipper(self.root, send=sink); self.spool([turn(1), turn(2)])
        sh.pump(flush=True); sh.pump(flush=True); sh.pump(flush=True)
        self.assertEqual([c[1] for c in sink.calls], [1, 1, 1]); self.assertEqual(sink.calls[0][2], sink.calls[2][2])
        self.spool([turn(3)]); sh.pump(flush=True); sh.pump(flush=True)
        self.assertEqual([c[1] for c in sink.calls][3:], [2])
        self.assertEqual(sorted(t["turn"] for c in sink.calls[2:] for t in c[2]["entries"]), [1, 2, 3])
        self.assertEqual(list((self.root / "live1").glob("part-*")), [])                  # deleted after the confirmation

    def test_kept_until_confirmed(self):
        sink = Sink(ok=False); sh = logship.Shipper(self.root, send=sink); self.spool([turn(1)]); sh.pump(flush=True)
        self.assertTrue((self.root / "live1" / "part-0001.json").exists())

    def test_restart_resumes_the_same_part(self):
        sh = logship.Shipper(self.root, send=Sink(ok=False)); self.spool([turn(1)]); sh.pump(flush=True)
        sink = Sink(); logship.Shipper(self.root, send=sink).pump(flush=True); self.assertEqual([c[1] for c in sink.calls], [1])

    def test_ten_mb_trigger(self):
        big = base64.b64encode(os.urandom(1_000_000)).decode(); sink = Sink(); sh = logship.Shipper(self.root, send=sink, every=1e9)
        self.spool([turn(i, jpg=big) for i in range(5)]); sh.pump(now=1); self.assertEqual(sink.calls, [])            # ~6.7 MB: not yet
        self.spool([turn(i, jpg=big) for i in range(5, 12)]); sh.pump(now=2)
        self.assertGreaterEqual(len(sink.calls), 1)
        for c in sink.calls: self.assertLessEqual(len(json.dumps(c[2])), 10 * 1024 * 1024 + 100)
        self.assertEqual([c[1] for c in sink.calls], list(range(1, len(sink.calls) + 1)))

    def test_session_end_is_final_and_cleans_up(self):
        sink = Sink(); sh = logship.Shipper(self.root, send=sink)
        self.spool([dict(kind="session", instruction="x"), turn(1), dict(kind="end", how="done", detail="")]); sh.pump(now=0)
        self.assertEqual(len(sink.calls), 1); self.assertTrue(sink.calls[0][2]["final"]); self.assertFalse((self.root / "live1").exists())

    def test_end_entry_carries_the_reason_and_the_server_log_slice(self):
        import types
        log = self.root / "server.log"; log.write_text("before the session\n")
        start = log.stat().st_size
        log.write_text(log.read_text() + "ready\n" + "x" * 900 + "\nlink dropped\n")
        text = logship.slice_of(log, start)
        self.assertNotIn("before the session", text); self.assertIn("link dropped", text)
        self.assertTrue(all(len(l) <= logship.SERVER_LOG_LINE for l in text.split("\n")))
        self.assertEqual(logship.slice_of(self.root / "none.log", 0), "")
        sent = []; real = logship.log_turn; logship.log_turn = sent.append
        try:
            s = types.SimpleNamespace(sid="live1", shipping=True, log=[])
            logship.end(s, "failed", reason="new_connection", server_log=text)
            s2 = types.SimpleNamespace(sid="live2", shipping=True, log=[])
            logship.end(s2, "stopped", reason="something odd")
        finally:
            logship.log_turn = real
        self.assertEqual((sent[0]["reason"], sent[0]["server_log"]), ("new_connection", text))
        self.assertEqual((sent[1]["reason"], sent[1]["server_log"]), ("unknown", ""))

    def test_final_flush_on_stop_not_final(self):
        import unittest.mock
        sink = Sink(); self.spool([turn(1), turn(2)]); (self.root / "STOP").write_text("1")
        with unittest.mock.patch.object(logship.Shipper, "_post", lambda self, sid, n, body: sink(sid, n, body)): logship.main(str(self.root))
        self.assertEqual(len(sink.calls), 1); self.assertEqual(len(sink.calls[0][2]["entries"]), 2); self.assertFalse(sink.calls[0][2]["final"])

    def test_flush_sends_everything_new(self):
        sink = Sink(); sh = logship.Shipper(self.root, send=sink, every=1e9); self.spool([turn(1)]); sh.pump(now=0); self.assertEqual(sink.calls, [])
        sh.pump(flush=True); self.assertEqual(len(sink.calls), 1); self.assertFalse(sink.calls[0][2]["final"])

    def test_backend_down_does_not_raise_and_keeps_data(self):
        sh = logship.Shipper(self.root, url="http://127.0.0.1:1", key=KEY); self.spool([turn(1)])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf): sh.pump(flush=True); sh.pump(flush=True, now=1e9)
        self.assertTrue((self.root / "live1" / "part-0001.json").exists()); self.assertGreaterEqual(sh.fails, 1)

    def test_no_secrets_in_output(self):
        sh = logship.Shipper(self.root, url="http://127.0.0.1:1", key=KEY); self.spool([turn(1)]); buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            sh.pump(flush=True); logship.log_turn(turn(2)); logship.log_turn(dict(session_id="bad id!", kind="turn"))
            self.settle(1)
        self.assertNotIn(KEY, buf.getvalue()); self.assertNotIn(KEY, repr(sh.__dict__.get("url")))
        for f in self.root.rglob("*"):
            if f.is_file(): self.assertNotIn(KEY.encode(), f.read_bytes())


class Writing(Base):
    def test_log_turn_writes_line_and_screenshot(self):
        logship.log_turn(dict(session_id="live1", kind="session", instruction="go")); logship.log_turn(turn(42)); self.settle(2)
        L = [json.loads(x) for x in (self.root / "live1" / "entries.jsonl").read_text().splitlines()]
        self.assertEqual(L[1]["screenshot"], "turn-000042.jpg"); self.assertNotIn("jpg", L[1]); self.assertNotIn("session_id", L[1])
        self.assertTrue((self.root / "live1" / "screens" / "turn-000042.jpg").exists())

    def test_one_time_code_turns_keep_only_number_and_time(self):
        class S: shipping = True; sid = "live1"; dumping = []
        s = S()
        for n, cmd in [(1, "«click!1,2»"), (2, '«note!"secret:start"»'), (3, "«type!\"123456\"»"), (4, '«note!"secret:end"»'), (5, "«click!3,4»")]:
            logship.turn(s, {"n": n, "text": cmd, "thought": "the code is 123456" if n in (2, 3, 4) else "ok", "jpg": JPG, "attempts": 2, "rejected": [{"text": "x"}], "p": n})
        self.settle(5)
        L = [json.loads(x) for x in (self.root / "live1" / "entries.jsonl").read_text().splitlines()]
        self.assertEqual([e.get("secret", False) for e in L], [False, True, True, True, False])
        for e in L[1:4]:
            self.assertEqual((e["command"], e["thought_full"], e["rejected"], e["screenshot"], e["timings"]), ("", "", [], None, {"p": e["turn"]}))
        self.assertEqual(sorted(x.name for x in (self.root / "live1" / "screens").iterdir()), ["turn-000001.jpg", "turn-000005.jpg"])
        self.assertNotIn("123456", (self.root / "live1" / "entries.jsonl").read_text())

    def test_noop_has_no_screenshot(self):
        logship.log_turn(turn(1, cmd="«noop!»")); logship.log_turn(turn(2, cmd="waiting\n«noop!»")); logship.log_turn(turn(3, cmd="«noop!»", jpg=None)); self.settle(3)
        L = [json.loads(x) for x in (self.root / "live1" / "entries.jsonl").read_text().splitlines()]
        self.assertEqual([e["screenshot"] for e in L], [None, None, None]); self.assertEqual(list((self.root / "live1" / "screens").iterdir()), [])

    def test_off_without_config(self):
        del os.environ["LIVE_LOG_KEY"]; logship.log_turn(turn(1)); time.sleep(.1); self.assertFalse((self.root / "live1").exists())
        self.assertIsNone(logship.start())

    def test_never_blocks(self):
        os.environ["LIVE_LOG_DIR"] = str(self.root / "file")                  # not writable as a folder: the writer fails, the caller must not notice
        (self.root / "file").write_text("x"); t = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()):
            for i in range(2000): logship.log_turn(turn(i))
            self.assertLess(time.perf_counter() - t, 1.0); time.sleep(.5)
        logship.log_turn(None)                                                  # garbage in: no exception

    def test_never_blocks_with_slow_disk(self):
        import unittest.mock
        with unittest.mock.patch("pathlib.Path.write_bytes", lambda *a, **k: time.sleep(.05)):
            t = time.perf_counter()
            for i in range(30): logship.log_turn(turn(i + 1000))
            self.assertLess(time.perf_counter() - t, .5)


class Reading(Base):
    def test_load_spool_and_s3_folder(self):
        self.spool([dict(kind="session", instruction="x"), turn(1), turn(2, cmd="«noop!»"), turn(3, rejected=[dict(attempt=1, text="hm", why="no command")], attempts=2), dict(kind="end", how="done", detail="")])
        L = logship.load(self.root / "live1"); self.assertEqual([e["n"] for e in L], [1, 2, 3])
        self.assertEqual(L[0]["jpg"], JPG); self.assertNotIn("jpg", L[1]); self.assertIsNone(L[1]["frame"]); self.assertEqual(L[2]["attempts"], 2); self.assertEqual(L[2]["rejected"][0]["why"], "no command")
        import gzip
        s3 = self.root / "s3"; (s3 / "log").mkdir(parents=True); (s3 / "screens").mkdir()
        (s3 / "log" / "0001.json.gz").write_bytes(gzip.compress(json.dumps({"entries": [json.loads(x) for x in (self.root / "live1" / "entries.jsonl").read_text().splitlines()]}).encode()))
        (s3 / "screens" / "turn-000001.jpg").write_bytes(base64.b64decode(JPG))
        self.assertEqual([e["n"] for e in logship.load(s3)], [1, 2, 3]); self.assertEqual(logship.load(s3)[0]["jpg"], JPG)

    def test_old_session_json_unchanged(self):
        f = self.root / "s.json"; f.write_text(json.dumps([{"text": "«a!»", "thought": "", "p": 1}])); self.assertEqual(logship.load(f), [{"text": "«a!»", "thought": "", "p": 1}])

    def test_viewer_renders(self):
        import subprocess
        self.spool([turn(1), turn(2, cmd="«noop!»")]); out = self.root / "v.html"
        r = subprocess.run([sys.executable, str(Path(logship.__file__).with_name("viewer.py")), str(self.root / "live1"), str(out)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr); h = out.read_text(); self.assertIn("2 turns, 1 with their screenshot", h); self.assertIn("noop!", h)


if __name__ == "__main__":
    unittest.main()
