"""Is a reply one FlashCUA command? A reply is valid when it holds exactly one valid command (ril's reader and checker); prose around it does not count. And what to do when it is not:
ask again in the same turn, twice at most (1: the newest screenshot and a short reminder of the form; 2: no thinking, the reply starts with «), then stop the step for a person."""
import re

import ril

FORMAT = ("Every answer is exactly ONE command between « and », and nothing else: no plan, no explanation, no list. Commands: «click!X,Y», «type!\"text\"», «key!ctrl,l» (key names separated by commas), «key!return», «scroll!-3», «noop!», "
          "«done!\"what you did or found\"», «fail!\"why\"». A quote inside a text is written \\\" (a backslash before it): «done!\"The title is \\\"Google\\\"\"». Never join commands with commas, > or new lines: to open the address bar, type, and press Return, answer «key!cmd,l», then «type!\"text\"», then «key!return», one in each answer.")
REMINDER = "Your last answer was not exactly one command, so nothing was carried out. " + FORMAT
HUMAN = '«fail!"human: invalid format"»'            # (the Mac's words for a step that needs a person: fail!"human: ...")
RETRIES = 2
TEXTS = ("done", "fail", "answer")                          # (events whose only argument is a sentence)


def check(reply):
    """-> None if valid, else why in a few words. `reply`: the model's text, or the program found in it; prose around the command is ignored."""
    reply = reply or ""; steps = ril.Reader().feed(reply)                                  # (typed text is a step of its own, and the reader gives no event for the type! that holds it)
    if not steps: return "no command" if "«" not in reply or not reply.strip() else "empty command"
    if len(steps) == 1 and steps[0][0] == "event" and steps[0][1] in TEXTS and len(steps[0][2]) > 1:   # (a quote inside the text ended it: the rest, and the word between, would be lost)
        return f'{steps[0][1]}! takes one text: write a quote inside it as \\" (a backslash before it)'
    return "more than one command" if len(steps) > 1 else ril.problem(steps[0])         # (type!"a">type!"b" is two text steps)


LAST_DONE_MAX = 3500                                          # (characters of the last refused done! that go with the failure: the unit text the backend reads is cut at 4000)
TAILS = re.compile(r"\s*\|\s*(NEEDS HUMAN|WARNINGS|OPTIONAL)\s*:.*$", re.I | re.S)


def human(last_done):
    """The reply that ends a step after three refused replies. Without a done! among them it is HUMAN. When the last refused reply was a complete done! (run 132: ten jobs lost), that text goes with the failure:
    fail!"human: invalid format | last done: <the text>"; the backend reads it (a person is not needed for a reply that only has the wrong form). -> a reply that passes check()"""
    m = re.search(r'done!\s*"(.*?)"?\s*»?\s*$', last_done or "", re.S)
    text = TAILS.sub("", (m.group(1) if m else "").replace('\\"', '"')).strip()[:LAST_DONE_MAX]
    if not text: return HUMAN
    reply = '«fail!"human: invalid format | last done: ' + text.replace("\\", "\\\\").replace('"', '\\"') + '"»'
    return reply if check(reply) is None else HUMAN


def repair(reply):
    """-> the reply with its quotes escaped when its ONLY fault is an unescaped quote inside the text of a done!/fail!/answer! (run 132: a complete done! with 10 jobs was thrown away over one quote); else None.
    Only a reply with a single command is repaired, so two commands are never joined into one text; the repaired reply must pass check()."""
    reply = reply or ""
    if reply.count("«") != 1: return None
    m = re.search(r'«(done|fail|answer)!"(.*)"\s*»', reply, re.S)
    if not m: return None
    text = re.sub(r'(?<!\\)"', '\\\\"', m.group(2))
    if text == m.group(2): return None
    fixed = reply[:m.start()] + f'«{m.group(1)}!"{text}"»' + reply[m.end():]
    return fixed if check(fixed) is None else None


def action(attempt, why):
    """What next, after reply number `attempt` (1, 2, 3) was judged: accept | remind (ask again with the reminder) | force (ask again, no thinking, starting with «) | human"""
    return "accept" if why is None else ("remind", "force", "human")[min(attempt, RETRIES + 1) - 1]
