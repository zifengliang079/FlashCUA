import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gaps


def turn(n, start, p, end, command="«click!1,1»", **k):
    return {"kind": "turn", "turn": n, "command": command, "timings": {"start": start, "p": p, "end": end}, **k}


class Gaps(unittest.TestCase):
    def test_median_gap_and_answer_time(self):
        e = [turn(1, 0, 10, 200), turn(2, 700, 710, 900), turn(3, 1500, 1510, 1700), turn(4, 2200, 2210, 2400)]
        s = gaps.summary(e)
        self.assertEqual((s["turns"], s["gaps"], s["median_gap_ms"], s["median_answer_ms"]), (4, 3, 500.0, 190.0))

    def test_a_turn_with_a_code_still_counts_by_its_times(self):
        e = [turn(1, 0, 10, 200), turn(2, 700, 710, 900, command="", secret=True), turn(3, 1400, 1410, 1600)]
        self.assertEqual(gaps.summary(e)["median_gap_ms"], 500.0)

    def test_waiting_turns_can_be_left_out(self):
        e = [turn(1, 0, 10, 200), turn(2, 300, 310, 400, command="«noop!»"), turn(3, 1000, 1010, 1200)]
        self.assertEqual(gaps.summary(e)["gaps"], 2)
        self.assertEqual(gaps.summary(e, skip_noop=True)["median_gap_ms"], 800.0)

    def test_nothing_to_measure(self):
        self.assertEqual(gaps.summary([])["median_gap_ms"], None)


if __name__ == "__main__":
    unittest.main()
