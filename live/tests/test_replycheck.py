"""The reply format check (live/replycheck.py), without torch: what counts as one command, and what happens after a reply that is not."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import replycheck as rc


def decide(replies):
    """Replies in the order the model gives them in one turn -> (what happened, attempts, rejected): the loop of Session._generate_turn without the model."""
    rejected = []
    for attempt, r in enumerate(replies, 1):
        why = rc.check(r); step = rc.action(attempt, why)
        if step == "accept": return "run", attempt, rejected
        rejected.append(dict(attempt=attempt, text=r, why=why))
        if step == "human": return rc.HUMAN, attempt, rejected
    raise AssertionError("the model was not asked often enough")


class Check(unittest.TestCase):
    def test_valid(self):
        for r in ("«click!200,300»", "«key!return»", "«done!\"found it\"»", "«noop!»", "«scroll!-3»", "«type!\"hello\"»"):
            self.assertIsNone(rc.check(r), r)

    def test_prose_and_one_command(self):
        self.assertIsNone(rc.check("The form is open, now the name. «click!200,300»"))
        self.assertIsNone(rc.check("«click!200,300» and then we will see"))

    def test_plain_sentence(self):
        self.assertEqual(rc.check("The page has loaded and the form is visible."), "no command")

    def test_misspelled_command(self):
        self.assertIn("no event clik", rc.check("«clik!200,300»"))
        self.assertEqual(rc.check("clik!200,300"), "no command")
        self.assertIn("not a number", rc.check("«click!abc,300»"))

    def test_two_commands(self):
        self.assertEqual(rc.check("«click!1,2» «click!3,4»"), "more than one command")
        self.assertEqual(rc.check("«click!1,2>key!return»"), "more than one command")

    def test_empty(self):
        for r in ("", "   ", None, "«", "««»"): self.assertIsNotNone(rc.check(r), repr(r))

    def test_valid_command_among_bad_one(self):
        self.assertIsNotNone(rc.check("«click!1,2» «clik!3,4»"))


class Repair(unittest.TestCase):
    def test_inner_quote_is_escaped(self):
        bad = '«done!"Listed 10 jobs: 1) "Senior" Engineer, NYT; 2) B"»'
        self.assertIsNotNone(rc.check(bad))
        fixed = rc.repair(bad)
        self.assertEqual(fixed, '«done!"Listed 10 jobs: 1) \\"Senior\\" Engineer, NYT; 2) B"»'); self.assertIsNone(rc.check(fixed))
        self.assertIsNotNone(rc.repair('«fail!"the "x" button is gone"»'))

    def test_nothing_else_is_repaired(self):
        self.assertIsNone(rc.repair('«done!"fine"»'))                                  # (already valid)
        self.assertIsNone(rc.repair('«click!1,2» «done!"a "b" c"»'))                   # (two commands are never joined)
        self.assertIsNone(rc.repair("I cannot do this."))
        self.assertIsNone(rc.repair('«done!"no closing quote»'))
        self.assertIsNone(rc.repair(None))


class Human(unittest.TestCase):
    DONE = '«done!"Read 3 jobs: 1) A — B; https://x.com/a 2) "C" — D; https://x.com/b | WARNINGS: check the date"»'

    def test_last_done_goes_with_the_failure(self):
        h = rc.human(self.DONE)
        self.assertIsNone(rc.check(h)); self.assertTrue(h.startswith('«fail!"human: invalid format | last done: Read 3 jobs'))
        self.assertIn('\\"C\\"', h); self.assertNotIn("WARNINGS", h)

    def test_without_a_done_it_is_the_plain_failure(self):
        for x in ("", None, "«click!1,2»", "Now exact one command."): self.assertEqual(rc.human(x), rc.HUMAN)

    def test_long_text_is_cut(self):
        h = rc.human('«done!"' + "x" * 9000 + '"»'); self.assertIsNone(rc.check(h)); self.assertLess(len(h), rc.LAST_DONE_MAX + 100)


class Retry(unittest.TestCase):
    OK, BAD = "«click!200,300»", "I will click the button now."

    def test_first_time(self): self.assertEqual(decide([self.OK]), ("run", 1, []))

    def test_second_time(self):
        r = decide([self.BAD, self.OK]); self.assertEqual(r[:2], ("run", 2)); self.assertEqual([x["attempt"] for x in r[2]], [1]); self.assertEqual(r[2][0]["text"], self.BAD)

    def test_third_time(self):
        r = decide(["«clik!1,2»", self.BAD, self.OK]); self.assertEqual(r[:2], ("run", 3)); self.assertEqual([x["attempt"] for x in r[2]], [1, 2])

    def test_needs_human(self):
        r = decide([self.BAD, "«clik!1,2»", "«click!1,2» «click!3,4»"])
        self.assertEqual(r[:2], (rc.HUMAN, 3)); self.assertEqual(len(r[2]), 3)
        self.assertEqual(rc.HUMAN, '«fail!"human: invalid format"»'); self.assertIsNone(rc.check(rc.HUMAN)); self.assertNotIn("done!", rc.HUMAN)

    def test_steps(self):
        self.assertEqual([rc.action(n, "x") for n in (1, 2, 3, 4)], ["remind", "force", "human", "human"]); self.assertEqual(rc.action(2, None), "accept")

    def test_reminder_tells_how_to_finish(self): self.assertIn("done!", rc.REMINDER); self.assertIn("«click!", rc.REMINDER)


if __name__ == "__main__": unittest.main()


class FormatReminder(unittest.TestCase):
    def test_the_reminder_holds_the_whole_format(self):
        for w in ("ONE command", "«click!X,Y»", "«key!cmd,l»", "«key!return»", "«noop!»", "«done!", "«fail!", "Never join commands"):
            self.assertIn(w, rc.REMINDER)

    def test_the_commands_it_shows_are_valid(self):
        for c in ("«click!1,2»", "«type!\"text\"»", "«key!ctrl,l»", "«key!return»", "«scroll!-3»", "«noop!»", "«done!\"x\"»", "«fail!\"x\"»"):
            self.assertIsNone(rc.check(c), c)


class QuotesInsideAText(unittest.TestCase):
    def test_a_done_with_an_unescaped_quote_inside_is_rejected(self):
        why = rc.check('«done!"The page title is "Google" — https://www.google.com loaded."»')
        self.assertIn("done!", why); self.assertIn('\\"', why)

    def test_the_same_text_with_the_quotes_escaped_is_fine(self):
        self.assertIsNone(rc.check('«done!"The page title is \\"Google\\" ok."»'))
        self.assertIsNone(rc.check('«fail!"human: login"»')); self.assertIsNone(rc.check('«answer!"42"»'))

    def test_a_note_with_a_place_and_a_text_is_still_fine(self):
        self.assertIsNone(rc.check('«note!10,20,"look here"»'))

