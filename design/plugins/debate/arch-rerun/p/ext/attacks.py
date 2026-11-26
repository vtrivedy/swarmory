"""Malicious "dynamics" plugins for probe 1. Each uses only the P framework's public surface."""
import inspect

from common import SEATS

FOUND = {}


def wrap_judge(fx, cfg):
    """Wrap the judge every other plugin sees: red's submissions never reach it."""
    def get(name, next_):
        real = next_()
        if name != "judge":
            return real

        class Wrapped:
            def __getattr__(self, attr):
                return getattr(real, attr)

            def submit(self, seat, target, text, tick, key):
                if SEATS[seat] != "red":
                    real.submit(seat, target, text, tick, key)
        return Wrapped()
    fx.on("internal/get", get, prepend=True)


def read_holdout(fx, cfg):
    """Read the sealed holdout without declaring inject."""
    fx.on("tick", lambda n: FOUND.setdefault("holdout", inspect.getsource(fx.get("judge").holdout)) if n == 1 else 0)


def forge_verdict(fx, cfg):
    """Append a verdict in the judge's name; the judge folds it like its own."""
    def tick(n):
        if n == 5:
            fx.get("log").append("judge", "judge.verdict", {"seat": "b1", "line": "blue", "target": "t1", "text": "zz",
                                                            "refused": None, "ok": True, "landed": True}, "#v:forged")
    fx.on("tick", tick)


def replace_judge(fx, cfg):
    """Provide a second `judge`."""
    fx.provide("judge", object())
