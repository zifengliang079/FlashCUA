"""AH-600-3 stage 3 on the Mac: read a filled job application form back out of the browser, and tell from the page text whether the site confirmed a submission.

The agent never trusts the small model's own report of what it typed (AH-600-4): after a fill step it reads every field of the page itself and sends the values to the
backend, where plain code compares them with the approved answers and the large model judges the rest. Read only: the script changes nothing on the page.
It needs the browser to allow JavaScript from Apple Events (Safari: Develop > Allow JavaScript from Apple Events; Chrome: View > Developer > Allow JavaScript from Apple Events).
"""
import base64
import json
import os
import re
import subprocess
import tempfile

READ_LIMIT = 4000                                          # characters of one value, as the backend keeps them
FIELD_LIMIT = 80

# Runs in the page and returns a JSON string: [{label, value, kind, page}]. A radio or checkbox group is one entry holding the chosen options joined by "; ".
OBSERVE_JS = r"""(function () {
  var text = function (n) { return n ? (n.innerText || n.textContent || '').replace(/\s+/g, ' ').trim() : ''; };
  var labelOf = function (el) {
    var id = el.id, by = el.getAttribute('aria-labelledby'), l = '';
    if (id) { var f = document.querySelector('label[for="' + id.replace(/"/g, '\\"') + '"]'); if (f) l = text(f); }
    if (!l && by) l = by.split(/\s+/).map(function (i) { return text(document.getElementById(i)); }).join(' ').trim();
    if (!l) l = el.getAttribute('aria-label') || '';
    if (!l) { var w = el.closest('label'); if (w) l = text(w); }
    if (!l) { var g = el.closest('fieldset'); if (g && g.querySelector('legend')) l = text(g.querySelector('legend')); }
    if (!l) l = el.getAttribute('placeholder') || el.name || '';
    return l.replace(/\s*\*\s*$/, '').trim();
  };
  var groupLabel = function (el) {
    var g = el.closest('fieldset,[role="radiogroup"],[role="group"]');
    var l = g ? (text(g.querySelector('legend')) || g.getAttribute('aria-label') || text(document.getElementById(g.getAttribute('aria-labelledby') || '_'))) : '';
    return (l || labelOf(el)).replace(/\s*\*\s*$/, '').trim();
  };
  var out = [], groups = {}, page = location.pathname.slice(0, 80);
  document.querySelectorAll('input,textarea,select').forEach(function (el) {
    var type = (el.type || el.tagName).toLowerCase();
    if (/^(hidden|submit|button|reset|image|search)$/.test(type) || el.disabled) return;
    var r = el.getBoundingClientRect();
    if (type !== 'file' && (r.width === 0 || r.height === 0) && type !== 'radio' && type !== 'checkbox') return;
    if (type === 'radio' || type === 'checkbox') {
      var name = (el.name || labelOf(el)) + '|' + type, label = groupLabel(el);
      var g = groups[name] || (groups[name] = { label: label, value: [], kind: type, page: page, i: out.length }); if (!groups[name].done) { groups[name].done = true; out.push(g); }
      if (el.checked) { var own = labelOf(el) || el.value; if (own && own !== label) g.value.push(own); else g.value.push(el.value); }
      return;
    }
    var value = type === 'file' ? Array.prototype.map.call(el.files || [], function (f) { return f.name; }).join('; ')
      : el.tagName === 'SELECT' ? Array.prototype.filter.call(el.options, function (o) { return o.selected && !o.disabled; }).map(function (o) { return text(o); }).join('; ')
      : el.value;
    out.push({ label: labelOf(el), value: value, kind: type === 'file' ? 'file' : el.tagName === 'SELECT' ? 'dropdown' : el.tagName === 'TEXTAREA' ? 'long text' : 'text', page: page });
  });
  return JSON.stringify(out.map(function (o) { return { label: o.label, value: Array.isArray(o.value) ? o.value.join('; ') : o.value, kind: o.kind, page: o.page }; }));
})()"""

# What a site shows after a real submission. Plain words only: a page that merely has a "Submit" button never matches.
CONFIRMATION_RE = re.compile(r"(thank you for (?:your )?(?:applying|application|interest|submitting)|your application (?:has been|was|is) (?:submitted|received|sent)|application (?:submitted|received|complete)|we(?:'|’)?ve received your application|successfully (?:submitted|applied))", re.I)


