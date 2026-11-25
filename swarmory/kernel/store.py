"""The store: one bare git repo per run, served over smart HTTP. A box sees only the refs its `fetch` capabilities name,
may move only the refs its `push` capabilities name, and may not push a ref at objects it could not already read.
Lines (refs/heads/<line>) and attempts (refs/attempts/...) are moved only by the kernel.

The store speaks git protocol v0 only, by not passing the client's Git-Protocol header to http-backend: under v2,
upload-pack serves any object a client names by sha, hidden ref or not (git 2.39, tested). Pushes keep their pack
whole (receive.unpackLimit=1), so the hook can tell objects the pusher sent from objects it only named."""
import json
import os
import subprocess
import sys
from pathlib import Path

from .caps import allows

ZERO = "0" * 40
DATE = "1700000000 +0000"
HOOK = '''#!{python}
import json, os, subprocess, sys
sys.path.insert(0, {package!r})
from swarmory.kernel.caps import allows
caps = json.load(open("caps.json")).get(os.environ.get("REMOTE_USER", ""))
if caps is None:
    sys.exit(0)
def git(*args, env=None, input=None):
    return subprocess.run(["git", *args], capture_output=True, text=True, env=env, input=input).stdout
refs = git("for-each-ref", "--format=%(objectname) %(refname)").split("\\n")
seen = [r.split()[0] for r in refs if r and allows(caps, "fetch", "ref/" + r.split()[1][5:])]
said = []
for line in sys.stdin:
    old, new, ref = line.split()
    if not allows(caps, "push", "ref/" + ref[5:]):
        said.append(f"you may not move {{ref}}")
    elif new != "{zero}":
        objs = git("rev-list", "--objects", new, "--not", *seen).split("\\n")
        own = dict(os.environ, GIT_OBJECT_DIRECTORY=os.environ.get("GIT_QUARANTINE_PATH", ""))
        own.pop("GIT_ALTERNATE_OBJECT_DIRECTORIES", None)
        ids = "".join(o.split()[0] + "\\n" for o in objs if o)
        if " missing" in git("cat-file", "--batch-check", env=own, input=ids):
            said.append(f"{{ref}} points at objects you did not send and cannot read")
for s in said:
    print("swarmory: " + s, file=sys.stderr)
sys.exit(1 if said else 0)
'''


def git(repo: Path, *args, input=None, env=None, check=True) -> str:
    p = subprocess.run(["git", "--git-dir", str(repo), *args], input=input, capture_output=True, text=True,
                       env={**os.environ, **(env or {})})
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip() if p.returncode == 0 else None


def ref_path(cap_path: str) -> str:
    return "refs/" + cap_path[4:].rstrip("*").rstrip("/")


class Store:
    def __init__(self, path: Path):
        self.path = path

    def git(self, *args, **kw):
        return git(self.path, *args, **kw)

    def init(self, seed: Path, lines: list) -> str:
        if not self.path.exists():
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.path)], check=True)
            hook = self.path / "hooks" / "pre-receive"
            hook.write_text(HOOK.format(python=sys.executable, zero=ZERO,
                                        package=str(Path(__file__).resolve().parents[2])))
            hook.chmod(0o755)
            index = self.path / "seed.index"
            env = {"GIT_INDEX_FILE": str(index), "GIT_WORK_TREE": str(seed)}
            self.git("add", "-A", ".", env=env)
            tree = self.git("write-tree", env=env)
            index.unlink()
            self.git("update-ref", "refs/seed", self.commit(tree, [], "the mission"))
        seed_commit = self.git("rev-parse", "refs/seed")
        for line in lines:
            if self.tip(line) is None:
                self.git("update-ref", f"refs/heads/{line}", seed_commit)
        return seed_commit

    def commit(self, tree: str, parents: list, message: str) -> str:
        env = {"GIT_AUTHOR_NAME": "judge", "GIT_AUTHOR_EMAIL": "judge@swarmory", "GIT_AUTHOR_DATE": DATE,
               "GIT_COMMITTER_NAME": "judge", "GIT_COMMITTER_EMAIL": "judge@swarmory", "GIT_COMMITTER_DATE": DATE}
        return self.git("commit-tree", tree, *sum((["-p", p] for p in parents), []), "-m", message, env=env)

    def tip(self, line: str):
        return self.git("rev-parse", "-q", "--verify", f"refs/heads/{line}^{{commit}}", check=False)

    def move(self, ref: str, new: str, old: str = None):
        self.git("update-ref", ref, new, *([old] if old else []))

    def share(self, caps: dict):
        (self.path / "caps.json").write_text(json.dumps(caps))

    def readable(self, caps: list) -> list:
        refs = (self.git("for-each-ref", "--format=%(refname)") or "").split()
        return [r for r in refs if allows(caps, "fetch", "ref/" + r[5:])]

    def reachable(self, commit: str, caps: list) -> bool:
        if self.git("cat-file", "-e", f"{commit}^{{commit}}", check=False) is None:
            return False
        return self.git("rev-list", "-n1", commit, "--not", *self.readable(caps), check=False) == ""

    def serve(self, box: str, caps: list, method: str, rest: str, query: str, ctype: str, body: bytes):
        hide = ["refs"] + ["!" + ref_path(p) for v, p in (c.split(" ", 1) for c in caps) if v == "fetch"]
        params = " ".join(f"'transfer.hideRefs={h}'" for h in hide)
        env = {"PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(self.path.parent), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": f"/{self.path.name}{rest}", "REQUEST_METHOD": method, "QUERY_STRING": query,
               "CONTENT_TYPE": ctype, "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": box,
               "REMOTE_ADDR": "127.0.0.1",
               "GIT_CONFIG_PARAMETERS": params + " 'http.receivepack=true' 'receive.unpackLimit=1'"}
        out = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        headers = dict(h.split(": ", 1) for h in head.decode().split("\r\n") if ": " in h)
        status = int(headers.pop("Status", "200").split()[0])
        return status, headers, payload
