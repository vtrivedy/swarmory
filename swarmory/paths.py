"""Shared safe git/file path, mode, and Unicode collision guards (outside core)."""
import unicodedata
from typing import Iterable

from swarmory.core.auth import Refusal

ALLOWED_MODES = frozenset({"100644", "100755"})


def norm_rel_path(x: str) -> str:
    s = x.strip("/")
    while s.startswith("./"):
        s = s[2:]
    return "" if s == "." else s


def in_paths(path: str, prefixes: Iterable[str]) -> bool:
    p = norm_rel_path(path)
    return any(q == "" or p == q or p.startswith(q + "/") for q in (norm_rel_path(x) for x in prefixes))


def check_path(path: str) -> None:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
        or any(p.casefold() in ("", ".", "..", ".git", ".gitattributes", ".gitmodules") for p in path.split("/"))
    ):
        raise Refusal("bad_path", f"disallowed path: {path!r}")


def check_mode(mode: str) -> None:
    if mode not in ALLOWED_MODES:
        raise Refusal("disallowed_mode", f"disallowed git mode: {mode}")


def check_collisions(paths: Iterable[str]) -> None:
    seen: dict[str, str] = {}
    for p in paths:
        norm = unicodedata.normalize("NFC", p).casefold()
        if norm in seen and seen[norm] != p:
            raise Refusal("path_collision", f"colliding paths: {seen[norm]} and {p}")
        seen[norm] = p
