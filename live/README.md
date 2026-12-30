# Live computer use

Live has a small Swift panel on macOS and a command-line client for Linux. A Rust link transports frames, microphone samples or text, and streamed actions. The [server](server.py) feeds the newest available image and context to vLLM through [session.py](session.py). Live handles one active session. A new connection can replace an older connection.

## Profiles

| `LIVE_MODEL` | Hardware for each candidate | Default warm-up frames | Action coordinates | Speculative decoding |
| --- | --- | --- | --- | --- |
| `qwen4` (default) | One B300 or B200 | 1280×736 and 1920×1088 | 0–1279, 0–735 | MTP, 5 draft tokens, 6-token verify kernel |
| `venus` | One RTX PRO 6000 (or B300) | 1280×736 and 1920×1088 | 0–1279, 0–735 | MTP, 5 draft tokens, stock decode |
| `inkling` | Two B300s | 1280×736 | Pixels of the first configured size | DSpark, 7 draft tokens |
| `deepseek` | Four B300s by default, two with `DS_TP=2` | 1600×896 | Pixels of the first configured size | DSpark |
| `glimmer` | One B300 | 1344×896 | 0–999 on each axis | DFlash, 15 draft tokens |

`venus` is Agent-Venus-35BA3B (inclusionAI's computer-use finetune of Qwen4-35B-A3B) as IteraCompute's third-party NVFP4 build, on the same image, vLLM and RIL prompt as `qwen4`. Put the weights on the volume once with `modal run venus/download.py` (a CPU job that fetches only weights and JSON at a pinned revision and checks every file against the repo's `SHA256SUMS`), then `LIVE_MODEL=venus live/deploy.sh`. `live/venus.sh` starts it the way `live/qwen4.sh` starts Qwen4 (one RTX PRO 6000, `IDLE=5`). The first start compiles kernels and then saves them to the volume (`venus_kernel_cache_<GPU>.tar.gz`), so it is much slower than later ones. Deploying a profile replaces the one deployed before it, so `live/deploy.sh` (no `LIVE_MODEL`) returns to Qwen4.

`SIZES` is a JSON list of `[width, height]` pairs, for example `SIZES='[[1280,736]]'`. It does not change the capture size on a client. Set the client's size separately, using multiples of 32. For Inkling and DeepSeek, keep its size equal to the first configured pair. For Qwen4, the historical system prompt names 1280×720 and the client maps to a 1280×736 frame. The mapping is retained for compatibility. Changing the prompt or coordinate system is a separate experiment.

### DeepSeek on a Mac

`LIVE_MODEL=deepseek` runs [the same Live session loop](session.py) as Qwen4. The four-GPU profile uses latency-specialized decode and FP8 KV. The two-GPU profile uses the standard decode backend. The [DSML adapter](../deepseek/compact_dsml.py) uses the [Mac prompt and tools](../deepseek/mac_policy.py) with low reasoning effort. Live defaults to temperature 1.0 and `top_p` 1.0 for DeepSeek. It keeps the tokenizer's native compact DSML tool format and screenshot pixels. On a 1600×896 capture, the bottom right pixel is (1599, 895).

The [DeepSeek session](../deepseek/live_session.py) inherits the Live scheduler and screenshot history. Its [vLLM patch](../deepseek/live_vllm.patch) is applied on top of the shared Live patch only for this profile.

The system and conversation prefix can be prefetched while the Mac is idle. The vision encoder can process a new frame independently. DeepSeek requests the first screenshot, then chooses one action per observation. Live streams typed text to the Mac while the model writes it. Clicks and key chords are sent when the first complete invocation has been validated. Live translates these calls into the same wire commands the Mac already executes for Qwen4.

The server waits for a frame captured at least 100 ms after input by default. Live checks both the acknowledged action ID and the elapsed time on the Mac's clock. A poll can still show the old screen. The prompt asks DeepSeek to call `wait` for at least a second if an expected change is missing. Waiting preserves the input timestamp. A visible result can be acted on immediately. There is no repeat-click filter.

`press_key` taps a key or shortcut. `key_down` holds keys across screenshots, and `key_up` releases the named keys or `all`. The screenshot message lists the keys currently held. Stopping Live releases them. `point` draws a ring for five seconds without moving the cursor or clicking.

The [processor comparison](../tools/check_vllm.py) checks patch values against the pinned vLLM processor. Live uses bicubic padding on the same grid. On a black menu bar, it masks an isolated purple recording dot on the model copy only. The original pixels stay available to decode the next frame delta.

## Set up the server

Follow the [local build instructions](../README.md#build-and-check-the-source) on Linux. Use a Modal account with access to the requested GPUs. The launcher uses the active environment or `UFV_VENV`, falling back to the checkout's `.modal_venv` if it exists. Set `MODAL_PROFILE` and `MODAL_ENVIRONMENT` as needed. The optional files `.local/MODAL_PROFILE` and `.local/MODAL_ENVIRONMENT` provide per-checkout defaults for the Bash launchers.

Live expects an existing Modal volume named `rt-vllm-models` mounted at `/models`. Place these assets in it for the profile you use.

| Profile | Path relative to the volume root |
| --- | --- |
| Qwen4 | `hf/RadixArk__Qwen4-35B-A3B-NVFP4` and compatible tokenizer and processor files from `ril/q38_27b_ril_nothink_s260_nvfp4` |
| Inkling | `hf/thinkingmachines__Inkling-2-Small` |
| DeepSeek | `hf/deepseek-ai__DeepSeek-V4.1-Flash-1214` |
| Glimmer | `hf/meta-models__Muse-Glimmer-1.5-30B-NVFP4` and `hf/meta-models__Muse-Glimmer-1.5-30B-NVFP4-assistant` |

The Qwen4 profile loads the NVFP4 weights and uses a different processor directory for the prompt and tokenizer conventions. Set `LIVE_QWEN_PROCESSOR=/models/path/to/processor` to supply compatible files. Only the processor and tokenizer subset is linked from that directory. Check token IDs before substituting another processor.

The image build installs PyAV and checks that it can create the HEVC decoder for Mac frames. Voice input on the server is enabled by default. It requires `X2Streaming-ASR-4B-1009` in a second volume named `rt-asr` mounted at `/v`. Set `LIVE_ASR=0` for typed input without this volume. The Mac client also supports local speech recognition.

## Run

Preparing the sources and Linux transport is local. It can download Rust dependencies and pinned upstream files.

```bash
live/serve.sh prepare
```

For DeepSeek, use `LIVE_MODEL=deepseek live/serve.sh prepare` to include the extra vision worker patch.

**The following command allocates cloud GPUs.** This example requests a single B300 for Qwen4 with server speech disabled. Use the same value of `LIVE_RUN` in all shells when running multiple servers.

```bash
N=1 HOURS=1 IDLE=20 GPU=B300 LIVE_ASR=0 LIVE_MODEL=qwen4 live/serve.sh
```

To run DeepSeek and probe the network from the Mac, use the Mac's registered host name and set Live to 1600×896.

```bash
N=1 MAC=my-mac LIVE_MODEL=deepseek live/serve.sh
```

With `N` omitted, the launcher probes four candidates for Qwen4 or Glimmer and two for Inkling or DeepSeek. Each candidate requests the GPU count in the table. Only the worker with the lowest measured round trip proceeds to model loading. Probing can itself incur charges. `WHICH` selects comma-separated Modal regions and defaults to `us-east`. The default duration is three hours. The function timeout is four hours including startup. `IDLE` is in minutes and zero disables the idle limit.

The controller runs with Modal's detach flag. Keep the local process attached to receive session files. Use another shell for these commands.

```bash
live/serve.sh log
live/serve.sh push '{"dump":false}'
live/serve.sh stop
```

`push` reloads the session, wire, speech and prompt files for the next session. For a DeepSeek worker, it also reloads the DeepSeek session, DSML adapter and Mac policy. A supplied JSON object replaces the prior override object. A code-only push keeps the overrides. A new launch is needed for engine flags, models and kernels.

The default run directory is `live/.run`. Set `LIVE_RUN` to an absolute path for a separate run ID, endpoint and logs. The key is shared from `live/.run/key`. The optional `MAC` setting names a machine registered with the external `ut` tool. It probes from that Mac and copies the endpoint to `~/live/endpoint.json`. Without `MAC`, probing runs on the launcher host.

### Wake without a Modal token

`live/serve.sh` needs a working Modal login on the launching machine. To start the server from a machine that has none (a Slack bot, a scheduled job), deploy it once and wake it over HTTPS.

```bash
live/deploy.sh        # one time, with a working `modal token new`: deploys rt-live and rt-live-wake, creates the secret rt-live-wake
LIVE_WAKE_URL=https://<workspace>--rt-live-wake-api.modal.run LIVE_WAKE_TOKEN=<token deploy.sh printed> \
  python live/wake.py wake --endpoint ~/live/endpoint.json     # waits until ready; also: status, stop
```

The caller holds only the wake token. It can start and stop the server and read its relay and key, and nothing else in the Modal account. Each wake uses a new key and returns the running server if there is one. The server stops after `--idle` minutes (default 5) without a client or after `--hours`. Sessions are not saved in this mode, because there is no launcher machine to receive them. Redeploy after changing the server code or settings: `live/deploy.sh` uses the settings of `live/qwen4.sh`.

## Run tasks from Slack

Slack is handled by the ElasticDash backend, not by this Mac. `live/agentd.py` is the Mac's side: it connects out to the backend over HTTPS with one key, claims one step at a time and runs it with `Live run`. It holds no Slack, Anthropic or Modal credential; the backend hands over the running server's relay and key with each step.

```
live/agent.sh start        # in the background; also: stop | restart | status | log [-f]
```

`live/agent.sh` keeps the agent's process id and log in `~/live` (`agentd.pid`, `agentd.log`), keeps the display awake while it runs, refuses to start a second copy, and `status` shows whether it runs, which settings are present and the last log lines. To run it in the foreground instead: `python3 live/agentd.py`.

Settings come from the environment or the repository's `.env` (gitignored): `LIVE_AGENT_URL` (`https://<backend>/api/live`) and `LIVE_AGENT_KEY` (the backend's `LIVE_AGENT_KEY`; use a separate key per environment). Optional: `LIVE_AGENT_NAME`, `LIVE_BIN`, `LIVE_SIZE` (1280x736), `LIVE_ENDPOINT_SYNC=0`, `LIVE_LAUNCH=direct`, `LIVE_BROWSER` (default Google Chrome), `LIVE_CLEAR_DESK=0`. A session is the life of the model server (the `/modal-start` to `/modal-stop` span; starting it is the heavy part): when the agent sees the server become ready (also when it comes back under a new key) and when it goes, it clears the screen: it quits the browser (Google Chrome, or `LIVE_BROWSER`), minimizes the windows of every other app except Live and Finder (VS Code keeps running, minimized) and, at the start, opens one fresh browser window. Steps in between touch nothing, so connected steps keep what is on screen. That step runs `osascript` from the agent's own process, so whatever starts the agent (Terminal, or python under launchd) needs Automation (System Events) and Device Control and Data Access in Privacy & Security, the first time it asks; without them it logs `clearing the desk failed` and the task still runs on whatever is on screen. The agent starts `Live run` through Live.app (macOS `open`), so the Screen Recording and Device Control permissions you granted to Live.app apply; nothing has to be granted to Terminal or python. `LIVE_LAUNCH=direct` runs the binary as a child of the agent instead. While it runs, the agent also keeps `~/live/endpoint.json` (what the Live panel connects to) in step with the server: the address once Modal is ready, no file otherwise, so `/modal-start` alone is enough for the panel; no `wake.py` needed. To start it at login, fill in `live/agentd.plist` and `launchctl load` it (then do not also use `agent.sh start`); the Mac must stay logged in and unlocked with Live.app's permissions granted.

**When a person is needed.** The agent adds a few words to each step's instruction (turn them off with `LIVE_HUMAN_GUIDE=0`): try another way to the same goal first, and only when none is left, or a person has to act (login, 2FA, payment, a CAPTCHA), finish with `fail!"human: <what to do>. Done so far: <...>"`. That step ends `needs_human`; `/complete` then also carries `reason` (`captcha`, `login`, `stuck`, `confusing`, `other`), `lastActions`, and `deferred` / `partial` / `warnings` when the model reported them (`done!"<what> | NEEDS HUMAN: a; b | WARNINGS: c"`). A step that acted at least 3 times and ends without a result, or has no new action for 90 s, is reported as `needs_human` with reason `stuck`. **Memory between steps.** The agent keeps a record of each of the last 4 steps and gives it to the next step, newest first. A record is in parts that each live a number of steps, and a part that has outlived them is dropped whole: the status and the result's first sentence (4 steps), the result text (2; at most 1,200 characters), the task wording (2), the last actions (1) and what needed a person or warned (3). The lives are `TRAIL_LIFE` in `agentd.py`. It is only in the agent's memory, never written out, and is dropped when the desk is cleared. A step that was stopped is not kept. A step may carry `mode` (`defer` leaves out what needs a person and carries on), `context`, `sources` and `previous` (the earlier attempt, for a rerun). The step that needs a person is also written to `~/live/last_step.json`, and cleared by the next step that does not. Test it with `live/mac/rt/captcha.html` (a form behind a check that cannot be passed; Ctrl+Shift+H passes it for the person's part), and `python3 -m unittest live/tests/test_agentd.py`.

**A candidate in the task.** When a step names a candidate (the backend sets `candidate` on the step from the Slack mention, or the text holds `candidate:<id>`) and carries no `context` of its own, the agent asks the backend before it starts: `POST /agent/candidate {"name", "ref", "stepId"}` -> `{"found": "one"|"none"|"many", "candidate": {profile fields}, "resume": {"text", "url", "filename"}, "matches": [{"id", "name", "email"}]}`. By default the model gets only a **cheat sheet**: about 1,400 characters of `key: value` facts a form usually asks for (name, email, phone, location, links, current job, years of experience, skills, education, what they are looking for, work arrangement, relocation, sponsorship, work authorization, minimum salary; a fact that is not on file is left out, never guessed). The profile Markdown, the resume text and the cover letter text stay on the Mac and are not shown to the model (`LIVE_CANDIDATE_FULL=1` gives it all of them, as before). The search conditions are added only when the task looks for jobs. **More on request (one candidate):** the cheat sheet ends with an index (`More on request: experience 1 (Backend Engineer - Acme), education, resume text (3 parts).`). A model that needs more finishes with `done!\"need: experience 1\"`; the agent does not report that as a result, adds that one part (the profile Markdown by its `##` headings, each role on its own, then the resume text; parts about 1,500 characters, a record stays whole up to 2,500) and starts another Live run on the same screen. Each reply ends with `[end of ...]` or `[part 1 of 2 - more: ask \"name, part 2\"]` and says how many requests are left; at most 3 requests and 4,000 characters in a step, then `No more requests`. The number is not in the first prompt. Unknown names get the index back and use a request. With several candidates only the cheat sheets are given. The text is kept in the agent's memory, not in the step, and not written to the last-step file. The resume file is saved under `~/live/candidate/<step>/` (deleted when the step ends) so a job application can upload it. No match, several matches, or a backend that does not answer ends the step without starting Live (`needs_human` with reason `candidate`, or `failed`), because running a job search without the candidate would only waste the run. **Several candidates** in one task: `/mac-run for:"Jane Doe, john@x.com, 42" <task>` (an id, an email or a full name each, separated by commas; up to 25). The agent fetches every one, and the model gets all of them labelled by name, with the facts and the resume text divided between them; each one's files are saved in their own folder and listed by name. **Files and cover letters.** The answer's `resume.url` and `coverLetter.url` are paths under the backend (`/agent/files/<token>`: signed, good for ten minutes, tied to the claimed step; the agent fetches them with its bearer key, at most 10 MB); a cover letter is the candidate's latest one and says which application it was written for (`for`). Both are saved and offered to the model as files to upload, and a cover letter's text is given for reuse. **Job search.** The answer also carries `search` (conditions written from the profile and target roles: roles, level, places, work arrangement, relocation, skills, years of experience, companies to skip, sponsorship; only what is on file) and `markdown` (the dashboard's Markdown profile without contact details). The model gets the conditions per candidate and, for a task that looks for jobs, is asked to report per candidate: the conditions searched by, then for each job its title, company, location, link, `Match:` and `Gap:`, so how well a job fits can be checked. The result may be up to 20000 characters; the backend posts all of it to Slack. If any one is not found or matches several people, the whole step stops (`needs_human`, listing each problem) instead of running for some of them. The backend turns a resume that was never parsed into text itself (PDF, DOCX, plain text; a scan or a legacy `.doc` comes back with no text). The desk (browser quit and reopened fresh) is not cleared between steps, not even after one that needed a person or for another candidate: a page a person opened by hand stays for the next step. It is cleared only when the model server comes up or goes away, when the agent starts, or when an admin asks: a step with `clear: true` clears it first, and a step of `kind: "clear"` only clears it and reports `done` (for a `/mac-clear` command; the backend side is not built yet). Cookies and logins the browser keeps carry over either way. The profile and resume are part of the instruction, so they are visible in this Mac's process list while the step runs (as the relay address is); the agent does not log them itself, but the log's `live:` lines carry what the model says, which can repeat them.

