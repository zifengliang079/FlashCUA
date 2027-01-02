#!/usr/bin/env python3
"""The Mac side of the live operator: claims steps from the ElasticDash backend and runs each one with `Live run`.

    python3 live/agentd.py          (setup: live/README.md, "Run tasks from Slack")

This machine only connects out, to one HTTPS address, with one key. It holds no Slack, Anthropic or Modal credential: the backend decides what
to run and hands over the relay and key of the running server with each step.

  heartbeat (every 15 s; the answer says whether the run was stopped) | claim (waits up to 20 s for a step) -> Live run -> events -> complete

Settings come from the environment or the repository's .env: LIVE_AGENT_URL (https://<backend>/api/live), LIVE_AGENT_KEY.
Optional: LIVE_AGENT_NAME (default: this machine's name), LIVE_BIN, LIVE_SIZE (1280x736), LIVE_ENDPOINT_SYNC=0 (do not touch ~/live/endpoint.json),
LIVE_BROWSER (the browser opened fresh when the model starts, default Google Chrome), LIVE_APPLY_BROWSER (the browser that fills application forms, default Safari, "off" = use LIVE_BROWSER; the desk reset never quits or minimizes it), LIVE_CLEAR_DESK=0 (do not clear the screen around a session),
LIVE_LAUNCH=direct (run the binary as a child of this script; by default it is started through Live.app so the permissions granted to Live.app apply),
LIVE_HUMAN_GUIDE=0 (do not add the "when to ask a person" words to the instruction of a step).
LIVE_DEVICE_NOTE=0 (do not tell the model it is on a Mac: cmd, not ctrl, and that the browser is open).
Reports the backend cannot take (turns, screenshots, a step's result) are kept in ~/live/outbox and sent again when it answers; the agent only pulls, it opens no port.
LIVE_CANDIDATE_FULL=1 (give the model the candidate's whole profile, resume text and cover letters; by default it gets a short cheat sheet and the resume file to upload).

The agent also keeps ~/live/endpoint.json, which the Live panel reads, in step with the server: the address while it is ready, no file otherwise.
"""
import collections
import datetime
import json
import os
import base64
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import replycheck                                           # AH-604: the answer format, added to every step's instruction
import secretspan                                            # AH-604: turns that hold a one-time code are reported by number and time only
import work                                                  # AH-601: a step of many small browser units, run here and uploaded once
import pageread                                              # AH-601: a page read by its link with no model (the text is sent to the backend, which reads it)
import formread                                              # AH-600-3: the filled form read back from the page, and the site's confirmation after a submit

ROOT = Path(__file__).resolve().parent.parent
END = re.compile(r'\b(done|fail)!"((?:[^"\\]|\\.)*)"')
END_BARE = re.compile(r'«(done|fail)!([^"»][^»]*)»')       # the model sometimes leaves the quotes out: «done!Berlin is the largest.»
ACTION = re.compile(r"^\s*\d+\s+\d+\s+(.+)$")
HEARTBEAT_SECONDS, EVENT_SECONDS = 15, 5
STOP_GRACE_SECONDS = 1.0                               # AH-601-11: after a stop, Live gets this long to let go of its keys and exit before it is killed
STOP_WAIT_SECONDS = 25                                 # the backend holds the stop request open this long (its LIVE_STOP_WAIT_MS); the Mac asks again at once
SILENCE_STOP_SECONDS = 60                              # AH-601-11: no answer from the backend for more than this while a step runs: the bot stops by itself (a shorter silence changes nothing)
ENDPOINT = Path.home() / "live" / "endpoint.json"      # where the Live panel looks for the server
IDLE_LOG_SECONDS = 60                                  # while waiting for work, say so this often (shows the claim loop is alive)
LAST_STEP = Path.home() / "live" / "last_step.json"    # the step that last ended needing a person, for a rerun from the panel
ACTION_CLIP = 800                                      # what the model said in one turn, kept for the report (the "Last: ..." in Slack), is cut at this many characters
OUTBOX = Path.home() / "live" / "outbox"               # reports the backend could not take (turns, screenshots, a step's result), kept until it can
TURN_SECONDS, READY_SECONDS = 2.0, 1.0                 # turn reports go out in a batch this often; a turn waits this long for its action line (the "executed" flag) before it is sent
SEND_TIMEOUT, OUTBOX_FILES, OUTBOX_DAYS = 10, 2000, 3  # seconds for one report request; reports kept at most (the oldest go first); days after which an unsent report is dropped
SHOT_BYTES, TURN_THOUGHT, TURN_BATCH = 1_500_000, 2000, 500   # a screenshot sent at most this big (JPEG bytes), the thought kept per turn, turns in one request
COMMAND = re.compile(r"«[^»]*»?")                      # the command in what the model said in a turn
URGENT = re.compile(r"\b(done|fail|answer)!")          # a turn that ends the run or asks a person: reported at once
TRIP = re.compile(r"connected in [\d.]+ ms, round trip ([\d.]+) ms")      # the line Live prints when it is connected to the model
ACTION_N = re.compile(r"^\s*\d+\s+(\d+)\s")            # the turn number of an action line
REPORT_CHARS = 20000                                  # the text of a finished step sent to the backend (which posts it to Slack in as many messages as it needs)


def clip(text, limit):
    """text cut at limit characters, with an ellipsis when something was left out."""
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


NOOP_STALL = 120                                         # turns of nothing but noop! in a row (well over ten seconds of an unchanging screen) end the step
LOOP_TURNS, LOOP_PAIRS, LOOP_SIMILAR = 10, 7, 0.5       # the last 10 turns: when 7 of the 9 neighbouring pairs share half their words, the model is going round in circles
CHALLENGE_TURNS = 5                                    # ... or when this many of them talk about a human check (CAPTCHA) it cannot pass
CHALLENGE = re.compile(r"captcha|not a robot|human verification|verify (?:that )?you(?:'re| are) (?:a )?human|security check", re.I)
ASK_SECONDS = 20                                       # after answer! (the model speaking to a person who is not there), this long without a new action ends the run
FAIL_GRACE = 3                                        # Live ends itself after a done! but not after a fail!: this long after a fail! (its result is kept) the agent ends it
STALL_SECONDS = 90                                     # after the first action, this long without a new one counts as stuck
STUCK_ACTIONS = 3                                      # a run that ends without a result after this many actions is stuck, not a plain failure
TRAIL_LIFE = {"outcome": 4, "result": 2, "task": 2, "actions": 1, "flags": 3}     # how many steps later each part of a step's record is still kept (it is forgotten after the longest)
TRAIL_RESULT, TRAIL_OUTCOME = 1200, 160                # characters of a step's result, and of its one-line outcome (the result's first sentence)
HISTORY_LIMIT = 1500                                   # characters of the previous attempt given to a rerun
CANDIDATE_DIR = Path.home() / "live" / "candidate"     # a candidate's resume file, for the length of one step
CANDIDATE = re.compile(r"\bcandidate[:=]\s*([\w.@-]+)", re.I)   # an explicit reference in the Slack text: candidate:c_123
FACTS_CHARS, RESUME_CHARS, FILE_BYTES = 4000, 6000, 10_000_000
FULL_CONTEXT = os.environ.get("LIVE_CANDIDATE_FULL") == "1"            # give the model the whole profile, resume and cover letters (default: a short cheat sheet)
TAILS = re.compile(r"\s*\|\s*(NEEDS HUMAN|WARNINGS|OPTIONAL)\s*:\s*", re.I)
FIELD = re.compile(r"^(?P<label>.+?)\s*\[(?P<kind>[A-Za-z ]{2,20}?)(?:\s*:\s*(?P<detail>[^\]]*))?\]\s*$")      # a form field the model left: "Pronouns [select: he/him, she/her]"
FIELD_LIMIT, FIELD_LABEL, FIELD_DETAIL = 40, 150, 1500      # the detail holds a choice field's options: a list of states is about 700 characters, and an option cut off is an option the form never offers
REASONS = [("captcha", ("captcha", "not a robot", "robot")), ("login", ("log in", "login", "sign in", "password", "2fa", "two-factor", "verification code")),
           ("stuck", ("stuck", "no progress")), ("confusing", ("understand", "unclear", "confus")), ("format", ("invalid format",))]

BROWSERS = ["Google Chrome"]                          # the only browser the agent quits (and opens); LIVE_BROWSER names another
APPLY_BROWSER = "Safari"                               # the browser that fills application forms (LIVE_APPLY_BROWSER; "off" = use the search browser): never quit, never minimized by the desk reset
KEEP_OPEN = ["Live", "Finder"]                         # everything else visible is minimized (VS Code stays running, just out of the way)

UNSEEN = object()                                      # the model server has not been looked at yet (the agent just started)

_print = print


STEP_LOG_HEAD, STEP_LOG_TAIL, STEP_LOG_LINE = 100_000, 200_000, 600   # AH-601: what one step may send to the backend: the first and the last characters of its log, one line cut at 600


class StepLog:
    """Every line the agent prints while a step is claimed, kept for the one upload that is made when the step ends (any reason). Lines between steps are not kept.
    Past the cap the first STEP_LOG_HEAD characters and the last STEP_LOG_TAIL stay, with the number of lines left out between them."""

    def __init__(self):
        self.lock, self.step_id = threading.Lock(), None
        self.head, self.tail, self.head_chars, self.tail_chars, self.dropped = [], collections.deque(), 0, 0, 0

    def start(self, step_id):
        with self.lock:
            self.step_id = step_id
            self.head, self.tail, self.head_chars, self.tail_chars, self.dropped = [], collections.deque(), 0, 0, 0

    def add(self, text):
        with self.lock:
            if self.step_id is None:
                return
            for line in str(text).splitlines() or [""]:
                line = line[:STEP_LOG_LINE]
                if self.head_chars < STEP_LOG_HEAD:
                    self.head.append(line)
                    self.head_chars += len(line) + 1
                    continue
                self.tail.append(line)
                self.tail_chars += len(line) + 1
                while self.tail_chars > STEP_LOG_TAIL and self.tail:
                    self.tail_chars -= len(self.tail.popleft()) + 1
                    self.dropped += 1

    def take(self):
        """-> (step id, text, line count, lines left out) and stops keeping; None when no step is being kept (so a step is sent once)."""
        with self.lock:
            if self.step_id is None:
                return None
            lines = self.head + ([f"... {self.dropped} lines left out ..."] if self.dropped else []) + list(self.tail)
            out = (self.step_id, "\n".join(lines), len(self.head) + len(self.tail), self.dropped)
            self.step_id = None
            self.head, self.tail = [], collections.deque()
            return out


STEP_LOG = StepLog()


def print(*args, **kw):                                # every log line starts with the time (agentd.log has no other clock)
    stamp = time.strftime("%H:%M:%S")
    _print(stamp, *args, **kw)
    STEP_LOG.add(stamp + " " + " ".join(str(a) for a in args))


def load_env(path):
    """KEY=VALUE lines of a .env file into the environment, without overriding what is already set."""
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name.strip()):
            os.environ.setdefault(name.strip(), value.strip().strip("'\""))


