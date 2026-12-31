"""Session logs out of the model server.  log_turn(entry) is what the turn loop calls; python logship.py is the shipper, its own process.
log_turn only puts the entry on a queue; a writer thread appends it as one JSON line to <spool>/<session id>/entries.jsonl (screenshots beside it, none for noop! turns).
The shipper reads the spool every second and sends the new entries as numbered parts (POST <LIVE_LOG_URL>/api/live/sessions/<id>/log-parts/<n>, bearer LIVE_LOG_KEY):
every 60 s, at 10 MB, when a session has ended, and when <spool>/STOP appears. A part is a file (part-0003.json) until the backend confirms it, so a retry sends the same number and bytes.
Without LIVE_LOG_URL and LIVE_LOG_KEY nothing is logged.  The key is never printed.   python logship.py [spool dir]"""
import base64
import gzip
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import urllib.request
from pathlib import Path

import secretspan

PART_BYTES, EVERY = 10 * 1024 * 1024, 60.0
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
enabled = lambda: bool(os.environ.get("LIVE_LOG_URL") and os.environ.get("LIVE_LOG_KEY"))
spool = lambda: Path(os.environ.get("LIVE_LOG_DIR") or "/tmp/livelog")
is_noop = lambda text: str(text or "").partition("«")[2].strip() == "noop!»"          # plain noop!: no screenshot kept


# ---- in the model process: never blocks, never raises
_q, _lock, _thread = queue.SimpleQueue(), threading.Lock(), None


def log_turn(entry):
    """entry: a contract entry plus "session_id" (and "jpg": base64 JPEG for a turn). Returns at once."""
    global _thread
    try:
        if not enabled() or not ID.fullmatch(str(entry.get("session_id", ""))): return
        with _lock:
            if _thread is None or not _thread.is_alive(): _thread = threading.Thread(target=_write, daemon=True, name="logship"); _thread.start()
        _q.put(dict(entry))
    except Exception: pass


def _write():
    while True:
        e = _q.get()
        try:
            sid, jpg = e.pop("session_id"), e.pop("jpg", None); d = spool() / sid; (d / "screens").mkdir(parents=True, exist_ok=True)
            if e.get("kind") == "turn":
                e["screenshot"] = None
                if jpg and not is_noop(e.get("command")):
                    name = "turn-%06d.jpg" % int(e["turn"]); tmp = d / "screens" / (name + ".tmp"); tmp.write_bytes(base64.b64decode(jpg)); tmp.replace(d / "screens" / name); e["screenshot"] = name
            with open(d / "entries.jsonl", "a") as f: f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except Exception as x: print(f"logship: could not write an entry ({type(x).__name__})", flush=True)


def begin(s):
    """Session start: the session entry. Logging is for sessions that got a session_id from the app."""
    s.shipping = enabled() and bool(getattr(s, "sid", None))
    if not s.shipping: return
    code = Path(__file__).with_name("session.py"); import hashlib
    settings = {k: v for k, v in s.o.items() if isinstance(v, (str, int, float, bool, list, type(None))) and k != "session_id"}
    log_turn(dict(session_id=s.sid, kind="session", instruction=str(s.o.get("instruction", "")), model=str(s.o.get("model") or os.environ.get("LIVE_MODEL", "")), prompt_version=str(s.o.get("prompt_version", "")),
                  code_version=hashlib.sha1(code.read_bytes()).hexdigest()[:10] if code.exists() else "", settings=settings))


TIMES = ("start", "p", "first", "end", "got", "t_cap", "cached", "cut", "est", "tokens", "prompt", "redo", "rtt", "frame", "say", "stamp")


def turn(s, rec):
    """Turn end. The screenshot is made by a thread after the turn (the dump): the entry waits for it, without blocking the loop."""
    if not getattr(s, "shipping", False): return
    if not hasattr(s, "span"): s.span = secretspan.Span()
    if s.span.feed(rec.get("text")):                                  # a one-time code is in play: the turn number and the times only, no screenshot, reasoning or command
        log_turn(dict(session_id=s.sid, kind="turn", turn=rec.get("n"), secret=True, thought_full="", command="", attempts=1, rejected=[], timings={k: rec[k] for k in TIMES if k in rec}))
        return
    def emit(_=None):
        log_turn(dict(session_id=s.sid, kind="turn", turn=rec.get("n"), thought_full=rec.get("thought", ""), command=rec.get("text", ""), attempts=rec.get("attempts", 1), rejected=rec.get("rejected", []),
                      timings={k: rec[k] for k in TIMES if k in rec}, jpg=rec.get("jpg")))
    pending = [f for f in s.dumping if not f.done()]
    if "jpg" not in rec and pending: pending[-1].add_done_callback(emit)
    else: emit()