**One-time codes (AH-604).** The model marks a span with `«note!"secret:start"»` before it opens a candidate's email for a code or link and `«note!"secret:end"»` once it is used (the agent adds this to every step). For every turn in the span (`live/secretspan.py`, read by `logship.py` on Modal and by `agentd.py`) only the turn number and times are logged or reported: no screenshot, reasoning or command, and the Mac's own picture of it is deleted. A code typed alone (`type!` of 4 to 10 digits) is hidden without a mark; a span never ended closes after 60 turns. `python3 live/gaps.py <session>` prints the median gap between turns.

**Turn reports and the outbox (AH-604).** Each `Live run` is one connection to the model and gets a session id, `live` + 8 hex characters, passed to Modal as the session option `session_id` (`Live run --options '{"session_id": ...}'`) and sent with every report. The app prints one `TURN {json}` line per turn (the record Modal sends over the direct link), `TURNERR <n> <why>` for an action it could not run, and `SHOT <n> error|handoff <file>` when it saved a picture (`--shots <folder>`: only on such an error, or when the model says `fail!` / `answer!`); agentd keeps these out of the output it parses for the result. The agent posts the turns to `POST /agent/steps/:id/turns` as `{name, sessionId, turns: [{turn, attempts, command, thought, frame, firstTokenMs, totalMs, roundTripMs, executed, repeat, rejected}]}` every 2 s, and at once for `done!`/`fail!`/`answer!`, an error and the end of the run; waiting turns (`noop!`) in a row are one turn with `repeat` = how many (sent again with the new count while the wait goes on). `executed` is true when the app printed that turn's action line. The answer's `stopRequested: true` stops the run (the agent only pulls: heartbeat, claim and these answers; it opens no port). A picture goes to `POST /agent/steps/:id/screenshots` as `{sessionId, turn, kind, jpegBase64}` after its turn. The Slack text of a finished step ends with `Model round trip <n> ms, session <id>` (the middle of the turns' round trips measured by the model server, else the one printed when the app connected); `/complete` also carries `sessionId` and `roundTripMs`. When the backend does not answer, every report (turn batch, screenshot, the step's result) is written to `~/live/outbox/` (files, kept 3 days, at most 2000) and sent again, oldest first, as soon as a request goes through (the heartbeat thread, the next batch, the next start of the agent); a down backend is tried again after 2, 4, ... 15 s, never held against the step, and status lines are skipped meanwhile. The backend must ignore a turn it already has (step, session, turn), updating only `executed` and `repeat`; a 4xx other than 408/429 is dropped, not kept.

