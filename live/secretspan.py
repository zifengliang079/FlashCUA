"""Which turns of a session hold a one-time code (AH-604-3/-4): their screenshot, reasoning and command are never saved, only the turn number and the time.
The model marks the span itself, in two harmless notes: «note!"secret:start"» before it opens a candidate's email for a code or a link, «note!"secret:end"» once the code or
link is used on the site. The model server (logship) and the Mac agent (agentd) both read the same replies with this class, so both leave out the same turns.
A code typed on its own (type! of 4 to 10 digits) is hidden even with no mark, and a span the model never ends is closed after MAX_TURNS."""
import re

AT = r"(?:-?\d+\s*,\s*-?\d+\s*,\s*)?"                  # (the model often writes a point before the text, like «note!190,204,"secret:start"»)
START = re.compile(r"«\s*note!\s*" + AT + r"\"?\s*secret:start\b", re.I)
END = re.compile(r"«\s*note!\s*" + AT + r"\"?\s*secret:end\b", re.I)
CODE = re.compile(r"«\s*type!\s*\"\s*[\d\s-]{4,12}\"?\s*»?\s*$", re.I)
MAX_TURNS = 60

GUIDE = ("A one-time code or a sign-in link may come by email. Before you open the candidate's email for it, answer «note!640,100,\"secret:start\"»; "
         "when the code or link has been used on the site, answer «note!640,100,\"secret:end\"» (a note always has a point: note!X,Y,\"text\"). "
         "Nothing between the two is recorded. Never say the code in your own words.")


class Span:
    """feed(text) -> True when the turn with this reply must be left out of every record. Call it once per turn, in order."""

    def __init__(self):
        self.on, self.count = False, 0

    def feed(self, text):
        text = str(text or "")
        if self.on:
            self.count += 1
            if END.search(text) or self.count >= MAX_TURNS:
                self.on, self.count = False, 0
            return True
        if START.search(text):
            self.on, self.count = not END.search(text), 0
            return True
        return bool(CODE.search(text.strip()))
