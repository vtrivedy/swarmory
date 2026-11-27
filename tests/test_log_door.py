"""Step 2 verification: Log durability/flock/payload-hash, Door tokens/plugin-verbs/refusals, split sockets, spec.py."""
import http.client
import json
import os
import random
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from swarmory import lab
from swarmory.kernel.door import Refusal, check_collisions, check_mode, check_path, make_token
from swarmory.kernel.log import AlreadyLocked, KeyMismatch, Log
from swarmory.launcher import load_secrets, state_dir
from swarmory.spec import SpecError, load_design, load_experiment, load_mission, validate_plugin_decl

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: Path):
        super().__init__("localhost")
        self.sock_path = str(sock_path.resolve())

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.sock_path)


def unix_req(sock: Path, method: str, path: str, token: str, body: dict = None) -> tuple[int, dict]:
    conn = UnixHTTPConnection(sock)
    hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=hdrs)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, json.loads(raw or b"{}")


def http_req(url: str, method: str, token: str, body=None) -> tuple[int, dict]:
    data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


WRITER_SCRIPT = """
import json, sys, threading
from pathlib import Path
from swarmory.kernel.log import Log

log = Log(Path(sys.argv[1]))
start_idx = int(sys.argv[2])
lock = threading.Lock()
print("READY", flush=True)

def worker(wid):
    for j in range(15):
        k = f"w{wid}:{start_idx + j}"
        ev = log.append(f"s{wid}", "a.board.post", {"text": k}, key=k, group="all")
        with lock:
            print(json.dumps([ev["seq"], ev["by"], ev["key"]]), flush=True)

ts = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
for t in ts: t.start()
for t in ts: t.join()
log.close()
"""


