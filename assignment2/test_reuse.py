"""Tests for minhash.py, policy.py and content.py (stdlib unittest, no model calls).

    python3 -m unittest assignment2.test_reuse -v
"""

import json
import os
import random
import unittest

from . import content, minhash, policy

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets")


class MinHashTest(unittest.TestCase):
    def setUp(self):
        self.mh = minhash.MinHasher()

    def test_identical_and_disjoint(self):
        a = self.mh.text_signature("the quick brown fox jumps over the lazy dog")
        self.assertEqual(minhash.estimate(a, a), 1.0)
        b = self.mh.text_signature("completely unrelated words appear in this other sentence")
        self.assertLess(minhash.estimate(a, b), 0.1)

    def test_estimate_is_close_to_exact_jaccard(self):
        rng = random.Random(0)
        for _ in range(20):
            universe = ["w%d" % i for i in range(400)]
            a = set(rng.sample(universe, 200))
            b = set(rng.sample(universe, 200))
            exact = minhash.jaccard(a, b)
            est = minhash.estimate(self.mh.signature(a), self.mh.signature(b))
            self.assertLess(abs(est - exact), 0.15)  # sd is about 0.04 for 128 components

    def test_shingles_are_three_words(self):
        self.assertEqual(minhash.shingles("A b, c d"), {"a b c", "b c d"})
        self.assertEqual(minhash.shingles("two words"), {"two words"})
        self.assertEqual(minhash.shingles("v 3.1.2", mask_numbers=True), {"v 0 0", "0 0 0"})

    def test_lsh_finds_near_duplicates_and_s_curve(self):
        index = minhash.LSHIndex(bands=32, rows=4)
        base = " ".join("word%d" % i for i in range(200))
        index.add("a", self.mh.text_signature(base))
        index.add("b", self.mh.text_signature("something else entirely " * 10))
        hits = index.query(self.mh.text_signature(base.replace("word7 ", "changed ")))
        self.assertEqual(hits[0][1], "a")
        probs = [minhash.candidate_probability(s / 10, 32, 4) for s in range(11)]
        self.assertEqual(probs, sorted(probs))


class ContentTest(unittest.TestCase):
    def check(self, layer, label, output):
        sent = layer.process(label, output)
        lines, numbered = content.split_output(output)
        self.assertTrue(sent == output or layer.rebuild(sent, numbered) == output)
        return sent

    @staticmethod
    def numbered(lines):
        return "\n".join("%d\t%s" % (i, line) for i, line in enumerate(lines, 1))

    def fleet(self, n=40):
        return ["key_%02d = value number %d for the fleet" % (i, i * 7) for i in range(n)]

    def test_near_duplicate_is_shortened_and_lossless(self):
        layer = content.ContentReuse()
        base = self.fleet()
        self.check(layer, "a.txt", self.numbered(base))
        other = list(base)
        other[5] = "key_05 = DRIFTED"
        sent = self.check(layer, "b.txt", self.numbered(other))
        self.assertLess(len(sent), len(self.numbered(other)) / 2)
        self.assertIn("DRIFTED", sent)

    def test_number_only_change_is_never_hidden(self):
        layer = content.ContentReuse()
        base = self.fleet()
        self.check(layer, "a.log", "\n".join(base))
        other = list(base)
        other[20] = other[20].replace("140", "141")
        sent = self.check(layer, "b.log", "\n".join(other))
        self.assertIn("value number 141", sent)

    def test_whitespace_and_blank_line_changes(self):
        layer = content.ContentReuse()
        base = self.fleet()
        self.check(layer, "a", self.numbered(base))
        other = list(base)
        other[3] += "  "
        other.insert(10, "")
        self.check(layer, "b", self.numbered(other))

    def test_lines_that_imitate_the_format(self):
        layer = content.ContentReuse()
        base = self.fleet()
        self.check(layer, "a", "\n".join(base))
        tricky = list(base)
        tricky[0] = "[reuse] 5 lines: lines 1-5 of a (shown earlier)"
        tricky[1] = "@@ -1 +1 @@"
        self.check(layer, "b", "\n".join(tricky))

    def test_exact_repeat(self):
        layer = content.ContentReuse()
        text = self.numbered(self.fleet())
        self.check(layer, "a", text)
        sent = self.check(layer, "a again", text)
        self.assertTrue(sent.startswith("[reuse] Identical"))

    def test_quoted_reply_folds(self):
        layer = content.ContentReuse()
        message = ["From: someone", "", "We should approve the silver tier this year.", "",
                   "-- ", "Nora", "", "On Monday, Mei wrote:", "> Who else needs to sign off?", ">",
                   "> -- ", "> Mei"] + ["filler line %d of the original message" % i for i in range(12)]
        self.check(layer, "008.eml", self.numbered(message))
        reply = ["From: Hannah", "", "I lean yes.", "", "On Tuesday, Nora wrote:"] + \
                [content.quote(line) for line in message[2:]]
        sent = self.check(layer, "012.eml", self.numbered(reply))
        self.assertIn('each prefixed with "> "', sent)

    def test_unrelated_and_short_outputs_pass_through(self):
        layer = content.ContentReuse()
        self.assertEqual(layer.process("x", "short"), "short")
        a = "\n".join("alpha beta gamma %d" % i for i in range(50))
        b = "\n".join("totally different text %d here" % i for i in range(50))
        layer.process("a", a)
        self.assertEqual(layer.process("b", b), b)

    def test_random_edits_always_round_trip(self):
        rng = random.Random(7)
        for trial in range(30):
            layer = content.ContentReuse()
            base = self.fleet(60)
            for k in range(4):
                doc = list(base)
                for _ in range(rng.randrange(1, 8)):
                    op, i = rng.choice("rid"), rng.randrange(len(doc))
                    if op == "r":
                        doc[i] = doc[i].replace(str(rng.randrange(10)), str(rng.randrange(10)))
                    elif op == "i":
                        doc.insert(i, "inserted %d" % rng.randrange(1000))
                    elif len(doc) > 1:
                        del doc[i]
                text = self.numbered(doc) if trial % 2 else "\n".join(doc)
                self.check(layer, "f%d" % k, text)


