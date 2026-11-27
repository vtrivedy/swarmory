"""Absence-based git store: bare store.git + isolated views/<seat>.git (no alternates) with fail-closed pre-receive."""
import os
import shutil
import subprocess
import sys
import threading
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs

from .door import Refusal

ZERO, DATE = "0" * 40, "1700000000 +0000"
GIT_PATHS = {"/info/refs", "/git-upload-pack", "/git-receive-pack"}
GIT_SERVICES = {"git-upload-pack", "git-receive-pack"}
GIT_HARDEN = (("http.getanyfile", "false"), ("uploadpack.allowAnySHA1InWant", "false"),
              ("uploadpack.allowReachableSHA1InWant", "false"),
              ("transfer.fsckObjects", "true"), ("receive.fsckObjects", "true"))

HOOK = '''#!{python}
import http.client, json, os, socket, subprocess, sys
user, expected = os.environ.get("REMOTE_USER", ""), os.environ.get("SWARMORY_SEAT", "")
if not user or user != expected:
    sys.exit("swarmory: missing or mismatched REMOTE_USER")
lines = [l.split() for l in sys.stdin.read().splitlines() if l.strip()]
if len(lines) != 1 or lines[0][2] != f"refs/heads/seat/{{user}}" or lines[0][1] == "{zero}":
    sys.exit(f"swarmory: only non-delete pushes to refs/heads/seat/{{user}} allowed")
old, new, ref = lines[0]
qdir, cap = os.environ.get("GIT_QUARANTINE_PATH", ""), int(os.environ.get("SWARMORY_MAX_UNCOMPRESSED", "33554432"))
if not qdir:
    sys.exit("swarmory: missing GIT_QUARANTINE_PATH")
qenv = {{k: v for k, v in os.environ.items() if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"}}
qenv["GIT_OBJECT_DIRECTORY"] = qdir
out = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)"],
                     capture_output=True, text=True, env=qenv, check=True).stdout
if sum(int(x) for x in out.split() if x.isdigit()) > cap:
    sys.exit("swarmory: quarantine exceeds uncompressed size cap")
store = os.environ["SWARMORY_STORE"]
revs = (f"{{new}}\\n" + (f"^{{old}}\\n" if old != "{zero}" else "")).encode()
pk = subprocess.run(["git", "pack-objects", "--revs", "--stdout"], input=revs, capture_output=True, check=True).stdout
senv = {{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}}
subprocess.run(["git", "--git-dir", store, "unpack-objects", "-q"], input=pk, env=senv, check=True)
subprocess.run(["git", "--git-dir", store, "update-ref", f"refs/seats/{{user}}/{{new}}", new], env=senv, check=True)
sock = os.environ.get("SWARMORY_INTERNAL_SOCK", "")
if not sock:
    sys.exit("swarmory: missing SWARMORY_INTERNAL_SOCK")
c = http.client.HTTPConnection("localhost")
c.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); c.sock.connect(sock)
c.request("POST", "/internal/push", json.dumps({{"seat": user, "ref": ref, "sha": new}}).encode(),
          {{"Authorization": f"Bearer {{os.environ['SWARMORY_GW_AUTH']}}", "Content-Type": "application/json"}})
r = c.getresponse(); r.read(); c.close()
if r.status != 200:
    sys.exit(f"swarmory: push log failed ({{r.status}})")
'''


def git(repo: Path, *args, input=None, env=None, check=True, text=True):
    p = subprocess.run(["git", "--git-dir", str(repo), *args], input=input, capture_output=True, text=text,
                       env={**os.environ, **(env or {})})
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(p.stderr if text else p.stderr.decode(errors='replace')).strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None


