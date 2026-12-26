#!/usr/bin/env python3
"""Wake, check or stop the deployed Live server with no Modal token.

  LIVE_WAKE_URL=https://<workspace>--rt-live-wake-api.modal.run LIVE_WAKE_TOKEN=... python live/wake.py wake [--hours 1] [--idle 5] [--endpoint FILE]
  python live/wake.py status | stop

`wake` waits until the server is ready and prints {"relay", "key"}; --endpoint writes that to FILE, readable by its owner only
(the Mac panel reads ~/live/endpoint.json). Exit status 1 if the server did not come up.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request


def call(method, path, body=None):
    url, token = os.environ.get("LIVE_WAKE_URL", "").rstrip("/"), os.environ.get("LIVE_WAKE_TOKEN", "")
    if not url.startswith("https://") or not token:
        sys.exit("Set LIVE_WAKE_URL (https) and LIVE_WAKE_TOKEN")
    req = urllib.request.Request(url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path}: HTTP {e.code} {e.read().decode(errors='replace')[:300]}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["wake", "status", "stop"])
    p.add_argument("--hours", type=float, default=1)
    p.add_argument("--idle", type=float, default=5)
    p.add_argument("--endpoint")
    p.add_argument("--timeout", type=float, default=1800)
    a = p.parse_args()
    if a.action != "wake":
        print(json.dumps(call("GET" if a.action == "status" else "POST", "/" + a.action)))
        return
    r, t0, shown = call("POST", "/wake", {"hours": a.hours, "idle": a.idle}), time.time(), None
    while r["state"] != "ready":
        if r["state"] != shown:
            shown = r["state"]
            print(f"[{time.time() - t0:5.0f} s] {shown}", file=sys.stderr, flush=True)
        if r["state"] in ("stopped", "error") or time.time() - t0 > a.timeout:
            if r.get("error"):
                print(r["error"], file=sys.stderr)                 # as the lines it is, not as one escaped string
            sys.exit("not ready: " + json.dumps({k: v for k, v in r.items() if k not in ("key", "error")}))
        time.sleep(5)
        r = call("GET", "/status")
    print(f"[{time.time() - t0:5.0f} s] ready", file=sys.stderr, flush=True)
    out = {"relay": r["relay"], "key": r["key"]}
    if a.endpoint:
        fd = os.open(a.endpoint, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(out, f)
    print(json.dumps({"relay": out["relay"]} if a.endpoint else out))


if __name__ == "__main__":
    main()
