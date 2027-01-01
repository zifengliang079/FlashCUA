"""AH-601: read one page by its link with no model: open it in the search browser, take the page's text, close the tab.

The backend decides what the text means; this only fetches. The text comes from the page itself (`document.body.innerText`, which needs Chrome's
"Allow JavaScript from Apple Events" switch) or, when that switch is off, from select-all + copy and the clipboard (which needs Accessibility for the process
that runs osascript). A challenge page ("Just a moment...") is reported as blocked, never as a page. Nothing here raises.
"""
import json
import random
import re
import subprocess
import time

PAGE_CHARS = 60000                                      # the most text kept of one page
LINK_CHARS = 400000                                     # a page read for its links (a search result page) may carry its source: the links are in it
MAX_LINKS = 400
LINKS_MARK = "---LINKS---"                              # after the text: one "anchor text<TAB>address" per line
SOURCE_MARK = "<!--source-->"                           # the text is the page's HTML source (the script switch was off): the backend takes the links out of it
GAP_MAX_SECONDS = 10
DATA_MARK = "---DATA---"                                # after it: the JSON {"rows": [[...]]} of a `data` read, or {"error": "..."}
DATA_CHARS = 60000                                      # the most a data read may return: cut JSON cannot be read, so a bigger answer fails instead
DATA_FIELDS_MAX = 20
DATA_NAME = re.compile(r"^[A-Za-z0-9_.]+$")             # the list path and the field names go inside a script: letters, digits, "_" and "." only
LOAD_SECONDS = 25                                       # how long a page may take to stop loading
SETTLE_SECONDS = 3                                      # a page that draws itself (a single-page app) gets this long after it says it has loaded
CHALLENGE_SECONDS = 20                                  # a bot check that clears by itself gets this long
CHALLENGE = re.compile(r"just a moment|enable javascript and cookies|verify you are human|attention required|access denied|are you a robot|captcha", re.I)
MIN_CHARS = 200                                         # less than this is an empty shell, not a page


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


# One script that returns the text, and the links when asked: no regex or backslash in it (it travels inside an AppleScript string).
_TEXT_JS = "document.body ? document.body.innerText : ''"
_LINKS_JS = ("(function(){var t=String.fromCharCode(9),n=String.fromCharCode(10);"
             "var a=Array.prototype.slice.call(document.querySelectorAll('a[href]'),0,%d).map(function(x){return (x.innerText||'').split(n).join(' ').trim().slice(0,200)+t+x.href});"
             "return (document.body?document.body.innerText:'')+n+'%s'+n+a.join(n)})()") % (MAX_LINKS, LINKS_MARK)


def data_request(data):
    """-> (list path, [field paths]) when `data` is { list, fields } with safe names, else None."""
    if not isinstance(data, dict): return None
    path, fields = data.get("list"), data.get("fields")
    if not (isinstance(path, str) and DATA_NAME.match(path) and isinstance(fields, list) and 0 < len(fields) <= DATA_FIELDS_MAX): return None
    if not all(isinstance(f, str) and DATA_NAME.match(f) for f in fields): return None
    return path, list(fields)


def _data_js(path, fields):
    """One script: the page's __NEXT_DATA__, the list at `path`, and for each item the named fields ([[...], ...] in the order of `fields`). The names were checked by data_request, so they are safe inside the quotes; no regex or backslash here."""
    get = "function(o,p){return p.split('.').reduce(function(a,k){return a==null?null:a[k]},o)}"
    return ("(function(){try{var el=document.getElementById('__NEXT_DATA__');"
            "if(!el)return JSON.stringify({error:'no __NEXT_DATA__ on the page'});"
            "var get=" + get + ";var list=get(JSON.parse(el.textContent),'" + path + "');"
            "if(!Array.isArray(list))return JSON.stringify({error:'no list at " + path + "'});"
            "var fields=" + repr(fields).replace("'", '"') + ";"
            "return JSON.stringify({rows:list.map(function(it){return fields.map(function(f){var v=get(it,f);return v===undefined?null:v})})})"
            "}catch(e){return JSON.stringify({error:String(e)})}})()")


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
    links=True also returns the page's links (a search result page): after LINKS_MARK from the script, or the whole HTML source after SOURCE_MARK when the script switch is off.
    data={list, fields} returns DATA_MARK + the JSON rows of that list in the page's own data (a job board's results): the script switch must be on, any other answer is a failure with its reason."""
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
        if request:
            return _read_data(browser, osa, title, request)
        text, how = "", "script"
        ok, out = osa(_tab(browser, f'return execute active tab of front window javascript "{_q(_LINKS_JS if links else _TEXT_JS)}"'), timeout=40)
        if ok:
            text = out
        elif links:                                                              # the switch is off: the page's source holds the links, and it is read by copying
            how = "source"
            osa(_tab(browser, f'tell front window to make new tab with properties {{URL:"view-source:{_q(url)}"}}'))
            opened += 1
            _wait_loaded(browser, osa, sleep, clock)
            text = _copy_all(osa, sleep, clip_read)
            text = (SOURCE_MARK + "\n" + text) if text else ""
        else:
            how = "copy"
            text = _copy_all(osa, sleep, clip_read)
        cap = LINK_CHARS if links else PAGE_CHARS
        text = re.sub(r"[ \t]+\n", "\n", str(text or "")).strip()
        head = text[:300]
        if CHALLENGE.search(title or "") or (CHALLENGE.search(head) and len(text) < 600):
            return {"status": "failed", "text": f"blocked: the page showed a check ({(title or head)[:80]})", "reason": "blocked"}
        if len(text) < MIN_CHARS:
            return {"status": "failed", "text": f"the page gave only {len(text)} characters ({how})"}
        return {"status": "done", "text": text[:cap]}
    finally:
        for _ in range(opened):
            osa(_tab(browser, "close active tab of front window"))              # every tab opened here is closed whatever happened


def _read_data(browser, osa, title, request):
    if CHALLENGE.search(title or ""):
        return {"status": "failed", "text": f"blocked: the page showed a check ({title[:80]})", "reason": "blocked"}
    ok, out = osa(_tab(browser, f'return execute active tab of front window javascript "{_q(_data_js(*request))}"'), timeout=40)
    if not ok:
        return {"status": "failed", "text": "the page data could not be read: turn on Chrome's View > Developer > Allow JavaScript from Apple Events"}
    try:
        answer = json.loads(out)
    except ValueError:
        return {"status": "failed", "text": "the page data could not be read: the answer was not JSON"}
    if not isinstance(answer, dict) or answer.get("error") or not isinstance(answer.get("rows"), list):
        return {"status": "failed", "text": f"the page data could not be read: {str((answer.get('error') if isinstance(answer, dict) else None) or 'no rows')[:120]}"}
    text = DATA_MARK + json.dumps({"rows": answer["rows"]}, ensure_ascii=False, separators=(",", ":"))
    if len(text) > DATA_CHARS:
        return {"status": "failed", "text": f"the page data is {len(text)} characters, over the limit of {DATA_CHARS}"}
    return {"status": "done", "text": text}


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