END_REASONS = ("link_closed", "new_connection", "error", "shutdown", "idle")
SERVER_LOG_CHARS, SERVER_LOG_LINE = 20_000, 400                  # AH-601: the server's own lines written during one session, last part only


def slice_of(path, start):
    """The text written to the server log since byte `start`, lines cut at SERVER_LOG_LINE and the last SERVER_LOG_CHARS kept; "" when it cannot be read."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, int(start))); data = f.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""
    return "\n".join(l[:SERVER_LOG_LINE] for l in data.splitlines())[-SERVER_LOG_CHARS:]


def end(s, how=None, detail="", reason=None, server_log=""):
    """Session end (after the dumps are done): how it ended, from the last command unless said. reason: why the server closed it (END_REASONS, else "unknown")."""
    if not getattr(s, "shipping", False): return
    last = next((x.get("text", "") for x in reversed(s.log) if "text" in x and "thought" in x), "")
    if not how: how = "done" if re.search(r"(^|[>«])done!", last) else "failed" if re.search(r"(^|[>«])fail!", last) else "needs_human" if "needs human" in last.lower() else "stopped"
    log_turn(dict(session_id=s.sid, kind="end", how=how, detail=detail or last[:300], reason=reason if reason in END_REASONS else "unknown", server_log=server_log or "")); s.shipping = False


# ---- the shipper
class Shipper:
    def __init__(self, root=None, url=None, key=None, send=None, every=EVERY, cap=PART_BYTES):
        self.root, self.every, self.cap = Path(root or spool()), every, cap
        self.url, self.key = url or os.environ.get("LIVE_LOG_URL", ""), key or os.environ.get("LIVE_LOG_KEY", ""); self.send = send or self._post
        self.seen, self.last, self.wait, self.fails = {}, {}, 0.0, 0

    def _post(self, sid, number, body):
        """True only when the backend confirmed the part."""
        r = urllib.request.Request(f"{self.url.rstrip('/')}/api/live/sessions/{sid}/log-parts/{number}", body, {"Content-Type": "application/json", "Authorization": "Bearer " + self.key}, method="POST")
        try:
            with urllib.request.urlopen(r, timeout=60) as x: ok = x.status == 200 and bool(json.loads(x.read() or b"{}").get("stored"))
        except urllib.error.HTTPError as e: print(f"logship: {sid} part {number}: HTTP {e.code}", flush=True); return False
        except Exception as e: print(f"logship: {sid} part {number}: {type(e).__name__}", flush=True); return False
        return ok

    def pump(self, flush=False, now=None):
        """One pass over all sessions in the spool; flush: send whatever is new. Never raises."""
        now = time.monotonic() if now is None else now
        if now < self.wait and not flush: return
        try: dirs = sorted(d for d in self.root.iterdir() if d.is_dir() and ID.fullmatch(d.name)) if self.root.exists() else []
        except OSError: return
        bad = False
        for d in dirs:
            try: bad |= not self._session(d, flush, now)
            except Exception as e: print(f"logship: {d.name}: {type(e).__name__}", flush=True); bad = True
        self.fails = self.fails + 1 if bad else 0; self.wait = now + min(2 ** self.fails, 30) if bad else 0.0

    def _session(self, d, flush, now):
        self.seen.setdefault(d, now); st = d / "state.json"; s = json.loads(st.read_text()) if st.exists() else {"next": 1, "offset": 0}
        while True:
            parts = sorted(d.glob("part-*.json"))
            if parts:
                p = parts[0]; body = json.loads(p.read_bytes())
                if not self.send(d.name, int(p.stem[5:]), p.read_bytes()): return False
                p.unlink(); self.last[d] = now
                if body.get("final"): shutil.rmtree(d, ignore_errors=True); self.seen.pop(d, None); return True
                continue
            part = self._build(d, s, flush or now - self.last.get(d, self.seen[d]) >= self.every)
            if not part: return True
            number = s["next"]; tmp = d / "part.tmp"; tmp.write_bytes(part[0]); tmp.replace(d / f"part-{number:04d}.json")
            s = {"next": number + 1, "offset": part[1]}; st.with_suffix(".tmp").write_text(json.dumps(s)); st.with_suffix(".tmp").replace(st)
            for n in part[2]: (d / "screens" / n).unlink(missing_ok=True)                   # (their bytes are in the part file now)

    def _build(self, d, s, due):
        """The next part from entries.jsonl after the offset: (body bytes, new offset, screenshot names) or None when nothing is to be sent yet."""
        f = d / "entries.jsonl"
        if not f.exists(): return None
        with open(f, "rb") as h: h.seek(s["offset"]); data = h.read()
        data = data[: data.rfind(b"\n") + 1]; entries, screens, size, used, final, full = [], {}, 0, 0, False, False
        for line in data.splitlines(True):
            try: e = json.loads(line)
            except ValueError: used += len(line); continue
            name = e.get("screenshot"); img = (d / "screens" / name) if name else None
            b64 = base64.b64encode(img.read_bytes()).decode() if img and img.exists() else None
            n = len(line) + (len(b64) + 16 if b64 else 0)
            if entries and size + n > self.cap: full = True; break
            entries.append(e); used += len(line); size += n
            if b64: screens[str(e["turn"])] = b64
            if e.get("kind") == "end": final = True; break
            if size >= self.cap: full = True; break
        if not entries or not (due or full or final): return None
        return json.dumps(dict(entries=entries, screens=screens, final=final), ensure_ascii=False).encode(), s["offset"] + used, [e["screenshot"] for e in entries if e.get("screenshot")]


def start():
    """Starts the shipper process if logging is on; returns it (or None)."""
    if not enabled(): return None
    import subprocess
    (spool() / "STOP").unlink(missing_ok=True); spool().mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(spool())], env=os.environ.copy())


def stop(p, wait=45):
    """The final flush before the machine stops: the shipper sends everything and exits."""
    if p is None: return
    try: (spool() / "STOP").write_text("1"); p.wait(timeout=wait)
    except Exception: p.kill()


def main(root):
    sh = Shipper(root); stop_file = Path(root) / "STOP"
    while not stop_file.exists(): sh.pump(); time.sleep(1)
    t = time.monotonic()
    while time.monotonic() - t < 40:                                                 # the final flush; a backend that is down gets 40 s
        sh.pump(True, time.monotonic() + 1e9)
        if sh.fails == 0: break
        time.sleep(2)
    print("logship: stopped", flush=True)


# ---- reading a session back (viewer.py, replay.py)
def _entries(path):
    """The entries and screenshots of a session as the backend keeps them (a folder with log/NNNN.json.gz and screens/), as the spool has them, or as one JSON/JSONL file."""
    p, E, S = Path(path), [], {}
    if p.is_dir():
        sd = p / "screens"
        for f in sorted((p / "log").glob("*.json*")) if (p / "log").is_dir() else []:
            b = json.loads((gzip.decompress(f.read_bytes()) if f.suffix == ".gz" else f.read_bytes()).decode()); E += b["entries"] if isinstance(b, dict) else b
            if isinstance(b, dict): S.update({int(k): v for k, v in b.get("screens", {}).items()})
        if (p / "entries.jsonl").exists(): E += [json.loads(x) for x in (p / "entries.jsonl").read_text().splitlines() if x.strip()]
        if sd.is_dir(): S.update({int(f.stem[5:]): base64.b64encode(f.read_bytes()).decode() for f in sd.glob("turn-*.jpg") if int(f.stem[5:]) not in S})
    else:
        t = p.read_text(); E = [json.loads(x) for x in t.splitlines() if x.strip()] if p.suffix == ".jsonl" else json.loads(t)
        if isinstance(E, dict): S = {int(k): v for k, v in E.get("screens", {}).items()}; E = E["entries"]
    return E, S


def load(path):
    """A session for viewer.py / replay.py: a recorded session list as it is, or one made from log entries (turns without screenshot have frame None)."""
    p = Path(path)
    if not p.is_dir() and p.suffix != ".jsonl":
        d = json.loads(p.read_text())
        if not (isinstance(d, dict) and "entries" in d or isinstance(d, list) and d and isinstance(d[0], dict) and d[0].get("kind") in ("session", "turn", "end")): return d
    E, S = _entries(p); L, seen = [], set()
    for e in E:
        if not isinstance(e, dict) or e.get("kind") != "turn" or e.get("turn") in seen: continue
        seen.add(e["turn"]); tm = dict(e.get("timings") or {}); t = e["turn"]; pp = tm.get("p", tm.get("start", t))
        jpg = S.get(t) if e.get("screenshot") else None
        L.append(dict(tm, n=t, text=e.get("command", ""), thought=e.get("thought_full", ""), p=pp, first=tm.get("first", pp), end=tm.get("end", pp), frame=tm.get("frame", t) if jpg else None,
                      attempts=e.get("attempts", 1), rejected=e.get("rejected") or [], **({"jpg": jpg} if jpg else {})))
    L.sort(key=lambda r: r["n"]); return L


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else str(spool()))
