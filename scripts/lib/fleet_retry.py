"""Owner-sealed, durable attempt allowances (P2-T11 Revision 2, B0).

One wave has one sealed limit. Every execution is reserved here, under the state
lock, before preflight. A reservation is never refunded and nothing resets a
counter: a new allowance needs a new wave that the owner links to the old one.
"""

import fleet_state

DEFAULT_LIMIT = 3


class Refused(Exception):
    """No attempt may be made: no usable policy, or the allowance is used up."""


class Exhausted(Refused):
    pass


def valid(limit):
    return type(limit) is int and limit >= 1


def seal(store, wave, revision, limit=None):
    """Create the wave's policy once; afterwards a different limit is refused."""
    with fleet_state.transaction(store):
        intent = store.read("intent")
        if intent is None:
            chosen = DEFAULT_LIMIT if limit is None else limit
            if not valid(chosen):
                raise Refused(f"attempt limit must be a positive integer, not {chosen!r}")
            return store.write("intent", {"wave": wave, "policy": revision,
                                          "attempt_limit": chosen})
    intent = load(store, revision)
    if limit is not None and limit != intent["attempt_limit"]:
        raise Refused(f"this wave is sealed at {intent['attempt_limit']} attempts; "
                      "another limit needs a new wave")
    return intent


def load(store, revision):
    intent = store.read("intent")
    if (not intent or intent.get("policy") != revision
            or not valid(intent.get("attempt_limit"))):
        raise Refused("no owner-sealed attempt policy for this wave")
    return intent


def counter(role, task="", lens=""):
    return "-".join(part for part in ("attempts", role, task, lens) if part)


def used(store, name):
    return len((store.read(name) or {"entries": []})["entries"])


def remaining(store, name, limit):
    return max(0, limit - used(store, name))


def require(store, names, limit):
    for name in names:
        if not remaining(store, name, limit):
            raise Exhausted(f"RETRY_EXHAUSTED: {name} used {used(store, name)} of {limit}")


def reserve(store, requests, limit):
    """Reserve one attempt for each (counter, execution id, input digest), or none.

    Reserving an execution id again changes nothing, so a resume is not charged
    twice. A crash part way through can only consume attempts.
    """
    with fleet_state.transaction(store):
        updates = []
        for name, execution, inputs in requests:
            entries = (store.read(name) or {"entries": []})["entries"]
            if any(entry["execution"] == execution for entry in entries):
                continue
            if len(entries) >= limit:
                raise Exhausted(f"RETRY_EXHAUSTED: {name} used {len(entries)} of {limit}")
            entry = {"execution": execution, "input": inputs, "ordinal": len(entries) + 1}
            updates.append((name, {"entries": entries + [entry]}))
        for name, record in updates:
            store.write(name, record)


def exhausted(store, names):
    """Whether any of the named counters of another wave has no allowance left."""
    intent = store.read("intent")
    return bool(intent) and any(
        used(store, name) >= intent["attempt_limit"] for name in names)