In the live-ops channel: `/modal-start`, `/modal-stop`, `/modal-status` control the server; `/mac-status` shows whether this agent is online; `/mac-test` runs a one-step test (open the browser); `/job-status` and `/job-stop` show or stop the current run. The backend only starts a run when Modal is ready and this agent has sent a heartbeat in the last 45 seconds.

## Clients

### macOS

Use macOS 26, Xcode with Swift 6.2, and Rust. From the repository root on the Mac, build the Rust static library first. SwiftPM expects the default Cargo target directory shown below.

```bash
(cd live/net && CARGO_TARGET_DIR=target cargo build --release --locked)
cd live/mac
swift build -c release
swift test -c release
LIVE_SIGN_IDENTITY=- bash bundle.sh
```

The example creates a local ad hoc signed `Live.app`. Set `LIVE_SIGN_IDENTITY` to a signing identity for a stable local identity across rebuilds. Without the variable, the script looks for an Apple Development or Developer ID Application identity, then falls back to ad hoc signing. The optional `MAC=my-mac live/push_mac.sh` helper transfers the client sources and builds them in `~/live` using `ut`.

The panel reads `~/live/endpoint.json`, a private JSON object with string fields `relay`, `key` and optionally `asr` (`"0"` or `"1"`). If configuring manually, copy the printed relay and the key from `live/.run/key` over a trusted channel and restrict the file to its owner. Saved preferences can override the defaults when flags are omitted. The `--tick` value sets the screen sampling period in milliseconds.

