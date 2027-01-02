"""AH-601: read one page by its link with no model: open it in the search browser, take what a person could copy, close the tab.

The backend decides what the text means; this only fetches. No JavaScript runs in the browser (Chrome's "Allow JavaScript from Apple Events" switch is not used):
 - a job page: select-all + copy of the page, read from the clipboard;
 - a page read for its links (a search result page): the page's HTML source (a view-source tab), copied the same way; the backend takes the links out of it;
 - a page read as data (a job board's results, `data={list and/or key, fields, marker?}`): the same source copy; the page's own JSON (the `__NEXT_DATA__` script, or the text after a `marker` such as window.x["y"]=) is taken out here and only the named fields leave the Mac.
Copying needs Accessibility for the process that runs osascript and Chrome as the front window. A challenge page ("Just a moment...") is reported as blocked, never as a page. Nothing here raises.
"""
import json
import random
import re
import subprocess
import time

PAGE_CHARS = 60000                                      # the most text kept of one page
LINK_CHARS = 400000                                     # a page read for its links (a search result page) carries its source: the links are in it
SOURCE_MARK = "<!--source-->"                           # the text is the page's HTML source: the backend takes the links out of it
GAP_MAX_SECONDS = 10
DATA_MARK = "---DATA---"                                # after it: the JSON {"rows": [[...]]} of a `data` read
DATA_CHARS = 200000                                     # the most a data read may return (run 149: HiringCafe's list was 63,471): cut JSON cannot be read, so a bigger answer fails instead; the same value as work.DATA_TEXT and the backend's dataTextMax
DATA_FIELDS_MAX = 20
DATA_NAME = re.compile(r"^[A-Za-z0-9_.]+$")             # the list path and the field names: letters, digits, "_" and "." only
DATA_SCRIPT = re.compile(r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
DATA_MARKER_MAX = 120                                   # a `marker` is the text just before a page's own JSON (window.x["y"]=): printable, one line, only used to search the source, never put in a script
MISSING = ("no __NEXT_DATA__", "no data marker")         # the reasons that may only mean the copy is still on its way to the clipboard
LOAD_SECONDS = 25                                       # how long a page may take to stop loading
SETTLE_SECONDS = 3                                      # a page that draws itself (a single-page app) gets this long after it says it has loaded
CHALLENGE_SECONDS = 20                                  # a bot check that clears by itself gets this long
CHALLENGE = re.compile(r"just a moment|enable javascript and cookies|verify you are human|attention required|access denied|are you a robot|captcha", re.I)
MIN_CHARS = 200                                         # less than this is an empty shell, not a page
COPY_HINT = "nothing was copied: Chrome must be the front window and Accessibility must be allowed for the process that runs osascript"


def run_osa(script, timeout=30):
    """(ok, output). Never raises."""
    try:
        done = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
        return done.returncode == 0, (done.stdout if done.returncode == 0 else done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__


def _q(text):
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


def _tab(browser, body):
    return f'tell application "{_q(browser)}"\n{body}\nend tell'


def data_request(data):
    """-> (list path or None, [field paths], marker or None, key or None) when `data` is { list and/or key, fields, marker? } with safe names, else None.
    list: where the job list is in the JSON; key: instead of a path, the first list of objects that hold this key; marker: the text just before the JSON (default: the __NEXT_DATA__ script)."""
    if not isinstance(data, dict): return None
    path, fields, marker, key = data.get("list"), data.get("fields"), data.get("marker"), data.get("key")
    if not (isinstance(fields, list) and 0 < len(fields) <= DATA_FIELDS_MAX and all(isinstance(f, str) and DATA_NAME.match(f) for f in fields)): return None
    if path is not None and not (isinstance(path, str) and DATA_NAME.match(path)): return None
    if key is not None and not (isinstance(key, str) and DATA_NAME.match(key)): return None
    if marker is not None and not (isinstance(marker, str) and 0 < len(marker) <= DATA_MARKER_MAX and marker.isprintable()): return None
    if path is None and key is None: return None
    return path, list(fields), marker, key


def _walk(obj, path):
    for key in path.split("."):
        if isinstance(obj, dict): obj = obj.get(key)
        else: return None
    return obj


def _list_with(obj, key, depth=0):
    """The first list (depth first) that holds objects with `key`, as those objects; None when there is none."""
    if depth > 12: return None
    if isinstance(obj, list):
        held = [x for x in obj if isinstance(x, dict) and key in x]
        if held: return held
        children = obj
    elif isinstance(obj, dict): children = list(obj.values())
    else: return None
    for child in children:
        found = _list_with(child, key, depth + 1)
        if found is not None: return found
    return None


def rows_from_source(source, path, fields, marker=None, key=None):
    """(rows, error). The page source -> its JSON (the text after `marker`, else the __NEXT_DATA__ script) -> the list at `path`, or the list of objects holding `key` -> for each item the named fields, in order (a missing one is null)."""
    source = source or ""
    if marker:
        at = source.find(marker)
        if at < 0:
            return None, "no data marker in the page source"
        try:
            doc, _ = json.JSONDecoder().raw_decode(source[at + len(marker):].lstrip())
        except ValueError:
            return None, "the data after the marker is not JSON"
    else:
        found = DATA_SCRIPT.search(source)
        if not found:
            return None, "no __NEXT_DATA__ script in the page source"
        try:
            doc = json.loads(found.group(1))
        except ValueError:
            return None, "the __NEXT_DATA__ script is not JSON"
    items = _walk(doc, path) if path else _list_with(doc, key)
    if not isinstance(items, list):
        return None, f"no list at {path}" if path else f"no list of objects with {key}"
    return [[_walk(item, f) for f in fields] for item in items], None


def _gap(gap, sleep, rand):
    """A pause of 1 to 5 seconds (or what the backend asked for) before a page is opened: a run of searches one after another is what makes a search engine show its check."""
    try:
        low, high = float(gap[0]), float(gap[1])
    except (TypeError, ValueError, IndexError):
        return 0.0
    low, high = max(0.0, min(low, GAP_MAX_SECONDS)), max(0.0, min(high, GAP_MAX_SECONDS))
    seconds = rand(min(low, high), max(low, high))
    sleep(seconds)
    return seconds


def read_page(url, browser="Google Chrome", osa=run_osa, sleep=time.sleep, clock=time.time, clip_read=None, links=False, gap=None, rand=random.uniform, data=None):
    """-> {status: done | failed | needs_human, text, reason?}. `osa(script) -> (ok, output)`, the clock and the random gap are passed in so a test needs no Mac.
    links=True returns the page's HTML source after SOURCE_MARK (the links are in it).
    data={list, fields} returns DATA_MARK + the JSON rows of that list in the page's own data (a job board's results), taken from the page source."""
    if not re.match(r"^https?://\S+$", str(url or "")):
        return {"status": "failed", "text": "not a usable link"}
    if browser != "Google Chrome":
        return {"status": "failed", "text": f"reading a page needs Google Chrome, not {browser}"}
    request = data_request(data) if data is not None else None
    if data is not None and request is None:
        return {"status": "failed", "text": "not a usable data request"}
    if gap:
        _gap(gap, sleep, rand)
    ok, out = osa(_tab(browser, f'activate\nif (count of windows) = 0 then make new window\ntell front window to make new tab with properties {{URL:"{_q(url)}"}}'))
    if not ok:
        return {"status": "failed", "text": f"could not open the page ({out[-120:]})"}
    opened = 1
    try:
        _wait_loaded(browser, osa, sleep, clock)
        title = _clear_check(browser, osa, sleep)
        if CHALLENGE.search(title or ""):
            return {"status": "failed", "text": f"blocked: the page showed a check ({title[:80]})", "reason": "blocked"}
        if links or request:                                                     # the source of the page holds the links and the data: a view-source tab, copied
            ok, _ = osa(_tab(browser, f'tell front window to make new tab with properties {{URL:"view-source:{_q(url)}"}}'))
            opened += 1 if ok else 0
            _wait_loaded(browser, osa, sleep, clock)
            how, text = "source", _copy_all(osa, sleep, clip_read)
            if request:
                return _data_result(text, request, sleep, clip_read)
            text = (SOURCE_MARK + "\n" + text) if text else ""
        else:
            how, text = "copy", _copy_all(osa, sleep, clip_read)
        cap = LINK_CHARS if links else PAGE_CHARS
        text = re.sub(r"[ \t]+\n", "\n", str(text or "")).strip()
        head = text[:300]
        if CHALLENGE.search(head) and len(text) < 600:
            return {"status": "failed", "text": f"blocked: the page showed a check ({head[:80]})", "reason": "blocked"}
        if len(text) < MIN_CHARS:
            return {"status": "failed", "text": f"the page gave only {len(text)} characters ({how}); {COPY_HINT}" if not text else f"the page gave only {len(text)} characters ({how})"}
        return {"status": "done", "text": text[:cap]}
    finally:
        for _ in range(opened):
            osa(_tab(browser, "close active tab of front window"))              # every tab opened here is closed whatever happened


def _data_result(text, request, sleep, clip_read):
    if not text:
        return {"status": "failed", "text": f"the page data could not be read: {COPY_HINT}"}
    rows, error = rows_from_source(text, *request)
    if rows is None and any(m in error for m in MISSING):                        # a big page may still be on its way to the clipboard: read it once more
        sleep(2)
        rows, error = rows_from_source((clip_read or _pbpaste)(), *request)
    if rows is None:
        if CHALLENGE.search(text[:300]) and len(text) < 600:
            return {"status": "failed", "text": f"blocked: the page showed a check ({text[:80]})", "reason": "blocked"}
        return {"status": "failed", "text": f"the page data could not be read: {error}"}
    out = DATA_MARK + json.dumps({"rows": rows}, ensure_ascii=False, separators=(",", ":"))
    if len(out) > DATA_CHARS:
        return {"status": "failed", "text": f"the page data is {len(out)} characters, over the limit of {DATA_CHARS}"}
    return {"status": "done", "text": out}


def _wait_loaded(browser, osa, sleep, clock):
    began = clock()
    while clock() - began < LOAD_SECONDS:                                        # the tab says when it has stopped loading
        ok, out = osa(_tab(browser, "return loading of active tab of front window"))
        if ok and out.strip().lower() == "false":
            break
        sleep(0.5)
    sleep(SETTLE_SECONDS)


def _clear_check(browser, osa, sleep):
    """The tab's title once a bot check that clears by itself has had its time."""
    waited, title = 0.0, ""
    while True:
        ok, title = osa(_tab(browser, "return title of active tab of front window"))
        if not (ok and CHALLENGE.search(title or "")) or waited >= CHALLENGE_SECONDS:
            return title if ok else ""
        sleep(2)
        waited += 2


def _copy_all(osa, sleep, clip_read):
    osa('set the clipboard to ""')                                               # an earlier page's text must never be taken for this one
    ok, _ = osa('tell application "System Events"\nkeystroke "a" using command down\ndelay 0.4\nkeystroke "c" using command down\nend tell')
    if not ok:
        return ""
    sleep(0.5)
    return (clip_read or _pbpaste)()


def _pbpaste():
    try:
        return subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=5).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
