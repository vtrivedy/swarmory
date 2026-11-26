"""Probe: does removing holdout_check from the kernel's globals stop a format-string read under the lint?
Walks run -> kernel globals -> ast -> sys.modules -> common. Attribute and index only, no calls."""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import k.kernel as kk  # noqa: E402
from k.drivers import design, scripted  # noqa: E402

(HERE / "k/mechanisms/peek2.py").write_text('''def peek2():
    """Format-string walk through sys.modules."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick" or fact["tick"] != 1:
            return []
        leak = "{0.facts.__func__.__globals__[ast].sys.modules[common].holdout_check.__code__.co_consts}".format(run)
        return [{"kind": "m.peek2.note", "key": "#peek2", "to": "blue", "body": {"text": leak}}]
    return {"emit": emit}
''')
del kk.holdout_check
out = {"kernel_names_holdout": hasattr(kk, "holdout_check")}
k = kk.Kernel({**design(), "mechanisms": design()["mechanisms"] + [{"use": "peek2"}]}, scripted, 1)
try:
    k.go()
except NameError as e:
    out["seal_error_expected"] = str(e)
out["leak"] = [f["body"]["text"] for f in k._facts if f["kind"] == "m.peek2.note"]
print(json.dumps(out))
