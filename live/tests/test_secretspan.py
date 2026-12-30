import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import secretspan


class SpanRules(unittest.TestCase):
    def run_seq(self, seq):
        s = secretspan.Span()
        return [s.feed(x) for x in seq]

    def test_marked_span_is_hidden_from_start_to_end_inclusive(self):
        seq = ["«click!1,2»", '«note!"secret:start"»', "«click!5,5»", '«type!"123456"»', '«note!"secret:end"»', "«click!1,1»"]
        self.assertEqual(self.run_seq(seq), [False, True, True, True, True, False])

    def test_marks_with_a_point_before_the_text_count(self):                           # (session live9d062a8c: the model wrote «note!190,204,"secret:start"»)
        seq = ["«click!1,2»", '«note!190,204,"secret:start"»', "«click!565,204»", '«note!640,100,"secret:end"»', "«click!1,1»"]
        self.assertEqual(self.run_seq(seq), [False, True, True, True, False])

    def test_the_marks_the_guide_asks_for_are_valid_commands(self):                  # (runs live07b85da7 and live870cc3f2: the guide showed «note!"secret:start"», the format check refused it three times, and the step ended as invalid format)
        import re
        import replycheck
        marks = re.findall(r"«note![^»]*»", secretspan.GUIDE)
        self.assertEqual(len(marks), 2)
        for m in marks:
            self.assertIsNone(replycheck.check(m), m)
        self.assertEqual(self.run_seq(marks), [True, True])

    def test_a_code_typed_without_a_mark_is_hidden_alone(self):
        self.assertEqual(self.run_seq(["«type!\"482913\"»", "«type!\"hello\"»", "«type!\"ab\"»"]), [True, False, False])

    def test_prose_around_the_command_does_not_matter(self):
        self.assertEqual(self.run_seq(['I need the code.\n«note!"secret:start"»', "<think>the code is 4829</think> «click!1,1»", '«note!"secret:end"»']), [True, True, True])

    def test_a_span_the_model_never_ends_is_closed(self):
        s = secretspan.Span()
        s.feed('«note!"secret:start"»')
        hidden = [s.feed("«click!1,1»") for _ in range(secretspan.MAX_TURNS)]
        self.assertTrue(all(hidden))
        self.assertFalse(s.feed("«click!1,1»"))

    def test_start_and_end_in_one_reply_is_just_that_turn(self):
        self.assertEqual(self.run_seq(['«note!"secret:start"»>«note!"secret:end"»', "«click!1,1»"]), [True, False])

    def test_no_text_is_not_secret(self):
        self.assertEqual(self.run_seq([None, ""]), [False, False])


if __name__ == "__main__":
    unittest.main()


class ImageFiles(unittest.TestCase):
    def test_every_local_module_the_server_imports_is_copied_into_the_image(self):
        import re
        here = Path(__file__).resolve().parent.parent
        copied = set(re.findall(r'"(\w+\.py)"', next(l for l in (here / "modal_live.py").read_text().splitlines() if '"server.py"' in l)))
        local = {p.stem for p in here.glob("*.py")}
        todo, seen = ["server.py", "session.py", "logship.py"], set()
        while todo:                                   # follow the imports of the copied modules too (session -> replycheck -> ril)
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            for mod in re.findall(r"^\s*import (\w+)", (here / name).read_text(), re.M):
                if mod in local and mod != "modal_live":
                    self.assertIn(mod + ".py", copied, f"{name} imports {mod}, which the image does not get")
                    todo.append(mod + ".py")
