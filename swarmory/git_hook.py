"""Fail-closed git pre-receive hook executed by views/<seat>.git/hooks/pre-receive."""
import http.client
import json
import os
import socket
import subprocess
import sys

ZERO = "0" * 40


def main():
    user, expected = os.environ.get("REMOTE_USER", ""), os.environ.get("SWARMORY_SEAT", "")
    if not user or user != expected:
        sys.exit("swarmory: missing or mismatched REMOTE_USER")
    lines = [ln.split() for ln in sys.stdin.read().splitlines() if ln.strip()]
    if len(lines) != 1 or lines[0][2] != f"refs/heads/seat/{user}" or lines[0][1] == ZERO:
        sys.exit(f"swarmory: only non-delete pushes to refs/heads/seat/{user} allowed")
    old, new, ref = lines[0]
    qdir = os.environ.get("GIT_QUARANTINE_PATH", "")
    if not qdir:
        sys.exit("swarmory: missing GIT_QUARANTINE_PATH")
    cap = int(os.environ.get("SWARMORY_MAX_UNCOMPRESSED", str(32 * 1024 * 1024)))
    git_iso = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    qenv = {k: v for k, v in os.environ.items() if k != "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    qenv.update(git_iso, GIT_OBJECT_DIRECTORY=qdir)
    out = subprocess.run(["git", "cat-file", "--batch-all-objects", "--batch-check=%(objectsize)"],
                         capture_output=True, text=True, env=qenv, check=True).stdout
    if sum(int(x) for x in out.split() if x.isdigit()) > cap:
        sys.exit("swarmory: quarantine exceeds uncompressed size cap")
    store = os.environ["SWARMORY_STORE"]
    revs = (f"{new}\n" + (f"^{old}\n" if old != ZERO else "")).encode()
    pk = subprocess.run(["git", "pack-objects", "--revs", "--stdout"], input=revs,
                        env={**os.environ, **git_iso}, capture_output=True, check=True).stdout
    senv = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **git_iso}
    subprocess.run(["git", "--git-dir", store, "unpack-objects", "-q"], input=pk, env=senv, check=True)
    subprocess.run(["git", "--git-dir", store, "update-ref", f"refs/seats/{user}/{new}", new], env=senv, check=True)
    sock = os.environ.get("SWARMORY_INTERNAL_SOCK", "")
    if not sock:
        sys.exit("swarmory: missing SWARMORY_INTERNAL_SOCK")
    c = http.client.HTTPConnection("localhost")
    c.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.sock.connect(sock)
    c.request("POST", "/internal/push", json.dumps({"seat": user, "ref": ref, "sha": new}).encode(),
              {"Authorization": f"Bearer {os.environ['SWARMORY_GW_AUTH']}", "Content-Type": "application/json"})
    r = c.getresponse()
    r.read()
    c.close()
    if r.status != 200:
        sys.exit(f"swarmory: push log failed ({r.status})")


if __name__ == "__main__":
    main()
