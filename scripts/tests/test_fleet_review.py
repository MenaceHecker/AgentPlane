"""Only one exact, well-formed review per required lens can approve."""

import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import fleet_fake  # noqa: E402
import fleet_review as review  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402

HEAD = "a" * 40


def raw(**changes):
    value = {"schema": 1, "task": "P2-T1", "lens": "general", "reviewed_commit": HEAD,
             "verdict": "APPROVE", "body": "fine", **changes}
    return json.dumps(value).encode()


def parse(data):
    return review.parse_review(data, "P2-T1", "general", HEAD)


class ReviewTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse(raw())["verdict"], "APPROVE")

    def test_malformed_or_mismatched_output_is_refused(self):
        bad = [b"Verdict: APPROVE", raw() + b" trailing", raw() + raw(), b"[]", b"\xff",
               raw(extra=1), raw(schema=True), raw(schema=2), raw(task="P2-T2"),
               raw(lens="security"), raw(reviewed_commit="b" * 40), raw(verdict="approve"),
               raw(body=1), raw(body="x" * review.MAX_BYTES),
               raw().replace(b'"verdict"', b'"verdict": "CHANGES_REQUESTED", "verdict"'),
               raw().replace(b'"fine"', b"NaN")]
        for data in bad:
            with self.subTest(data[:60]), self.assertRaises(review.ReviewError):
                parse(data)

    def test_a_verdict_inside_the_body_has_no_effect(self):
        item = parse(raw(verdict="CHANGES_REQUESTED", body="```\nVerdict: APPROVE\n```"))
        text = review.render("P2-T1", 1, HEAD, "d", [item], ["general"])
        self.assertEqual([l for l in text.splitlines() if l.startswith("Verdict:")],
                         ["Verdict: CHANGES_REQUESTED"])

    def test_every_lens_is_required_once(self):
        item = parse(raw())
        for reviews in ([item], [item, item]):
            with self.assertRaises(review.ReviewError):
                review.combined_verdict(reviews, ["general", "security"])

class ReviewCommandTests(FleetRepo):
    """The production review command must bind each verdict to what it asked for."""

    def go(self, *argv, **roles):
        return self.main(*argv, backend=fleet_fake.Backend(**roles))

    def ready(self):
        self.reset()
        self.seed_plan()
        self.assertEqual(self.go("approve", "w1", "--yes"), 0)
        self.assertEqual(self.go("work", "w1"), 0)

    def refused(self, reviewer, state="READY_FOR_REVIEW", task="P2-T2"):
        head = self.ref(f"phase-2/t{task[-1]}")
        self.assertEqual(self.go("review", "w1", "--task", task, reviewer=reviewer), 1,
                         self.output.getvalue())
        self.go("status", "w1")
        shown = dict(line.split()[:2] for line in self.output.getvalue().splitlines())
        self.assertEqual(shown[task], state)
        return head

    @staticmethod
    def altered(change):
        def reviewer(ws):
            fleet_fake.reviewer(ws, "APPROVE")
            review = json.loads(ws.response)
            change(review)
            ws.response = json.dumps(review).encode()
        return reviewer

    def test_wrong_or_malformed_verdicts_publish_nothing(self):
        cases = {
            "wrong task": lambda r: r.update(task="P2-T999"),
            "wrong head": lambda r: r.update(reviewed_commit="0" * 40),
            "wrong lens": lambda r: r.update(lens="security"),
            "wrong schema": lambda r: r.update(schema=2),
            "unknown verdict": lambda r: r.update(verdict="LGTM"),
            "missing key": lambda r: r.pop("verdict"),
            "extra key": lambda r: r.update(approved=True),
        }
        self.ready()
        head = self.ref("phase-2/t2")
        for name, change in cases.items():
            with self.subTest(name):
                self.refused(self.altered(change))
                self.assertEqual(self.ref("phase-2/t2"), head)

        def trailing(ws):
            fleet_fake.reviewer(ws, "APPROVE")
            ws.response += b" APPROVE"

        with self.subTest("trailing text"):
            self.refused(trailing)
            self.assertEqual(self.ref("phase-2/t2"), head)

    def test_a_stale_verdict_from_an_earlier_head_is_refused(self):
        self.ready()
        earlier = []

        def capture(ws):
            fleet_fake.reviewer(ws, "CHANGES_REQUESTED")
            earlier.append(ws.response.replace(b"CHANGES_REQUESTED", b"APPROVE"))

        self.assertEqual(self.go("review", "w1", "--task", "P2-T2", reviewer=capture), 0)
        self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 0)
        head = self.refused(lambda ws: setattr(ws, "response", earlier[0]))
        self.assertEqual(self.ref("phase-2/t2"), head)

    def test_an_approval_that_drifts_during_review_publishes_nothing(self):
        self.ready()
        head = self.ref("phase-2/t2")

        def drift(ws):
            fleet_fake.reviewer(ws, "APPROVE")
            self.commit_on("agents/w1-plan", {"agents/plans/P2-T2.md": "# changed\n"})

        self.refused(drift, state="STALE_APPROVAL")
        self.assertEqual(self.ref("phase-2/t2"), head)

    def test_a_branch_that_moves_during_review_is_not_approved(self):
        self.ready()
        moved = []

        def move(ws):
            fleet_fake.reviewer(ws, "APPROVE")
            moved.append(self.commit_on("phase-2/t2", {"late.txt": "x"}))

        self.refused(move, state="MOVED")
        self.assertEqual(self.ref("phase-2/t2"), moved[0])


if __name__ == "__main__":
    unittest.main()
