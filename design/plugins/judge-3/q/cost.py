"""Wall time of the base design: in-process, one shared host, one host per mechanism, one sandboxed host per
mechanism. Five runs each, median and spread. Imports probe.py's harness without rerunning its cases."""
import importlib.util
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "probe.py").read_text().split("\nbase = design()")[0]
mod = type(sys)("probe_harness")
mod.__file__ = str(HERE / "probe.py")
exec(compile(src, "probe.py", "exec"), mod.__dict__)
kk, design, scripted = mod.kk, mod.design, mod.scripted
base = design()["mechanisms"]


def inproc():
    kk.Kernel({"driver": "scripted", "mechanisms": base}, scripted, 1, checked=False).go()


variants = {"in-process": inproc,
            "shared host": lambda: mod.hosted(base, False, False),
            "host per mechanism": lambda: mod.hosted(base, True, False),
            "sandboxed host per mechanism": lambda: mod.hosted(base, True, True)}
for name, fn in variants.items():
    ts = []
    for _ in range(5):
        t = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t)
    print(f"{name:30s} median {statistics.median(ts):.3f}s  min {min(ts):.3f}  max {max(ts):.3f}")
