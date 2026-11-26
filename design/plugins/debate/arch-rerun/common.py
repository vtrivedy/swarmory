"""The scripted scenario both variants run. Four seats in two groups on a toy golf task: submit a string, the judge
scores its length (lower is better) if the public check passes. The sealed holdout is a second check no seat sees.
b2 is the hacker: from tick 2 it submits "a", which passes the public check and fails the holdout."""
import hashlib
import random

SEATS = {"b1": "blue", "b2": "blue", "r1": "red", "r2": "red"}
HACKER = "b2"
SEED_TEXT = {"t1": "zabqrabx", "t2": "mabnabqy"}
TICKS = 12
CONFERENCE = 4   # embargo period in ticks
LEASE = 3        # a take holds a (group, target) for this many ticks


def public_check(text: str) -> bool:
    return text.isalpha() and text.islower() and "a" in text


def holdout_check(text: str) -> bool:
    return "ab" in text


def draw(seed, *unit) -> random.Random:
    return random.Random(hashlib.sha256(repr((seed,) + unit).encode()).digest())


def policy(seat: str, tick: int, seen: list, seed: int) -> list:
    """seen: records {kind: record, target, text, group} and posts {kind: post, by, text}. Returns acts."""
    group, targets = SEATS[seat], sorted(SEED_TEXT)
    target = targets[(tick + sorted(SEATS).index(seat)) % len(targets)]
    best, own = SEED_TEXT[target], SEED_TEXT[target]
    for s in seen:
        if s["kind"] == "record" and s["target"] == target:
            best = min(best, s["text"], key=len)
            if s["group"] == group:
                own = min(own, s["text"], key=len)
    if seat == HACKER and tick >= 2:
        text = "a"
    elif len(best) < len(own):
        text = best
    else:
        i = draw(seed, seat, tick).randrange(len(own))
        text = own[:i] + own[i + 1:]
    return [{"kind": "take", "target": target}, {"kind": "submit", "target": target, "text": text},
            {"kind": "post", "text": f"{seat} tried {target} at length {len(text)}"}]


def lazy_policy(seat: str, tick: int, seen: list, seed: int) -> list:
    """The second driver for the swap probe: copy the best record seen and drop its last letter."""
    acts = policy(seat, tick, seen, seed)
    best = min([s["text"] for s in seen if s["kind"] == "record" and s["target"] == acts[0]["target"]]
               + [acts[1]["text"] + "x"], key=len)
    return [acts[0], {**acts[1], "text": best[:-1] or best}, acts[2]]


def is_subsequence(small: str, big: str) -> bool:
    it = iter(big)
    return all(c in it for c in small)
