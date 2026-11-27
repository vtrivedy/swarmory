"""Client for a box talking to its kernel over HTTP (/next, /inbox, /turn-end, /act, /submit, /git/)."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
import urllib.error
import urllib.request

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Refused(Exception):
    def __init__(self, code: int, error: str, kind: str = None):
        super().__init__(f"{code}: {error}")
        self.code, self.error, self.kind = code, error, kind


def read_door_token(env: dict = None) -> str:
    e = os.environ if env is None else env
    if tf := e.get("SWARMORY_TOKEN_FILE"):
        return open(tf).read().strip()
    if os.path.isfile("/run/swarmory/token"):
        return open("/run/swarmory/token").read().strip()
    return e["SWARMORY_TOKEN"]


class Box:
    def __init__(self):
        e = os.environ
        self.url, self.token, self.name = e["SWARMORY_URL"], read_door_token(e), e["SWARMORY_NAME"]
        self.cell, self.line, self.seed = e.get("SWARMORY_CELL", "all"), e.get("SWARMORY_LINE", "main"), \
            int(e.get("SWARMORY_SEED", "0"))
        self.args = json.loads(e.get("SWARMORY_ARGS") or "{}")
        self.parent = os.getppid()
        self._ord_path = Path(e["SWARMORY_DIR"]) / ".last_ordinal" if e.get("SWARMORY_DIR") else None
        self.last_ordinal = self._read_ordinal()

    def _read_ordinal(self) -> int:
        if self._ord_path and self._ord_path.is_file():
            try:
                raw = self._ord_path.read_text().strip()
                if raw.isdigit():
                    return int(raw)
            except OSError:
                pass
        return 0

    def _record_ordinals(self, res: dict):
        mx = max(self.last_ordinal, self._read_ordinal())
        for f in res.get("facts") or ():
            o = f.get("ordinal")
            if type(o) is int and o > mx:
                mx = o
        self.last_ordinal = mx
        if self._ord_path and mx > 0:
            try:
                self._ord_path.parent.mkdir(parents=True, exist_ok=True)
                self._ord_path.write_text(str(mx))
            except OSError:
                pass

    def alive(self):
        if os.getppid() != self.parent:
            sys.exit(0)

    def post(self, path: str, body: dict = None, timeout: float = 60, headers: dict = None):
        self.alive()
        data = json.dumps(body or {}).encode()
        hdrs = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json", **(headers or {})}
        for attempt in range(200):
            req = urllib.request.Request(self.url + path, data=data, method="POST", headers=hdrs)
            try:
                with OPENER.open(req, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as err:
                d = json.loads(err.read() or b"{}")
                raise Refused(err.code, d.get("error", ""), d.get("kind")) from None
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                self.alive()
                time.sleep(min(0.05 * 2 ** attempt, 1))
        raise ConnectionError("the kernel does not answer")

    def act(self, verb: str, body: dict, key: str, to: str = None, on: int = None) -> dict:
        req = {"verb": verb, "key": key, "body": body}
        if to is not None:
            req["to"] = to
        if on is not None:
            req["on"] = on
        return self.post("/act", req)

    def next(self, wait: float = 0) -> dict:
        cur = max(self.last_ordinal, self._read_ordinal())
        res = self.post("/next", {"wait": wait}, timeout=wait + 30, headers={"X-Swarmory-Last-Ordinal": str(cur)})
        self._record_ordinals(res)
        return res

    def inbox(self, wait: float = 0) -> dict:
        cur = max(self.last_ordinal, self._read_ordinal())
        res = self.post("/inbox", {"wait": wait}, timeout=wait + 30, headers={"X-Swarmory-Last-Ordinal": str(cur)})
        self._record_ordinals(res)
        return res

    def turn_end(self, turn: int = 0, status: str = "ok", check_model: bool = False) -> dict:
        return self.post("/turn-end", {"turn": turn, "status": status, "check_model": check_model})

    def upload_trace(self, filename: str, data: str) -> dict:
        return self.post("/trace", {"file": filename, "data": data}, timeout=10)

    def submit(self, commit: str, target: str = None, expect=None, note=None, key=None, wait=True) -> dict:
        a = self.post("/submit", {"target": target, "commit": commit, "expect": expect, "note": note, "key": key})
        if "verdict" in a or not wait:
            return a
        aid = a.get("attempt")
        while True:
            res = self.inbox(wait=5)
            for f in res.get("facts", ()):
                if f["kind"] == "judge.verdict" and f["body"].get("attempt") == aid:
                    return {**a, "verdict": f["body"]}
            if res.get("status") == "ended":
                return a

    def git(self, repo, *args, check=True) -> str:
        self.alive()
        p = subprocess.run(["git", "-c", f"http.extraHeader=Authorization: Bearer {self.token}", *args], cwd=repo,
                           capture_output=True, text=True)
        if check and p.returncode:
            raise RuntimeError(f"git {args[0]}: {p.stderr.strip()}")
        return p.stdout.strip() if p.returncode == 0 else None

    def remote(self) -> str:
        return self.url + "/git"
