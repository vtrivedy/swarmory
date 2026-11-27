"""Bare git store served over hardened smart HTTP with capability-filtered refs and streaming responses."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs

ZERO, DATE = "0" * 40, "1700000000 +0000"
GIT_PATHS = {"/info/refs", "/git-upload-pack", "/git-receive-pack"}
GIT_SERVICES = {"git-upload-pack", "git-receive-pack"}
GIT_HARDEN = (("http.getanyfile", "false"), ("uploadpack.allowAnySHA1InWant", "false"),
              ("uploadpack.allowReachableSHA1InWant", "false"),
              ("transfer.fsckObjects", "true"), ("receive.fsckObjects", "true"))
HARDEN_PARAMS = " ".join(f"'{k}={v}'" for k, v in (*GIT_HARDEN, ("http.receivepack", "true"),
                                                   ("receive.unpackLimit", "1")))


class Denied(Exception):
    pass


def allows(caps: list, verb: str, path: str) -> bool:
    return any(v == verb and (path.startswith(p[:-1]) if p.endswith("*") else path == p)
               for v, _, p in (c.partition(" ") for c in caps))


def need(caps: list, verb: str, path: str):
    if not allows(caps, verb, path):
        raise Denied(f"no capability `{verb} {path}`")


HOOK = '''#!{python}
import json, os, subprocess, sys
sys.path.insert(0, {package!r})
from swarmory.kernel.store import allows
caps = json.load(open("caps.json")).get(os.environ.get("REMOTE_USER", ""))
if caps is None:
    print("swarmory: unknown user", file=sys.stderr)
    sys.exit(1)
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
            for k, v in GIT_HARDEN:
                self.git("config", k, v)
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
        return (self.git("cat-file", "-e", f"{commit}^{{commit}}", check=False) is not None
                and self.git("rev-list", "-n1", commit, "--not", *self.readable(caps), check=False) == "")

    def serve(self, box: str, caps: list, method: str, rest: str, query: str, ctype: str, body: bytes):
        if rest not in GIT_PATHS:
            raise LookupError(f"no such git path {rest}")
        svc = parse_qs(query).get("service")
        if (rest == "/info/refs" and (method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES)) \
                or (rest != "/info/refs" and method != "POST"):
            raise Denied("disallowed git request")
        hide = ["refs"] + ["!" + ref_path(p) for v, p in (c.split(" ", 1) for c in caps) if v == "fetch"]
        env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_PROJECT_ROOT": str(self.path.parent), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": f"/{self.path.name}{rest}", "REQUEST_METHOD": method, "QUERY_STRING": query,
               "CONTENT_TYPE": ctype, "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": box,
               "REMOTE_ADDR": "127.0.0.1",
               "GIT_CONFIG_PARAMETERS": " ".join(f"'transfer.hideRefs={h}'" for h in hide) + " " + HARDEN_PARAMS}
        proc = subprocess.Popen(["git", "http-backend"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=env)
        def feed():
            with proc.stdin:
                if body:
                    try:
                        proc.stdin.write(body)
                    except OSError:
                        pass
        threading.Thread(target=feed, daemon=True).start() if len(body) > 65536 else feed()
        headers = {}
        while (line := proc.stdout.readline()) not in (b"", b"\r\n", b"\n"):
            if b":" in line:
                k, v = line.decode("latin-1").split(":", 1)
                headers[k.strip()] = v.strip()
        status = int(headers.pop("Status", "200").split()[0])
        return (500 if not headers and proc.poll() not in (None, 0) else status), headers, proc
