"""Prints a CSV (reply, verdict, action taken, microseconds added) for the reply format check: python3 live/tests/replycheck_cases.py > reply_format_test.csv
The action is that of the first attempt; the microseconds are what the check costs on that reply (the best of many runs)."""
import csv
import sys
import timeit
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import replycheck as rc

CASES = ["«click!200,300»", "«done!\"All fields are filled in.\"»", "«type!\"Jane Doe\"»", "«noop!»", "Now I click the Apply button. «click!640,400»", "«click!640,400» and then the form should open.",
         "The form is open and I will fill in the name next.", "I am done.", "clik!200,300", "«clik!200,300»", "«click!abc,300»", "«click!200»", "«click!1,2» «click!3,4»", "«click!1,2>key!return»", "«click!1,2» «clik!3,4»", "", "«"]
ACTIONS = {"accept": "run the command", "remind": "reject, ask again with the reminder and the newest screenshot", "force": "reject, ask again without thinking, starting with «", "human": "stop: needs human: invalid format"}


def main(out=sys.stdout):
    w = csv.writer(out); w.writerow(["reply", "verdict", "action taken", "microseconds added"])
    for r in CASES:
        why = rc.check(r); us = min(timeit.repeat(lambda: rc.check(r), number=2000, repeat=5)) / 2000 * 1e6
        w.writerow([r, "valid" if why is None else f"invalid: {why}", ACTIONS[rc.action(1, why)], f"{us:.1f}"])
    w.writerow(["(third reply in a row invalid)", "invalid", ACTIONS[rc.action(3, "x")] + " (never done!)", ""])


if __name__ == "__main__": main()
