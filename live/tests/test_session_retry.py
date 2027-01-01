"""AH-604-6: what the server does with a reply that is not a valid command, through the real Session._generate_turn (torch is stubbed; the engine is a script of replies)."""
import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.modules.setdefault("torch", mock.MagicMock())
import replycheck  # noqa: E402
import session  # noqa: E402

MARK = "</think>"
VALID = "«click!100,200»"


def run_turn(model_replies, inject=(), pace=None):
    """One turn of a session whose model answers with `model_replies` in order (the last one repeats). -> (session stand-in, the log entry, prompts, requests made)"""
    c = types.SimpleNamespace(turns=[], cut=0, mark=MARK, effort="on", lead="", end=7, format="qwen4", calls=False, one=False, enc=lambda s: [9], length=lambda: 0)
    prompts, asked, logged = [], [], []
    c.prompt = lambda n, cut, f, say, stamp: (prompts.append(stamp), ([1, 2, 3], None, None))[1]
    s = types.SimpleNamespace(ctx=c, o={"dump": False, **({"inject_replies": list(inject)} if inject else {})},         # (the test replies come in the options, as the Mac sends them)
                               acts=[], n=0, used=0, latest=None, small=None, said=[], sentences=[], stopped=False, errors={}, since=None, need=0, need_at=0,
                              keep_waits=False, one=False, resting=False, hold=0.0, settle=0.0, log=[], dumping=[], inject=[], loop=None, sid="liveabc",
                              link=mock.MagicMock(), pace=pace, _send=lambda: None, stamp=lambda f: "", _track_held=lambda *a: None)
    s.link.rtt.return_value = 160.0
    s._forced = lambda ids=None: True if ids is None else list(ids) + [99]              # (the prompt that ends with «: 99 marks it)
    s._canned = types.MethodType(session.Session._canned, s)

    async def model(ids, at, max_tokens, **k):
        asked.append(list(ids)); i = min(len(asked) - 1, len(model_replies) - 1)
        text = model_replies[i].removeprefix("«") if ids[-1] == 99 else MARK + model_replies[i]            # (after the prompt's own « when it is forced)
        yield types.SimpleNamespace(outputs=[types.SimpleNamespace(text=text, token_ids=[1, 2, 3])], finished=True, num_cached_tokens=None)
    s._request = model
    f = types.SimpleNamespace(n=1, at=0.0, t=0.0, raw=None, item=None)
    with mock.patch.object(session.logship, "turn", lambda sess, rec: logged.append(rec)):
        asyncio.run(session.Session._generate_turn(s, f, "", [], None, 0.0))
    return s, logged[0], prompts, asked


class RejectedReplies(unittest.TestCase):
    def test_a_plain_sentence_is_rejected_and_asked_again(self):
        s, rec, prompts, asked = run_turn(["I'll search for jobs, then fill in the sheet.", VALID])
        self.assertEqual(len(asked), 2); self.assertEqual(rec["attempts"], 2)
        self.assertEqual([r["why"] for r in rec["rejected"]], ["no command"])
        self.assertEqual(rec["text"], VALID)

    def test_a_misspelled_command_is_rejected_and_asked_again(self):
        s, rec, prompts, asked = run_turn(["«clik!1,2»", VALID])
        self.assertEqual(rec["attempts"], 2); self.assertIn("clik", rec["rejected"][0]["why"]); self.assertEqual(rec["text"], VALID)

    def test_commands_joined_in_one_answer_are_rejected(self):
        s, rec, prompts, asked = run_turn(['«type!"a"\nkeypress!return»', VALID])
        self.assertEqual(rec["attempts"], 2); self.assertEqual(rec["text"], VALID)

    def test_the_rejected_reply_is_saved_in_the_log_but_not_in_the_history(self):
        s, rec, prompts, asked = run_turn(["I will start now.", VALID])
        self.assertIn("I will start now.", rec["rejected"][0]["text"])
        self.assertEqual(len(s.ctx.turns), 1)                                           # (one turn in the model's history: the accepted reply only)
        self.assertNotIn("I will start now.", repr(s.ctx.turns[0].reply))
        self.assertEqual(s.ctx.turns[0].reply, [1, 2, 3, 7][:len(s.ctx.turns[0].reply)])

    def test_the_retry_carries_the_whole_format_reminder(self):
        s, rec, prompts, asked = run_turn(["words", "more words", VALID])
        self.assertNotIn(replycheck.FORMAT, prompts[0])
        self.assertIn(replycheck.REMINDER, prompts[1]); self.assertIn(replycheck.REMINDER, prompts[2])

    def test_the_third_try_is_forced_to_start_with_the_command(self):
        s0, rec, prompts, asked = run_turn(["words", "more words", VALID])
        self.assertEqual([a[-1] for a in asked], [3, 3, 99])                            # (only the third is asked for with the prompt that ends with «)
        self.assertEqual(rec["attempts"], 3); self.assertEqual(rec["text"], VALID)


