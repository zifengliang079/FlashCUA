"""Launch Live on Modal. Only the candidate with the lowest measured RTT loads weights."""
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import modal

HERE = Path(__file__).parent
if modal.is_local():
    ROOT = HERE.parent
    sys.path.insert(0, str(ROOT.resolve()))
    from tools.prepare import set_live_source
    from tools.live_control import probe, save_session, tell_mac, write_private
    model = os.getenv("LIVE_MODEL", "qwen4")
    if model not in ("qwen4", "venus", "glimmer", "inkling", "deepseek"):
        raise ValueError(f"Unsupported LIVE_MODEL: {model}")
    if model != "glimmer":
        set_live_source("deepseek" if model == "deepseek" else "live")
GLIMMER = os.environ.get("LIVE_MODEL") == "glimmer" if modal.is_local() else Path("/glive/live_g.py").exists()     # LIVE_MODEL=glimmer: Muse Glimmer 1.5
INKLING = os.environ.get("LIVE_MODEL") == "inkling" if modal.is_local() else Path("/ilive/live_i.py").exists()     # LIVE_MODEL=inkling: Inkling 2 Small on two B300s
VENUS = os.environ.get("LIVE_MODEL") == "venus" if modal.is_local() else Path("/vlive/live_v.py").exists()     # LIVE_MODEL=venus: Agent-Venus-35BA3B, NVFP4, on v1's image
DEEPSEEK = os.environ.get("LIVE_MODEL") == "deepseek" if modal.is_local() else Path("/dlive/live_d.py").exists()     # LIVE_MODEL=deepseek: DeepSeek-V4.1-Flash-1214 on four B300s by default
if DEEPSEEK:
    sys.path[:0] = [str(HERE / "../deepseek"), str(HERE / "../v1")] if modal.is_local() else ["/dlive", "/v1"]
    import live_d as v1                                           # v1's image; DeepSeek-V4.1-Flash-1214, DS_TP=4 by default, with host-resident engram tables
elif INKLING:
    sys.path[:0] = [str(HERE / "../inkling"), str(HERE / "../v1")] if modal.is_local() else ["/ilive", "/v1"]
    import live_i as v1                                           # v1's image; Inkling 2 Small, tensor parallel over two B300s
elif VENUS:
    sys.path[:0] = [str(HERE / "../venus"), str(HERE / "../v1")] if modal.is_local() else ["/vlive", "/v1"]
    import live_v as v1                                           # v1's image and settings, the Agent-Venus checkpoint, stock decode
elif GLIMMER:
    sys.path.insert(0, str(HERE / "../glimmer") if modal.is_local() else "/glive")
    import live_g as v1                                           # modal_g.py's image (glimmer/vllm.patch and our kernels) and its fastest settings
else:
    sys.path.insert(0, str(HERE / "../v1") if modal.is_local() else "/v1")
    import modal_v1 as v1                                         # the same image, checkpoint and settings; vLLM with live/vllm.patch

DEEPSEEK_FILES = ("deepseek/mac_policy.py", "deepseek/compact_dsml.py", "deepseek/live_session.py")
image = v1.image
if modal.is_local() and GLIMMER:
    image = image.add_local_file(str(HERE / "../glimmer/modal_g.py"), "/glive/modal_g.py").add_local_file(str(HERE / "../glimmer/live_g.py"), "/glive/live_g.py")
if modal.is_local() and VENUS:
    image = image.add_local_file(str(HERE / "../venus/live_v.py"), "/vlive/live_v.py")
if modal.is_local() and INKLING:
    image = image.add_local_file(str(HERE / "../inkling/live_i.py"), "/ilive/live_i.py")
if modal.is_local() and DEEPSEEK:
    image = image.add_local_file(str(HERE / "../deepseek/live_d.py"), "/dlive/live_d.py")
    for name in DEEPSEEK_FILES:
        image = image.add_local_file(str(ROOT / name), "/live/" + name)
