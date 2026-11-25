"""Capabilities: `VERB PATH`, where a PATH ending in `*` covers every path with that prefix. A box may act only as its
capabilities allow, and a box it spawns gets a subset of them."""
VERBS = {"read", "append", "fetch", "push", "ref", "submit", "challenge", "call", "spawn"}


class Denied(Exception):
    pass


def parse(cap: str) -> tuple[str, str]:
    verb, _, path = cap.partition(" ")
    if verb not in VERBS or not path:
        raise ValueError(f"not a capability: {cap!r}")
    return verb, path


def covers(pattern: str, path: str) -> bool:
    return path.startswith(pattern[:-1]) if pattern.endswith("*") else path == pattern


def allows(caps: list, verb: str, path: str) -> bool:
    return any(v == verb and covers(p, path) for v, p in map(parse, caps))


def within(child: list, parent: list) -> bool:
    return all(allows(parent, *parse(c)) for c in child)


def need(caps: list, verb: str, path: str):
    if not allows(caps, verb, path):
        raise Denied(f"no capability `{verb} {path}`")
