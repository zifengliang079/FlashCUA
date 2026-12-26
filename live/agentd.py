#!/usr/bin/env python3
"""The Mac side of the live operator: claims steps from the ElasticDash backend and runs each one with `Live run`.

    python3 live/agentd.py          (setup: live/README.md, "Run tasks from Slack")

This machine only connects out, to one HTTPS address, with one key. It holds no Slack, Anthropic or Modal credential: the backend decides what
to run and hands over the relay and key of the running server with each step.

  heartbeat (every 15 s; the answer says whether the run was stopped) | claim (waits up to 20 s for a step) -> Live run -> events -> complete

Settings come from the environment or the repository's .env: LIVE_AGENT_URL (https://<backend>/api/live), LIVE_AGENT_KEY.
Optional: LIVE_AGENT_NAME (default: this machine's name), LIVE_BIN, LIVE_SIZE (1280x736).
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
END = re.compile(r'\b(done|fail)!"((?:[^"\\]|\\.)*)"')
ACTION = re.compile(r"^\s*\d+\s+\d+\s+(.+)$")
HEARTBEAT_SECONDS, EVENT_SECONDS = 15, 5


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


def step_result(kind, text, stopped):
    """The status and text reported for a finished step."""
    if stopped:
        return "stopped", "Stopped on request."
    if kind == "done":
        return "done", text
    if kind == "fail":
        return ("needs_human", text[6:].strip() or text) if text.lower().startswith("human:") else ("failed", text)
    return "failed", "Ended without a result (time limit, or the connection was lost)."


class Agent:
    def __init__(self, backend, live_bin, size):
        self.api, self.live_bin, self.size = backend, live_bin, size
        self.step_id, self.proc, self.stopped = None, None, False

    def heartbeats(self):
        while True:
            try:
                if self.api.call("/agent/heartbeat", {"name": self.api.name, "stepId": self.step_id}, 15).get("stop") and self.step_id:
                    self.stopped = True
                    if self.proc and self.proc.poll() is None:
                        self.proc.terminate()
            except (OSError, ValueError) as exc:
                print("heartbeat failed:", type(exc).__name__, flush=True)
            time.sleep(HEARTBEAT_SECONDS)

    def run_step(self, step):
        self.step_id, self.stopped = step["id"], False
        secrets = [s for s in (step["key"],) if s]
        scrub = lambda t: re.sub("|".join(map(re.escape, secrets)), "***", t) if secrets else t
        cmd = [str(self.live_bin), "run", "--relay", step["relay"], "--size", self.size, "--say", step["instruction"],
               "--seconds", str(step["maxSeconds"]), "--until-done"]
        lines, last_post = [], 0.0
        try:
            proc = self.proc = subprocess.Popen(cmd, env={**os.environ, "LIVE_KEY": step["key"]}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            watchdog = threading.Timer(step["maxSeconds"] + 45, proc.kill)
            watchdog.start()
            try:
                for raw in proc.stdout:
                    line = scrub(raw.rstrip())
                    lines.append(line)
                    m = ACTION.match(line)
                    if m and time.time() - last_post >= EVENT_SECONDS and not END.search(line):
                        last_post = time.time()
                        self.post(f"/agent/steps/{step['id']}/events", {"text": m.group(1)[:300]})
                proc.wait()
            finally:
                watchdog.cancel()
            status, text = step_result(*parse_end(lines), self.stopped)
        except OSError as exc:
            status, text = "failed", f"could not run Live: {type(exc).__name__}"
        finally:
            self.proc = None
        self.post(f"/agent/steps/{step['id']}/complete", {"status": status, "text": scrub(text)[:4000]}, retries=5)
        self.step_id = None
        print(f"step {step['id']} ({step['kind']}): {status}", flush=True)

    def post(self, path, body, retries=1):
        for attempt in range(retries):
            try:
                return self.api.call(path, body, 20)
            except (OSError, ValueError) as exc:
                print(f"{path} failed:", type(exc).__name__, flush=True)
                time.sleep(2 * (attempt + 1))

    def loop(self):
        threading.Thread(target=self.heartbeats, daemon=True).start()
        delay = 1
        while True:
            try:
                step = self.api.call("/agent/claim", {"name": self.api.name}, 40).get("step")
                delay = 1
            except (OSError, ValueError) as exc:
                print("claim failed:", type(exc).__name__, f"(retry in {delay} s)", flush=True)
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if step:
                self.run_step(step)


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
    print(f"agent {name} connecting to {env['LIVE_AGENT_URL']}", flush=True)
    Agent(Backend(env["LIVE_AGENT_URL"], env["LIVE_AGENT_KEY"], name), live_bin, env.get("LIVE_SIZE", "1280x736")).loop()


if __name__ == "__main__":
    main()