Launch the app with the capture size for your server. For the default DeepSeek profile, run this from `live/mac` with Live closed.

```bash
open Live.app --args app --size 1600x896 --tick 100
```

For the default Qwen4 profile, use `--size 1280x736`.

- Allow Screen Recording and Accessibility for the client. Start by typing a request and pressing Return. From pause this starts with the microphone off.
- The microphone button starts voice input. Server recognition sends audio to the configured server. Setting the `voice` preference to `mac` uses the system recognizer and sends text. Voice modes may require Microphone and Speech Recognition permissions.
- Escape stops the current action and cancels a queued request. Hover over the panel and use × to pause. Using × again while paused quits.

### Linux

`python live/cli.py --help` lists the X11 client commands. It reads the endpoint from `LIVE_RUN` or `live/.run` and accepts `--relay`. Set `LIVE_KEY` or use the launcher's key file. For an isolated test with no cloud model or existing desktop, use `python tools/check_desktop.py` from the repository root.

## Context and timing

The Live engine uses a 131,072-token limit by default. Qwen4 can prefill a frame while waiting for a request. Its default loop allows a frame after 1.5 seconds without an acknowledgment. The DeepSeek Mac profile requires an acknowledgment for input and stops with a visible error if it cannot get a fresh observation within eight seconds.

