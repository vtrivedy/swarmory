"""Offline verification for Step 9: ModalBox invariants, 3-UID secret split, Volume sync, sys.gap, and swarmory export."""
import io
import json
import os
import stat
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmory import cli, lab
from swarmory.backends.local import BoxStartError, build_runner_spec, make_box
from swarmory.backends.modal import (
    SEAT_MOUNT,
    ModalBox,
    VolumeSyncer,
    export_run,
    modal_server_entrypoint,
    server_image_spec,
    split_secrets,
)
from swarmory.client import Box
from swarmory.kernel.kernel import Kernel
from swarmory.launcher import Handler, PreflightError, Server

ROOT = Path(__file__).resolve().parents[1]
GOLF = ROOT / "missions" / "golf"


class _FakeWriter:
    def __init__(self, on_eof=None):
        self.buf = bytearray()
        self.drained = 0
        self.eof = False
        self._on_eof = on_eof

    def write(self, data):
        self.buf.extend(data if isinstance(data, (bytes, bytearray)) else data.encode())

    def drain(self):
        self.drained += 1

    def write_eof(self):
        self.eof = True
        if self._on_eof:
            self._on_eof(bytes(self.buf))


class _FakeProc:
    def __init__(self, stdout_chunks=(), code=0, on_eof=None):
        self.stdin = _FakeWriter(on_eof=on_eof)
        self.stdout = list(stdout_chunks)
        self._code = code
        self.waited = False

    def wait(self):
        self.waited = True
        return self._code


class _FakeSandbox:
    def __init__(self, oid: str, args: tuple, kwargs: dict, responses=None):
        self.object_id = oid
        self.args = args
        self.kwargs = dict(kwargs)
        self._tags = dict(kwargs.get("tags") or {})
        self._alive = True
        self.terminated = False
        self.exec_calls = []
        self.staged_tar: bytes | None = None
        self._responses = list(responses or ())

    def poll(self):
        return None if self._alive else 0

    def get_tags(self):
        return dict(self._tags)

    def exec(self, *args, **kwargs):
        self.exec_calls.append((args, kwargs))
        if len(args) >= 3 and "tar -x" in args[2]:
            def _capture(b):
                self.staged_tar = b
            return _FakeProc(code=0, on_eof=_capture)
        if args and args[0] == "sync":
            return _FakeProc(code=0)
        chunks = self._responses.pop(0) if self._responses else [b'{"answer":42}\n']
        return _FakeProc(stdout_chunks=chunks, code=0)

    def terminate(self, *, wait: bool = False):
        self._alive = False
        self.terminated = True
        return 0


class _FakeVolume:
    def __init__(self, name: str, files: dict[str, bytes] = None):
        self.name = name
        self.files = dict(files or {})
        self.mounts = []

    def with_mount_options(self, *, sub_path: str):
        self.mounts.append(sub_path)
        return {"volume": self.name, "sub_path": sub_path}

    def listdir(self, prefix: str, *, recursive: bool = False):
        pref = prefix.rstrip("/") + "/"
        out = []
        for k in sorted(self.files):
            if k.startswith(pref):
                out.append(SimpleNamespace(path=k, type="FILE"))
        return out

    def read_file(self, path: str):
        data = self.files[path]
        yield data[:16]
        if len(data) > 16:
            yield data[16:]


def _make_fake_modal(vol_files: dict[str, bytes] = None, fail_create: bool = False, responses=None):
    state = {"created": [], "volumes": {}, "apps": {}}

    class _App:
        @staticmethod
        def lookup(name, create_if_missing=True):
            app = state["apps"].setdefault(name, SimpleNamespace(name=name, app_id=f"ap-{name}"))
            return app

    class _Image:
        @staticmethod
        def debian_slim(python_version="3.12"):
            return f"img:py{python_version}"

        @staticmethod
        def from_id(iid):
            return f"img:{iid}"

    class _Volume:
        @staticmethod
        def from_name(name, create_if_missing=True, version=None):
            if name not in state["volumes"]:
                state["volumes"][name] = _FakeVolume(name, vol_files)
            return state["volumes"][name]

    class _Sandbox:
        @staticmethod
        def create(*args, **kwargs):
            if fail_create:
                raise RuntimeError("modal capacity error")
            oid = f"sb-{len(state['created']) + 1}"
            sb = _FakeSandbox(oid, args, kwargs, responses=responses)
            state["created"].append(sb)
            return sb

        @staticmethod
        def list(*, app_id=None, tags=None):
            tags = tags or {}
            return [
                sb for sb in state["created"]
                if sb.poll() is None and all(sb.get_tags().get(k) == v for k, v in tags.items())
            ]

        @staticmethod
        def from_id(oid):
            for sb in state["created"]:
                if sb.object_id == oid:
                    return sb
            raise KeyError(oid)

    mod = SimpleNamespace(App=_App, Image=_Image, Volume=_Volume, Sandbox=_Sandbox)
    return mod, state


