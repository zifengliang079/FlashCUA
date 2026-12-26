"""Wake Live from anywhere without a Modal token: an HTTPS endpoint that starts and stops the deployed rt-live server.

Deploy once with live/deploy.sh. Callers send `Authorization: Bearer <WAKE_TOKEN>` (the secret rt-live-wake) and never hold Modal credentials.
  POST /wake    start a server unless one is running; body {"hours": 1, "idle": 5} is optional
  GET  /status  {"state": starting | loading | ready | stopped | error, "relay", "key"}; poll it, loading takes minutes
  POST /stop    stop the running server
"""
import hashlib
import hmac
import os
import secrets
import time

import modal

app = modal.App("rt-live-wake", image=modal.Image.debian_slim(python_version="3.11").pip_install("fastapi[standard]==0.115.6"))
box = modal.Dict.from_name("rt-live-box", create_if_missing=True)
START = 900          # seconds a worker may take to appear (a GPU and the image) before the run counts as lost
LOST = 30            # seconds without a heartbeat from a running server


def view(run):
    """What a caller needs to know about one run."""
    if not run:
        return {"state": "stopped"}
    id, now = run["id"], time.time()
    get = lambda name: box.get(f"{id}/{name}")
    beat = get("beat")
    if get("error"):
        return {"state": "error", "run_id": id, "error": get("error")[-30000:]}
    if get("stopped") or (beat and now - beat > LOST) or (not beat and now - run["at"] > START):
        return {"state": "stopped", "run_id": id}
    state = "ready" if get("ready") else "loading" if get("relay") else "starting"
    out = {"state": state, "run_id": id}
    if get("relay"):
        out.update(relay=get("relay"), key=run["key"])
    return out


@app.function(secrets=[modal.Secret.from_name("rt-live-wake")])
@modal.asgi_app()
def api():
    from fastapi import Body, FastAPI, Header, HTTPException

    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def allow(authorization):
        want = os.environ.get("WAKE_TOKEN", "")
        got = (authorization or "").removeprefix("Bearer ")
        if not want or not hmac.compare_digest(got.encode(), want.encode()):
            raise HTTPException(401, "unauthorized")

    @web.get("/health")                                            # TEMPORARY: what secret this container holds, as a length and a short hash
    def health():
        want = os.environ.get("WAKE_TOKEN", "")
        return {"token_set": bool(want), "token_len": len(want), "token_sha": hashlib.sha256(want.encode()).hexdigest()[:8]}

    @web.post("/wake")
    def wake(body: dict = Body(default=None), authorization: str = Header(None)):
        allow(authorization)
        body = body or {}
        hours, idle = float(body.get("hours", 1)), float(body.get("idle", 5))
        if not 0 < hours <= 4 or not 0 <= idle <= 60:
            raise HTTPException(400, "require 0 < hours <= 4 and 0 <= idle <= 60")
        current = view(box.get("current"))
        if current["state"] not in ("stopped", "error"):
            return current
        if not box.put("wake_lock", time.time(), skip_if_exists=True):          # two wakes at once start one server
            if time.time() - (box.get("wake_lock") or 0) < 30:
                return {"state": "starting"}
            box["wake_lock"] = time.time()
        try:
            run = {"id": "w%s-%s" % (time.strftime("%m%d%H%M%S"), secrets.token_hex(2)), "key": secrets.token_hex(12), "at": time.time()}
            try:
                modal.Function.from_name("rt-live", "host").spawn(run["id"], run["key"], hours, idle)
            except modal.exception.NotFoundError:
                raise HTTPException(503, "rt-live is not deployed: run live/deploy.sh")
            box["current"] = run
        finally:
            box.pop("wake_lock", None)
        return view(run)

    @web.get("/status")
    def status(authorization: str = Header(None)):
        allow(authorization)
        return view(box.get("current"))

    @web.post("/stop")
    def stop(authorization: str = Header(None)):
        allow(authorization)
        run = box.get("current")
        if run:
            box[f"{run['id']}/ctl"] = {"stop": True}
        return view(run)

    return web
