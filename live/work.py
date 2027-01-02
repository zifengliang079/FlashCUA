"""A work step (AH-601): a list of small browser units the backend hands over in one step, run here one after another.

The Mac keeps a working copy only: each finished unit is appended to ~/live/work/<workId>/units.jsonl at once, so a restart (or a step the backend re-sends
under the same workId) continues with the first unit that has no result, and everything is uploaded to the backend in one post when the run ends or is
stopped. The backend holds the permanent copy; the folder is deleted after a successful upload. Nothing here talks to the network or to Live: the caller
passes the function that runs one unit.
"""
import json
import re
import shutil
import time
from pathlib import Path

WORK_DIR = Path.home() / "live" / "work"               # working data only: never the source of truth, never under ~/live/candidate
KEEP_SECONDS = 2 * 24 * 3600                          # a folder left by an upload that never went through is deleted after this long: nothing here is kept for good
PROGRESS_EVERY = 5                                     # units between two progress events
MAX_UNITS, MAX_INSTRUCTION = 100, 4000                 # what the backend may send in one step (stepDetail.WORK_INSTRUCTION_MAX: a job board's instruction is about 2,400 characters)
STATUSES = ("done", "failed", "needs_human", "skipped")
UNIT_TEXT = 4000
LINK_TEXT = 400000                                      # a `page` unit that asks for its links (a search page) may return its source
PAGE_TEXT = 60000                                       # a `page` unit (a link to read, no model) returns the page text


def folder_of(work_id):
    return WORK_DIR / (re.sub(r"[^\w.-]", "_", str(work_id))[:80] or "work")


class WorkStore:
    """One unit result per line. A line that cannot be read (the machine died while writing it) is dropped, and that unit simply runs again."""

    def __init__(self, work_id, root=None):
        self.dir = (Path(root) / folder_of(work_id).name) if root else folder_of(work_id)
        self.file = self.dir / "units.jsonl"

    def results(self):
        found = {}
        try:
            lines = self.file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return found
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id") is not None:
                found[str(row["id"])] = row
        return found

    def add(self, result):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.file, "a", encoding="utf-8") as out:
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
            out.flush()

    def clear(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def prune(root=None, max_age=KEEP_SECONDS, clock=time.time):
    """Delete the work folders nobody touched for max_age seconds (an upload that never went through, a run that was dropped). -> how many were deleted."""
    root, gone = Path(root) if root else WORK_DIR, 0
    try:
        folders = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return 0
    for folder in folders:
        try:
            newest = max([folder.stat().st_mtime] + [f.stat().st_mtime for f in folder.iterdir()])
        except OSError:
            continue
        if clock() - newest > max_age:
            shutil.rmtree(folder, ignore_errors=True)
            gone += 1
    return gone


def clean_units(raw):
    """The units of a step that are usable: [{id, instruction, maxSeconds}] for a model unit, [{id, kind: "page", url, maxSeconds}] for a page to read with no model (optionally links, gap, link, or data: {list, fields}).
    One without an id, or with neither an instruction nor a link, is dropped; a long instruction is cut; at most MAX_UNITS."""
    units = []
    for unit in raw if isinstance(raw, list) else []:
        if not isinstance(unit, dict) or unit.get("id") in (None, ""):
            continue
        seconds = unit.get("maxSeconds")
        secs = int(seconds) if isinstance(seconds, (int, float)) and 30 <= seconds <= 900 else 300
        if unit.get("kind") == "page":
            url = str(unit.get("url") or "").strip()
            if re.match(r"^https?://\S+$", url):
                row = {"id": str(unit["id"]), "kind": "page", "url": url[:2000], "instruction": "", "maxSeconds": secs}
                if unit.get("links") is True:
                    row["links"] = True
                if "data" in unit:                                               # a read of the page's own data (a job board's results): pageread checks the names and fails with a reason when they are not safe
                    row["data"] = unit["data"] if isinstance(unit["data"], dict) else {}
                if "link" in unit:                                               # one address to bring back with the page (the employer's own link): pageread checks the request
                    row["link"] = unit["link"] if isinstance(unit["link"], dict) else {}
                gap = unit.get("gap")
                if isinstance(gap, list) and len(gap) == 2 and all(isinstance(x, (int, float)) and 0 <= x <= 10 for x in gap):
                    row["gap"] = [gap[0], gap[1]]
                units.append(row)
            continue
        if not str(unit.get("instruction") or "").strip():
            continue
        row = {"id": str(unit["id"]), "instruction": str(unit["instruction"]).strip()[:MAX_INSTRUCTION], "maxSeconds": secs}
        pace = unit.get("pace")                                                  # seconds kept between two actions of the model on this unit: [min, max], 0 to 10
        if isinstance(pace, list) and len(pace) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x <= 10 for x in pace) and pace[0] <= pace[1]:
            row["pace"] = [pace[0], pace[1]]
        units.append(row)
    return units[:MAX_UNITS]


