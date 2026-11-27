"""Absence-based git store: bare store.git + isolated views/<seat>.git (no alternates), per-seat lock & lazy sync."""
import os, shlex, shutil, subprocess, sys, threading, time
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs

from .door import Refusal

DATE, HOOK_PY = "1700000000 +0000", Path(__file__).resolve().parents[1] / "git_hook.py"
GIT_PATHS, GIT_SERVICES = {"/info/refs", "/git-upload-pack", "/git-receive-pack"}, {"git-upload-pack", "git-receive-pack"}
GIT_HARDEN = (("http.getanyfile", "false"), ("uploadpack.allowAnySHA1InWant", "false"),
              ("uploadpack.allowReachableSHA1InWant", "false"), ("transfer.fsckObjects", "true"), ("receive.fsckObjects", "true"))

def git(repo: Path, *args, input=None, env=None, check=True, text=True):
    p = subprocess.run(["git", "--git-dir", str(repo), *args], input=input, capture_output=True, text=text, env={**os.environ, **(env or {})})
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(p.stderr if text else p.stderr.decode(errors='replace')).strip()}")
    return (p.stdout.strip() if text else p.stdout) if p.returncode == 0 else None

def build_tree(repo: Path, entries: dict) -> str:
    idx = repo / f"tmp-{threading.get_ident()}-{time.monotonic_ns()}.index"
    try:
        git(repo, "update-index", "--index-info", input="".join(f"{m} {s}\t{p}\n" for p, (m, s, _) in sorted(entries.items())), env={"GIT_INDEX_FILE": str(idx)})
        return git(repo, "write-tree", env={"GIT_INDEX_FILE": str(idx)})
    finally: idx.unlink(missing_ok=True)

def ls_tree_entries(repo: Path, tree_ish: str) -> list[tuple[str, str, int, str]]:
    out = []
    for item in (git(repo, "ls-tree", "-r", "-z", "-l", tree_ish, text=False) or b"").split(b"\x00"):
        if item:
            meta, _, pbytes = item.partition(b"\t")
            parts = meta.decode("ascii").split()
            out.append((parts[0], parts[2], int(parts[3]) if parts[3].isdigit() else 0, pbytes.decode("utf-8", errors="surrogateescape")))
    return out