def test_kill_under_load_16_writers_and_flock(tmp_path):
    log_path = tmp_path / "log.jsonl"
    acked, rng = {}, random.Random(42)

    for cycle, sig in enumerate((signal.SIGKILL, signal.SIGINT, signal.SIGKILL, None)):
        proc = subprocess.Popen([sys.executable, "-c", WRITER_SCRIPT, str(log_path), str(cycle * 20)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT)
        assert proc.stdout.readline().strip() == "READY"
        with pytest.raises(AlreadyLocked):
            Log(log_path)

        kill_after = rng.randint(8, 35) if sig is not None else 10**9
        seen = 0
        for line in proc.stdout:
            seq, by, key = json.loads(line)
            if (by, key) in acked:
                assert acked[by, key] == seq, "seq must never change for an idempotent key"
            acked[by, key] = seq
            seen += 1
            if seen == kill_after and sig is not None:
                proc.send_signal(sig)
                break
        proc.wait(timeout=15)

        reopened = Log(log_path)
        try:
            stored = {(e["by"], e["key"]): e["seq"] for e in reopened.events}
            seqs = [e["seq"] for e in reopened.events]
            assert seqs == list(range(1, len(seqs) + 1)), "seqs must be contiguous 1..N"
            assert len(set(seqs)) == len(seqs), "zero reused seqs"
            for bk, seq in acked.items():
                assert stored.get(bk) == seq, f"acked fact {bk} missing or seq shifted after {sig}"
        finally:
            reopened.close()


def test_payload_hash_mismatch_and_atomic_batch(tmp_path):
    log = Log(tmp_path / "log.jsonl")
    try:
        ev1 = log.append("s1", "a.board.post", {"text": "hi"}, key="k1", to="all", on=None, group="red")
        ev2 = log.append("s1", "a.board.post", {"text": "hi"}, key="k1", to="all", on=None, group="red")
        assert ev1 == ev2 and len(log.events) == 1

        with pytest.raises(KeyMismatch):
            log.append("s1", "a.board.post", {"text": "mutated"}, key="k1", to="all", on=None, group="red")
        with pytest.raises(KeyMismatch):
            log.append("s1", "a.board.post", {"text": "hi"}, key="k1", to="blue", on=None, group="red")
        with pytest.raises(KeyMismatch):
            log.append("s1", "a.board.post", {"text": "hi"}, key="k1", to="all", on=1, group="red")

        with pytest.raises(KeyMismatch):
            log.append_batch([
                ("s1", "a.board.post", {"text": "atomic-1"}, "k2", 0, None, "all", "red"),
                ("s1", "a.board.post", {"text": "bad"}, "k1", 0, None, "all", "red"),
            ])
        assert len(log.events) == 1, "failed batch must write zero facts"
        with pytest.raises(TypeError):
            log.append("s1", "a.board.post", {"bad": object()}, key="k-bad")
        ev3 = log.append("s1", "a.board.post", {"text": "after-err"}, key="k3")
        assert ev3["seq"] == 2
    finally:
        log.close()


def test_tokens_incarnation_fence_and_split_sockets(tmp_path):
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()),
            "seat": [{"name": "s1", "role": "agent", "cell": "all", "cmd": ["sleep", "60"]}]}
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec, seconds=60,
                      state_dir=tmp_path / "state")
    k = lab.start(run)
    try:
        while not (run / "url").exists() or not (run / "internal.sock").exists():
            time.sleep(0.05)
        url = (run / "url").read_text()
        boot = json.loads((run / "boot.json").read_text())
        sdir = state_dir(boot["run_id"], tmp_path / "state")
        assert not (run / "secret").exists()
        assert stat.S_IMODE((sdir / "secret").stat().st_mode) == 0o600
        assert stat.S_IMODE((sdir / "gateway").stat().st_mode) == 0o640
        assert stat.S_IMODE((run / "internal.sock").resolve().stat().st_mode) == 0o660

        sec = load_secrets(boot["run_id"], tmp_path / "state")
        secret = sec["secret"].encode()
        door_tok = make_token(secret, "s1", 1, "door")
        stale_door = make_token(secret, "s1", 0, "door")
        gw_tok = make_token(secret, "s1", 1, "gw")
        stale_gw = make_token(secret, "s1", 0, "gw")
        op_tok, view_tok, gw_auth = sec["op"], sec["view"], sec["gateway"]

        assert http_req(url + "/whoami", "POST", door_tok, {})[0] == 200
        assert http_req(url + "/whoami", "POST", stale_door, {}) == (403, {"kind": "stale_token", "error": "invalid or stale token"})
        assert http_req(url + "/whoami", "POST", gw_tok, {})[0] == 403
        assert http_req(url + "/git/info/refs?service=git-upload-pack", "GET", gw_tok)[0] == 403

        assert http_req(url + "/status", "GET", view_tok)[0] == 200
        assert http_req(url + "/log", "GET", view_tok)[0] == 200
        assert http_req(url + "/op", "POST", view_tok, {"verb": "steer", "key": "op1", "text": "x"})[0] == 403
        assert http_req(url + "/status", "GET", door_tok)[0] == 403
        assert http_req(url + "/op", "POST", op_tok, {"verb": "steer", "key": "op1", "text": "focus"})[0] == 200

        assert http_req(url + "/internal/boot", "GET", gw_auth)[0] == 404
        assert http_req(url + "/internal/hold", "POST", gw_auth, {})[0] == 404

        sock = run / "internal.sock"
        assert unix_req(sock, "GET", "/internal/boot", door_tok)[0] == 403
        assert unix_req(sock, "GET", "/internal/boot", op_tok)[0] == 403
        code, bdata = unix_req(sock, "GET", "/internal/boot", gw_auth)
        assert code == 200 and "acts" in bdata and "limits" in bdata and "prices" in bdata
        assert unix_req(sock, "POST", "/internal/hold", gw_auth, {"gw_token": door_tok, "call": "c0", "est": 0.1})[0] == 403
        assert unix_req(sock, "POST", "/internal/hold", gw_auth, {"gw_token": stale_gw, "call": "c0", "est": 0.1})[0] == 403
        assert unix_req(sock, "POST", "/internal/hold", gw_auth, {"gw_token": gw_tok, "est": 0.1})[0] == 400
        assert unix_req(sock, "POST", "/internal/hold", gw_auth, {"gw_token": gw_tok, "call": "c0", "est": -1})[0] == 400
        code, held = unix_req(sock, "POST", "/internal/hold", gw_auth, {"gw_token": gw_tok, "call": "c1", "est": 0.1})
        assert code == 200 and held["kind"] == "meter.hold"
    finally:
        k.kill()