# A unit that ended because the model stopped acting (not because the page was hard): two of these in a row means the model is unhealthy, not the companies.
STALLED_PREFIXES = ("stuck: no new action", "stuck: ended without a result", "stuck: the connection to the model closed")


def stalled(row):
    return str(row.get("text") or "").startswith(STALLED_PREFIXES)


def upload_every(rules):
    """How many finished units make a batch (rules.uploadEvery, 1 to 20); 0 = no batches, everything goes in the last upload. Only the backend asks for batches."""
    n = rules.get("uploadEvery") if isinstance(rules, dict) else 0
    return max(1, min(20, int(n))) if isinstance(n, (int, float)) and not isinstance(n, bool) and n >= 1 else 0


def run_units(units, rules, store, run_unit, stopped, progress, clock=time.time, flush=None):
    """Run every unit that has no result yet; -> why it ended: "finished", "stopped", "time" or "unhealthy" (rules.stopAfterStuck units in a row ended because the model stopped acting).

    run_unit(unit) -> {status, text}; status "stopped" means the person stopped it mid-unit, and that unit is not saved (it runs again next time).
    A failed unit runs once more (rules.retries); one that needs a person (a CAPTCHA) is saved as it is and the loop carries on with the next.
    stopped() -> bool is asked before each unit; progress(text) is called every PROGRESS_EVERY units.
    flush() is called after every rules.uploadEvery units finished in this call (a batch to send); it may fail, the loop never does.
    """
    retries = max(0, min(2, int(rules.get("retries", 1) or 0)))
    limit = rules.get("stopAfterSeconds")
    began, handled, in_a_row = clock(), 0, 0
    stuck_limit = max(0, int(rules.get("stopAfterStuck", 0) or 0))
    have = store.results()
    every = upload_every(rules)
    for unit in units:
        if unit["id"] in have:
            continue
        if stopped():
            return "stopped"
        if isinstance(limit, (int, float)) and clock() - began >= limit:
            return "time"
        attempts, started = 0, clock()
        while True:
            attempts += 1
            done = run_unit(unit)
            status = done.get("status")
            if status == "stopped":
                return "stopped"
            if status == "failed" and attempts <= retries and not stopped():
                continue
            break
        row = {"id": unit["id"], "status": status if status in STATUSES else "failed", "text": str(done.get("text") or "")[:(LINK_TEXT if unit.get("links") else PAGE_TEXT) if unit.get("kind") == "page" else UNIT_TEXT],
               "seconds": round(clock() - started, 1), "startedAt": started, "endedAt": clock(), "attempts": attempts}
        if done.get("reason"):
            row["reason"] = str(done["reason"])[:40]
        if done.get("link"):
            row["link"] = str(done["link"])[:2000]
        elif done.get("linkError"):
            row["linkError"] = str(done["linkError"])[:120]
        store.add(row)
        have[unit["id"]] = row
        handled += 1
        in_a_row = in_a_row + 1 if stalled(row) else 0
        if stuck_limit and in_a_row >= stuck_limit:
            progress(f"the model looks stuck: {in_a_row} units in a row ended with no new action")
            return "unhealthy"
        if handled % PROGRESS_EVERY == 0:
            progress(f"progress: {len(have)}/{len(units)} units")
        if flush and every and handled % every == 0:
            try:
                flush()
            except Exception:                                                    # a batch that cannot be sent never stops the reading: the last upload carries it
                pass
    return "finished"


def upload_body(work_id, units, store, reason, skip=()):
    """What is posted to the backend: the saved result of every unit that has one, in the order the units came, except the ids in `skip` (already sent in a batch). A unit with none is left out and sent again later."""
    have = store.results()
    return {"workId": str(work_id), "reason": reason, "results": [have[u["id"]] for u in units if u["id"] in have and u["id"] not in skip]}


def summary(units, store, reason):
    have = store.results()
    counts = {s: sum(1 for r in have.values() if r.get("status") == s) for s in STATUSES}
    left = sum(1 for u in units if u["id"] not in have)
    parts = [f"{n} {s}" for s, n in counts.items() if n]
    return f"Work {reason}: {len(have)} of {len(units)} units ({', '.join(parts) or 'none'})" + (f", {left} left" if left else "") + ". Uploaded."
