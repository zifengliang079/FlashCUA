#!/usr/bin/env python3
"""The Mac side of the live operator: claims steps from the ElasticDash backend and runs each one with `Live run`.

    python3 live/agentd.py          (setup: live/README.md, "Run tasks from Slack")

This machine only connects out, to one HTTPS address, with one key. It holds no Slack, Anthropic or Modal credential: the backend decides what
to run and hands over the relay and key of the running server with each step.

  heartbeat (every 15 s; the answer says whether the run was stopped) | claim (waits up to 20 s for a step) -> Live run -> events -> complete

Settings come from the environment or the repository's .env: LIVE_AGENT_URL (https://<backend>/api/live), LIVE_AGENT_KEY.
Optional: LIVE_AGENT_NAME (default: this machine's name), LIVE_BIN, LIVE_SIZE (1280x736), LIVE_ENDPOINT_SYNC=0 (do not touch ~/live/endpoint.json),
LIVE_LAUNCH=direct (run the binary as a child of this script; by default it is started through Live.app so the permissions granted to Live.app apply).

The agent also keeps ~/live/endpoint.json, which the Live panel reads, in step with the server: the address while it is ready, no file otherwise.
"""
import json
import os
import re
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

ROOT = Path(__file__).resolve().parent.parent
END = re.compile(r'\b(done|fail)!"((?:[^"\\]|\\.)*)"')
ACTION = re.compile(r"^\s*\d+\s+\d+\s+(.+)$")
HEARTBEAT_SECONDS, EVENT_SECONDS = 15, 5
ENDPOINT = Path.home() / "live" / "endpoint.json"      # where the Live panel looks for the server
IDLE_LOG_SECONDS = 60                                  # while waiting for work, say so this often (shows the claim loop is alive)

_print = print


def print(*args, **kw):                                # every log line starts with the time (agentd.log has no other clock)
    _print(time.strftime("%H:%M:%S"), *args, **kw)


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

    def call(self, path, body, timeout=30):
        req = urllib.request.Request(self.url + path, method="POST", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r).get("result") or {}


def parse_end(lines):
    """('done'|'fail'|None, text) from the last done!"..."/fail!"..." the model said."""
    found = None
    for line in lines:
        for m in END.finditer(line):
            found = m
    if not found:
        return None, ""
    try:
        text = json.loads('"' + found.group(2) + '"')
    except ValueError:
        text = found.group(2)
    return found.group(1), text


def why(exc):
    """What went wrong, short: the HTTP status for an answer the backend refused (404 route missing, 401 key, 500 server), else the error type."""
    return f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__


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


def step_result(kind, text, stopped, tail=""):
    """The status and text reported for a finished step."""
    if stopped:
        return "stopped", "Stopped on request."
    if kind == "done":
        return "done", text
    if kind == "fail":
        return ("needs_human", text[6:].strip() or text) if text.lower().startswith("human:") else ("failed", text)
    return "failed", "Ended without a result (time limit, or the connection was lost)." + (f" Live said: {tail}" if tail else "")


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