class Store:
    def __init__(self, path: Path, max_push: int = 16 * 1024 * 1024, max_uncompressed: int = 32 * 1024 * 1024):
        self.path, self.views, self.max_push, self.max_uncompressed = path, path.parent / "views", max_push, max_uncompressed
        self.locks, self._synced, self.internal_sock, self.gw_auth = defaultdict(threading.Lock), defaultdict(set), "", ""

    def git(self, *args, **kw): return git(self.path, *args, **kw)
    def tip(self, line: str): return self.git("rev-parse", "-q", "--verify", f"refs/heads/{line}^{{commit}}", check=False)
    def move(self, ref: str, new: str, old: str = None): return self.git("update-ref", ref, new, *([old] if old else []))
    def has_push(self, seat: str, sha: str) -> bool: return self.git("rev-parse", "-q", "--verify", f"refs/seats/{seat}/{sha}^{{commit}}", check=False) == sha
    def view_path(self, seat: str) -> Path: return self.views / f"{seat}.git"

    def _init_bare(self, repo: Path, with_hook: bool = False):
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(repo)], check=True)
        for k, v in (*GIT_HARDEN, ("http.receivepack", "true"), ("receive.maxInputSize", str(self.max_push))): git(repo, "config", k, v)
        if with_hook:
            hook = repo / "hooks" / "pre-receive"
            hook.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(HOOK_PY))}\n")
            hook.chmod(0o755)

    def init(self, seed: Path, lines: list) -> str:
        if not self.path.exists():
            self._init_bare(self.path)
            idx, env = self.path / "seed.index", {"GIT_INDEX_FILE": str(self.path / "seed.index"), "GIT_WORK_TREE": str(seed)}
            self.git("add", "-A", ".", env=env)
            self.git("update-ref", "refs/seed", self.commit(self.git("write-tree", env=env), [], "the mission"))
            idx.unlink()
        seed_commit = self.git("rev-parse", "refs/seed")
        for line in lines:
            if self.tip(line) is None: self.git("update-ref", f"refs/heads/{line}", seed_commit)
        return seed_commit

    def commit(self, tree: str, parents: list, message: str) -> str:
        env = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "judge"), ("EMAIL", "judge@swarmory"), ("DATE", DATE))}
        return self.git("commit-tree", tree, *sum((["-p", p] for p in parents), []), "-m", message, env=env)

    def _sync_unlocked(self, seat: str, visible_refs: dict, head_ref: str = None):
        vp, synced = self.view_path(seat), self._synced[seat]
        if not vp.exists():
            vp.parent.mkdir(parents=True, exist_ok=True)
            self._init_bare(vp, with_hook=True)
            synced.clear()
        if missing := [s for s in dict.fromkeys(visible_refs.values()) if s and s not in synced]:
            revs = ("\n".join(missing + [f"^{h}" for h in synced]) + "\n").encode()
            git(vp, "unpack-objects", "-q", input=self.git("pack-objects", "--revs", "--stdout", input=revs, text=False), text=False)
            synced.update(missing)
        cur = {r: s for r, s in (ln.split(" ", 1) for ln in (git(vp, "for-each-ref", "--format=%(refname) %(objectname)") or "").splitlines())
               if r != f"refs/heads/seat/{seat}"}
        cmds = [f"update {r} {s}" for r, s in visible_refs.items() if s and cur.get(r) != s] + [f"delete {r}" for r in cur if r not in visible_refs]
        if cmds: git(vp, "update-ref", "--stdin", input="\n".join(cmds) + "\n")
        if head_ref and head_ref in visible_refs: git(vp, "symbolic-ref", "HEAD", head_ref)

    def rebuild_view(self, seat: str, visible_refs: dict, pushed_shas: list = (), head_ref: str = None):
        with self.locks[seat]:
            if (vp := self.view_path(seat)).exists(): shutil.rmtree(vp)
            self._synced[seat].clear()
            self._sync_unlocked(seat, {**visible_refs, **({f"refs/heads/seat/{seat}": pushed_shas[-1]} if pushed_shas else {})}, head_ref)

    def serve(self, seat: str, visible_refs: dict, head_ref: str, method: str, rest: str, query: str, ctype: str, body: bytes):
        if rest not in GIT_PATHS: raise LookupError(f"no such git path {rest}")
        svc = parse_qs(query).get("service")
        if (rest == "/info/refs" and (method != "GET" or not svc or len(svc) != 1 or svc[0] not in GIT_SERVICES)) or (rest != "/info/refs" and method != "POST"):
            raise Refusal("unauthorized_verb", "disallowed git request", 403)
        lock, proc = self.locks[seat], None
        lock.acquire()
        try:
            self._sync_unlocked(seat, visible_refs, head_ref)
            params = " ".join(f"'{k}={v}'" for k, v in (*GIT_HARDEN, ("http.receivepack", "true"), ("receive.maxInputSize", str(self.max_push))))
            env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                   "GIT_PROJECT_ROOT": str(self.views), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": f"/{seat}.git{rest}",
                   "REQUEST_METHOD": method, "QUERY_STRING": query, "CONTENT_TYPE": ctype, "CONTENT_LENGTH": str(len(body)),
                   "REMOTE_USER": seat, "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_PARAMETERS": params, "SWARMORY_SEAT": seat,
                   "SWARMORY_STORE": str(self.path), "SWARMORY_MAX_UNCOMPRESSED": str(self.max_uncompressed),
                   "SWARMORY_INTERNAL_SOCK": self.internal_sock, "SWARMORY_GW_AUTH": self.gw_auth}
            proc = subprocess.Popen(["git", "http-backend"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            def feed():
                with proc.stdin:
                    if body:
                        try: proc.stdin.write(body)
                        except OSError: pass
            threading.Thread(target=feed, daemon=True).start() if len(body) > 65536 else feed()
            headers = {}
            while (line := proc.stdout.readline()) not in (b"", b"\r\n", b"\n"):
                if b":" in line:
                    k, v = line.decode("latin-1").split(":", 1)
                    headers[k.strip()] = v.strip()
            status = int(headers.pop("Status", "200").split()[0])
            return (500 if not headers and proc.poll() not in (None, 0) else status), headers, proc, lock.release
        except BaseException:
            if proc is not None:
                proc.stdout.close()
                if proc.poll() is None: proc.kill()
                proc.wait()
            lock.release()
            raise