- Each captured turn can prepare a smaller image during generation. By default the session switches the previous batch to small images after 16 eligible screenshots. Waits are retained unless `keep_waits` is disabled.
- `shrink_ahead` prepares the future small-image prefix in groups of four turns and handles any final remainder. It waits for at least three gap samples and compares recent gaps against measured prefill time. It skips preparation when a fresh frame or instruction is queued. The foreground turn commits the change. This predicts idle time and cannot guarantee a latency reduction.
- `keep` defaults to `[120,240]`. The normal history path collapses older screenshots in batches. The `full` threshold of 115,000 estimated tokens can force earlier shortening. DeepSeek keeps the conversation across follow-ups on the same connection. It uses 714×420 thumbnails (182 tokens) after each group of 16 full screens, instead of 882 tokens per 1600×896 image. Its history is bounded by image and token budgets. There is no fixed number of calls per request.
- For a controlled comparison, use `{"shrink_ahead":false}`. This leaves the older prefix prefill (`ahead`) and history collapse preparation (`prepare` in the code) separate. Inspect the `shrunk` and `prepared` records in session logs to see what actually ran.

DeepSeek logs `tool`, `effort`, `system_sha256`, `since_input_ms`, `sends`, `images`, `full_images`, `cut` and `cached` for each turn. The `v` timestamp records an early vision submission. Only a matching worker event (`worker.preencode_hit` with profiling enabled) proves reuse. `first` measures the first generated token, which may precede a usable action. `first_send` records the first command bytes sent to the client. Use the Mac's own frame and action completion times for end-to-end measurements.

