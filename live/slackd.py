#!/usr/bin/env python3
"""Run tasks from a Slack channel. A message becomes a task for the Live agent on this Mac once Claude has judged and refined it and an allowed
person has approved it with a reaction.

    .slack_venv/bin/python live/slackd.py          (setup: live/README.md, "Run tasks from Slack")

Slack (Socket Mode: this machine only connects out) -> allowlist -> triage (`claude -p` with no tools) -> the refined task in a thread, ✅ to run or
❌ to cancel -> live/wake.py wakes the server (no Modal token) -> `Live run` here with the task -> the result in the thread.
"stop" in the channel ends the running task and the server; "status" says what is going on.

Settings come from the environment or the repository's .env: SLACK_APP_TOKEN, SLACK_BOT_TOKEN, SLACK_CHANNEL_ID, SLACK_MEMBER_ID (allowed people,
comma separated), LIVE_WAKE_URL, LIVE_WAKE_TOKEN. Optional: LIVE_BIN, SLACK_SIZE (1280x736), SLACK_MAX_SECONDS (300), LIVE_IDLE (5 minutes),
SLACK_TRIAGE (claude, or off to take the message as it is), SLACK_TRIAGE_MODEL, SLACK_AUTO_APPROVE (low: run low-risk tasks without a reaction).
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE = ROOT / "live"
GO, NO = "white_check_mark", "x"
RISKS = ("low", "medium", "high")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["perform", "task", "risk", "reason"],
          "properties": {"perform": {"type": "boolean"}, "task": {"type": "string"}, "risk": {"type": "string", "enum": list(RISKS)}, "reason": {"type": "string"}}}
END = re.compile(r'\b(done|fail)!"((?:[^"\\]|\\.)*)"')
APPROVAL_SECONDS = 15 * 60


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


class Config:
    def __init__(self, env):
        missing = [n for n in ("SLACK_APP_TOKEN", "SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID", "SLACK_MEMBER_ID", "LIVE_WAKE_URL", "LIVE_WAKE_TOKEN") if not env.get(n)]
        if missing:
            raise SystemExit("Missing settings: " + ", ".join(missing))
        self.app_token, self.bot_token = env["SLACK_APP_TOKEN"], env["SLACK_BOT_TOKEN"]
        if not self.app_token.startswith("xapp-") or not self.bot_token.startswith("xoxb-"):
            raise SystemExit("SLACK_APP_TOKEN must start with xapp- and SLACK_BOT_TOKEN with xoxb-")
        self.channel = env["SLACK_CHANNEL_ID"]
        self.allowed = {m.strip() for m in env["SLACK_MEMBER_ID"].split(",") if m.strip()}
        if not self.allowed or not all(re.fullmatch(r"[UW][A-Z0-9]+", m) for m in self.allowed):
            raise SystemExit("SLACK_MEMBER_ID must be member IDs (U...), comma separated")
        self.live_bin = Path(env.get("LIVE_BIN") or LIVE / "mac/Live.app/Contents/MacOS/Live")
        self.size = env.get("SLACK_SIZE", "1280x736")
        self.max_seconds = float(env.get("SLACK_MAX_SECONDS", "300"))
        self.idle = float(env.get("LIVE_IDLE", "5"))
        self.triage = env.get("SLACK_TRIAGE", "claude")
        self.model = env.get("SLACK_TRIAGE_MODEL", "claude-haiku-5-5")
        self.auto = env.get("SLACK_AUTO_APPROVE", "")
        if self.triage not in ("claude", "off") or self.auto not in ("", "low"):
            raise SystemExit("SLACK_TRIAGE is claude or off; SLACK_AUTO_APPROVE is empty or low")
        if not 0 < self.max_seconds <= 3600:
            raise SystemExit("SLACK_MAX_SECONDS must be between 0 and 3600")


def clean_text(text):
    """The plain text of a Slack message: links, mentions and entities resolved."""
    text = re.sub(r"<![^>]*>|<@[A-Z0-9]+>", "", text)
    text = re.sub(r"<[^>|]+\|([^>]+)>", r"\1", text)
    return html.unescape(re.sub(r"<([^>]+)>", r"\1", text)).strip()


def check_triage(obj):
    """The verdict if it is well formed, else a refusal that says so. Nothing the model returns is trusted as it is."""
    ok = (isinstance(obj, dict) and set(obj) == {"perform", "task", "risk", "reason"} and type(obj["perform"]) is bool and obj["risk"] in RISKS
          and isinstance(obj["task"], str) and isinstance(obj["reason"], str) and len(obj["task"]) <= 500 and len(obj["reason"]) <= 400)
    if not ok or (obj["perform"] and not obj["task"].strip()):
        return {"perform": False, "task": "", "risk": "high", "reason": "The triage answer was not usable, so nothing was started."}
    return obj


def triage(cfg, text):
    """Claude's verdict on a message. `claude -p` runs in an empty directory without tools, MCP servers, skills or settings (otherwise each call
    loads this machine's whole setup), and the message goes in on stdin so that it can never be read as a flag."""
    if cfg.triage == "off":
        return {"perform": True, "task": text[:400], "risk": "medium", "reason": "No triage: the message as it is."}
    claude = shutil.which("claude")
    if not claude:
        return {"perform": False, "task": "", "risk": "high", "reason": "Claude Code is not installed here, so the message could not be judged."}
    cmd = [claude, "-p", "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "project", "--no-session-persistence",
           "--model", cfg.model, "--system-prompt", (LIVE / "triage_prompt.txt").read_text(), "--output-format", "json", "--json-schema", json.dumps(SCHEMA)]
    try:
        with tempfile.TemporaryDirectory(prefix="triage") as cwd:
            out = subprocess.run(cmd, input=text, cwd=cwd, capture_output=True, text=True, timeout=90)
        answer = json.loads(out.stdout)
        return check_triage(answer.get("structured_output") or json.loads(answer["result"]))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return check_triage(None)