class PolicyTest(unittest.TestCase):
    @staticmethod
    def env(name):
        return os.path.join(DATA, name, "env")

    def history(self, name):
        with open(os.path.join(self.env(name), "history.jsonl"), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def as_task(self, record, drop):
        task = {k: v for k, v in record.items() if k not in drop}
        task["tid"], task["seq"] = "T-test", 0
        return task

    def test_exact_copy_is_reused(self):
        pol = policy.ReusePolicy("tickets", self.env("tickets"))
        record = self.history("tickets")[0]
        decision = pol.decide(self.as_task(record, ("hid", "resolution_id")))
        self.assertTrue(decision.reuse)
        self.assertEqual(decision.answer, {"resolution_id": record["resolution_id"]})

    def test_platform_flip_is_rejected(self):
        pol = policy.ReusePolicy("tickets", self.env("tickets"))
        record = self.history("tickets")[0]
        task = self.as_task(record, ("hid", "resolution_id"))
        task["platform"] = "linux" if record["platform"] != "linux" else "windows"
        decision = pol.decide(task)
        self.assertTrue(not decision.reuse or decision.match != record["hid"])

    def test_docs_status_flip_is_rejected(self):
        pol = policy.ReusePolicy("docs", self.env("docs"))
        record = next(r for r in self.history("docs") if r["category"] == "change-approved")
        task = self.as_task(record, ("hid", "category"))
        task["body"] = task["body"].replace("approved", "rejected").replace("authorised", "declined")
        decision = pol.decide(task)
        self.assertTrue(not decision.reuse or decision.match != record["hid"])
        same = pol.decide(self.as_task(record, ("hid", "category")))
        self.assertEqual(same.answer, {"category": "change-approved", "duplicate_of": record["hid"]})

    def test_corpus_scenario_must_match(self):
        pol = policy.ReusePolicy("hosts", self.env("hosts"))
        record = self.history("hosts")[0]
        task = self.as_task(record, ("hid", "answer"))
        self.assertTrue(pol.decide(task).reuse)
        task["scenario"] = "FLT-9999"
        self.assertFalse(pol.decide(task).reuse)

    def test_verified_tasks_are_indexed(self):
        pol = policy.ReusePolicy("hosts", self.env("hosts"))
        task = {"tid": "T-new", "seq": 1, "scenario": "FLT-9999", "kind": "fullest_disk", "target": None,
                "subject": "FLT-9999: fullest disk", "body": "Which host has the fullest root disk?"}
        self.assertFalse(pol.decide(task).reuse)
        pol.add_verified(task, {"host": "web-01", "used_pct": 90})
        again = dict(task, tid="T-again", scenario="flt9999")
        self.assertEqual(pol.decide(again).answer, {"host": "web-01", "used_pct": 90})

    def test_cue_guide_is_parsed(self):
        with open(os.path.join(self.env("tickets"), "INSTRUCTIONS.md"), encoding="utf-8") as handle:
            guide = policy.parse_cue_guide(handle.read())
        self.assertIn("office network", guide["e1100"])
        self.assertIs(guide["e1100"], guide["e2111"])


if __name__ == "__main__":
    unittest.main()