## Privacy and deployment

Treat this as a research system for trusted environments. The rendezvous sends the shared key over an unencrypted TCP relay. The direct QUIC implementation does not authenticate a public server certificate. Restrict network access to trusted peers. Do not expose the controller, reload interface, or development servers to untrusted clients.

The server saves instructions, actions, and timings in session JSON. By default, it also saves screenshots, rendered prompts, and each compact DeepSeek turn's reasoning. Set `{"dump":false}` to omit those three items from subsequent sessions. The Linux client writes its own screenshots and reports. Generated HTML can contain sensitive content. Keep these files private. Only run trusted replay data, shell setup and check commands, and serialized Python inputs.

For local review, run `python live/viewer.py PATH_TO_SESSION OUTPUT.html`. The viewer shows the reasoning effort and image count for compact DeepSeek sessions. Expand a turn to see the raw tool call and any saved message history. The [design notes](DESIGN.md) document historical experiments.

## Two browsers: searching and filling forms

A step that fills an application form (the backend marks it `keepWindow`) works in a second browser, `LIVE_APPLY_BROWSER` (default Safari; `off` uses `LIVE_BROWSER`). Every other step works in `LIVE_BROWSER` (Chrome). Before Live starts, the agent brings the step's browser to the front and stretches its front window over the screen; for a form step it first opens the job link in a new window of the apply browser. The other browser is left open behind it.