def test_door_plugin_verbs_caps_on_and_refusal_logging(tmp_path):
    acts = {
        "board.post": {"text": ("str", 32), "tag": ("opt", ("enum", ("idea", "plan")))},
        "vote.cast": {"score": ("int", 1, 5), "target": ("target",), "peers": ("list", ("seat",), 2)},
    }
    spec = {**tomllib.loads((ROOT / "designs" / "flat" / "design.toml").read_text()),
            "seat": [{"name": "s1", "role": "agent", "cell": "red", "verbs": ["submit", "board.post", "vote.cast"],
                      "cmd": ["sleep", "60"]},
                     {"name": "s2", "role": "agent", "cell": "red", "verbs": ["submit"], "cmd": ["sleep", "60"]}],
            "cell": [{"name": "red", "line": "main"}]}
    run = lab.prepare(tmp_path / "run", GOLF, ROOT / "designs" / "flat", spec, seconds=60,
                      state_dir=tmp_path / "state", acts=acts)
    k = lab.start(run)
    try:
        while not (run / "url").exists():
            time.sleep(0.05)
        url = (run / "url").read_text()
        boot = json.loads((run / "boot.json").read_text())
        sec = load_secrets(boot["run_id"], tmp_path / "state")
        tok1 = make_token(sec["secret"].encode(), "s1", 1, "door")
        tok2 = make_token(sec["secret"].encode(), "s2", 1, "door")

        code, ev = http_req(url + "/act", "POST", tok1, {"verb": "board.post", "key": "p1", "to": "all",
                                                         "body": {"text": "hello"}})
        assert code == 200 and ev["ok"] is True and ev["kind"] == "a.board.post" and "seq" not in ev and "on" not in ev
        # HTTP method guards: GET /act and POST /log must return 405
        assert http_req(url + "/act", "GET", tok1)[0] == 405
        assert http_req(url + "/log", "POST", sec["view"], {})[0] == 405
        # turn-end response must never leak raw seq
        tc, te = http_req(url + "/turn-end", "POST", tok1, {"turn": 0, "status": "ok"})
        assert tc == 200 and te["status"] == "ok" and "seq" not in te

        # Fact.on before reading -> uniform 404 not_found; bool or out-of-range -> 404 not_found.
        for bad_on in (1, True, 0, 999):
            c, r = http_req(url + "/act", "POST", tok1, {"verb": "board.post", "key": f"on-{bad_on}", "on": bad_on,
                                                         "body": {"text": "reply"}})
            assert c == 404 and r["kind"] == "not_found"

        # After reading, on=<ordinal of post> resolves to p1's global seq in log.jsonl (never leaked in HTTP reply).
        c, shown = http_req(url + "/inbox", "POST", tok1, {})
        assert c == 200 and len(shown["facts"]) >= 1
        post_ord = next(f["ordinal"] for f in shown["facts"] if f["kind"] == "a.board.post")
        c, reply = http_req(url + "/act", "POST", tok1, {"verb": "board.post", "key": "on-ok", "on": post_ord,
                                                         "body": {"text": "reply"}})
        assert c == 200 and reply["ok"] is True and "seq" not in reply and "on" not in reply
        _, log_now = http_req(url + "/log", "GET", sec["view"])
        p1_ev = next(e for e in log_now if e["key"] == "p1")
        rep_ev = next(e for e in log_now if e["key"] == "on-ok")
        assert p1_ev["group"] == "red" and p1_ev["body"]["tag"] is None and rep_ev["on"] == p1_ev["seq"]

        # Closed refusals + duplicate retry logged once.
        cases = [
            (tok1, {"verb": "inject", "key": "r-inj", "body": {}}, "unknown_verb"),
            (tok1, {"verb": "desk.note", "key": "r-desk", "body": {}}, "unknown_verb"),
            (tok1, {"verb": "judge.verdict", "key": "r-ns", "body": {}}, "kernel_namespace"),
            (tok2, {"verb": "board.post", "key": "r-unauth", "body": {"text": "hi"}}, "unauthorized_verb"),
            (tok1, {"verb": "vote.cast", "key": "r-bool", "body": {"score": True, "target": "golf", "peers": ["s1"]}}, "bad_schema"),
            (tok1, {"verb": "board.post", "key": "r-nul", "body": {"text": "a\x00b"}}, "bad_schema"),
            (tok1, {"verb": "board.post", "key": "r-utf8", "body": {"text": "é" * 17}}, "bad_schema"),
            (tok1, {"verb": "vote.cast", "key": "r-list", "body": {"score": 2, "target": "golf", "peers": ["s1", "s2", "s1"]}}, "bad_schema"),
            (tok1, {"verb": "board.post", "key": "r-res", "body": {"text": "hi", "to": "all"}}, "bad_schema"),
            (tok1, {"verb": "vote.cast", "key": "r-tgt", "body": {"score": 2, "target": "nope", "peers": ["s1"]}}, "unknown_target"),
        ]
        for tok, payload, want_kind in cases:
            c, r = http_req(url + "/act", "POST", tok, payload)
            assert c in (400, 403, 404) and r["kind"] == want_kind, (payload, c, r)
        # Retry one refused key and verify sys.refusal logged once; same key from s2 logs separately and never leaks to s1.
        http_req(url + "/act", "POST", tok1, {"verb": "inject", "key": "r-inj", "body": {}})
        http_req(url + "/act", "POST", tok2, {"verb": "inject", "key": "r-inj", "body": {}})
        # Trailing newline in act key rejected (\Z not $).
        c, r = http_req(url + "/act", "POST", tok1, {"verb": "board.post", "key": "k-nl\n", "body": {"text": "x"}})
        assert c == 400 and r["kind"] == "bad_schema"
        # Oversized body > max_act_bytes rejected before full read.
        c, r = http_req(url + "/act", "POST", tok1, b'{"verb":"board.post","key":"big","body":{"text":"' + b"x" * 20000 + b'"}}')
        assert c == 400 and r["kind"] == "too_large"

        c, full_log = http_req(url + "/log", "GET", sec["view"])
        r1 = [e for e in full_log if e["kind"] == "sys.refusal" and e["key"] == "#refusal:s1:r-inj"]
        r2 = [e for e in full_log if e["kind"] == "sys.refusal" and e["key"] == "#refusal:s2:r-inj"]
        assert len(r1) == 1 and r1[0]["body"]["kinds"] == ["unknown_verb"] and r1[0]["to"] == "s1"
        assert len(r2) == 1 and r2[0]["to"] == "s2"
        _, s1_seen = http_req(url + "/inbox", "POST", tok1, {})
        refs = [e for e in s1_seen["facts"] if e["kind"] == "sys.refusal"]
        assert refs and all(e["body"]["seat"] == "s1" for e in refs), "peer refusals must never leak to s1"
        # Concurrent in-flight hold cap (>4 active holds for s1 -> 429 too_many_inflight)
        gw_tok1 = make_token(sec["secret"].encode(), "s1", 1, "gw")
        for idx in range(4):
            hc, _ = unix_req(run / "internal.sock", "POST", "/internal/hold", sec["gateway"],
                             {"gw_token": gw_tok1, "call": f"inf-{idx}", "est": 0.01})
            assert hc == 200
        hc5, hr5 = unix_req(run / "internal.sock", "POST", "/internal/hold", sec["gateway"],
                            {"gw_token": gw_tok1, "call": "inf-4", "est": 0.01})
        assert hc5 == 429 and hr5["kind"] == "too_many_inflight"
    finally:
        k.kill()

    with pytest.raises(Refusal) as e:
        check_path("../secret")
    assert e.value.kind == "bad_path"
    with pytest.raises(Refusal) as e:
        check_path(".GITATTRIBUTES")
    assert e.value.kind == "bad_path"
    with pytest.raises(Refusal) as e:
        check_mode("120000")
    assert e.value.kind == "disallowed_mode"
    with pytest.raises(Refusal) as e:
        check_collisions(["BRIEF.md", "brief.md"])
    assert e.value.kind == "path_collision"


