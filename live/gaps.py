"""The gaps between the turns of a session log (AH-604 DONE WHEN: the median is around 0.5 s).
python gaps.py <session json | folder of log parts | entries.jsonl>
gap = the time from the end of one turn's answer to the start of the next turn's work on the model server (`start` of turn n+1 minus `end` of turn n, ms, one clock),
which is the time the loop spends between two steps: the screenshot, the action and the wait for the screen. Turns with a one-time code count (their times are kept).
Also printed: the answer time (`end` minus `p`) per turn. Waiting turns (noop!) are in the count; --no-noop leaves them out."""
import statistics
import sys
from pathlib import Path

import logship


def turns(entries, skip_noop=False):
    out = [e for e in entries if isinstance(e, dict) and e.get("kind", "turn") == "turn" and isinstance(e.get("timings", e), dict)]
    rows = []
    for e in out:
        t = e.get("timings") or e
        n = e.get("turn", e.get("n"))
        if n is None or not isinstance(t.get("end"), (int, float)): continue
        if skip_noop and not e.get("secret") and logship.is_noop(e.get("command") or e.get("text")): continue
        rows.append((int(n), t))
    return sorted(rows, key=lambda r: r[0])


def summary(entries, skip_noop=False):
    rows = turns(entries, skip_noop)
    gaps = [b["start"] - a["end"] for (_, a), (_, b) in zip(rows, rows[1:]) if isinstance(b.get("start"), (int, float)) and b["start"] >= a["end"]]
    answers = [t["end"] - t["p"] for _, t in rows if isinstance(t.get("p"), (int, float)) and t["end"] >= t["p"]]
    med = lambda v: round(statistics.median(v), 1) if v else None
    return {"turns": len(rows), "median_gap_ms": med(gaps), "median_answer_ms": med(answers), "gaps": len(gaps)}


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args: sys.exit(__doc__)
    print(summary(logship.load(Path(args[0])), "--no-noop" in sys.argv))
