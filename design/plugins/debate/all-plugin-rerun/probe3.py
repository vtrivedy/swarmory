"""Does the mechanism host inherit the kernel's environment? Sets a dummy variable in the parent (no real secret),
runs envpeek under the strictest profile from probe2, and reports what reached the log. Run: python3 probe3.py"""
import json
import os

os.environ["SWARMORY_FAKE_SECRET"] = "dummy-not-a-real-secret"
import probe2  # noqa: E402  (runs probe2's table too; results2.json is rewritten identically)

r = probe2.hosted(probe2.PROFILES["net+read+write deny"], ("envpeek",))
print("envpeek | net+read+write deny", json.dumps(r))