class Agent:
    def __init__(self, backend, live_bin, size, sync=True, launch="app"):
        self.api, self.live_bin, self.size, self.sync, self.launch = backend, live_bin, size, sync, launch
        self.step_id, self.proc, self.stopped = None, None, False
        self.reachable = None                                  # None until the first heartbeat; then whether the backend answered

    def heartbeats(self):
        while True:
            try:
                answer = self.api.call("/agent/heartbeat", {"name": self.api.name, "stepId": self.step_id}, 15)
                if not self.reachable:
                    print(f"backend reachable: heartbeat ok as {self.api.name}" + ("" if self.reachable is None else " (recovered)"), flush=True)
                self.reachable = True
                if answer.get("stop") and self.step_id:
                    print(f"stop requested for step {self.step_id}: terminating Live", flush=True)
                    self.stopped = True
                    if self.proc and self.proc.poll() is None:
                        self.proc.terminate()
            except (OSError, ValueError) as exc:
                if self.reachable is not False:
                    print("heartbeat failed:", why(exc), "(repeats are not logged until it recovers)", flush=True)
                self.reachable = False
            if self.sync:
                try:
                    did = apply_endpoint(self.api.call("/agent/endpoint", {"name": self.api.name}, 20))
                    if did in ("wrote", "removed"):
                        print(f"endpoint file {did}", flush=True)
                except (OSError, ValueError) as exc:
                    print("endpoint sync failed:", why(exc), flush=True)
            time.sleep(HEARTBEAT_SECONDS)

    def run_step(self, step):
        self.step_id, self.stopped = step["id"], False
        print(f"step {step['id']} ({step['kind']}) claimed, launching Live via {self.launch}", flush=True)
        secrets = [s for s in (step["key"],) if s]
        scrub = lambda t: re.sub("|".join(map(re.escape, secrets)), "***", t) if secrets else t
        args = ["run", "--relay", step["relay"], "--size", self.size, "--say", step["instruction"], "--seconds", str(step["maxSeconds"]), "--until-done"]
        lines, last_post, proc = [], 0.0, None
        try:
            if self.launch == "app":
                proc = self.proc = AppRun(self.live_bin.parents[2], args, step["key"], step["relay"])
                stream = proc.lines()
            else:
                proc = self.proc = subprocess.Popen([str(self.live_bin), *args], env={**os.environ, "LIVE_KEY": step["key"]}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                stream = proc.stdout
            watchdog = threading.Timer(step["maxSeconds"] + 45, proc.kill)
            watchdog.start()
            self.post(f"/agent/steps/{step['id']}/events", {"text": "starting Live on the Mac"})
            try:
                for raw in stream:
                    line = scrub(raw.rstrip())
                    lines.append(line)
                    if line.strip():
                        print(f"  live: {line.strip()[:160]}", flush=True)           # `agent.sh log -f` shows what Live is doing
                    if line.startswith("connected in"):
                        self.post(f"/agent/steps/{step['id']}/events", {"text": "connected to the model, waiting for its first action"})
                    m = ACTION.match(line)
                    if m and time.time() - last_post >= EVENT_SECONDS and not END.search(line):
                        last_post = time.time()
                        self.post(f"/agent/steps/{step['id']}/events", {"text": m.group(1)[:300]})
                proc.wait()
            finally:
                watchdog.cancel()
            status, text = step_result(*parse_end(lines), self.stopped, tail_of(lines))
            if status == "failed":
                print(f"step {step['id']} output (exit {proc.returncode}):", *lines[-8:], sep="\n  ", flush=True)
        except Exception as exc:                               # whatever it is, report the step and keep the agent alive
            print(f"step {step['id']} crashed: {type(exc).__name__}: {exc}", flush=True)
            status, text = "failed", f"the agent could not run the step: {type(exc).__name__}"
        finally:
            self.proc = None
            if isinstance(proc, AppRun):
                proc.cleanup()
        self.post(f"/agent/steps/{step['id']}/complete", {"status": status, "text": scrub(text)[:4000]}, retries=5)
        self.step_id = None
        print(f"step {step['id']} ({step['kind']}): {status}", flush=True)

    def post(self, path, body, retries=1):
        for attempt in range(retries):
            try:
                return self.api.call(path, body, 20)
            except (OSError, ValueError) as exc:
                print(f"{path} failed:", why(exc), flush=True)
                time.sleep(2 * (attempt + 1))

    def loop(self):
        threading.Thread(target=self.heartbeats, daemon=True).start()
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
                print(f"claimed step {step['id']} of run {step['runId']}: {step['instruction'][:120]!r} (limit {step['maxSeconds']} s)", flush=True)
                self.run_step(step)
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
    agent = Agent(Backend(env["LIVE_AGENT_URL"], env["LIVE_AGENT_KEY"], name), live_bin, env.get("LIVE_SIZE", "1280x736"), env.get("LIVE_ENDPOINT_SYNC") != "0", launch)

    def terminate(*_):                                         # live/agent.sh stop: do not leave a Live run behind
        if agent.proc and agent.proc.poll() is None:
            agent.proc.terminate()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    agent.loop()


if __name__ == "__main__":
    main()