def test_modal_box_invariants_seat_candidate_readoption_and_sync(tmp_path):
    """ModalBox enforces zero Secrets, block_network=True on candidates, fail-closed net, sub_path, and tag re-adoption."""
    mod, state = _make_fake_modal(responses=[[b'{"answer":[2,3,5]}\n']])
    sync_calls = []
    syncer = VolumeSyncer(data_dir=tmp_path, interval_s=5.0, sync_fn=lambda: sync_calls.append(time.monotonic()))
    box = ModalBox(app_name="smoke-app", volume_name="smoke-vol", syncer=syncer, modal_mod=mod)

    # 1. Fail-closed net & zero Modal Secrets on seats
    for bad_net in (None, "", [], ["*.modal.run"], ["bad host"]):
        with pytest.raises(ValueError):
            box.start({"net": bad_net, "tags": {"run": "r1", "role": "seat", "id": "a1"}})
    with pytest.raises(ValueError):
        box.start({"net": ["srv.modal.run"], "secrets": ["swarmory-server"], "tags": {"run": "r1", "role": "seat", "id": "a1"}})
    with pytest.raises(ValueError):
        box.start({"net": ["srv.modal.run"], "grants": ["aws"], "tags": {"run": "r1", "role": "seat", "id": "a1"}})
    with pytest.raises(PreflightError):
        box.start({"net": ["srv.modal.run"], "env": {"ANTHROPIC_API_KEY": "sk-bad"}, "tags": {"run": "r1", "role": "seat", "id": "a1"}})
    for bad_sub in ("../escape", "runs/r1", "seats", "seats/.", "seats/r1/..", "seats\\r1"):
        with pytest.raises(ValueError):
            box.start({"net": ["srv.modal.run"], "sub_path": bad_sub, "tags": {"run": "r1", "role": "seat", "id": "a1"}})

    # 2. Valid seat start: allowlist, sub_path mount, zero secrets, before_sandbox sync, tag re-adoption (no double-start)
    sb1 = box.start({
        "net": ["srv.modal.run"],
        "env": {"SWARMORY_URL": "https://srv.modal.run/r/r1", "SWARMORY_GW_TOKEN": "a1.1.gw"},
        "tags": {"run": "r1", "role": "seat", "id": "a1", "gen": "1"},
    })
    assert len(state["created"]) == 1 and len(sync_calls) == 1
    kw = state["created"][0].kwargs
    assert kw["secrets"] == []
    assert kw["outbound_domain_allowlist"] == ["srv.modal.run"]
    assert "block_network" not in kw
    assert kw["volumes"][SEAT_MOUNT]["sub_path"] == "seats/r1/a1"

    # Re-adopts live sandbox on same or lower generation without creating a duplicate
    sb1_again = box.start({"net": ["srv.modal.run"], "tags": {"run": "r1", "role": "seat", "id": "a1", "gen": "1"}})
    assert sb1_again == sb1 and len(state["created"]) == 1
    assert [x["id"] for x in box.live({"run": "r1", "role": "seat"})] == [sb1]

    # Higher generation starts a fresh sandbox
    sb2 = box.start({"net": ["srv.modal.run"], "tags": {"run": "r1", "role": "seat", "id": "a1", "gen": "2"}})
    assert sb2 != sb1 and len(state["created"]) == 2

    # Stop syncs /swarmory and terminates
    box.stop(sb1)
    assert state["created"][0].terminated is True
    assert any(args[0] == "sync" and args[1] == SEAT_MOUNT for args, _ in state["created"][0].exec_calls)

    # 3. Candidate run(): block_network=True, zero secrets, no volumes, tar staging + 1-by-1 io_handler + atomic terminate
    work = tmp_path / "cand_work"
    work.mkdir()
    (work / "solution.py").write_text("def primes(n): return [2,3,5]\n")
    runner = tmp_path / "runner.py"
    runner.write_text("# runner\n")
    spec, py, _ = build_runner_spec("modal", work, runner, "python-call", 65536)
    assert py == "python3" and spec["net"] == "none"

    with pytest.raises(ValueError):
        box.run({**spec, "net": ["srv.modal.run"]}, lambda i, o: None, timeout=10)
    with pytest.raises(ValueError):
        box.run({**spec, "secrets": ["x"]}, lambda i, o: None, timeout=10)
    with pytest.raises(PreflightError):
        box.run({**spec, "env": {"ANTHROPIC_API_KEY": "sk-cand-bad"}}, lambda i, o: None, timeout=10)

    def _io(stdin, stdout):
        stdin.write(b'{"call":"primes","args":[5]}\n')
        stdin.flush()
        line = stdout.readline(1024)
        stdin.close()
        return json.loads(line.decode())

    code, ans = box.run(spec, _io, timeout=10)
    assert code == 0 and ans == {"answer": [2, 3, 5]}
    cand_sb = state["created"][-1]
    assert cand_sb.kwargs["block_network"] is True
    assert cand_sb.kwargs["secrets"] == []
    assert "volumes" not in cand_sb.kwargs
    assert cand_sb.terminated is True
    with tarfile.open(fileobj=io.BytesIO(cand_sb.staged_tar), mode="r") as tf:
        members = tf.getmembers()
        names = {m.name for m in members}
        assert all((m.mode & 0o222) == 0 and m.uid == 0 and m.gid == 0 for m in members)
    assert "work/solution.py" in names and "judge/runner.py" in names
    assert any("chmod -R a-w /work /judge" in " ".join(args) for args, _ in cand_sb.exec_calls)
    assert any(args[:6] == ("setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs", "--")
               for args, _ in cand_sb.exec_calls)

    # Creation failure raises BoxStartError (for Judge seed canary)
    bad_mod, _ = _make_fake_modal(fail_create=True)
    bad_box = ModalBox(app_name="smoke-app", modal_mod=bad_mod)
    with pytest.raises(BoxStartError):
        bad_box.run(spec, _io, timeout=5)

    # Bounded VolumeSyncer cadence + forced before_end
    n0 = len(sync_calls)
    assert syncer.sync_now(force=False) is False
    assert syncer.before_end() is True and len(sync_calls) == n0 + 1

    # Trusted AST & factory wiring
    assert (lab.SWARMORY_DIR / "backends" / "modal.py") in lab._trusted_only_ast_paths()
    assert isinstance(make_box("modal"), ModalBox)
    assert server_image_spec()["max_containers"] == 1