if modal.is_local():
    for name in ("server.py", "wire.py", "session.py", "logship.py", "secretspan.py", "replycheck.py", "ril.py", "ears.py", "prompt.txt"):
        image = image.add_local_file(str(HERE / name), "/live/" + name)
    for name in ("engine.py", "live.py", "server.py", "stream.py", "author.py"):
        image = image.add_local_file(str(ROOT / "asr/x2" / name), "/asr/x2/" + name)
    NET = Path(os.getenv("CARGO_TARGET_DIR", ROOT / ".target")) / "release"
    image = image.add_local_file(str(NET / "liblivenet.so"), "/livenet.so")
app = modal.App("rt-live", image=image)
box = modal.Dict.from_name("rt-live-box", create_if_missing=True)  # between the script here and the container: verdicts, settings, new code for the next session


ASR = os.getenv("LIVE_ASR", "1")
if ASR not in ("0", "1"):
    raise ValueError("LIVE_ASR must be 0 or 1")
VOLUMES = dict(v1.B300["volumes"])
if ASR == "1":
    VOLUMES["/v"] = modal.Volume.from_name("rt-asr").read_only()


def launch_options():
    """Capture local settings once, before allocating any containers."""
    default_sizes = ([[1344, 896]] if GLIMMER else [[1600, 896]] if DEEPSEEK else
                     [[1280, 736]] if INKLING else [[1280, 736], [1920, 1088]])
    sizes = json.loads(os.environ["SIZES"]) if "SIZES" in os.environ else default_sizes
    if not (isinstance(sizes, list) and sizes and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n > 1 for n in pair)
        for pair in sizes
    )):
        raise ValueError("SIZES must be a nonempty JSON list of [width, height] pairs")
    env = {"VLLM_RT_V_STREAM": os.getenv("V_STREAM", "0"),
           "VLLM_RT_TENSOR_DELTA_CHECK": os.getenv("CHECK", "0"),
           "ASR_DIR": "/asr/x2" if ASR == "1" else ""}
    if os.getenv("PROFILE"):
        env["VLLM_RT_PROFILE_DIR"] = "/tmp/prof"
    processor = os.getenv("LIVE_QWEN_PROCESSOR")
    if processor:
        if GLIMMER or INKLING or DEEPSEEK:
            raise ValueError("LIVE_QWEN_PROCESSOR only applies to Qwen4")
        if Path("/models") not in Path(processor).parents or ".." in Path(processor).parts:
            raise ValueError("Select an existing processor directory under /models")
    maxlen = os.getenv("MAXLEN")
    if maxlen and int(maxlen) <= 0:
        raise ValueError("MAXLEN must be positive")
    opts = {"sizes": sizes, "env": env, "processor": processor, "maxlen": maxlen}
    if DEEPSEEK:
        opts.update(compact=True, effort="low", settle_ms=100, max_model_len=int(maxlen or 131072))
    return opts


def engine_args(maxlen=None):
    """No HTTP templates. Live supplies token IDs and images directly."""
    args = list(v1.ARGS)
    length = args.index("--max-model-len") + 1
    args[length] = maxlen or (args[length] if INKLING or DEEPSEEK else "131072")
    args[args.index("--limit-mm-per-prompt") + 1] = '{"image":1024}'
    for flag in ("--chat-template", "--chat-template-content-format"):
        if flag in args:
            i = args.index(flag)
            del args[i:i + 2]
    return args


def session_options(initial, control):
    # Code-only reloads and unrelated options must preserve the launch-time
    # image size. Inkling derives the pixel coordinate system from sizes[0].
    return {**initial, **control.get("options", {})}


LAUNCH_OPTIONS = json.dumps(launch_options()) if modal.is_local() else "{}"     # for `host`: the launch settings travel with the deployed app
WORKER = {**v1.B300, "max_containers": None, "volumes": VOLUMES,
          "region": None if os.environ.get("WHICH") in ("none", "any") else os.environ.get("WHICH", "us-east").split(","), "timeout": 4 * 3600,       # WHICH=none: no region, so no price multiplier (1.15x for "us", 1.75x for "us-east")
          "single_use_containers": True, "secrets": [modal.Secret.from_dict({"LIVE_KEY": os.environ.get("LIVE_KEY", ""), "LIVE_ASR": ASR, "LIVE_OPTIONS": LAUNCH_OPTIONS, "VENUS_SPEC": os.environ.get("VENUS_SPEC", "1"), "LIVE_MODEL": os.environ.get("LIVE_MODEL", "qwen4"), **{k: os.environ[k] for k in ("LIVE_LOG_URL", "LIVE_LOG_KEY") if os.environ.get(k)}})]}


