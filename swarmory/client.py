"""What a box uses to talk to its kernel: the agent CLI and scripted agents all go through this. A box exits when the
kernel that started it is gone, so a restarted kernel never runs two copies of a box."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Refused(Exception):
    def __init__(self, code: int, error: str):
        super().__init__(f"{code}: {error}")
        self.code, self.error = code, error


class Box:
    def __init__(self):
        e = os.environ
        self.url, self.token, self.name = e["SWARMORY_URL"], e["SWARMORY_TOKEN"], e["SWARMORY_NAME"]
        self.cell, self.line, self.seed = e.get("SWARMORY_CELL", "all"), e.get("SWARMORY_LINE", "main"), \
            int(e.get("SWARMORY_SEED", "0"))
        self.args = json.loads(e.get("SWARMORY_ARGS") or "{}")
        self.parent = os.getppid()

    def alive(self):
        if os.getppid() != self.parent:
            sys.exit(0)

    def post(self, path: str, body: dict = None, timeout: float = 60):
        self.alive()
        data = json.dumps(body or {}).encode()
        for attempt in range(200):
            req = urllib.request.Request(self.url + path, data=data, method="POST", headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            try:
                with OPENER.open(req, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as err:
                raise Refused(err.code, json.loads(err.read() or b"{}").get("error", "")) from None
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                self.alive()
                time.sleep(min(0.05 * 2 ** attempt, 1))
        raise ConnectionError("the kernel does not answer")

    def append(self, topic: str, body: dict, key: str = None) -> dict:
        return self.post("/append", {"topic": topic, "body": body, "key": key})

    def read(self, after: int = 0, topics=(), wait: float = 0) -> list:
        return self.post("/read", {"after": after, "topics": list(topics), "wait": wait}, timeout=wait + 30)

    def submit(self, commit: str, target: str = None, expect=None, note=None, key=None, wait=True) -> dict:
        a = self.post("/submit", {"target": target, "commit": commit, "expect": expect, "note": note, "key": key})
        after = a["seq"]
        while wait:
            for ev in self.read(after, [f"judge/{a['cell']}"], wait=10):
                after = ev["seq"]
                if ev.get("type") == "verdict" and ev["attempt"] == a["id"]:
                    return {**a, "verdict": ev}
        return a

    def ref(self, ref: str, sha: str) -> dict:
        return self.post("/ref", {"ref": ref, "sha": sha})

    def git(self, repo, *args, check=True) -> str:
        self.alive()
        p = subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Bearer {self.token}", *args], cwd=repo,
                           capture_output=True, text=True)
        if check and p.returncode:
            raise RuntimeError(f"git {args[0]}: {p.stderr.strip()}")
        return p.stdout.strip() if p.returncode == 0 else None

    def remote(self) -> str:
        return self.url + "/git"