def test_three_uid_secret_split_and_entrypoint(tmp_path, monkeypatch):
    """3-UID split: front=0 secrets, gateway=provider keys+GwAuth, kernel=master/Modal+GwAuth, parent env scrubbed, chown, __main__."""
    import subprocess
    import sys

    parent_env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OPENAI_API_KEY": "sk-oai-secret",
        "GEMINI_API_KEY": "gm-secret",
        "CLAUDE_CODE_OAUTH_TOKEN": "oa-claude",
        "CODEX_AUTH_JSON": '{"tokens":{}}',
        "SWARMORY_SECRET": "master-hex",
        "SWARMORY_OP_TOKEN": "op-hex",
        "SWARMORY_VIEW_TOKEN": "view-hex",
        "MODAL_TOKEN_ID": "ak-modal",
        "MODAL_TOKEN_SECRET": "as-modal",
        "AWS_SECRET_ACCESS_KEY": "aws-custom-secret",
        "SWARMORY_GW_AUTH": "raw-gw-auth",
    }
    chown_calls = []
    monkeypatch.setattr(os, "chown", lambda p, u, g: chown_calls.append((Path(p).name, u, g)))
    res = split_secrets(parent_env, tmp_path / "rt", scrub_parent=True, kernel_uid=1002, gw_gid=2001)
    assert chown_calls == [("gw_auth", 1002, 2001)]

    # Parent env scrubbed of ALL non-FRONT_SAFE_ENV vars (including unknown/custom secrets)
    assert set(parent_env) == {"PATH", "LANG"}
    assert "AWS_SECRET_ACCESS_KEY" not in parent_env and "SWARMORY_GW_AUTH" not in parent_env

    # Front holds ZERO secrets
    assert set(res["front"]) == {"PATH", "LANG"}
    assert "SWARMORY_GW_AUTH_FILE" not in res["front"]

    # Gateway holds ONLY provider keys/OAuth + 0640 GwAuth
    assert res["gateway"]["ANTHROPIC_API_KEY"] == "sk-ant-secret"
    assert res["gateway"]["CLAUDE_CODE_OAUTH_TOKEN"] == "oa-claude"
    assert res["gateway"]["CODEX_AUTH_JSON"] == '{"tokens":{}}'
    assert "SWARMORY_SECRET" not in res["gateway"] and "MODAL_TOKEN_ID" not in res["gateway"]
    assert "SWARMORY_OP_TOKEN" not in res["gateway"]
    gw_auth_p = Path(res["gw_auth_file"])
    assert stat.S_IMODE(gw_auth_p.stat().st_mode) == 0o640

    # Kernel holds ONLY master secret + op/view + Modal creds + GwAuth (ZERO provider keys)
    assert res["kernel"]["SWARMORY_SECRET"] == "master-hex"
    assert res["kernel"]["MODAL_TOKEN_ID"] == "ak-modal"
    assert res["kernel"]["SWARMORY_GW_AUTH_FILE"] == str(gw_auth_p)
    for pk in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_AUTH_JSON"):
        assert pk not in res["kernel"]

    # Entrypoint spawns gateway & front with isolated envs and scrubs parent
    spawned = {}

    def _fake_spawn(cmd, env=None, **kw):
        role = "gateway" if "swarmory.gateway" in cmd else "front"
        spawned[role] = {"cmd": cmd, "env": dict(env or {})}
        return SimpleNamespace(pid=100 + len(spawned))

    ep_env = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "k1", "SWARMORY_SECRET": "s1", "MODAL_TOKEN_ID": "m1"}
    out = modal_server_entrypoint(tmp_path / "rt2", data_dir=tmp_path / "data", port=9090, spawn=_fake_spawn, env=ep_env)
    assert "ANTHROPIC_API_KEY" not in ep_env and "SWARMORY_SECRET" not in ep_env and "MODAL_TOKEN_ID" not in ep_env
    assert "ANTHROPIC_API_KEY" in spawned["gateway"]["env"] and "SWARMORY_SECRET" not in spawned["gateway"]["env"]
    assert "ANTHROPIC_API_KEY" not in spawned["front"]["env"] and "SWARMORY_SECRET" not in spawned["front"]["env"]
    assert "--runs-dir" in spawned["front"]["cmd"] and out["gateway_sock"].endswith("gateway.sock")

    # __main__ entrypoint responds to --help cleanly
    r = subprocess.run([sys.executable, "-m", "swarmory.backends.modal", "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "--serve" in r.stdout


def test_volume_rollback_last_ordinal_appends_sys_gap_and_excludes_row(tmp_path, monkeypatch):
    """X-Swarmory-Last-Ordinal > shown count appends idempotent sys.gap and flags Exclude.log_gap in lab.row() & status()."""
    design_dir = tmp_path / "design"
    design_dir.mkdir()
    (design_dir / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep"},
        "group": [{"name": "g1", "line": "main"}],
        "seat": [{"name": "a1", "group": "g1", "harness": "codex", "model": "gpt-5.4"}],
        "plugin": [{"use": "board"}],
    }
    run_dir, state_dir = tmp_path / "run", tmp_path / "state"
    lab.prepare(run_dir, GOLF, design_dir, design=design, budget={"ticks": 4}, state_dir=state_dir)
    k = Kernel(run_dir)
    pub = Server(("127.0.0.1", 0), Handler)
    pub.kernel, pub.internal = k, False
    threading.Thread(target=pub.serve_forever, daemon=True).start()
    try:
        seat_dir = tmp_path / "seat_a1"
        seat_dir.mkdir()
        monkeypatch.setenv("SWARMORY_URL", f"http://127.0.0.1:{pub.server_address[1]}")
        monkeypatch.setenv("SWARMORY_NAME", "a1")
        monkeypatch.setenv("SWARMORY_TOKEN", k.door_token("a1"))
        monkeypatch.setenv("SWARMORY_DIR", str(seat_dir))
        b = Box()

        # First turn delivery advances ordinal cleanly (no gap)
        b.act("board.post", {"text": "hello"}, key="k1")
        r1 = b.inbox(wait=0)
        assert b.last_ordinal >= 1
        assert not any(e["kind"] == "sys.gap" for e in k.log.events)

        # Simulate Volume rollback: seat remembers ordinal 99, kernel only has shown count < 99
        (seat_dir / ".last_ordinal").write_text("99")
        b2 = Box()
        assert b2.last_ordinal == 99
        b2.inbox(wait=0)
        b2.next(wait=0)  # repeated header with same (acked, last) is idempotent
        # Distinct higher acked values at same (seat, last) must NOT flood log.jsonl or raise 409
        for rogue_ord in ("100", "101", "²", "9" * 40):
            b2.post("/inbox", {"wait": 0}, headers={"X-Swarmory-Last-Ordinal": rogue_ord})
        gaps = [e for e in k.log.events if e["kind"] == "sys.gap"]
        assert len(gaps) == 1
        assert gaps[0]["body"]["seat"] == "a1" and gaps[0]["body"]["acked"] == 99
        assert gaps[0]["body"]["last"] < 99

        k.end("completed")
    finally:
        pub.shutdown()
        pub.server_close()
        k.close()

    row = lab.row(run_dir)
    assert "log_gap" in row["exclude"]
    st = lab.status(run_dir)
    assert st["verdict"] == "failing" and "log_gap" in st["reasons"]


def test_swarmory_export_cli_and_traversal_guard(tmp_path, monkeypatch, capsys):
    """swarmory export pulls Volume files cleanly and blocks path traversal."""
    vol_files = {
        "runs/r42/boot.json": b'{"run_id":"r42"}',
        "runs/r42/log.jsonl": b'{"seq":1,"kind":"sys.boot"}\n',
        "runs/r42/traces/a1/session-001.jsonl": b'{"kind":"say","text":"hi"}\n',
        "runs/r420/boot.json": b'{"run_id":"r420"}',
    }
    mod, _ = _make_fake_modal(vol_files=vol_files)
    # Also simulate a Volume.listdir that returns sibling prefix entries (runs/r420/...) and IntEnum DIRECTORY (type=2)
    mod.Volume.from_name("test-vol").listdir = lambda prefix, recursive=False: [
        SimpleNamespace(path="runs/r42/traces", type=2),
        SimpleNamespace(path="runs/r42/public.sock", type=5),
        *(SimpleNamespace(path=k, type=1) for k in sorted(vol_files)),
    ]
    out_dir = tmp_path / "exported"
    res = export_run("r42", out_dir, volume_name="test-vol", modal_mod=mod)
    assert res["files"] == 3 and (out_dir / "boot.json").read_text() == '{"run_id":"r42"}'
    assert (out_dir / "traces" / "a1" / "session-001.jsonl").is_file()
    assert not (out_dir / "runs" / "r420" / "boot.json").exists()

    # Path traversal refused on run_id and volume entry
    with pytest.raises(ValueError):
        export_run("../evil", out_dir, modal_mod=mod)
    bad_mod, _ = _make_fake_modal(vol_files={"runs/r42/../../escape.txt": b"pwn"})
    with pytest.raises(ValueError):
        export_run("r42", tmp_path / "out2", modal_mod=bad_mod)

    # CLI dispatch wires `swarmory export <run_id> --out <dir>`
    import swarmory.backends.modal as mmod
    monkeypatch.setattr(mmod, "_modal", lambda _=None: mod)
    cli_out = tmp_path / "cli_exported"
    cli.main(["export", "r42", "--out", str(cli_out), "--volume", "test-vol"])
    printed = json.loads(capsys.readouterr().out)
    assert printed["run_id"] == "r42" and printed["files"] == 3
    assert (cli_out / "log.jsonl").is_file()


def test_modal_launcher_and_dynamic_gateway_runs_dir(tmp_path):
    """ModalLauncher supervises zero-secret seat sandboxes with allowlist & sub_path; Gateway resolves runs_dir dynamically."""
    from swarmory.backends.modal import ModalLauncher
    from swarmory.gateway import Gateway

    mod, state = _make_fake_modal()
    syncer = VolumeSyncer(data_dir=tmp_path, sync_fn=lambda: None)
    mbox = ModalBox(app_name="smoke-app", volume_name="smoke-vol", syncer=syncer, modal_mod=mod)
    ddir = tmp_path / "design"
    ddir.mkdir()
    (ddir / "design.toml").write_text("")
    design = {
        "tick": {"driver": "lockstep"},
        "kit": "classic",
        "group": [{"name": "team", "line": "main"}],
        "seat": [
            {"name": "c1", "group": "team", "harness": "claude-code", "model": "claude-haiku-4-5"},
            {"name": "x1", "group": "team", "harness": "codex", "model": "gpt-6.2-astra"},
        ],
    }
    run_dir = tmp_path / "runs" / "r99"
    lab.prepare(run_dir, GOLF, ddir, design=design, budget={"usd": 1.0, "ticks": 2}, state_dir=tmp_path / "state")
    k = Kernel(run_dir)
    try:
        ml = ModalLauncher(k, mbox, "https://srv.modal.host", data_dir=tmp_path)
        ml.start(k.boxes["c1"])
        ml.start(k.boxes["x1"])
        assert len(state["created"]) == 2
        for sb in state["created"]:
            assert sb.kwargs["secrets"] == []
            assert sb.kwargs["outbound_domain_allowlist"] == ["srv.modal.host"]
            assert sb.kwargs["volumes"][SEAT_MOUNT]["sub_path"].startswith(f"seats/{k.boot['run_id']}/")
            assert sb.kwargs["env"]["SWARMORY_URL"] == f"https://srv.modal.host/r/{k.boot['run_id']}"
            assert sb.kwargs["env"]["SWARMORY_GATEWAY_URL"] == f"https://srv.modal.host/r/{k.boot['run_id']}/model"
        # Live op.fire terminates the fired seat's Modal sandbox cleanly via ModalLauncher.stop_seat()
        from swarmory.launcher import handle_op
        ev = handle_op(k, {"verb": "fire", "seat": "c1", "key": "fire-c1", "why": "audit"}, launcher=ml)
        assert ev["kind"] == "op.fire" and k.sight.seat_state["c1"] == "fired"
        assert state["created"][0].terminated is True and state["created"][1].terminated is False
        assert "c1" not in ml.box_ids and "x1" in ml.box_ids
        ml.stop_all()
        assert all(sb.terminated for sb in state["created"])
    finally:
        k.close()

    # Gateway dynamic --runs-dir + --gw-auth-file resolution
    gw_auth_f = tmp_path / "gw_auth"
    gw_auth_f.write_text("secret-gw-auth")
    fake_sock = tmp_path / "runs" / "abc123" / "internal.sock"
    fake_sock.parent.mkdir(parents=True, exist_ok=True)
    fake_sock.write_text("")
    gw = Gateway(runs_dir=str(tmp_path / "runs"), gw_auth_file=str(gw_auth_f))
    assert gw._run_target("abc123") == (str(fake_sock), "secret-gw-auth")
    assert gw._run_target("../escape") is None

    # Viewer opens an exported Modal run folder whose boot.json references /data/state without touching /data
    from swarmory.view import ViewerState, create_viewer_server
    import urllib.request
    exp_dir = tmp_path / "exported_modal_run"
    exp_dir.mkdir()
    (exp_dir / "boot.json").write_text(json.dumps({"run_id": "r-modal", "state_dir": "/data/state"}))
    (exp_dir / "log.jsonl").write_text('{"seq":1,"tick":0,"by":"kernel","kind":"sys.boot","body":{"seats":[]}}\n')
    vs = ViewerState(exp_dir, steer=False)
    assert len(vs.get_log(0)) == 1 and vs.op_token == ""
    vsrv = create_viewer_server(exp_dir, steer=False)
    threading.Thread(target=vsrv.serve_forever, daemon=True).start()
    try:
        vurl = f"http://127.0.0.1:{vsrv.server_address[1]}"
        with urllib.request.urlopen(vurl + "/api/status", timeout=5) as r:
            st = json.loads(r.read())
        assert st == {"ended": False, "tick": 0, "events": 1}
    finally:
        vsrv.shutdown()
        vsrv.server_close()

    # Gateway accepts bounded Transfer-Encoding: chunked and rejects trailers / ambiguous CL+TE
    from swarmory.gateway import _read_gateway_body
    fake_h = lambda hdrs, raw: SimpleNamespace(headers=hdrs, rfile=io.BytesIO(raw))
    assert _read_gateway_body(fake_h({"Transfer-Encoding": "chunked"}, b"5\r\nhello\r\n0\r\n\r\n"), 1024) == (200, "", b"hello")
    assert _read_gateway_body(fake_h({"Transfer-Encoding": "chunked", "Content-Length": "5"}, b""), 1024)[0] == 400
    assert _read_gateway_body(fake_h({"Transfer-Encoding": "chunked"}, b"0\r\nX-Smug: 1\r\n\r\n"), 1024)[0] == 400
    assert _read_gateway_body(fake_h({"Transfer-Encoding": "chunked"}, b"a\r\n0123456789\r\n0\r\n\r\n"), 5)[0] == 413
    assert _read_gateway_body(fake_h({"Transfer-Encoding": "chunked"}, b"1" * 2048), 4096)[0] == 400