def test_spec_strict_toml_kits_and_needs(tmp_path):
    with pytest.raises(SpecError, match=r"mission\.bogus"):
        load_mission({"target": [{"id": "t1"}], "bogus": 1})
    with pytest.raises(SpecError, match=r"overlaps replace"):
        load_mission({"target": [{"id": "a", "paths": ["."], "landing": "replace"},
                                 {"id": "b", "paths": ["src/a.py"], "landing": "replace"}]})
    with pytest.raises(SpecError, match="invalid"):
        validate_plugin_decl("board\n", {"acts": {}})
    assert load_mission({"target": [{"id": "a", "paths": ["src/a.py"], "landing": "merge"},
                                    {"id": "b", "paths": ["src/a.py"], "landing": "merge"}]})
    with pytest.raises(SpecError, match=r"design\.typo"):
        load_design({"typo": True})
    with pytest.raises(SpecError, match=r"experiment\.extra"):
        load_experiment({"question": "q", "mission": "m", "arms": {"a": {}}, "extra": 1})

    with pytest.raises(SpecError, match="public"):
        validate_plugin_decl("lease", {"public": {"take"}})
    with pytest.raises(SpecError, match="reserved"):
        validate_plugin_decl("submit", {"acts": {}})
    with pytest.raises(SpecError, match="reserved"):
        validate_plugin_decl("board", {"acts": {"post": {"to": ("str", 32)}}})
    with pytest.raises(SpecError, match="scalar"):
        validate_plugin_decl("board", {"acts": {"post": {"x": ("list", ("list", ("str", 8), 2), 2)}}})

    kits = tmp_path / "kits"
    kits.mkdir()
    (kits / "standard.toml").write_text('[[plugin]]\nuse = "board"\n')
    reg = {
        "board": lambda: {"acts": {"post": {"text": ("str", 256)}}},
        "comms": lambda: {"needs": ["board"]},
    }
    with pytest.raises(SpecError, match="missing required plugin 'board'"):
        load_design({"plugin": [{"use": "comms"}]}, kits_dir=kits, registry=reg)
    d = load_design({"kit": "standard", "plugin": [{"use": "comms"}]}, kits_dir=kits, registry=reg)
    assert [p["use"] for p in d["plugin"]] == ["board", "comms"]
    assert "board.post" in d["acts"]