def summarize(lines):
    """(status, text, last actions) of a `Live run` transcript: its done!"..." or fail!"..." if it printed one."""
    status, text = "ended", ""
    for line in lines:
        m = END.search(line)
        if m:
            status = m.group(1)
            try:
                text = json.loads('"' + m.group(2) + '"')
            except ValueError:
                text = m.group(2)
    actions = [l.strip() for l in lines if re.match(r"\s*\d+\s+\d+\s+\S", l)][-8:]
    return status, text, actions


def wake(cfg, tmp):
    """Start the server (or find the running one) with live/wake.py; returns (relay, key). The key goes through a private file, never a command line."""
    endpoint = Path(tmp) / "endpoint.json"
    cmd = [sys.executable, str(LIVE / "wake.py"), "wake", "--idle", f"{cfg.idle:g}", "--hours", "1", "--endpoint", str(endpoint)]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=1900)
    if done.returncode:
        raise RuntimeError("The server did not start:\n" + done.stderr[-800:])
    data = json.loads(endpoint.read_text())
    endpoint.unlink(missing_ok=True)
    return data["relay"], data["key"]


class Operator:
    def __init__(self, cfg, web):
        self.cfg, self.web = cfg, web
        self.lock = threading.Lock()
        self.busy, self.proc, self.pending, self.seen = False, None, {}, []

    # -- Slack
    def say(self, text, thread=None):
        reply = self.web.chat_postMessage(channel=self.cfg.channel, text=text[:3500], thread_ts=thread)
        return reply["ts"]

    def react(self, ts, name):
        try:
            self.web.reactions_add(channel=self.cfg.channel, timestamp=ts, name=name)
        except Exception:
            pass                                                   # (a reaction that cannot be added is not worth a failure)

    def first_time(self, key):
        with self.lock:
            if key in self.seen:
                return False
            self.seen = (self.seen + [key])[-200:]
            return True

    # -- events
    def on_message(self, event):
        if event.get("channel") != self.cfg.channel or event.get("subtype") or event.get("bot_id") or event.get("user") not in self.cfg.allowed:
            return
        if event.get("thread_ts") not in (None, event.get("ts")):
            return                                                 # replies inside a thread are conversation, not commands
        text = clean_text(event.get("text", ""))
        if not text or not self.first_time(event["ts"]):
            return
        word = text.lower().strip(" .!")
        if word in ("stop", "cancel"):
            self.stop(event["ts"])
        elif word == "status":
            self.say(("Running a task." if self.busy else "Idle.") + f" {len(self.pending)} waiting for approval.", event["ts"])
        else:
            threading.Thread(target=self.propose, args=(event["ts"], text), daemon=True).start()

    def on_reaction(self, event):
        item = event.get("item", {})
        if item.get("type") != "message" or item.get("channel") != self.cfg.channel or event.get("user") not in self.cfg.allowed or event.get("reaction") not in (GO, NO):
            return
        with self.lock:
            proposal = self.pending.pop(item.get("ts"), None)
        if not proposal:
            return
        if time.time() - proposal["at"] > APPROVAL_SECONDS:
            self.say("That proposal expired. Send the request again.", proposal["thread"])
        elif event["reaction"] == NO:
            self.say("Cancelled.", proposal["thread"])
        else:
            self.start(proposal["thread"], proposal["task"])

    # -- the work
    def propose(self, ts, text):
        try:
            self.react(ts, "eyes")
            verdict = check_triage(triage(self.cfg, text))
            if not verdict["perform"]:
                self.say("Not started: " + verdict["reason"], ts)
            elif self.cfg.auto == "low" and verdict["risk"] == "low":
                self.start(ts, verdict["task"])
            else:
                note = f" ({verdict['reason']})" if verdict["reason"] else ""
                mine = self.say(f"*Task:* {verdict['task']}\n*Risk:* {verdict['risk']}{note}\nReact :{GO}: to run it or :{NO}: to cancel.", ts)
                with self.lock:
                    self.pending[mine] = {"task": verdict["task"], "thread": ts, "at": time.time()}
                    for stale in [k for k, p in self.pending.items() if time.time() - p["at"] > APPROVAL_SECONDS]:
                        del self.pending[stale]
                self.react(mine, GO)
                self.react(mine, NO)
        except Exception as exc:
            print("propose failed:", type(exc).__name__, flush=True)
            self.say("Something went wrong while judging that message.", ts)

    def start(self, thread, task):
        with self.lock:
            if self.busy:
                self.say("Busy with another task. Send this one again when it has finished.", thread)
                return
            self.busy = True
        threading.Thread(target=self.execute, args=(thread, task), daemon=True).start()

    def execute(self, thread, task):
        try:
            self.say("Starting the model server. After a long pause this can take a few minutes.", thread)
            with tempfile.TemporaryDirectory(prefix="slackd") as tmp:
                relay, key = wake(self.cfg, tmp)
                self.say("Server is up. Running the task.", thread)
                runs = Path.home() / "live" / "slack_runs"
                runs.mkdir(parents=True, exist_ok=True, mode=0o700)
                status, text, actions = self.run(relay, key, task, runs / (time.strftime("%Y%m%d-%H%M%S") + ".json"))
            head = {"done": ":white_check_mark: Done: ", "fail": ":x: Failed: "}.get(status, ":warning: Ended without a result (time limit, or the connection was lost). ")
            self.say(head + text + ("\n```\n" + "\n".join(actions) + "\n```" if actions else ""), thread)
        except Exception as exc:
            print("task failed:", type(exc).__name__, flush=True)
            self.say(":x: " + (str(exc)[-900:] if isinstance(exc, RuntimeError) else "The task could not be run."), thread)
        finally:
            self.busy, self.proc = False, None

    def run(self, relay, key, task, log):
        cmd = [str(self.cfg.live_bin), "run", "--relay", relay, "--size", self.cfg.size, "--say", task, "--seconds", f"{self.cfg.max_seconds:g}",
               "--until-done", "--log", str(log)]
        proc = self.proc = subprocess.Popen(cmd, env={**os.environ, "LIVE_KEY": key}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        watchdog = threading.Timer(self.cfg.max_seconds + 45, proc.kill)
        watchdog.start()
        try:
            lines = [l.rstrip() for l in proc.stdout]
            proc.wait()
        finally:
            watchdog.cancel()
        return summarize(lines)

    def stop(self, thread):
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()
        subprocess.Popen([sys.executable, str(LIVE / "wake.py"), "stop"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.say("Stopped the task and asked the server to stop.", thread)


def main():
    load_env(ROOT / ".env")
    cfg = Config(os.environ)
    if not cfg.live_bin.exists():
        raise SystemExit(f"No Live binary at {cfg.live_bin}: build it (live/mac/bundle.sh) or set LIVE_BIN")
    try:
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.response import SocketModeResponse
        from slack_sdk.web import WebClient
    except ImportError:
        raise SystemExit("Install slack_sdk: python3 -m venv .slack_venv && .slack_venv/bin/pip install -r live/requirements-slack.txt")
    web = WebClient(token=cfg.bot_token)
    web.auth_test()
    operator = Operator(cfg, web)
    handlers = {"message": operator.on_message, "reaction_added": operator.on_reaction}

    def listen(client, request):
        client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        if request.type == "events_api":
            event = request.payload.get("event", {})
            try:
                handlers.get(event.get("type"), lambda e: None)(event)
            except Exception as exc:
                print("event failed:", type(exc).__name__, flush=True)

    client = SocketModeClient(app_token=cfg.app_token, web_client=web)
    client.socket_mode_request_listeners.append(listen)
    client.connect()
    operator.say(f"Live operator online. Send a request, then react :{GO}: on my proposal to run it. `status` and `stop` work too.")
    print("listening; Ctrl-C to quit", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