The desk reset (a model session starting or ending, `/mac-clear`) still quits Chrome and minimizes the other apps, but it never quits or minimizes the apply browser, so a filled form stays for review even after the model stops. A clear step with `all` (the admin's "Close kept windows") also closes every window of the apply browser. If the apply browser is not installed, the form is opened in Chrome instead and the log says so.

macOS asks once whether the agent may control Safari (an Automation prompt): accept it at the Mac's screen the first time.

## Work steps (AH-601: company search)

A step of `kind: "work"` carries `work: {workId, units: [{id, instruction, maxSeconds}], rules: {retries, stopAfterSeconds}}`: a list of small browser units (at most 100) that the backend planned. `live/work.py` runs them one after another through the normal `Live run`, retries a failed unit once and passes over one that needs a person (a CAPTCHA). Each finished unit is appended at once to `~/live/work/<workId>/units.jsonl` (working data only, outside `~/live/candidate/`; `/mac-clear` never touches it), so after a restart, or when the backend sends the same `workId` again, the agent continues with the first unit that has no result. Progress goes to the step's events every 5 units (counts only). When the list is done, a stop was asked for (`/job-stop`) or `stopAfterSeconds` has passed, everything is posted **once** to `POST /agent/steps/<id>/work {workId, reason, results}` and only then is the folder deleted and the step completed; if the upload fails the folder stays and the step is reported `failed`, and the backend re-sends the work (a folder an upload never cleared is deleted at the next agent start once it is 2 days old: nothing on this Mac is kept for good). The backend keeps the permanent copy, parses each unit's text and decides what comes next; the agent holds no company list and no Slack key. Tests: `python3 live/tests/test_work.py`.