class Store:
    def __init__(self, path: Path, max_push: int = 16 * 1024 * 1024, max_uncompressed: int = 32 * 1024 * 1024):
        self.path, self.views = path, path.parent / "views"
        self.max_push, self.max_uncompressed = max_push, max_uncompressed
        self.locks, self._synced = defaultdict(threading.Lock), defaultdict(set)
        self.internal_sock, self.gw_auth = "", ""

    def git(self, *args, **kw):
        return git(self.path, *args, **kw)

    def _init_bare(self, repo: Path, with_hook: bool = False):
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(repo)], check=True)
        for k, v in (*GIT_HARDEN, ("http.receivepack", "true"), ("receive.maxInputSize", str(self.max_push))):
            git(repo, "config", k, v)
        if with_hook:
            hook = repo / "hooks" / "pre-receive"
            hook.write_text(HOOK.format(python=sys.executable, zero=ZERO)); hook.chmod(0o755)

    def init(self, seed: Path, lines: list) -> str:
        if not self.path.exists():
            self._init_bare(self.path)
            idx = self.path / "seed.index"; env = {"GIT_INDEX_FILE": str(idx), "GIT_WORK_TREE": str(seed)}
            self.git("add", "-A", ".", env=env); tree = self.git("write-tree", env=env); idx.unlink()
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

    def has_push(self, seat: str, sha: str) -> bool:
        return self.git("rev-parse", "-q", "--verify", f"refs/seats/{seat}/{sha}^{{commit}}", check=False) == sha

    def view_path(self, seat: str) -> Path:
        return self.views / f"{seat}.git"

    def _sync_unlocked(self, seat: str, visible_refs: dict, head_ref: str = None):
        vp = self.view_path(seat)
        if not vp.exists():
            self.views.mkdir(parents=True, exist_ok=True); self._init_bare(vp, with_hook=True); self._synced[seat].clear()
        synced = self._synced[seat]
        if missing := [s for s in dict.fromkeys(visible_refs.values()) if s and s not in synced]:
            revs = ("\n".join(missing + [f"^{h}" for h in synced]) + "\n").encode()
            pk = self.git("pack-objects", "--revs", "--stdout", input=revs, text=False)
            git(vp, "unpack-objects", "-q", input=pk, text=False); synced.update(missing)
        cur = {r: s for r, s in (ln.split(" ", 1) for ln in (git(vp, "for-each-ref", "--format=%(refname) %(objectname)") or "").splitlines())
               if r != f"refs/heads/seat/{seat}"}
        cmds = [f"update {r} {s}" for r, s in visible_refs.items() if s and cur.get(r) != s] + [f"delete {r}" for r in cur if r not in visible_refs]
        if cmds:
            git(vp, "update-ref", "--stdin", input="\n".join(cmds) + "\n")
        if head_ref and head_ref in visible_refs:
            git(vp, "symbolic-ref", "HEAD", head_ref)

    def rebuild_view(self, seat: str, visible_refs: dict, pushed_shas: list = (), head_ref: str = None):
        with self.locks[seat]:
            vp = self.view_path(seat)
            if vp.exists():
                shutil.rmtree(vp)
            self._synced[seat].clear()
            refs = {**visible_refs, **({f"refs/heads/seat/{seat}": pushed_shas[-1]} if pushed_shas else {})}
            self._sync_unlocked(seat, refs, head_ref)

    def serve(self, seat: str, visible_refs: dict, head_ref: str, method: str, rest: str, query: str, ctype: str, body: bytes):
        if rest not in GIT_PATHS:
            raise LookupError(f"no such git path {rest}")
        svc = parse_qs(query).get("service")
        if (rest == "/info/refs" and (method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES)) \
                or (rest != "/info/refs" and method != "POST"):
            raise Refusal("unauthorized_verb", "disallowed git request", 403)
        lock = self.locks[seat]; lock.acquire()
        proc = None
        try:
            self._sync_unlocked(seat, visible_refs, head_ref)
            params = " ".join(f"'{k}={v}'" for k, v in (*GIT_HARDEN, ("http.receivepack", "true"), ("receive.maxInputSize", str(self.max_push))))
            env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                   "GIT_PROJECT_ROOT": str(self.views), "GIT_HTTP_EXPORT_ALL": "1",
                   "PATH_INFO": f"/{seat}.git{rest}", "REQUEST_METHOD": method, "QUERY_STRING": query,
                   "CONTENT_TYPE": ctype, "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": seat,
                   "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_PARAMETERS": params, "SWARMORY_SEAT": seat,
                   "SWARMORY_STORE": str(self.path), "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed),
                   "SWARMORY_INTERNAL_SOCK": self.internal_sock, "SWARMORY_GW_AUTH": self.gw_auth}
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
                    k, v = line.decode("latin-1").split(":", 1); headers[k.strip()] = v.strip()
            status = int(headers.pop("Status", "200").split()[0])
            return (500 if not headers and proc.poll() not in (None, 0) else status), headers, proc, lock.release
        except BaseException:
            if proc is not None:
                proc.stdout.close()
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            lock.release(); raise