class Backend:
    def __init__(self, url, key, name):
        self.url, self.key, self.name = url.rstrip("/"), key, name
        self.last_ok = time.time()                             # AH-601-11: when the backend last answered anything (a 4xx or 5xx is an answer too: the server is there)

    def call(self, path, body, timeout=30):
        req = urllib.request.Request(self.url + path, method="POST", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.load(r).get("result") or {}
        except urllib.error.HTTPError:
            self.last_ok = time.time()
            raise
        self.last_ok = time.time()
        return out

    def send(self, path, body, timeout=SEND_TIMEOUT):
        """call() for the report routes: the answer as the backend gave it ({"result": {...}} or the object itself)."""
        req = urllib.request.Request(self.url + path, method="POST", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError:
            self.last_ok = time.time()
            raise
        self.last_ok = time.time()
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return {}                                          # accepted (2xx) but not JSON: nothing to read, nothing to resend
        inner = data.get("result") if isinstance(data, dict) else None
        return inner if isinstance(inner, dict) else data if isinstance(data, dict) else {}

    def download(self, path, limit, timeout=30):
        """The bytes at a path under the backend (a file link from /agent/candidate), at most limit of them, sent with the agent's key."""
        req = urllib.request.Request(self.url + path, headers={"Authorization": "Bearer " + self.key})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(limit)


def is_fail(action):
    """True for an action line that is a fail!"..." (the run is over: Live does not end itself after it as it does after a done!)."""
    return "«fail!" in action


def parse_end(lines):
    """('done'|'fail'|None, text) from the last done!"..."/fail!"..." the model said (also without the quotes, inside « »). The answer may run over several lines."""
    whole = "\n".join(lines)
    found = None                                           # the last one in the output wins
    for pattern in (END, END_BARE):
        for m in pattern.finditer(whole):
            if found is None or m.start() >= found.start():
                found = m
    if not found:
        return None, ""
    if found.re is END_BARE:
        return found.group(1), found.group(2).strip()
    raw = found.group(2)
    if not re.match(r"[ \t]*(»|\n|$)", whole[found.end():]):         # a quote inside the text, not escaped, ended it early: it goes on to the quote before the closing »
        end = whole.find('"»', found.end())
        if end != -1:
            return found.group(1), whole[found.start(2):end].replace('\\"', '"')
    try:
        text = json.loads('"' + raw + '"', strict=False)
    except ValueError:
        text = raw
    return found.group(1), text


def why(exc):
    """What went wrong, short: the HTTP status for an answer the backend refused (404 route missing, 401 key, 500 server), else the error type."""
    return f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__


def thought(lines):
    """What the model said in one turn, as one line: its <think> text when it has one, else the text itself (the JSON of the action is left out)."""
    text = " ".join(l.strip() for l in lines if l.strip())
    m = re.search(r"<think>(.*?)</think>", text, re.S) or re.match(r"<think>(.*)", text, re.S)
    return re.sub(r"\s+", " ", m.group(1) if m else text).strip()


def last_turns(lines, n=5):
    """The last n turns of the model, each as the whole of what it said (a turn starts at an action line and runs to the next one), not only its first line."""
    turns = []
    for line in lines:
        m = ACTION.match(line)
        if m:
            turns.append([m.group(1)])
        elif turns:
            turns[-1].append(line)
    return [clip(thought(t), ACTION_CLIP) for t in turns[-n:]]


def turn_texts(lines):
    """Every turn of the model as the lines of what it said, uncut (last_turns cuts each to its thought)."""
    turns = []
    for line in lines:
        m = ACTION.match(line)
        if m:
            turns.append([m.group(1)])
        elif turns:
            turns[-1].append(line)
    return turns


SPOT = 25                                              # clicks this close (pixels) count as the same spot


def act_key(text):
    """The last RIL action in a turn as (verb, text or spot), or None when it has none: «click!650,457» -> ("click", (26, 18)); so two clicks far apart are different."""
    found = re.findall(r"«(\w+)!([^»]*)»?", text)
    if not found:
        return None
    verb, args = found[-1]
    nums = re.findall(r"-?\d+", args)
    if verb in ("click", "dblclick", "rclick", "move", "drag") and len(nums) >= 2:
        return verb, tuple(int(n) // SPOT for n in nums[:2])
    return verb, args.strip()


def circling(lines):
    """None, or why the run is going nowhere: "captcha" when its last turns keep talking about a human check, "loop" when they say the same thing again and again.
    A run that does this spends its whole time limit (run 21: 206 clicks on one challenge), so it is ended early and a person is asked.
    A turn that only waits (noop!) is not repeating anything: the model answers noop! on purpose while a page loads (about ten of them a second), so waiting turns
    are left out of the comparison. A model that does nothing but wait for NOOP_STALL turns in a row (a screen that never changes) is a loop as well."""
    raw = turn_texts(lines)
    waiting = ["noop!" in " ".join(t) for t in raw]
    if len(raw) >= NOOP_STALL and all(waiting[-NOOP_STALL:]):
        return "loop"
    scrolling = ["«scroll!" in " ".join(t) for t in raw]  # a page scrolled the same way again and again is reading a long page, not a loop
    kept = [(t, w) for t, w, sc in zip(raw, waiting, scrolling) if not w and not sc]
    acting = [clip(thought(t), ACTION_CLIP) for t, _ in kept]
    turns = acting[-LOOP_TURNS:]
    if len(turns) < LOOP_TURNS:
        return None
    if sum(bool(CHALLENGE.search(t)) for t in turns) >= CHALLENGE_TURNS:
        return "captcha"
    keys = [act_key(t) for t in turns]
    if all(keys):                                          # every turn did something on screen: the same again means the same action at the same spot, not just the same words
        same = sum(a == b for a, b in zip(keys, keys[1:]))
        return "loop" if same >= LOOP_PAIRS else None
    words = [set(re.findall(r"\w+", t.lower())) for t in turns]
    same = sum(len(a & b) / max(1, len(a | b)) >= LOOP_SIMILAR for a, b in zip(words, words[1:]))
    return "loop" if same >= LOOP_PAIRS else None


def tail_of(lines, n=4, limit=400):
    """The last few output lines of Live, for a run that ended without done!/fail!: usually the reason it could not start."""
    return " | ".join(l.strip() for l in lines[-n:] if l.strip())[-limit:]


def apply_endpoint(result, path=ENDPOINT):
    """Keep the panel's endpoint file in step with the backend: the address while the server is ready, no file otherwise.
    Returns what it did: "wrote", "removed", "same" or "none"."""
    if result.get("state") == "ready" and result.get("relay") and result.get("key"):
        want = {"relay": result["relay"], "key": result["key"]}
        try:
            if json.loads(path.read_text()) == want:
                return "same"
        except (OSError, ValueError):
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(want, f)
        os.replace(tmp, path)
        return "wrote"
    try:
        path.unlink()
        return "removed"
    except FileNotFoundError:
        return "none"


def desk_script(browsers=BROWSERS, keep=KEEP_OPEN):
    """AppleScript that quits the browser if it is running (no site from an earlier task is left to interrupt the next one) and minimizes the
    windows of the other visible apps, so the screen is empty. Apps stay running; only the browser is quit.
    Browsers are never named to AppleScript unless a process of that name is running: naming an app that is not installed (even to ask
    whether it is running) makes macOS open a "Where is <app>?" file dialog."""
    names = lambda items: "{" + ", ".join(json.dumps(n) for n in items) + "}"
    return f"""
set browsers to {names(browsers)}
set keepOpen to {names(keep)}
tell application "System Events" to set alive to name of every application process
repeat with b in browsers
    set n to contents of b
    if n is in alive then
        try
            tell application n to quit
        end try
        repeat 50 times
            tell application "System Events" to set still to name of every application process
            if n is not in still then exit repeat
            delay 0.1
        end repeat
    end if
end repeat
tell application "System Events"
    repeat with p in (every application process whose background only is false)
        if name of p is not in keepOpen then
            try
                repeat with w in (windows of p)
                    set value of attribute "AXMinimized" of w to true
                end repeat
            end try
        end if
    end repeat
end tell
"""


def installed(app):
    """Whether macOS knows an app of this name. `open -Ra` never shows the "Where is <app>?" dialog that naming a missing app to AppleScript does."""
    try:
        return subprocess.run(["/usr/bin/open", "-Ra", app], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def osa(script, timeout=20):
    """Run an AppleScript; True when it worked. Never raises: a browser that could not be arranged must not fail the step."""
    try:
        done = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
        if done.returncode:
            print("AppleScript failed:", done.stderr.strip()[-200:], flush=True)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        print("AppleScript failed:", type(exc).__name__, flush=True)
        return False


def open_script(browser, url):
    """AppleScript that opens the link in a new window of the browser (Safari: a new document; Chrome and the like: a new window with one tab)."""
    b, u = json.dumps(browser), json.dumps(url)
    if browser == "Safari":
        return f"tell application {b} to make new document with properties {{URL:{u}}}"
    return f"tell application {b}\n    make new window\n    set URL of active tab of front window to {u}\nend tell"


def front_script(browser):
    """AppleScript that brings the browser to the front and stretches its front window over the screen, so the other browser's window does not show around it."""
    b = json.dumps(browser)
    return f"""
tell application "Finder" to set area to bounds of window of desktop
tell application {b} to activate
delay 0.5
try
    tell application {b} to set bounds of front window to {{0, 25, item 3 of area, item 4 of area}}
end try
"""


def close_script(browser):
    """AppleScript that closes every window of the browser (the app stays running), when it is running."""
    b = json.dumps(browser)
    return f"""
tell application "System Events" to set alive to name of every application process
if {b} is in alive then tell application {b} to close every window
"""


def clear_desk(browser, open_browser, keep=KEEP_OPEN):
    """Empty the screen for a session: quit the browser, minimize the rest and, when one starts, open one fresh browser window to start from.
    Never raises: a desk that could not be cleared must not fail the step."""
    t0 = time.time()
    try:
        done = subprocess.run(["/usr/bin/osascript", "-e", desk_script([browser], keep)], capture_output=True, text=True, timeout=30)
        if done.returncode:
            print("clearing the desk failed:", done.stderr.strip()[-300:], flush=True)
            return
        if open_browser:
            subprocess.run(["/usr/bin/open", "-a", browser, "--args", "--new-window", "about:blank"], capture_output=True, timeout=15)
            time.sleep(2)                                      # let the window appear before the model takes its first look
        print("desk cleared" + (f", fresh {browser} window open" if open_browser else "") + f" ({time.time() - t0:.0f} s)", flush=True)
    except subprocess.TimeoutExpired:
        print(f"clearing the desk timed out after {time.time() - t0:.0f} s: a permission prompt (Automation) or a browser dialog may be waiting on this Mac's screen", flush=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print("clearing the desk failed:", type(exc).__name__, flush=True)


def split_tails(text, optional=False):
    """(text, deferred, warnings) from '<what was done> | NEEDS HUMAN: a; b | WARNINGS: c': the two tails the model may add to its last words.
    With optional=True also the third, '| OPTIONAL: d; e' (optional form fields left empty), as a fourth item."""
    head, *rest = TAILS.split(text)
    found = {"needs human": [], "warnings": [], "optional": []}
    for label, body in zip(rest[::2], rest[1::2]):
        found[label.lower()] += [item.strip() for item in body.split(";") if item.strip()]
    if optional:
        return head.strip(), found["needs human"], found["warnings"], found["optional"]
    return head.strip(), found["needs human"], found["warnings"]


def form_fields(required, optional):
    """The form fields the model left, as [{label, required, kind, detail}]: every OPTIONAL item, and a NEEDS HUMAN item that has its [kind: detail] (one without
    it is something else a person must do: a login, a CAPTCHA). Capped, so one odd reply cannot flood the report."""
    fields = []
    for items, is_required in ((required, True), (optional, False)):
        for item in items:
            m = FIELD.match(item)
            if not m and is_required:
                continue
            label, kind, detail = (m["label"], m["kind"].strip().lower(), (m["detail"] or "").strip()) if m else (item, "", "")
            fields.append({"label": label.strip()[:FIELD_LABEL], "required": is_required, **({"kind": kind} if kind else {}), **({"detail": detail[:FIELD_DETAIL]} if detail else {})})
    return fields[:FIELD_LIMIT]


def scrubbed(value, scrub):
    """value (a string, or a list or dict of them) with scrub applied to every string in it."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [scrubbed(v, scrub) for v in value]
    if isinstance(value, dict):
        return {k: scrubbed(v, scrub) for k, v in value.items()}
    return value


def reason_of(text):
    """Why a person is needed, as one word the backend can show: captcha, login, stuck, confusing, format, other."""
    low = text.lower()
    return next((name for name, words in REASONS if any(w in low for w in words)), "other")


def outcome(kind, text, stopped, tail="", acted=0, last=(), stalled=False, blocked=None, closed=False):
    """What is reported for a finished step: status and text, and for a step that needs a person or has warnings, the details that go with them."""
    if stalled or closed:                                  # Live ends itself 1.5 s after a real done!: a run that sat idle for STALL_SECONDS (or lost its model connection) never said one, even if its thinking quoted one
        kind, text = None, ""
    text, deferred, warnings, optional = split_tails(text, optional=True)
    fields = form_fields(deferred, optional) if kind == "done" else []
    if stopped:
        status, text = "stopped", "Stopped on request."
    elif kind == "done":
        status = "needs_human" if deferred else "done"
    elif kind == "fail":
        human = text.lower().startswith("human:")
        status, text = ("needs_human", text[6:].strip() or text) if human else ("failed", text)
    elif blocked:                                          # ended early by circling(): the same thing again and again, or a human check it cannot pass
        status = "needs_human"
        text = (f"a human check (CAPTCHA) keeps coming up and could not be passed, after {acted} actions." if blocked == "captcha"
                else f"stuck: the model asked a question that nobody can answer, after {acted} actions." if blocked == "asked"
                else f"stuck: repeating the same attempts, after {acted} actions.") + (f" Last: {last[-1]}" if last else "")
    elif stalled or acted >= STUCK_ACTIONS or (closed and acted):
        status = "needs_human"
        text = (f"stuck: no new action for {STALL_SECONDS} s after {acted} actions." if stalled
                else f"stuck: the connection to the model closed after {acted} actions." if closed
                else f"stuck: ended without a result after {acted} actions (time limit, or the connection was lost).")
        text += f" Last: {last[-1]}" if last else ""
    else:
        status, text = "failed", "Ended without a result (time limit, or the connection was lost)." + (f" Live said: {tail}" if tail else "")
    out = {"status": status, "text": text}
    if status == "needs_human":
        out |= {"reason": reason_of(text), "partial": bool(deferred), "deferred": deferred, "lastActions": list(last)}
    if warnings:
        out["warnings"] = warnings
    if fields and status in ("needs_human", "done"):
        out["fields"] = fields                                 # what the form still needs, required or not: the admin decides in Slack
    return out


GUIDE = ('If something blocks you, first try another way to the same goal (another search engine, site or method; at most two tries on each). \
Only when no way is left, or a person has to act (a login, 2FA, a payment, a CAPTCHA you cannot pass), finish with fail!"human: <what the person must do>. Done so far: <what you have already finished>". \
If something failed but another way worked, finish with done!"<the result> | WARNINGS: <what failed>; <what you used instead>".')
DEVICE = ("This is a Mac: the shortcut key is cmd, never ctrl (cmd+l focuses the browser's address bar, cmd+t opens a tab, cmd+w closes it, "
          "cmd+a selects all, cmd+c and cmd+v copy and paste).")
FORM_REPORT = ('No one is watching, so never wait for anyone: fill in what the facts cover and leave the rest empty. '
               'A fact the candidate declined to give is still filled in: pick the decline option the form itself offers, however it is worded ("Declined to identify", "Decline to self-identify", "Decline to state", "Prefer not to say"). \
When you stop: if every field is filled in, done!"All fields filled in." Else \
done!"Filled in: <the fields>. | NEEDS HUMAN: <label> [<kind>: <options or limit>]; ... | OPTIONAL: <label> [<kind>]; ..." \
(required fields left empty after NEEDS HUMAN, optional ones after OPTIONAL, a tail with none left out).')
GUIDE_DEFER = (' Do not stop for one item that needs a person when the rest does not depend on it: leave it out, never invent a value, do not submit a form that is missing a required value, \
carry on with the rest and finish with done!"<what you did> | NEEDS HUMAN: <item>; <item>".')


def candidate_refs(step):
    """Every candidate the step names, once each, in order: the step's own field (the backend sets it from the Slack mention; one, or a list) and any candidate:<id> in the text."""
    named = step.get("candidate")
    named = named if isinstance(named, list) else [named]
    refs = [str(r.get("id") or r.get("name")) if isinstance(r, dict) else str(r) for r in named if r]
    return list(dict.fromkeys(refs + CANDIDATE.findall(step["instruction"])))


def candidate_facts(profile, limit=FACTS_CHARS):
    """The candidate's profile as short facts for the model: scalars as they are, lists and records compact, whole thing capped at limit characters."""
    facts = {}
    for key, value in profile.items():
        if value in (None, "", [], {}):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        facts[key] = text[:800]
    while len(json.dumps(facts, ensure_ascii=False)) > limit and facts:
        facts.popitem()                                    # the profile's last fields go first
    return facts


CHEAT_LINE, CHEAT_CHARS = 200, 1400                       # one fact, and the whole cheat sheet: what a form usually asks for, not the profile


EEO_LABELS = {"gender": "gender", "race / ethnicity": "race / ethnicity", "veteran status": "veteran status", "disability status": "disability status"}
DECLINED = re.compile(r"don'?t wish|do not wish|prefer not|decline|rather not", re.I)
PRONOUNS = {"male": "he/him", "man": "he/him", "female": "she/her", "woman": "she/her"}


def eeo_facts(markdown):
    """{gender, race / ethnicity, veteran status, disability status, preferred pronouns} from the profile Markdown's '- **Gender:** ...' lines under its
    Voluntary Self-Identification (EEO) heading; what is not there is left out. Pronouns come only from the candidate's own gender answer: a declined
    answer says to pick the form's decline option, and one with no pronouns of its own (anything but male or female) gives none, so it is reported as empty."""
    facts = {}
    for label, value in re.findall(r"(?m)^\s*[-*]\s*\*\*([^*:]+?):?\*\*:?\s*(.+?)\s*$", str(markdown or "")):
        key = EEO_LABELS.get(label.strip().lower())
        if key and value.strip():
            facts[key] = value.strip()
    gender = facts.get("gender", "")
    if DECLINED.search(gender):
        facts["preferred pronouns"] = "declined"
    elif PRONOUNS.get(gender.lower()):
        facts["preferred pronouns"] = PRONOUNS[gender.lower()]
    return facts


def cheat_sheet(profile, brief=None, limit=CHEAT_CHARS, eeo=None):
    """The few facts a form usually asks for, as short key: value pairs (None for a fact that is not on file: never guessed). The profile text, the resume
    text and the cover letters stay on this Mac; the model gets only this, plus the resume file to upload."""
    brief = brief if isinstance(brief, dict) else {}
    contact = profile.get("contact") if isinstance(profile.get("contact"), dict) else {}
    links = contact.get("links")
    links = links if isinstance(links, dict) else {}
    jobs = [e for e in profile.get("experience") or [] if isinstance(e, dict)]
    job = next((e for e in jobs if e.get("current")), jobs[0] if jobs else {})
    schools = [e for e in profile.get("education") or [] if isinstance(e, dict)]
    skills = brief.get("skills") or [x for x in profile.get("skills") or [] if isinstance(x, str)][:15]
    facts = {
        "name": profile.get("name") or contact.get("fullName"),
        "email": profile.get("email") or contact.get("email"),
        "phone": " ".join(str(contact[k]) for k in ("phoneCountryCode", "phone") if contact.get(k)),
        "location": contact.get("location") or brief.get("homeLocation"),
        "linkedin": links.get("linkedin"), "github": links.get("github"),
        "current job": " at ".join(str(job[k]) for k in ("title", "company") if job.get(k)),
        "years of experience": brief.get("yearsOfExperience"),
        "skills": ", ".join(map(str, skills)),
        "education": ", ".join(str(schools[0][k]) for k in ("degree", "field", "school", "institution") if schools and schools[0].get(k)),
        "looking for": ", ".join(map(str, brief.get("roles") or [])),
        "work arrangement": brief.get("workArrangement"), "willing to relocate": brief.get("willingToRelocate"),
        "needs visa sponsorship": brief.get("needsSponsorship"), "work authorized": brief.get("workAuthorized"),
        "desired salary from": brief.get("desiredSalaryMin"),
        **(eeo or {}),
    }
    out = {}
    for key, value in facts.items():
        text = str(value).strip() if value not in (None, "", [], {}) else ""
        if text:
            out[key] = text[:CHEAT_LINE]
    keep = set(eeo or {})                                  # the self-identification answers are short and every form asks them: they go last, after every other fact
    while len(json.dumps(out, ensure_ascii=False)) > limit and out:
        out.pop(next((k for k in reversed(out) if k not in keep), next(reversed(out))))   # the last (least asked for) facts go first
    return out


CHUNK_CHARS, CHUNK_HARD = 1500, 2500                      # a part of the candidate's text: about this long, a record may run to the hard limit, never more
MORE_REQUESTS, MORE_CHARS = 3, 4000                       # what the model may ask for in one step, in all
NO_MORE = "No more requests: leave a field out and say so at the end."


def split_text(text, soft=CHUNK_CHARS, hard=CHUNK_HARD):
    """Parts of a text, cut at paragraph ends. A text up to hard long stays whole; a longer one is cut into parts of about soft, and a paragraph that alone is over hard is cut at the last line break before it."""
    text = text.strip()
    if len(text) <= hard:
        return [text] if text else []
    pieces = []
    for para in text.split("\n\n"):
        while len(para) > hard:
            cut = para.rfind("\n", 0, hard)
            cut = cut if cut > 0 else hard
            pieces.append(para[:cut])
            para = para[cut:].lstrip("\n")
        if para.strip():
            pieces.append(para)
    parts, current = [], ""
    for piece in pieces:
        if current and len(current) + len(piece) + 2 > soft:
            parts.append(current)
            current = piece
        else:
            current = f"{current}\n\n{piece}" if current else piece
    return parts + ([current] if current else [])


def sections_of(markdown, resume_text=""):
    """{name: text} the model may ask for, and {name: hint}: the profile Markdown by its ## headings (each role of Experience on its own, as experience 1, 2, ...), then the resume text."""
    sections, hints, name, buf = {}, {}, None, []

    def close():
        if name and any(l.strip() for l in buf):
            body = "\n".join(buf).strip()
            if name == "experience":
                roles = [r for r in re.split(r"(?m)^(?=### )", body) if r.strip()]
                for i, role in enumerate(roles, 1):
                    sections[f"experience {i}"] = role.strip()
                    hints[f"experience {i}"] = re.sub(r"^#+\s*", "", role.strip().splitlines()[0])[:60]
            else:
                sections[name] = body
    for line in str(markdown or "").splitlines():
        m = re.match(r"##\s+(.+)", line)
        if m:
            close()
            name, buf = re.sub(r"\s+", " ", m.group(1).strip().lower()), []
        elif name:
            buf.append(line)
    close()
    if str(resume_text or "").strip():
        sections["resume text"] = str(resume_text).strip()
    return sections, hints


class More:
    """What the model may ask for after the cheat sheet, one part at a time, within a budget. The text stays here; the model gets the index and what it asks for."""

    def __init__(self, sections, hints=None, requests=MORE_REQUESTS, chars=MORE_CHARS):
        self.parts = {name: split_text(text) for name, text in sections.items() if text.strip()}
        self.hints, self.left, self.chars, self.got, self.missing = hints or {}, requests, chars, [], []

    def index(self):
        if not self.parts:
            return ""
        items = [name + (f" ({self.hints[name]})" if name in self.hints else "") + (f" ({len(p)} parts)" if len(p) > 1 else "") for name, p in self.parts.items()]
        return "More on request: " + ", ".join(items) + "."

    def ask(self, request):
        """The text for one request (a name, or 'name, part 2') or why there is none; every request, a good one or not, uses one of the requests."""
        if self.left <= 0:
            return NO_MORE
        self.left -= 1
        m = re.match(r"(.*?)(?:[,;]?\s*part\s*(\d+))?\s*$", request.strip().strip("\"'.").lower(), re.S)
        name, part = re.sub(r"\s+", " ", (m.group(1) if m else request).strip(" ,;")), int(m.group(2) or 1) if m else 1
        parts = self.parts.get(name)
        if not parts:
            self.missing.append(name[:40])                 # something a form asked for that is not on file: the report says so, whatever the model's last words are
            return (f"Nothing called '{name[:40]}' is on file for this candidate, so leave that field out and say so at the end. "
                    f"Carry on with the other fields. (Ask only for an item of the list: {self.index().removeprefix('More on request: ')})")
        if part > len(parts):
            return f"There is no part {part} of {name}; it has {len(parts)}."
        text = parts[part - 1]
        if len(text) > self.chars:
            self.left = 0
            return NO_MORE
        self.chars -= len(text)
        marker = f'[part {part} of {len(parts)} - more: ask "{name}, part {part + 1}"]' if part < len(parts) else f"[end of {name}]"
        self.got.append(f"{name}{f', part {part}' if len(parts) > 1 else ''}:\n{text}\n{marker}")
        return ""

    def fields(self, note=""):
        """What goes into the next prompt: the text asked for so far, what is left, and the index while there is anything left to ask."""
        left = f"{self.left} request{'s' if self.left != 1 else ''} left." if self.left > 0 else NO_MORE
        return {"moreIndex": self.index() if self.left > 0 else "", "moreGot": "\n\n".join(([note] if note else []) + self.got + [left])}


def with_missing(result, missing, why="not on file for this candidate"):
    """The result with the fields the model needed and the candidate has nothing on: a finished step becomes one that needs a person, and says which fields are empty."""
    items = [f"{name}: {why}" for name in dict.fromkeys(missing)]
    if not items or result.get("status") not in ("done", "needs_human"):
        return result
    deferred = [*result.get("deferred", []), *[i for i in items if i not in result.get("deferred", [])]]
    text = str(result.get("text") or "").strip()
    return {**result, "status": "needs_human", "reason": result.get("reason") or "other", "partial": True, "deferred": deferred,
            "text": (text + " | " if text else "") + "NEEDS HUMAN: " + "; ".join(items)}


CLIP_CHARS = 500                                       # an answer longer than this is not typed by the model: it is pasted from the clipboard


class Clipboard:
    """The Mac's clipboard, for the long texts of a filled-in form: the model only pastes them. Never logged; emptied when the step is over."""

    def set(self, text):
        try:
            return subprocess.run(["/usr/bin/pbcopy"], input=text.encode(), timeout=5, capture_output=True).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def clear(self):
        try:
            subprocess.run(["/usr/bin/pbcopy"], input=b"", timeout=5, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            print("could not clear the clipboard", flush=True)


class Clips:
    """The approved answers of a fill step: the short ones go in the prompt, the long ones are on the clipboard one at a time (the model pastes one, says
    done!"need: next paste", and the next one is put there)."""

    def __init__(self, answers, board):
        answers = [a for a in answers or [] if isinstance(a, dict) and a.get("text")]
        self.short = [a for a in answers if len(a["text"]) <= CLIP_CHARS]
        self.queue = [a for a in answers if len(a["text"]) > CLIP_CHARS]
        self.board, self.current = board, None

    def take(self):
        """Puts the next long text on the clipboard. False when there is none; one that cannot be put there is typed like the short ones."""
        while self.queue:
            a = self.queue.pop(0)
            if self.board.set(a["text"]):
                self.current = a
                return True
            self.short.append(a)
        self.current = None
        return False

    def fields(self, first):
        """What the next prompt gets: the short answers (the first time only), and which field is on the clipboard now and how many are still to come."""
        return {"answers": self.short if first else [], "clipLabel": self.current["label"] if self.current else "", "clipLeft": len(self.queue)}


def wants_next_paste(result):
    return result.get("status") == "done" and bool(re.match(r"\s*need\s*:\s*next\b", str(result.get("text") or ""), re.I))


def need_of(result):
    """What the model asked for, when it finished with done!"need: experience 2" (a request for more text, not a result); else None."""
    m = re.match(r"\s*need\s*:\s*(.+)", str(result.get("text") or ""), re.I | re.S) if result.get("status") == "done" else None
    return m.group(1).strip() if m else None


def save_file(url, folder, filename, backend=None):
    """A candidate's file (resume, cover letter) where a file dialog can pick it. url is a path under the backend (/agent/files/...: fetched with the
    agent's key) or an https:// link (a file:// link must never be read); None when it cannot be fetched or is too big."""
    url = str(url)
    if url.startswith("/") and backend is not None:
        fetch = lambda: backend.download(url, FILE_BYTES + 1)
    elif url.startswith("https://"):
        def fetch():
            with urllib.request.urlopen(url, timeout=30) as r:
                return r.read(FILE_BYTES + 1)
    else:
        return None
    name = re.sub(r"[^\w.-]", "_", filename or "resume.pdf")[:80] or "resume.pdf"
    try:
        data = fetch()
        if len(data) > FILE_BYTES:
            return None
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = folder / name
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return dest
    except (OSError, ValueError):
        return None


save_resume = save_file


def application_files(step, folder, saver=None, backend=None):
    """AH-600-3: the application's OWN resume and cover letter, saved where a file dialog can pick them (never the candidate's own upload). -> the step with `files` set
    ("Files on this Mac" in the instruction), or the step unchanged when it carries none. A file that cannot be fetched is left out; the server's upload check then fails closed."""
    given = step.get("applicationFiles") or {}
    if not given:
        return step
    saver = saver or save_file
    mine = {"label": "This application"}
    for key in ("resume", "coverLetter"):
        doc = given.get(key) or {}
        if doc.get("url") and doc.get("filename"):
            path = saver(doc["url"], folder / key, doc["filename"], backend)
            if path:
                mine[key] = str(path)
    return {**step, "files": [mine]} if len(mine) > 1 else step


JOB_SEARCH = re.compile(r"\bjob[- ]search\b|\b(find|search|look|list|discover)\b[^.]{0,80}\b(jobs?|roles?|positions?|openings?|vacanc\w+)\b", re.I)    # a task that looks for jobs gets the report format below
URL = re.compile(r"\S+://\S+|\b[\w-]+(\.[\w-]+)+/\S*")                         # a job board's address ("jobs.ashbyhq.com") is not a request to search


def looks_for_jobs(instruction):
    return bool(JOB_SEARCH.search(URL.sub(" ", str(instruction))))


REPORT = ("Report it like this: say done! with, for each candidate, their name on a line, then the conditions you searched by, then one line per job you found: "
          "title, company, location, the link, then 'Match:' (how it meets their conditions: role, level, skills, years, place) and 'Gap:' (what it does not meet, or none). "
          "Separate the lines with \\n. A candidate with no jobs found gets a line saying so and which conditions you tried. Never invent a job: report only what you saw on a page.")


def search_text(label, brief):
    """One candidate's search conditions as a sentence the model can search by (what the backend wrote down from the profile, nothing added)."""
    parts = []
    def add(text, value):
        if value:
            parts.append(f"{text}: {', '.join(map(str, value)) if isinstance(value, list) else value}")
    add("roles", brief.get("roles"))
    add("level", brief.get("seniority"))
    add("employment", brief.get("employmentType"))
    add("places", brief.get("locations"))
    add("home", brief.get("homeLocation"))
    add("work arrangement", brief.get("workArrangement"))
    add("willing to relocate", brief.get("willingToRelocate"))
    add("skills", brief.get("skills"))
    if brief.get("yearsOfExperience"):
        parts.append(f"about {brief['yearsOfExperience']} years of experience")
    add("skip these companies", brief.get("excludeCompanies"))
    add("needs visa sponsorship", brief.get("needsSponsorship"))
    add("work authorized in the US", brief.get("workAuthorized"))
    add("desired salary from", brief.get("desiredSalaryMin"))
    return f"Search conditions for {label}: " + "; ".join(parts) + "." if parts else ""


def build_instruction(step, guide=True, device=True, browser=None):
    """The words given to the model: the task, then the facts it may use, the sources it may try, how to ask for a person, and for a rerun what the last attempt did."""
    parts = [step["instruction"]]
    if device:
        parts.append(DEVICE + (f" {browser} is already open with the application page loaded in front: work in that window, do not open another window or tab." if browser and step.get("keepWindow")
                               else f" {browser} is already open in a fresh window." if browser else ""))
    names = step.get("candidates") or []
    if len(names) > 1:
        parts.append(f"The facts{' and resumes' if step.get('resume') else ''} below are of {len(names)} candidates, each labelled with a name: {', '.join(names)}. "
                     "Do the task for each of them, and use only a candidate's own facts for that candidate.")
    if step.get("context"):
        facts = step["context"]
        parts.append("Facts you may use (use nothing else to fill anything in): " + (", ".join(f"{k}: {v}" for k, v in facts.items()) if isinstance(facts, dict) else str(facts)))
    if step.get("resume"):
        parts.append(("The candidates' resumes" if len(names) > 1 else "The candidate's resume") + ", for anything the facts do not cover: "
                     + str(step["resume"])[:RESUME_CHARS + 200 * len(names)])
    if step.get("moreIndex"):
        example = step["moreIndex"].split(": ", 1)[-1].split(",")[0].split(" (")[0]
        parts.append(step["moreIndex"] + " If a field asks for something the facts do not have, do not guess and do not stop: finish with done!\"need: " + example + "\" "
                     "(one item from that list) and you will get that text and carry on from what is on screen. If you are told there is no more, leave the field out and say so at the end.")
    if step.get("moreGot"):
        parts.append("Reply to your request: " + step["moreGot"] + " The page is already open and may be half filled in: look at the screen and carry on, do not redo what is done.")
    if step.get("coverLetters"):
        parts.append("Cover letters already written (each for one application; reuse one only where it fits the job): " + str(step["coverLetters"]))
    if step.get("answers"):
        parts.append("Fill in these fields of the form, each with exactly the text given and not a word changed: "
                     + "; ".join(a["label"] + (f" [{a['kind']}]" if a.get("kind") else "") + f': "{a["text"]}"' for a in step["answers"]) + ".")
    if step.get("clipLabel"):
        parts.append(f'The text for the field "{step["clipLabel"]}" is on the clipboard: click that field and press cmd+v, do not type it.'
                     + (' When it is pasted and the rest is done, finish with done!"need: next paste" and the next text will be on the clipboard.' if step.get("clipLeft") else ""))
    files = step.get("files") or []
    if files:
        lines = []
        for f in files:
            what = [f"resume {f['resume']}" if f.get("resume") else "", f"cover letter {f['coverLetter']}" + (f" (written for {f['coverLetterFor']})" if f.get("coverLetterFor") else "") if f.get("coverLetter") else ""]
            lines.append(f"{f['label']}: {', '.join(w for w in what if w)}")
        parts.append("Files on this Mac. To upload one, in the file dialog press Cmd+Shift+G, type its path and press Return. " + "; ".join(lines) + ".")
    elif step.get("resumeFile"):
        parts.append(f"The resume file is at {step['resumeFile']}. To upload it, in the file dialog press Cmd+Shift+G, type this path and press Return.")
    if step.get("searches") and looks_for_jobs(step["instruction"]):
        for label, brief in step["searches"].items():
            parts.append(search_text(label, brief))
        parts.append("Search for jobs by each candidate's conditions, and keep to them. " + REPORT)
    if step.get("sources"):
        parts.append("Sources you may use: " + ", ".join(map(str, step["sources"])) + ".")
    if step.get("context") and not looks_for_jobs(step["instruction"]):
        parts.append(FORM_REPORT)
    if guide:
        parts.append(GUIDE + (GUIDE_DEFER if step.get("mode") == "defer" else "") + " " + secretspan.GUIDE + " " + replycheck.FORMAT)
    if step.get("trail"):
        parts.append("Steps before this one on this screen, newest first (the older, the shorter; the page may have changed since, so trust the screen over this): " + step["trail"])
    if step.get("previous"):
        parts.append("Previous attempt, stopped because a person was needed (a person has since dealt with it; carry on from what is on screen and do not redo what is done): " + str(step["previous"])[:HISTORY_LIMIT])
    return " ".join(parts)


class Trail:
    """What the last few steps did, for the next step on the same screen. A step's record is in parts, each with its own life (TRAIL_LIFE): after every
    step the parts that have outlived it are dropped whole, so the oldest records are only a status and a line, and the play-by-play goes first.
    Kept in the agent's memory only (never written out), and dropped when the desk is cleared, since the screen then starts over."""
    def __init__(self, life=TRAIL_LIFE):
        self.life, self.steps = life, []                   # newest first: {"status", and the parts "outcome", "result", "task", "actions", "flags" that are still alive}

    def add(self, task, status, text, last=(), deferred=(), warnings=()):
        text = " ".join(str(text).split())
        flags = "; ".join(p for p in (("needs a person: " + "; ".join(map(str, deferred))) if deferred else "", ("warnings: " + "; ".join(map(str, warnings))) if warnings else "") if p)
        record = {"status": status, "outcome": re.split(r"(?<=[.!?]) ", text, 1)[0][:TRAIL_OUTCOME], "result": text[:TRAIL_RESULT], "task": " ".join(str(task).split()),
                  "actions": "; ".join(map(str, list(last or ())[-3:])), "flags": flags}
        self.steps.insert(0, record)
        self.steps = [{k: v for k, v in r.items() if k == "status" or (v and self.life.get(k, 0) >= age)} for age, r in enumerate(self.steps, 1) if age <= max(self.life.values())]

    def text(self):
        lines = []
        for age, r in enumerate(self.steps, 1):
            what = r["result"] if "result" in r else r.get("outcome", "")      # the result holds the outcome: the one line is only for when the result is gone
            line = (f"task {r['task']!r}, " if "task" in r else "") + r["status"] + (f": {what}" if what else "")
            line += (f" [last actions: {r['actions']}]" if "actions" in r else "") + (f" [{r['flags']}]" if "flags" in r else "")
            lines.append(f"{age} step{'s' if age > 1 else ''} ago - {line}")
        return "\n".join(lines)


def note_last_step(step, result, path=LAST_STEP):
    """Keep the step that needs a person where the panel can offer a rerun of it; a step that ended any other way clears it."""
    try:
        if result["status"] != "needs_human":
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"stepId": step["id"], "runId": step.get("runId"), "instruction": step["instruction"], "at": time.time(), **result}, f)
    except OSError as exc:
        print("could not write the last step:", type(exc).__name__, flush=True)


class AppRun:
    """`Live run` started through macOS `open`, so it runs as Live.app itself and the permissions granted to Live.app apply. A child of this
    script would get the permissions of the program that started the script (Terminal, python), which are not Live's. Output goes to a private
    file that is read as it grows. The key goes as `--env LIVE_KEY=<key>`: `open` does not pass a bare `--env LIVE_KEY` on (Live then sends an empty key and the
    relay hangs up), so for the length of the run the key is in this user's process list, like the relay address next to it. It is a per-server key."""

    def __init__(self, app, args, key, relay):
        self.dir = Path(tempfile.mkdtemp(prefix="agentd"))
        self.out = self.dir / "out.txt"
        self.out.touch(mode=0o600)
        self.match = f"{app}/Contents/MacOS/Live run --relay {relay}"
        self.errors = self.dir / "open.txt"            # what `open` itself says (it cannot launch the app, the app is damaged, ...)
        with open(self.errors, "w") as err:
            self.p = subprocess.Popen(["/usr/bin/open", "-n", "-W", "-a", str(app), "--stdout", str(self.out), "--stderr", str(self.out), "--env", f"LIVE_KEY={key}", "--args", *args],
                                      stdout=subprocess.DEVNULL, stderr=err)

    returncode = property(lambda self: self.p.returncode)

    def poll(self):
        return self.p.poll()

    def wait(self):
        return self.p.wait()

    def _signal(self, name):
        subprocess.run(["/usr/bin/pkill", f"-{name}", "-f", self.match], capture_output=True)

    def terminate(self):
        self._signal("TERM")
        self.p.terminate()

    def kill(self):
        self._signal("KILL")
        self.p.kill()

    def gone(self):
        """AH-601-11: `open` has ended and no process of this run is left (the process list is asked, not trusted to `open`)."""
        return self.p.poll() is not None and subprocess.run(["/usr/bin/pgrep", "-f", self.match], capture_output=True).returncode != 0

    def lines(self):
        pos, rest = 0, ""
        while True:
            finished = self.p.poll() is not None
            with open(self.out, errors="replace") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            rest += chunk
            *whole, rest = rest.split("\n")
            yield from whole
            if finished and not chunk:
                if rest:
                    yield rest
                if pos == 0:                                    # Live printed nothing: say why `open` ended
                    said = self.errors.read_text(errors="replace").strip()
                    yield f"Live did not start (open exit {self.p.returncode}){': ' + said if said else ''}"
                return
            time.sleep(0.2)

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def permanent(exc):
    """A refusal that sending again will not change (a 4xx other than 'too early' and 'slow down'): the report is dropped, not kept."""
    return isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500 and exc.code not in (408, 429)


def test_options():
    """Test only (AH-604-6): ~/live/inject.json, a JSON list of replies, makes the model server answer the first turn with them instead of the model. Used once: the file is renamed to inject.used.json."""
    f = Path(os.environ.get("LIVE_INJECT", str(Path.home() / "live" / "inject.json")))
    try:
        replies = json.loads(f.read_text())
        f.rename(f.with_suffix(".used.json"))
    except (OSError, ValueError):
        return {}
    return {"inject_replies": [str(r) for r in replies][:6]} if isinstance(replies, list) else {}


def new_session_id():
    """One id per connection to the model: "live" and 8 hex characters. It goes to the model server as the session option session_id and to the backend with every report."""
    return "live" + secrets.token_hex(4)


class Outbox:
    """What the backend could not take, kept in files on this Mac (one per request, oldest first) and sent again once it answers: turn batches, screenshots and
    the result of a step. The backend ignores a turn it already has (same step, session and turn), so a resend never makes a duplicate. While it is down, the
    failure is noticed once and the next tries wait a little longer each time (up to 15 s), so a step is never held up by it."""

    def __init__(self, folder=OUTBOX, clock=time.time):
        self.dir, self.clock, self.retry_at, self.fails = Path(folder), clock, 0.0, 0
        self.lock, self.flushing, self.seq = threading.Lock(), threading.Lock(), 0

    def files(self):
        try:
            return sorted(self.dir.glob("*.json"))
        except OSError:
            return []

    def count(self):
        return len(self.files())

    def put(self, path, body):
        with self.lock:
            try:
                self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                files = self.files()
                if len(files) >= OUTBOX_FILES:
                    files[0].unlink(missing_ok=True)       # a backend that stays away for days: the oldest report goes first
                self.seq += 1
                name = self.dir / f"{time.time_ns():020d}-{self.seq:05d}.json"
                tmp = name.with_suffix(".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump({"path": path, "body": body, "at": self.clock()}, f)
                os.replace(tmp, name)
            except OSError as exc:
                print("could not keep a report on this Mac:", type(exc).__name__, flush=True)

    def down(self, exc):
        if not self.fails:
            print(f"backend not reachable ({why(exc)}): reports are kept in {self.dir} and sent when it answers", flush=True)
        self.fails += 1
        self.retry_at = self.clock() + min(2 * self.fails, 15)

    def up(self):
        if self.fails:
            print("backend answers again: sending the kept reports", flush=True)
        self.fails, self.retry_at = 0, 0.0

    def prune(self):
        """Drop what is older than OUTBOX_DAYS (a step nobody waits for any more). -> how many."""
        old = 0
        for f in self.files():
            try:
                if self.clock() - json.loads(f.read_text()).get("at", 0) > OUTBOX_DAYS * 86400:
                    f.unlink(missing_ok=True)
                    old += 1
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
        return old

    def flush(self, api, on_reply=None):
        """Send the kept reports, oldest first, until one cannot be sent. -> how many went."""
        if self.clock() < self.retry_at or not self.flushing.acquire(blocking=False):
            return 0
        sent = 0
        try:
            for f in self.files():
                try:
                    item = json.loads(f.read_text())
                except (OSError, ValueError):
                    f.unlink(missing_ok=True)
                    continue
                try:
                    reply = api.send(item["path"], item["body"])
                except (OSError, ValueError) as exc:
                    if permanent(exc):
                        print(f"dropped a kept report for {item['path']}: {why(exc)}", flush=True)
                        f.unlink(missing_ok=True)
                        continue
                    self.down(exc)
                    break
                f.unlink(missing_ok=True)
                self.up()
                sent += 1
                if on_reply:
                    on_reply(item["path"], reply)
        finally:
            self.flushing.release()
        if sent:
            print(f"sent {sent} kept report(s)", flush=True)
        return sent

    def deliver(self, api, path, body, on_reply=None):
        """Send one report now, after the kept ones; when the backend cannot take it (or is being given a rest) keep it. -> whether it was sent."""
        if self.clock() >= self.retry_at:
            self.flush(api, on_reply)
            if not self.count():
                try:
                    reply = api.send(path, body)
                except (OSError, ValueError) as exc:
                    if permanent(exc):
                        print(f"report for {path} refused: {why(exc)}", flush=True)
                        return False
                    self.down(exc)
                else:
                    self.up()
                    if on_reply:
                        on_reply(path, reply)
                    return True
        self.put(path, body)
        return False


def turn_record(rec):
    """The turn as the backend stores it, from what the model server sent the app (live/session.py, wire.ctrl(turn=...)). Its times are ms on the server's clock."""
    text = str(rec.get("text") or "")
    m = COMMAND.search(text)
    base = max(rec.get("got") or 0, rec.get("p") or 0)           # when the picture the answer is for was in hand: what the Live panel measures "answers in" from
    since = lambda v: round(v - base) if isinstance(v, (int, float)) and base and v >= base else None
    rtt = rec.get("rtt")
    rejected = [{"attempt": r.get("attempt"), "text": clip(str(r.get("text") or ""), 500), "why": str(r.get("why") or "")[:200]} for r in rec.get("rejected") or [] if isinstance(r, dict)]
    return {"turn": int(rec.get("n") or 0), "attempts": int(rec.get("attempts") or 1), "command": clip(m.group(0) if m else text, 600),
            "thought": clip(" ".join(str(rec.get("thought") or "").split()), TURN_THOUGHT), "frame": rec.get("frame"), "firstTokenMs": since(rec.get("first")),
            "totalMs": since(rec.get("end")), "roundTripMs": round(rtt) if isinstance(rtt, (int, float)) else None, "executed": False, "repeat": 1, "rejected": rejected}


def is_noop(turn):
    return turn["command"].strip() == "«noop!»" and not turn["rejected"] and turn["attempts"] == 1


class TurnReporter:
    """Sends the turns of one Live run (one connection to the model, one session id) to the backend: a batch every TURN_SECONDS, at once for a turn that ends the
    run or asks a person, for an error, and at the end of the run. Waiting turns (noop!) that follow each other are one turn with `repeat` = how many. A screenshot
    (only on an error or a hand-over to a person) goes after its turn. What the backend does not take goes to the Outbox. It only pulls: the answer to a batch can ask for a stop."""

    def __init__(self, api, outbox, step_id, session_id, name, on_stop=None, clock=time.time):
        self.api, self.outbox, self.step_id, self.session_id, self.name, self.on_stop, self.clock = api, outbox, step_id, session_id, name, on_stop, clock
        self.span, self.hidden = secretspan.Span(), set()      # turns with a one-time code: nothing but their number and times leaves the Mac
        self.lock = threading.RLock()
        self.dirty, self.tail, self.urgent, self.last = [], None, False, clock()       # turns still to send (in order), the newest turn, whether to send now, when the last batch went
        self.seen, self.errors, self.sent, self.shots, self.rtts, self.connect_rtt = set(), set(), set(), [], [], None
        self.unsure = []                                       # turns sent before their action line was seen
        self.done, self.thread = threading.Event(), None

    path = property(lambda self: f"/agent/steps/{self.step_id}/turns")

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.done.wait(0.25):
            try:
                self.tick()
            except Exception as exc:                           # a report that cannot be made must never end the step
                print("turn report failed:", type(exc).__name__, exc, flush=True)

    def add_json(self, text):
        try:
            rec = json.loads(text)
        except ValueError:
            return
        if isinstance(rec, dict):
            self.add(rec)

    def add(self, rec):
        turn = turn_record(rec)
        if self.span.feed(rec.get("text")):
            turn.update(command="", thought="", rejected=[], attempts=1, frame=None, secret=True)
            self.hidden.add(turn["turn"])
        with self.lock:
            if isinstance(rec.get("rtt"), (int, float)):
                self.rtts.append(rec["rtt"])
            if self.tail is not None and is_noop(turn) and is_noop(self.tail):
                self.tail["repeat"] += 1                       # waiting again: the same turn, once more
                if not any(t is self.tail for t in self.dirty):
                    self.dirty.append(self.tail)
                return
            turn["_at"] = self.clock()
            self.tail = turn
            self.dirty.append(turn)
            if URGENT.search(turn["command"]):
                self.urgent = True

    def saw_action(self, n):
        with self.lock:
            self.seen.add(n)

    def error(self, n):
        with self.lock:
            self.errors.add(n)
            self.urgent = True

    def shot(self, n, kind, path):
        with self.lock:
            if n in self.hidden:                               # a picture of a turn with a code is never kept or sent
                Path(path).unlink(missing_ok=True)
                return
            self.shots.append({"turn": n, "kind": kind, "path": path, "at": self.clock()})
            self.urgent = True

    def median_rtt(self):
        """The round trip to the model in ms: the middle one of the turns' (measured on the server), else the one of the connection."""
        r = sorted(self.rtts)
        return round(r[len(r) // 2]) if r else round(self.connect_rtt) if self.connect_rtt else None

    def body(self, turns):
        out = []
        for t in turns:
            row = {k: v for k, v in t.items() if not k.startswith("_")}
            row["executed"] = t["turn"] in self.seen and t["turn"] not in self.errors
            out.append(row)
        return {"name": self.name, "sessionId": self.session_id, "turns": out}

    def reply(self, path, answer):
        if path == self.path and isinstance(answer, dict) and answer.get("stopRequested") and self.on_stop:
            self.on_stop()

    def tick(self, final=False):
        """Send what is due. final: the run is over, everything goes now."""
        with self.lock:
            now = self.clock()
            if not (final or self.urgent or now - self.last >= TURN_SECONDS):
                return
            ready = []
            for t in self.dirty:
                if not (final or self.urgent or t["turn"] in self.seen or t["turn"] in self.errors or now - t["_at"] >= READY_SECONDS):
                    break                                      # in order: a turn waits for the ones before it (and for its action line, unless it is urgent)
                ready.append(t)
            batch, self.dirty = ready[:TURN_BATCH], ready[TURN_BATCH:] + self.dirty[len(ready):]
            if final:                                          # a turn sent before its action line was seen is sent again if the line came after (the backend updates `executed`)
                batch += [t for t in self.unsure if t["turn"] in self.seen and t["turn"] not in self.errors and not any(t is b for b in batch)]
                self.unsure = []
            else:
                self.unsure += [t for t in batch if t["turn"] not in self.seen and t["turn"] not in self.errors]
            self.sent |= {t["turn"] for t in batch}
            shots = [s for s in self.shots if final or s["turn"] in self.sent or now - s["at"] >= 10]
            self.shots = [s for s in self.shots if s not in shots]
            self.last, self.urgent = now, bool(self.dirty and any(URGENT.search(t["command"]) for t in self.dirty))
            body = self.body(batch) if batch else None
        if body:
            self.outbox.deliver(self.api, self.path, body, self.reply)
        else:
            self.outbox.flush(self.api, self.reply)            # nothing new: still the time to send what was kept
        for s in shots:
            self.send_shot(s)

    def send_shot(self, s):
        try:
            data = Path(s["path"]).read_bytes()
            Path(s["path"]).unlink(missing_ok=True)
        except OSError:
            return
        if data and len(data) <= SHOT_BYTES:
            self.outbox.deliver(self.api, f"/agent/steps/{self.step_id}/screenshots", {"name": self.name, "sessionId": self.session_id, "turn": s["turn"], "kind": s["kind"],
                                                                                      "jpegBase64": base64.b64encode(data).decode()}, self.reply)

    def spool(self):
        """Keep what is not sent yet in the Outbox (the agent is being stopped)."""
        with self.lock:
            batch, self.dirty = self.dirty, []
        if batch:
            self.outbox.put(self.path, self.body(batch))

    def close(self):
        """The run is over: stop the thread and send everything that is left."""
        self.done.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=SEND_TIMEOUT + 5)
        self.tick(final=True)
        while self.dirty:                                      # more than one request's worth
            self.tick(final=True)


def form_too_old(step, now=None):
    """AH-600-3: a submit step carries when the form was filled (`filledAt`, ISO time) and how long that stays good (`maxAgeMinutes`). Older: nothing is pressed."""
    when, limit = step.get("filledAt"), step.get("maxAgeMinutes")
    if not when or not limit:
        return False
    try:
        then = datetime.datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return (now - then).total_seconds() > float(limit) * 60


def probe_report(step, result, browser, reader, send_picture, sleep):
    """AH-600-3 session probe: after the model moved Next / Back on a multi-step form, reload the page the way a person would and read every field again, so the
    server learns whether this ATS kept the values. Never reloads while a CAPTCHA is on the page (the challenge would be lost) and never touches Submit."""
    if reader.captcha_present(browser):
        return {**result, "status": "needs_human", "reason": "captcha", "partial": True, "text": "The page was not reloaded: a CAPTCHA is on it and a reload would lose the challenge."}
    if not reader.reload_page(browser):
        return {**result, "status": "needs_human", "reason": "other", "partial": True, "text": "The page could not be reloaded (is JavaScript from Apple Events allowed in the browser?)."}
    sleep(4)
    if reader.session_lost(browser):
        return {**result, "status": "needs_human", "reason": "session", "partial": True, "text": "After the reload the page asks to sign in again: the session of this form ended."}
    observed = reader.read_form(browser)
    if send_picture:
        data = reader.take_picture()
        if data:
            send_picture("filled", formread.picture_body("filled", data))
    return {**result, "observed": observed or []}


def stage3_report(step, result, reader=formread, send_picture=None, sleep=time.sleep):
    """AH-600-3: the step's result with what the page itself shows. After a fill (`observe`) every field is read back out of the browser, so the server compares what the form
    holds, never what the small model says it typed; after a submit (`submitOnly`) the page must show the site's own confirmation. When the page cannot be read, or shows no
    confirmation, the step needs a person: nothing is ever reported as filled or submitted on the model's word."""
    if result.get("status") != "done" or not (step.get("observe") or step.get("submitOnly")):
        return result
    browser = step.get("front") or APPLY_BROWSER
    if step.get("probe"):
        return probe_report(step, result, browser, reader, send_picture, sleep)

    def picture(kind):                                         # the page as it stands, for the Slack message: a missing picture never changes the result
        data = reader.take_picture() if send_picture else None
        if data:
            send_picture(kind, formread.picture_body(kind, data))

    if step.get("observe"):
        picture("filled")
        observed = reader.read_form(browser)
        if not observed:
            return {**result, "status": "needs_human", "reason": "other", "partial": True, "text": "The form could not be read back from the page (is JavaScript from Apple Events allowed in " + browser + "?), so it cannot be checked."}
        result = {**result, "observed": observed}
    if step.get("submitOnly"):
        picture("submitted")
        confirmation = reader.read_confirmation(browser)
        if not confirmation and reader.session_lost(browser):                # the form timed out the person: the backend fills it again once
            return {**result, "status": "needs_human", "reason": "session", "partial": True, "text": "The session of the form ended before it was submitted (sign-in page or a session expired text). Nothing was sent."}
        if not confirmation:
            return {**result, "status": "needs_human", "reason": "other", "partial": True, "text": "The page does not show that the application was sent. A person checks the form."}
        result = {**result, "submitted": True, "confirmation": confirmation}
    return result


def with_trip(result):
    """The result as posted: with the model's round trip and the session in its text, so the Slack message carries them."""
    ms, sid = result.get("roundTripMs"), result.get("sessionId")
    if not ms and not sid:
        return result
    note = "Model round trip " + (f"{ms} ms" if ms else "unknown") + (f", session {sid}" if sid else "")
    text = str(result.get("text") or "")
    return {**result, "text": (text + "\n" if text else "") + note}


class Agent:
    more = None                                           # the candidate's text the model may still ask for (More), for the step that is running
    def __init__(self, backend, live_bin, size, sync=True, launch="app", browser=None, apply_browser=None):
        self.api, self.live_bin, self.size, self.sync, self.launch = backend, live_bin, size, sync, launch
        self.browser = browser                                 # None: leave the desk alone around a session
        self.apply_browser = apply_browser                     # fills application forms; the desk reset leaves it alone (None: forms are filled in self.browser)
        self.session = UNSEEN                                  # a session is the life of one model server: (relay, key) while it is ready, None while it is not
        self.desk = threading.Lock()                           # clearing the desk takes seconds; a step waits for it rather than racing it
        self.board = Clipboard()
        self.step_id, self.proc, self.stopped = None, None, False
        self.stop_lock = threading.Lock()
        self.stop_done = threading.Event()                     # set when a stop has finished its work (Live gone, keys let go): the step is not reported before
        self.stop_by, self.stop_at, self.stop_seconds, self.live_gone = None, None, None, True     # AH-601-11: who stopped the step, when this Mac learned of it, how long until Live was gone, whether it was confirmed gone
        self.trail = Trail()                                   # what the last steps did, for the next one
        self.reachable = None                                  # None until the first heartbeat; then whether the backend answered
        self.outbox = Outbox()                                 # reports the backend could not take, sent again when it can
        self.reporter = None                                   # the TurnReporter of the Live run in progress

    def request_stop(self, by="admin"):
        """The backend asked for a stop (the stop request that is kept open, the heartbeat or the answer to a turn report): see stop_now."""
        self.stop_now(by)

    def begin(self, step):
        """A step was claimed: from here a stop is seen, even before Live starts (the desk is cleared and the browser opened first, which takes seconds)."""
        self.step_id, self.stopped = step["id"], False
        self.stop_by, self.stop_at, self.stop_seconds, self.live_gone = None, None, None, True
        self.stop_done.clear()

    def stop_now(self, by="admin"):
        """AH-601-11: end the step now. Live gets the stop signal (it lets go of every key and mouse button itself, then exits), is killed when still there
        after STOP_GRACE_SECONDS, and is confirmed gone before anything is reported. After a kill it cannot have let go, so a blind release follows.
        Safe to call from any thread, more than once: only the first call does the work. With no Live running yet the flag alone is enough: nothing starts after it."""
        with self.stop_lock:
            if not self.step_id or self.stopped:
                return
            self.stopped, self.stop_by, self.stop_at = True, by, time.time()
            proc = self.proc
        print(f"stop requested for step {self.step_id} ({by}): " + ("ending Live" if proc else "Live has not started, it will not"), flush=True)
        try:
            if proc is not None:
                self.end_live(proc)
            else:
                self.stop_seconds = 0.0
        finally:
            self.stop_done.set()

    def end_live(self, proc):
        gone = lambda: proc.gone() if hasattr(proc, "gone") else proc.poll() is not None
        began, killed = time.time(), False
        try:
            proc.terminate()
            while time.time() - began < STOP_GRACE_SECONDS and not gone():
                time.sleep(0.02)
            if not gone():
                killed = True
                print(f"step {self.step_id}: Live was still there after {STOP_GRACE_SECONDS:.0f} s, killing it", flush=True)
                proc.kill()
                until = time.time() + 0.5
                while time.time() < until and not gone():
                    time.sleep(0.02)
        except OSError as exc:
            print(f"step {self.step_id}: ending Live failed: {why(exc)}", flush=True)
        self.live_gone = bool(gone())
        self.stop_seconds = round(time.time() - (self.stop_at or began), 1)
        if killed:
            self.release_blind()
        print(f"step {self.step_id}: Live " + ("is gone" if self.live_gone else "is STILL RUNNING") + f" {self.stop_seconds} s after the stop", flush=True)

    def release_blind(self):
        """After a kill Live's own list of held keys is gone: Live's `release` command lets go of every key and button (best effort, a few seconds at most)."""
        try:
            if self.launch == "app":
                subprocess.run(["/usr/bin/open", "-n", "-W", "-a", str(self.live_bin.parents[2]), "--args", "release"], capture_output=True, timeout=5)
            else:
                subprocess.run([str(self.live_bin), "release"], capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"step {self.step_id}: the blind release failed: {why(exc)}", flush=True)

    def stop_fields(self):
        """What the stop adds to the step's report: who asked, seconds until Live was gone, whether it was confirmed gone."""
        return {"stoppedBy": self.stop_by or "admin", "secondsToStop": self.stop_seconds if self.stop_seconds is not None else 0.0, "liveGone": self.live_gone}

    def stop_result(self):
        by = self.stop_by or "admin"
        text = "Stopped on request." if by == "admin" else f"Stopped by the Mac: no answer from the backend for more than {SILENCE_STOP_SECONDS} s."
        return {"status": "stopped", "text": text, **self.stop_fields()}

    def stop_poll(self):
        """One round of the request that is kept open for a stop. True when it asked this Mac to stop."""
        sid = self.step_id
        if not sid or self.stopped:
            return None
        try:
            answer = self.api.call("/agent/stop-wait", {"name": self.api.name, "stepId": sid}, STOP_WAIT_SECONDS + 10)
        except (OSError, ValueError):
            return False                                       # the backend is away: the silence check decides, the heartbeat is the backup
        if answer.get("stop") and self.step_id == sid:
            self.stop_now("admin")
            return True
        return False

    def stop_watch(self):
        """AH-601-11: one request kept open to the backend, only for a stop. It does not wait for the 15 s heartbeat, which can be held up by anything else it does."""
        while True:
            ran = self.stop_poll()
            time.sleep(0.2 if ran is None else 1 if ran is False and self.api_resting_hint() else 0)

    def api_resting_hint(self):
        return time.time() - self.api.last_ok > 5              # the last answer is old: do not ask in a tight loop

    def silence_check(self, now=None):
        """AH-601-11: no answer from the backend for more than SILENCE_STOP_SECONDS while a step runs: stop, the same way. The report is kept and sent when it is back."""
        if self.step_id and not self.stopped and (now or time.time()) - self.api.last_ok > SILENCE_STOP_SECONDS:
            print(f"step {self.step_id}: the backend has not answered for {SILENCE_STOP_SECONDS} s, stopping", flush=True)
            self.stop_now("backend silent")
            return True
        return False

    def silence_watch(self):
        while True:
            time.sleep(1)
            self.silence_check()

    def stash(self):
        """The agent is being stopped: the turns not yet sent are kept for the next start."""
        if self.reporter:
            self.reporter.spool()

    def heartbeats(self):
        while True:
            try:
                answer = self.api.call("/agent/heartbeat", {"name": self.api.name, "stepId": self.step_id}, 15)
                if not self.reachable:
                    print(f"backend reachable: heartbeat ok as {self.api.name}" + ("" if self.reachable is None else " (recovered)"), flush=True)
                self.reachable = True
                if answer.get("stop") and self.step_id:
                    self.request_stop()
                if self.outbox.count():
                    self.outbox.flush(self.api)                # what the backend missed while it was away
            except (OSError, ValueError) as exc:
                if self.reachable is not False:
                    print("heartbeat failed:", why(exc), "(repeats are not logged until it recovers)", flush=True)
                self.reachable = False
            if self.sync or self.browser:
                try:
                    result = self.api.call("/agent/endpoint", {"name": self.api.name}, 20)
                    self.track_session(result)
                    did = apply_endpoint(result) if self.sync else None
                    if did in ("wrote", "removed"):
                        print(f"endpoint file {did}", flush=True)
                except (OSError, ValueError) as exc:
                    print("endpoint sync failed:", why(exc), flush=True)
            time.sleep(HEARTBEAT_SECONDS)

    def with_candidate(self, step):
        """(the step with the candidates' profiles and resumes added, None); or (the step, the result that ends it now) when a candidate cannot be fetched,
        is not found or is ambiguous (nothing runs with only some of the people asked for). Nothing is fetched when the step names no candidate or the
        backend already sent the facts. Several candidates share the model's room: each gets its part of the facts and of the resume text."""
        refs = candidate_refs(step)
        if not refs or step.get("context"):
            return step, None
        found, problems = [], []
        for ref in refs:
            try:
                answer = self.api.call("/agent/candidate", {"name": self.api.name, "ref": ref, "stepId": step["id"]}, 30)
            except (OSError, ValueError) as exc:
                print(f"step {step['id']}: fetching the candidate failed:", why(exc), flush=True)
                return step, {"status": "failed", "text": f"Could not fetch the candidate {ref!r} from the backend ({why(exc)})."}
            profile = answer.get("candidate") or {}
            if answer.get("found") == "many" or (answer.get("found") != "none" and not profile and answer.get("matches")):
                options = "; ".join(f"{m.get('name', '?')} ({m.get('email') or m.get('id', '?')})" for m in (answer.get("matches") or [])[:5])
                problems.append(f"More than one candidate matches {ref!r}: {options}. Say which one.")
            elif not profile:
                problems.append(f"No candidate matches {ref!r}. Give the candidate's id, full name or email.")
            else:
                found.append((ref, profile, answer))
        if problems:
            return step, {"status": "needs_human", "reason": "candidate", "text": " ".join(problems)}
        n = len(found)
        facts_limit, resume_limit = (FACTS_CHARS, RESUME_CHARS) if n == 1 else (max(FACTS_CHARS // n, 800), max(RESUME_CHARS // n, 1500))
        base = CANDIDATE_DIR / re.sub(r"\W", "_", str(step["id"]))
        context, resumes, letters, searches, files, file, downloads = {}, [], [], {}, [], None, 0
        for index, (ref, profile, answer) in enumerate(found):
            resume, letter = answer.get("resume") or {}, answer.get("coverLetter") or {}
            label = str(profile.get("name") or ref)
            if label in context or label in searches:      # two people with one name: the id tells them apart
                label = f"{label} ({profile.get('id') or ref})"
            if FULL_CONTEXT:                               # everything in the prompt (LIVE_CANDIDATE_FULL=1): the profile as the dashboard's Markdown, the resume and the letters as text
                if answer.get("markdown"):
                    facts = {k: str(profile[k]) for k in ("name", "email") if profile.get(k)}
                    facts["profile"] = str(answer["markdown"])[:facts_limit]
                else:
                    facts = candidate_facts(profile, facts_limit)
                text, letter_text = str(resume.get("text") or "")[:resume_limit], str(letter.get("text") or "")[:resume_limit // 2]
            else:                                          # only the cheat sheet: a small model does worse the more it has to read before the first action
                facts, text, letter_text = cheat_sheet(profile, answer.get("search"), max(CHEAT_CHARS // n, 500), eeo_facts(answer.get("markdown"))), "", ""
            if answer.get("search"):
                searches[label] = answer["search"]
            if n == 1:
                context = facts
            else:
                context[label] = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
            if text:
                resumes.append(text if n == 1 else f"[{label}]\n{text}")
            if letter_text:
                letters.append(f"[{label}, written for {letter.get('for') or 'one application'}]\n{letter_text}")
            folder = base if n == 1 else base / str(index + 1)
            mine = {"label": label}
            for kind, doc in (("resume", resume), ("coverLetter", letter)):
                if doc.get("url") and doc.get("filename"):
                    path = save_file(doc["url"], folder / kind, doc["filename"], self.api)
                    if path:
                        mine[kind] = str(path)
                        downloads += 1
            if letter.get("for"):
                mine["coverLetterFor"] = letter["for"]
            if len(mine) > 1:
                files.append(mine)
            if n == 1 and mine.get("resume"):
                file = mine["resume"]
        names = [] if n == 1 else list(context)
        self.more = None
        if n == 1 and not FULL_CONTEXT:                    # one candidate: the rest of their text can be asked for, a part at a time
            sections, hints = sections_of(found[0][2].get("markdown"), (found[0][2].get("resume") or {}).get("text") or "")
            more = More(sections, hints)
            if more.parts:
                self.more = more
        shown = len(json.dumps(context, ensure_ascii=False)) + sum(map(len, resumes)) + sum(map(len, letters))
        print(f"step {step['id']}: {n} candidate{'s' if n > 1 else ''} found: {sum(len(profile) for _, profile, _ in found)} profile fields, "
              f"{shown} characters given to the model ({'everything' if FULL_CONTEXT else 'cheat sheet only'}), "
              f"{downloads} file{'s' if downloads != 1 else ''} saved", flush=True)
        key = ",".join(sorted(str(profile.get("id") or ref) for ref, profile, _ in found))
        return {**step, "context": context, "resume": "\n\n".join(resumes), "resumeFile": file or "", "coverLetters": "\n\n".join(letters), "searches": searches,
                "files": files, "candidates": names, "candidateKey": key, "moreIndex": self.more.index() if self.more else ""}, None

    def finish(self, step, result, scrub=lambda t: t):
        """Report a finished step to the backend (and keep the panel's last-step file in step with it)."""
        self.more = None
        result = {k: (scrubbed(v, scrub) if isinstance(v, (list, dict)) else scrub(v)[:REPORT_CHARS] if isinstance(v, str) else v) for k, v in result.items() if k == "text" or v != []}
        note_last_step(step, result)
        shutil.rmtree(CANDIDATE_DIR / re.sub(r"\W", "_", str(step["id"])), ignore_errors=True)       # the resume file does not outlive its step
        if not self.outbox.deliver(self.api, f"/agent/steps/{step['id']}/complete", with_trip(result)):
            print(f"step {step['id']}: the result could not be sent; it is kept in {self.outbox.dir} and sent when the backend answers", flush=True)
        self.step_id = None
        print(f"step {step['id']} ({step['kind']}): {result['status']}" + (f" ({result['reason']})" if result.get("reason") else ""), flush=True)
        self.send_step_log(result["status"] + (f": {result['reason']}" if result.get("reason") else ""))

    def send_step_log(self, reason, offline=False):
        """AH-601: the step's log lines go to the backend in ONE post (through the outbox, so a backend that is away loses nothing). offline: only write it to the outbox
        folder, with no network call (the agent is being stopped, agent.sh gives it 5 s). The result of the step never waits for this and never fails on it."""
        taken = STEP_LOG.take()
        if not taken:
            return
        step_id, text, count, dropped = taken
        body = {"lines": text, "lineCount": count, "truncated": dropped, "reason": str(reason)[:80], "agent": self.api.name}
        path = f"/agent/steps/{step_id}/log"
        try:
            if offline:
                self.outbox.put(path, body)
            else:
                self.outbox.deliver(self.api, path, body)
        except Exception as exc:                           # a log must never break a step
            _print(time.strftime("%H:%M:%S"), f"step {step_id}: the log could not be sent ({type(exc).__name__})", flush=True)

    def run_work(self, step):
        """A `work` step (AH-601): the backend's list of small browser units, run one after another with Live. Every finished unit is saved on this Mac at once
        (a restart, or the same work sent again, carries on from the first unit without a result) and everything is uploaded when the list is done (in batches as it goes when the backend asks for them, rules.uploadEvery, then one last post with the rest),
        a stop was asked for or the time is up; only then is the local copy deleted. The backend keeps the permanent copy and does the parsing and the logic."""
        spec = step.get("work") if isinstance(step.get("work"), dict) else {}
        rules = spec.get("rules") if isinstance(spec.get("rules"), dict) else {}
        units, work_id = work.clean_units(spec.get("units")), spec.get("workId") or step["runId"]
        if not units:
            return self.finish(step, {"status": "failed", "text": "The work step had no usable units."})
        if self.stopped:
            return self.finish(step, self.stop_result())
        store = work.WorkStore(work_id)
        step = self.show(step)
        base = {k: step[k] for k in ("id", "relay", "key", "front") if k in step}
        kept = len(store.results())
        print(f"step {step['id']}: work {work_id}: {len(units)} units, {kept} already done on this Mac", flush=True)

        def run_unit(unit):
            if unit.get("kind") == "page":                     # a link to read: no model, the page text goes to the backend
                return pageread.read_page(unit["url"], browser=BROWSERS[0], links=bool(unit.get("links")), gap=unit.get("gap"), data=unit.get("data"))
            result, scrub = self.run_live({**base, "kind": "task", "instruction": unit["instruction"], "maxSeconds": unit["maxSeconds"], **({"pace": unit["pace"]} if unit.get("pace") else {})})
            return {"status": result["status"], "text": scrub(str(result.get("text") or "")), "reason": result.get("reason")}

        path, sent_ids, batches = f"/agent/steps/{step['id']}/work", set(), {"on": True}

        def flush():                                           # AH-601-13: the backend asked for batches: each one goes as soon as it is read, so nothing waits for the end
            if not batches["on"]:
                return
            body = work.upload_body(work_id, units, store, "partial", skip=sent_ids)
            if not body["results"]:
                return
            if self.post(path, body, retries=2) is None:       # not sent: no more batches for this step (they would slow the reading); the last upload carries everything not sent
                batches["on"] = False
                print(f"step {step['id']}: a batch could not be sent; the rest goes in the last upload", flush=True)
                return
            sent_ids.update(r["id"] for r in body["results"])

        reason = work.run_units(units, rules, store, run_unit, lambda: self.stopped, lambda text: self.post(f"/agent/steps/{step['id']}/events", {"text": text}), flush=flush)
        sent = self.post(path, work.upload_body(work_id, units, store, reason, skip=sent_ids), retries=5)
        if sent is None:                                       # not uploaded: the folder stays, and the backend sends the same work again
            return self.finish(step, {"status": "failed", "text": f"The work ended ({reason}) but the upload failed; the results are kept on this Mac."})
        text = work.summary(units, store, reason)
        store.clear()
        self.finish(step, {"status": "stopped", "text": text, **self.stop_fields()} if reason == "stopped" and self.stopped else {"status": "stopped" if reason == "stopped" else "done", "text": text})

    def run_step(self, step):
        if self.step_id != step["id"]:
            self.begin(step)                                    # (the loop has done it already; a step started directly has not)
        if step["kind"] == "work":
            return self.run_work(step)
        print(f"step {step['id']} ({step['kind']}) claimed, launching Live via {self.launch}", flush=True)
        if self.stopped:                                        # AH-601-11: a stop that came before anything started: nothing starts
            return self.finish(step, self.stop_result())
        if step.get("submitOnly") and form_too_old(step):
            return self.finish(step, {"status": "needs_human", "reason": "session", "partial": True, "text": "The form was filled in too long ago for its session to still be good, so Submit was not pressed. It is filled in again first."})
        step, early = self.with_candidate(step)
        if early:
            return self.finish(step, early)
        step = application_files(step, CANDIDATE_DIR / re.sub(r"\W", "_", str(step["id"])), backend=self.api)
        if self.stopped:
            return self.finish(step, self.stop_result())
        if self.browser and (step.get("clear") or step["kind"] == "clear"):    # the desk is cleared only when an admin says so (or when the model server comes or goes): what a person left on screen stays for the next step
            print(f"step {step['id']}: an admin asked for a clear desk", flush=True)
            self.clear(True)
            if step["kind"] == "clear":
                closed = bool(step.get("all") and self.apply_browser and osa(close_script(self.apply_browser)))
                return self.finish(step, {"status": "done", "text": "The desk was cleared: the browser was quit and opened fresh." + (f" The windows of {self.apply_browser} were closed too." if closed else "")})
        step = self.show(step)
        if self.stopped:
            return self.finish(step, self.stop_result())
        step = {**step, "trail": self.trail.text()}
        deadline = time.time() + step["maxSeconds"]
        clips = Clips(step.get("answers"), self.board) if step.get("answers") else None
        try:
            if clips:
                clips.take()
                step = {**step, **clips.fields(True)}
                print(f"step {step['id']}: {len(clips.short)} answers in the prompt, {len(clips.queue) + bool(clips.current)} to paste from the clipboard", flush=True)
            while True:
                if self.stopped:                                # a stop before every start and restart of Live, also in the loops for pasting and for more text
                    result, scrub = self.stop_result(), (lambda t: t)
                    break
                result, scrub = self.run_live(step)
                if self.stopped:
                    break
                if clips and clips.current and wants_next_paste(result):
                    remaining = int(deadline - time.time())
                    if remaining < 30:
                        result = {"status": "failed", "text": "The time ran out while the long texts were being pasted."}
                        break
                    if not clips.take():
                        result = {"status": "done", "text": "All the given texts are in."}
                        break
                    print(f"step {step['id']}: the next long text is on the clipboard ({len(clips.queue)} more)", flush=True)
                    self.post(f"/agent/steps/{step['id']}/events", {"text": "pasting the next long text"})
                    step = {**step, "maxSeconds": remaining, **clips.fields(False)}
                    continue
                more = self.more
                ask = need_of(result) if more else None
                if not ask or more is None:
                    break
                remaining = int(deadline - time.time())
                if remaining < 30:
                    result = {"status": "failed", "text": "The time ran out while the model was asking for more of the candidate's text."}
                    break
                reply = more.ask(ask)
                print(f"step {step['id']}: the model asked for more ({ask[:40]!r}): {'refused: ' + reply[:60] if reply else 'sent'}; {more.left} request(s) left", flush=True)
                self.post(f"/agent/steps/{step['id']}/events", {"text": f"asked for more of the candidate's text: {ask[:40]}"})
                step = {**step, "maxSeconds": remaining, **more.fields(reply)}
            if result["status"] != "stopped":
                self.trail.add(step["instruction"], result["status"], scrub(result.get("text", "")), result.get("lastActions"), [scrub(d) for d in result.get("deferred") or []], [scrub(w) for w in result.get("warnings") or []])
            if self.more:
                result = with_missing(result, self.more.missing)
            if clips and clips.queue:                          # a long text the model never got to: it is left for a person, said in the report
                result = with_missing(result, [a["label"] for a in clips.queue], "was not pasted")
            if result.get("status") == "done" and not str(result.get("text") or "").strip() and step.get("context"):
                result = {**result, "text": "Finished, but the model did not say which fields it filled in or left out. Check the form."}
            result = stage3_report(step, result, send_picture=lambda kind, body: self.post(f"/agent/steps/{step['id']}/shot", body))
            self.finish(step, result, scrub)
        finally:
            if clips:
                self.board.clear()                             # whatever ended the step, a candidate's text does not stay on the clipboard

    def run_live(self, step):
        """One Live run of the step: -> (what is reported for it, the function that hides the secrets)."""
        if self.stopped:                                       # AH-601-11: never start Live after a stop
            return self.stop_result(), (lambda t: t)
        secrets = [s for s in (step["key"],) if s]
        scrub = lambda t: re.sub("|".join(map(re.escape, secrets)), "***", t) if secrets else t
        args = ["run", "--relay", step["relay"], "--size", self.size, "--say", build_instruction(step, os.environ.get("LIVE_HUMAN_GUIDE") != "0", os.environ.get("LIVE_DEVICE_NOTE") != "0", step.get("front") or self.browser), "--seconds", str(step["maxSeconds"]), "--until-done"]
        sid, shots = new_session_id(), Path(tempfile.mkdtemp(prefix="agentshots"))
        args += ["--options", json.dumps({"session_id": sid, **({"pace": step["pace"]} if step.get("pace") else {}), **test_options()}), "--shots", str(shots)]      # the model server names the session by it; Live saves a picture on an error or a hand-over there
        reporter = self.reporter = TurnReporter(self.api, self.outbox, step["id"], sid, self.api.name, self.request_stop)
        reporter.start()
        lines, last_post, proc = [], 0.0, None
        pulse = {"at": None, "stalled": False, "blocked": None, "asked": False, "closed": False}  # when the latest action came (None before the first), whether it was too long ago, and whether circling() ended the run
        waited = time.time()
        with self.desk:                                        # the desk is ready before Live looks at it
            pass
        if time.time() - waited >= 1:
            print(f"step {step['id']} waited {time.time() - waited:.0f} s for the desk to be cleared", flush=True)
        began, actions = time.time(), 0
        try:
            if self.launch == "app":
                proc = self.proc = AppRun(self.live_bin.parents[2], args, step["key"], step["relay"])
                stream = proc.lines()
            else:
                proc = self.proc = subprocess.Popen([str(self.live_bin), *args], env={**os.environ, "LIVE_KEY": step["key"]}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                stream = proc.stdout
            if self.stopped:                                   # the stop came while Live was being launched: stop_now saw no process then, so end it here
                self.end_live(proc)
            watchdog = threading.Timer(step["maxSeconds"] + 45, proc.kill)
            watchdog.start()
            ended = threading.Event()

            def stall_watch():                                 # a model that has stopped acting (and said nothing final) is stuck: do not wait for the time limit
                while not ended.wait(5):
                    if pulse["at"] and pulse["asked"] and time.time() - pulse["at"] >= ASK_SECONDS and proc.poll() is None:
                        pulse["blocked"] = "asked"
                        print(f"step {step['id']}: the model asked a question and nobody can answer it, ending it", flush=True)
                        proc.terminate()
                        return
                    if pulse["at"] and time.time() - pulse["at"] >= STALL_SECONDS and proc.poll() is None:
                        pulse["stalled"] = True
                        print(f"step {step['id']}: no new action for {STALL_SECONDS} s, treating it as stuck", flush=True)
                        proc.terminate()
                        return
            threading.Thread(target=stall_watch, daemon=True).start()
            self.post(f"/agent/steps/{step['id']}/events", {"text": "starting Live on the Mac"})
            try:
                line_span = secretspan.Span()
                for raw in stream:
                    line = scrub(raw.rstrip())
                    if line.startswith(("TURN ", "TURNERR ", "SHOT ")):      # the app's record of a turn, an error it met, a picture it saved: for the report, not for the output below
                        word, _, rest = line.partition(" ")
                        first = rest.split(" ", 1)[0]
                        if word == "TURN":
                            reporter.add_json(rest)
                        elif word == "TURNERR" and first.isdigit():
                            reporter.error(int(first))
                        elif word == "SHOT" and first.isdigit() and len(rest.split(" ", 2)) == 3:
                            _, kind, path = rest.split(" ", 2)
                            reporter.shot(int(first), kind, path)
                        continue
                    shown = ACTION.match(line)
                    if shown and line_span.feed(shown.group(1)):       # the action line of a turn with a one-time code: neither the log, the events nor Slack get its words
                        line = re.sub(r"^(\s*\d+\s+\d+\s+).+$", r"\1[one-time code, not recorded]", line)
                    lines.append(line)
                    trip = TRIP.match(line)
                    if trip:
                        reporter.connect_rtt = float(trip.group(1))
                    seen = ACTION_N.match(line)
                    if seen:
                        reporter.saw_action(int(seen.group(1)))
                    if line.strip():
                        print(f"  live: {line.strip()[:160]}", flush=True)           # `agent.sh log -f` shows what Live is doing
                    if line.strip() == "closed" and not pulse["closed"] and not self.stopped and not any(END.search(x) or END_BARE.search(x) for x in lines):
                        pulse["closed"] = True                 # Live's session to the model closed with no done!/fail!: waiting STALL_SECONDS would only burn model time (runs 110, 114, 115)
                        print(f"step {step['id']}: the connection to the model closed after {actions} actions, ending it", flush=True)
                        proc.terminate()
                    if line.startswith("connected in"):
                        self.post(f"/agent/steps/{step['id']}/events", {"text": "connected to the model, waiting for its first action"})
                    m = ACTION.match(line)
                    actions += bool(m)
                    if m:
                        pulse["at"] = time.time()
                        pulse["asked"] = "«answer!" in m.group(1)
                        if is_fail(m.group(1)) and not pulse.get("ending"):
                            pulse["ending"] = True
                            threading.Timer(FAIL_GRACE, lambda: proc.poll() is None and proc.terminate()).start()
                        if actions >= LOOP_TURNS and actions % 2 == 0 and not pulse["blocked"]:
                            pulse["blocked"] = circling(lines)
                            if pulse["blocked"]:
                                print(f"step {step['id']}: the model is going nowhere ({pulse['blocked']}) after {actions} actions, ending it", flush=True)
                                proc.terminate()
                    if m and time.time() - last_post >= EVENT_SECONDS and not END.search(line) and not END_BARE.search(line):
                        last_post = time.time()
                        self.post(f"/agent/steps/{step['id']}/events", {"text": m.group(1)[:300]})
                proc.wait()
            finally:
                watchdog.cancel()
                ended.set()
                reporter.close()                               # the rest of the turns go now, and what the backend does not take is kept
            kind = parse_end(lines)[0]
            print(f"step {step['id']}: Live exited with code {proc.returncode} after {time.time() - began:.0f} s; {actions} model actions, "
                  f"result {kind or 'none'}{', stop was requested' if self.stopped else ''}", flush=True)
            if actions and not kind and not self.stopped:
                print(f"step {step['id']}: the model acted but never finished; if nothing happened on screen, check Live's permissions line above", flush=True)
            result = outcome(*parse_end(lines), self.stopped, tail_of(lines), actions, last_turns(lines), pulse["stalled"], pulse["blocked"], pulse["closed"])
            trip = reporter.median_rtt()
            if self.stopped:
                self.stop_done.wait(8)                         # Live is gone and the keys are let go before the step is reported as stopped
                result = {**result, "text": self.stop_result()["text"], **self.stop_fields()}
            result = {**result, "sessionId": sid, **({"roundTripMs": trip} if trip else {})}
            if result["status"] == "failed":
                print(f"step {step['id']} output (exit {proc.returncode}):", *lines[-8:], sep="\n  ", flush=True)
        except Exception as exc:                               # whatever it is, report the step and keep the agent alive
            print(f"step {step['id']} crashed: {type(exc).__name__}: {exc}", flush=True)
            result = {"status": "failed", "text": f"the agent could not run the step: {type(exc).__name__}"}
        finally:
            self.proc = None
            reporter.close()                                   # (again if Live never ran)
            self.reporter = None
            shutil.rmtree(shots, ignore_errors=True)
            if isinstance(proc, AppRun):
                proc.cleanup()
        return result, scrub

    def track_session(self, result):
        """A session is the life of the model server, not of a step or run: starting it is the heavy part, so steps that follow each other
        while it is up keep what is on screen. The desk is cleared when the server becomes ready (also when it comes back under a new key), when it goes,
        and when this agent starts, whatever the server is doing then: a server that was already up gets its fresh browser, one that is not gets an empty screen."""
        now = (result["relay"], result["key"]) if result.get("state") == "ready" and result.get("relay") and result.get("key") else None
        if now == self.session or not self.browser:
            self.session = now
            return
        first, self.session = self.session is UNSEEN, now
        print(("agent started, " if first else "") + ("model server ready: session starts" if now else "model server not ready: " + ("desk cleared" if first else "session over")), flush=True)
        threading.Thread(target=self.clear, args=(bool(now),), daemon=True).start()

    def enter_session(self, step):
        """A claimed step carries the model server's address, so the session it runs in is known at once. The heartbeat thread only notices a new session on its next
        round (up to HEARTBEAT_SECONDS later) and would then clear the desk in the middle of the step (run 46: Chrome was quit and reopened while the model was
        typing the job link). So the desk is cleared here, before Live starts, and the session is recorded so that thread finds nothing left to do."""
        now = (step.get("relay"), step.get("key"))
        if not self.browser or not now[0] or not now[1] or now == self.session:
            return
        first, self.session = self.session is UNSEEN, now
        print(("agent started, " if first else "") + "model server ready: session starts (seen from the claimed step)", flush=True)
        self.clear(True)

    def clear(self, open_browser):
        self.trail = Trail()                                   # a fresh screen: nothing of the steps before it applies
        with self.desk:
            clear_desk(self.browser, open_browser, KEEP_OPEN + [self.apply_browser] if self.apply_browser else KEEP_OPEN)

    def show(self, step):
        """The step with "front": the browser that is now in front for it. A step that fills a form (keepWindow) uses the apply browser and has the job link opened
        there in a new window; every other step uses the search browser. The browser is brought to the front over the other, which is left open behind it."""
        if not self.browser:
            return step
        want = self.apply_browser if step.get("keepWindow") and self.apply_browser else self.browser
        if want != self.browser and not installed(want):
            print(f"step {step['id']}: {want} is not installed, using {self.browser}", flush=True)
            want = self.browser
        url = str(step.get("jobUrl") or "")
        if step.get("keepWindow") and url.startswith("https://") and not step.get("submitOnly") and not step.get("probe"):      # a submit step works on the form already filled in: opening the link again would wipe it
            osa(open_script(want, url), 30)
            time.sleep(2)                                      # let the page start loading before the model takes its first look
        osa(front_script(want), 30)
        print(f"step {step['id']}: {want} is in front", flush=True)
        return {**step, "front": want}

    def post(self, path, body, retries=1):
        if path.endswith("/events") and self.api_resting():
            return None                                        # the backend is away: a status line is not worth holding the run up for
        for attempt in range(retries):
            try:
                return self.api.call(path, body, 20)
            except (OSError, ValueError) as exc:
                print(f"{path} failed:", why(exc), flush=True)
                if not isinstance(exc, urllib.error.HTTPError):
                    self.outbox.down(exc)
                time.sleep(2 * (attempt + 1))

    def api_resting(self):
        return self.outbox.clock() < self.outbox.retry_at

    def loop(self):
        gone = work.prune()
        if gone:
            print(f"deleted {gone} old work folder(s) of uploads that never went through", flush=True)
        old = self.outbox.prune()
        if old or self.outbox.count():
            print(f"{self.outbox.count()} report(s) kept on this Mac from before ({old} too old, dropped): sending them", flush=True)
        threading.Thread(target=self.heartbeats, daemon=True).start()
        threading.Thread(target=self.stop_watch, daemon=True).start()
        threading.Thread(target=self.silence_watch, daemon=True).start()
        delay, polls, since = 1, 0, time.time()
        while True:
            try:
                step = self.api.call("/agent/claim", {"name": self.api.name}, 40).get("step")
                delay, polls = 1, polls + 1
                if not step and time.time() - since >= IDLE_LOG_SECONDS:
                    print(f"waiting for work ({polls} claim polls, none had a step)", flush=True)
                    polls, since = 0, time.time()
            except (OSError, ValueError) as exc:
                print("claim failed:", why(exc), f"(retry in {delay} s)", flush=True)
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if step:
                STEP_LOG.start(step["id"])                      # AH-601: the step's lines are kept from here, for one upload when it ends
                print(f"claimed step {step['id']} of run {step['runId']}: {step['instruction'][:120]!r} (limit {step['maxSeconds']} s)", flush=True)
                try:
                    self.begin(step)                            # a stop is seen from here on, also while the desk is being cleared
                    self.enter_session(step)
                    self.run_step(step)
                finally:
                    self.send_step_log("ended without a report", offline=True)   # only when finish() did not send it already (take() gives it once)
                polls, since = 0, time.time()


def main():
    load_env(ROOT / ".env")
    env = os.environ
    missing = [n for n in ("LIVE_AGENT_URL", "LIVE_AGENT_KEY") if not env.get(n)]
    if missing:
        raise SystemExit("Missing settings: " + ", ".join(missing))
    if not env["LIVE_AGENT_URL"].startswith("https://"):
        raise SystemExit("LIVE_AGENT_URL must be https://<backend>/api/live")
    name = re.sub(r"[^\w.-]", "-", env.get("LIVE_AGENT_NAME") or socket.gethostname().split(".")[0])[:60]
    live_bin = Path(env.get("LIVE_BIN") or ROOT / "live/mac/Live.app/Contents/MacOS/Live")
    if not live_bin.exists():
        raise SystemExit(f"No Live binary at {live_bin}: build it (live/mac/bundle.sh) or set LIVE_BIN")
    # Through Live.app when it is an app bundle (macOS permissions are Live.app's); LIVE_LAUNCH=direct runs the binary as a child of this script.
    launch = env.get("LIVE_LAUNCH") or ("app" if live_bin.parents[1].name == "Contents" and Path("/usr/bin/open").exists() else "direct")
    print(f"agent {name} connecting to {env['LIVE_AGENT_URL']}", flush=True)
    macos = subprocess.run(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True).stdout.strip() if Path("/usr/bin/sw_vers").exists() else "?"
    print(f"settings: launch={launch} live={live_bin} size={env.get('LIVE_SIZE', '1280x736')} macOS={macos} python={sys.version.split()[0]} "
          f"browser={'off' if env.get('LIVE_CLEAR_DESK') == '0' else env.get('LIVE_BROWSER', 'Google Chrome')} endpoint_sync={'off' if env.get('LIVE_ENDPOINT_SYNC') == '0' else 'on'}", flush=True)
    agent = Agent(Backend(env["LIVE_AGENT_URL"], env["LIVE_AGENT_KEY"], name), live_bin, env.get("LIVE_SIZE", "1280x736"), env.get("LIVE_ENDPOINT_SYNC") != "0", launch,
                  None if env.get("LIVE_CLEAR_DESK") == "0" else env.get("LIVE_BROWSER", "Google Chrome"))
    wanted = env.get("LIVE_APPLY_BROWSER", APPLY_BROWSER)
    if agent.browser and wanted.lower() != "off" and wanted != agent.browser:
        agent.apply_browser = wanted

    def terminate(*_):                                         # live/agent.sh stop: do not leave a Live run behind
        if agent.proc and agent.proc.poll() is None:
            agent.proc.terminate()
        agent.stash()
        agent.send_step_log("the agent was stopped", offline=True)     # to the outbox on disk only: agent.sh stop gives this 5 s
        agent.board.clear()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    agent.board.clear()                                        # a text left on the clipboard by a run that was killed
    agent.loop()


if __name__ == "__main__":
    main()