@app.function(**WORKER)
def server(run_id: str, k: int, hours: float, idle: float = 20):
    yield from server_events(run_id, k, hours, idle)


@app.function(**WORKER)
def host(run_id: str, key: str, hours: float = 1.0, idle: float = 20.0):
    run_host(run_id, key, hours, idle)


def run_host(run_id, key, hours, idle):
    """One server with no launcher machine, started by live/modal_wake.py. Its progress goes to the Dict, under <run id>/."""
    box[f"{run_id}/options"] = json.loads(os.environ["LIVE_OPTIONS"])
    box[f"{run_id}/0"] = True                                      # (a single worker, so nothing to compare it with)
    try:
        for event in server_events(run_id, 0, hours, idle, key):
            if "relay" in event: box[f"{run_id}/relay"] = event["relay"]
            elif "ready" in event: box[f"{run_id}/ready"] = time.time()
            elif "error" in event: box[f"{run_id}/error"] = event["error"]
    finally:
        box[f"{run_id}/stopped"] = time.time()


def server_events(run_id, k, hours, idle=20, key=""):
    run = Path("/tmp/liverun")
    run.mkdir(parents=True)
    opts = box.get(f"{run_id}/options", {})
    processor = opts.pop("processor", None)
    a = engine_args(opts.pop("maxlen", None))
    e = {**os.environ, **v1.RUN, **v1.ENV, "CUDA_HOME": v1.CUDA,
         "LIBRARY_PATH": f"{v1.CUDA}/lib", "PATH": f"{v1.V}/bin:{v1.CUDA}/bin:" + os.environ["PATH"],
         "LIVENET": "/livenet.so", "PYTHONUNBUFFERED": "1", **opts.pop("env", {}), **({"LIVE_KEY": key} if key else {})}
    if directory := e.get("VLLM_RT_PROFILE_DIR"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    def publish(path, data):
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(data)
        tmp.replace(path)
    publish(run / "options.json", json.dumps(opts))
    if v1.CACHE.exists(): subprocess.run(f"mkdir -p /root/.cache && tar -xzf {v1.CACHE} -C /root/.cache", shell=True)
    if hasattr(v1, "setup"): v1.setup()
    subprocess.run("cp -r /live /tmp/live", shell=True, check=True)
    sys.path.insert(0, "/tmp/live"); import logship; shipper = logship.start()                  # session logs to the backend: its own process, off without LIVE_LOG_URL/LIVE_LOG_KEY
    model_dir = v1.serving_dir(processor) if processor else v1.serving_dir()
    log = open(run / "server.log", "w"); p = subprocess.Popen([v1.PY, "/tmp/live/server.py", str(run), "--model", model_dir, *a], env=e, stdout=log, stderr=subprocess.STDOUT); tail = lambda n: "\n".join(x[:300] for x in (run / "server.log").read_text(errors="replace").splitlines()[-n:])
    with modal.forward(9000, unencrypted=True) as t:
        yield dict(relay="%s:%d" % t.tcp_socket, gpu=v1.GPU); t0 = time.time(); verdict = None
        while verdict is None and time.time() - t0 < 120: verdict = box.get(f"{run_id}/{k}"); time.sleep(.1)
        if not verdict: p.kill(); logship.stop(shipper); return
        (run / "go").touch()
        seen, sent, ver, last_log, beat = False, 0, None, None, 0
        while time.time() - t0 < hours * 3600:
            time.sleep(.5)
            if time.time() - beat > 5: beat = time.time(); box[f"{run_id}/beat"] = beat        # (how the wake endpoint tells a running server from a lost one)
            if p.poll() is not None:
                logship.stop(shipper); died = tail(400); print("the server died:\n" + died, flush=True)      # (the root cause is far above the last lines: the traceback is of the engine's parent)
                yield dict(error="the server died:\n" + died); return
            if not seen and (run / "ready").exists():
                seen = True; yield dict(ready=float((run / "ready").read_text()), log=tail(12))
                if hasattr(v1, "save_cache"):                      # (after the yield: the wake endpoint need not wait for it)
                    try: v1.save_cache()
                    except Exception as exc: print(f"kernel cache not saved: {exc!r}", flush=True)
            for f in sorted(run.glob("session*.json"))[sent:]: sent += 1; yield dict(session=json.loads(f.read_text()), log=tail(8), events=events(e.get("VLLM_RT_PROFILE_DIR")))
            if (run / "shutdown").exists(): yield dict(log="the app asked the server to stop"); break      # (after this session's log was sent above)
            c = box.get(f"{run_id}/ctl") or {}
            if c.get("stop"): break
            used = run / "active"
            if seen and idle and time.time() - max(x.stat().st_mtime for x in (used, run / "ready") if x.exists()) > idle * 60: yield dict(log=f"nobody connected for {idle:g} minutes"); break
            if c.get("version") != ver:                            # new code or settings for the next session
                ver = c["version"]
                for name, text in c.get("files", {}).items():
                    if name not in ("session.py", "wire.py", "prompt.txt", "ears.py") and not (DEEPSEEK and name in DEEPSEEK_FILES):
                        raise ValueError(f"Unexpected Live reload file: {name}")
                    x = Path("/tmp/live", name)
                    if x.read_text() != text:
                        publish(x, text)
                publish(run / "options.json", json.dumps(session_options(opts, c)))
            if c.get("log") and c["log"] != last_log: last_log = c["log"]; yield dict(log=tail(60))
        p.terminate(); logship.stop(shipper); yield dict(stopped=True)


def events(d):
    """The GPU events recorded since the last call (time.monotonic, as the session's own times)."""
    out = []
    for p in Path(d).glob("events*.jsonl") if d else []:
        at = events.at.get(p, 0); b = p.read_bytes()[at:]; b = b[: b.rfind(b"\n") + 1]; events.at[p] = at + len(b); out += [l for l in b.decode().splitlines() if '"gpu' in l]
    return out


events.at = {}


def select_server(run_id, n, hours, idle, say):
    """Probe concurrently launched workers and return the selected event stream."""
    offers = queue.Queue()
    streams = [queue.Queue() for _ in range(n)]

    def one(k):
        announced = False
        try:
            for event in server.remote_gen(run_id, k, hours, idle):
                if "relay" in event:
                    announced = True
                    offers.put((k, event))
                else:
                    streams[k].put(event)
        except Exception as exc:
            # The SDK exception can include the submitted environment.
            streams[k].put(dict(error=f"worker {k} failed ({type(exc).__name__}), see the Modal logs"))
        finally:
            if not announced:
                offers.put((k, None))
            streams[k].put(dict(over=True))

    started = time.monotonic()
    for k in range(n):
        threading.Thread(target=one, args=(k,), daemon=True).start()
    candidates = {}
    for _ in range(n):
        # Wait up to 90 seconds for alternatives, or 15 minutes for the first.
        remaining = (90 if candidates else 900) - (time.monotonic() - started)
        try:
            k, offer = offers.get(timeout=max(0, remaining))
        except queue.Empty:
            break
        if offer:
            candidates[k] = offer
        else:
            say(f"worker {k} exited before probing, see the Modal logs")
    if not candidates:
        raise SystemExit("No workers reached the probe stage")
    addresses = {event["relay"]: k for k, event in candidates.items()}
    say(f"{len(candidates)} of {n} up: " + ", ".join(sorted(m.get("gpu", "?") for m in candidates.values())))
    result = probe(list(addresses))
    times = {}
    for line in result.stdout.splitlines():
        host, _, value = line.partition(" ")
        try:
            ms = float(value)
        except ValueError:
            continue
        if host in addresses and math.isfinite(ms) and ms >= 0:
            times[addresses[host]] = ms
    if not times:
        raise SystemExit("No direct path to a worker. Check the probe host and UDP connectivity.")
    best = min(times, key=times.get)
    gpu = candidates[best].get("gpu", "?")
    say("round trips " + ", ".join(f"{v:.1f}" for v in sorted(times.values())) +
        f" ms; keeping {times[best]:.1f} ms ({gpu}), loading the model there")
    return best, candidates[best]["relay"], streams[best]


def record_warmup(run_id, event, since):
    """One line per server start in .temp/warmup.jsonl: how long the model took to load and to warm up."""
    row = dict(at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), run=run_id, model=os.getenv("LIVE_MODEL", "qwen4"), gpu=os.getenv("GPU", "any"),
               loaded_s=round(event["ready"]), launch_to_ready_s=round(since), warmup=[l for l in event["log"].splitlines() if l.startswith("warm-up")])
    try:
        path = ROOT / ".temp" / "warmup.jsonl"
        path.parent.mkdir(exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def record_session(run_id, saved, event):
    """The run's trace in .temp/logs/<run id>/: one file per session with every turn (what the model thought and answered, its actions, timings), and the server's own log."""
    try:
        folder = ROOT / ".temp" / "logs" / run_id
        folder.mkdir(parents=True, exist_ok=True)
        turns = [{k: v for k, v in r.items() if k not in ("jpg", "asked")} if isinstance(r, dict) else r for r in event["session"]]
        (folder / saved.name).write_text(json.dumps(turns, ensure_ascii=False, indent=1))
        with (folder / "server.log").open("a") as f:
            f.write(f"--- {saved.name} ---\n{event['log']}\n")
    except OSError:
        pass


def run_live(n, hours, idle):
    if n < 1 or not 0 < hours <= 4 or not math.isfinite(idle) or idle < 0:
        raise ValueError("Require N >= 1, 0 < HOURS <= 4 and IDLE >= 0")
    run_id = os.environ["RUN_ID"]
    d = Path(os.environ.get("LIVE_RUN", HERE / ".run"))
    d.mkdir(parents=True, exist_ok=True)
    endpoint = d / "endpoint"
    start = time.monotonic()

    def say(text):
        line = f"[{time.monotonic() - start:5.0f} s] {text}"
        print(line, flush=True)
        try:
            folder = ROOT / ".temp" / "logs" / run_id
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / "launcher.log").open("a") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {line}\n")
        except OSError:
            pass

    box[f"{run_id}/options"] = launch_options()
    best = None
    try:
        best, relay, stream = select_server(run_id, n, hours, idle, say)
    finally:
        for k in range(n):
            box[f"{run_id}/{k}"] = k == best

    ready = False
    try:
        while True:
            event = stream.get()
            if "ready" in event:
                record_warmup(run_id, event, time.monotonic() - start)
                tell_mac(relay)
                write_private(endpoint, relay)
                ready = True
                say(f"ready (loaded in {event['ready']:.0f} s)\n{event['log']}\n  endpoint {relay}")
            elif "session" in event:
                f = save_session(d, event["session"], event.get("events"))
                record_session(run_id, f, event)
                say(f"session saved: {f}\n{event['log']}")
            elif "error" in event:
                raise SystemExit(event["error"])
            elif "over" in event or "stopped" in event:
                if not ready and "stopped" not in event:
                    raise SystemExit("The selected worker ended before the server was ready")
                say("stopped")
                return
            elif "log" in event:
                say("log\n" + event["log"])
    except (Exception, SystemExit):
        box[f"{run_id}/ctl"] = {"stop": True}
        raise
    finally:
        if endpoint.exists() and endpoint.read_text() == relay:
            endpoint.unlink(missing_ok=True)


@app.local_entrypoint()
def serve(n: int = 4, hours: float = 1.0, idle: float = 20.0):
    run_live(n, hours, idle)