class PaceBetweenActions(unittest.TestCase):
    def test_pace_option_is_a_range_of_seconds_or_nothing(self):
        self.assertEqual(session.pace_of([0.5, 3]), (0.5, 3.0))
        self.assertEqual(session.pace_of((0, 0)), (0.0, 0.0))
        for bad in (None, [], [1], [3, 0.5], [0, 11], [-1, 2], ["a", 1], [True, 2], "1,2", {"a": 1}, [1, 2, 3]):
            self.assertIsNone(session.pace_of(bad))

    def test_the_next_turn_waits_a_random_time_inside_the_range_after_an_action(self):
        s, rec, prompts, asked = run_turn([VALID], pace=(2.0, 2.0))
        self.assertAlmostEqual(s.hold - rec["end"], 2000.0, places=3)
        with mock.patch.object(session.random, "uniform", lambda a, b: b):
            s, rec, prompts, asked = run_turn([VALID], pace=(0.5, 3.0))
        self.assertAlmostEqual(s.hold - rec["end"], 3000.0, places=3)

    def test_no_pace_no_wait_and_a_noop_is_never_paced(self):
        s, rec, prompts, asked = run_turn([VALID])
        self.assertAlmostEqual(s.hold - rec["end"], 0.0, places=3)
        s, rec, prompts, asked = run_turn(["«noop!»"], pace=(2.0, 2.0))
        self.assertAlmostEqual(s.hold - rec["end"], 0.0, places=3)


class SentenceWithACommand(unittest.TestCase):
    def test_a_sentence_with_a_valid_command_still_runs_the_command(self):
        s, rec, prompts, asked = run_turn(["Okay, I will click the box now. «click!100,200»"])
        self.assertEqual(len(asked), 1); self.assertEqual(rec["attempts"], 1); self.assertEqual(rec["rejected"], [])
        self.assertIn("click!100,200", rec["text"])


class ThreeWrongRepliesInARow(unittest.TestCase):
    def test_the_step_stops_as_needs_human_invalid_format(self):
        s, rec, prompts, asked = run_turn(["words", "«clik!1,2»", '«type!"a"\nkeypress!return»', VALID])
        self.assertEqual(len(asked), 3)                                                 # (two retries, no third: the fourth reply is never asked for)
        self.assertEqual(rec["attempts"], 3); self.assertEqual(len(rec["rejected"]), 3)
        self.assertEqual(rec["text"], replycheck.HUMAN); self.assertIn('fail!"human: invalid format"', rec["text"])
        self.assertEqual(s.acts[-1][3], replycheck.HUMAN)                               # (what the Mac gets)

    def test_done_is_never_made_up_for_the_model(self):
        s, rec, prompts, asked = run_turn(["words"])
        self.assertNotIn("done!", rec["text"]); self.assertEqual(s.ctx.turns, [])       # (and the halted turn is not in the history)


class InjectedReplies(unittest.TestCase):
    def test_test_replies_come_first_then_the_model_answers_and_they_are_marked(self):
        s, rec, prompts, asked = run_turn([VALID], inject=["only a sentence", "«clik!1,2»"])
        self.assertEqual(len(asked), 1)                                                 # (the engine was asked once: for the third answer)
        self.assertEqual(rec["attempts"], 3); self.assertEqual([r.get("test") for r in rec["rejected"]], [True, True]); self.assertEqual(rec["text"], VALID)

    def test_three_test_replies_stop_the_step_without_asking_the_model(self):
        s, rec, prompts, asked = run_turn([VALID], inject=["a", "b", "c"])
        self.assertEqual(asked, []); self.assertEqual(rec["text"], replycheck.HUMAN)


if __name__ == "__main__":
    unittest.main()
