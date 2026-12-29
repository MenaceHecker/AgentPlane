"""Strict reviewer output. Agent text is quoted data, never authority."""

import json

SCHEMA = 1
VERDICTS = ("APPROVE", "CHANGES_REQUESTED")
FIELDS = {"schema", "task", "lens", "reviewed_commit", "verdict", "body"}
MAX_BYTES = 256 * 1024


class ReviewError(Exception):
    pass


def _unique(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ReviewError("duplicate JSON key")
    return dict(pairs)


def _refuse_constant(name):
    raise ReviewError(f"non-standard JSON constant {name}")


def parse_review(data, task, lens, commit):
    """Return the review only if it is exactly the expected one."""
    if len(data) > MAX_BYTES:
        raise ReviewError("review is too large")
    try:
        review = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                            parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ReviewError(f"review is not one JSON object: {error}")
    if not isinstance(review, dict) or set(review) != FIELDS:
        raise ReviewError("review has missing or unknown fields")
    expected = {"schema": SCHEMA, "task": task, "lens": lens, "reviewed_commit": commit}
    for name, value in expected.items():
        if type(review[name]) is not type(value) or review[name] != value:
            raise ReviewError(f"review {name} does not match this request")
    if review["verdict"] not in VERDICTS:
        raise ReviewError("unknown verdict")
    if not isinstance(review["body"], str):
        raise ReviewError("body must be a string")
    return review


def combined_verdict(reviews, lenses):
    """APPROVE only when every required lens is present and approves."""
    given = {r["lens"]: r["verdict"] for r in reviews}
    if set(given) != set(lenses) or len(reviews) != len(lenses):
        raise ReviewError("a required lens is missing or repeated")
    return "APPROVE" if all(v == "APPROVE" for v in given.values()) else "CHANGES_REQUESTED"


def render(task, number, commit, approval, reviews, lenses):
    lines = [f"# Review {task}-r{number}", f"Verdict: {combined_verdict(reviews, lenses)}", "",
             f"Reviewed commit: `{commit}`", f"Approval: `{approval}`"]
    for review in reviews:
        quoted = [f"> {line}" for line in review["body"].splitlines()] or [">"]
        lines += ["", f"## Lens: {review['lens']}", "",
                  f"Lens verdict: {review['verdict']}", "", *quoted]
    return "\n".join(lines) + "\n"