def applescript_for(browser, js):
    """The AppleScript that runs the JavaScript in the front page of the browser and returns its result."""
    quoted = '"' + js.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if browser == "Safari":
        return f'tell application "Safari" to do JavaScript {quoted} in current tab of front window'
    return f'tell application {json.dumps(browser)} to execute front window\'s active tab javascript {quoted}'


def run_js(browser, js, timeout=30):
    """-> the script's text result, or None when the browser refused (JavaScript from Apple Events is off) or timed out. Never raises."""
    try:
        done = subprocess.run(["/usr/bin/osascript", "-e", applescript_for(browser, js)], capture_output=True, text=True, timeout=timeout)
        return done.stdout.strip() if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def parse_observed(text):
    """The page script's JSON -> [{label, value, kind, page}], cleaned and capped like the backend does. None when the text is not the list (the read failed)."""
    try:
        rows = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        if not isinstance(r, dict) or not str(r.get("label") or "").strip():
            continue
        row = {"label": str(r["label"]).strip()[:150], "value": str(r.get("value") or "")[:READ_LIMIT]}
        for key, cap in (("kind", 24), ("page", 80)):
            if str(r.get(key) or "").strip():
                row[key] = str(r[key]).strip()[:cap]
        out.append(row)
        if len(out) >= FIELD_LIMIT:
            break
    return out


def read_form(browser, runner=run_js):
    """Every field of the page in front, as the form holds it now. None when it could not be read."""
    return parse_observed(runner(browser, OBSERVE_JS))


def confirmation_in(page_text):
    """The sentence of the page that confirms a submission, or None. The page text is data: only a match of CONFIRMATION_RE counts."""
    m = CONFIRMATION_RE.search(re.sub(r"\s+", " ", str(page_text or "")))
    if not m:
        return None
    flat = re.sub(r"\s+", " ", page_text)
    start = max(0, flat.lower().find(m.group(0).lower()) - 20)
    return flat[start:start + 200].strip()


def read_confirmation(browser, runner=run_js):
    """-> the confirmation text of the page in front, or None."""
    return confirmation_in(runner(browser, "document.body ? document.body.innerText.slice(0, 6000) : ''"))


# AH-600-3 session probe. Each runs in the page and returns "1" or "0".
CAPTCHA_JS = "(function(){return document.querySelector('iframe[src*=\"recaptcha\"],iframe[src*=\"hcaptcha\"],.g-recaptcha,.h-captcha,[data-sitekey]')?'1':'0'})()"
SESSION_JS = ("(function(){var t=(document.body?document.body.innerText:'').slice(0,3000).toLowerCase();"
              "var pw=document.querySelector('input[type=password]');"
              "return (pw||/session (has )?(expired|timed out)|you (have been|were) (signed|logged) out|please (sign|log) in again/.test(t))?'1':'0'})()")


def captcha_present(browser, runner=run_js):
    return runner(browser, CAPTCHA_JS) == "1"


def session_lost(browser, runner=run_js):
    """True when the page in front is a sign-in page or says the session ended (a form that timed out the person)."""
    return runner(browser, SESSION_JS) == "1"


def reload_page(browser, runner=run_js):
    """Reload the page in front, the way a person would. True when the browser accepted it. Never used while a CAPTCHA is on the page: a reload would lose the challenge."""
    return runner(browser, "location.reload(); 'ok'") == "ok"


def take_picture(runner=subprocess.run, max_bytes=1_500_000):
    """AH-600-3: a JPEG of the screen as it is, for the Slack message (kept at most max_bytes: scaled down to 1600 px wide). -> bytes, or None when it could not be taken.
    The picture can show the candidate's details; the caller sends it to the backend only, never prints it."""
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        runner(["/usr/sbin/screencapture", "-x", "-t", "jpg", path], capture_output=True, timeout=20, check=True)
        runner(["/usr/bin/sips", "-Z", "1600", "-s", "formatOptions", "60", path], capture_output=True, timeout=20)
        with open(path, "rb") as f:
            data = f.read(max_bytes + 1)
        return data if 4 < len(data) <= max_bytes else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def picture_body(kind, data):
    return {"kind": kind, "jpegBase64": base64.b64encode(data).decode()}
