"""Offline test suite for v4 sandboxes (LocalSandbox + 1-App/2-Function ModalSandbox) & AsyncLauncher."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest

from swarmory.core import Runtime
from swarmory.extensions.git_repo import GitRepoExtension, build_tree, commit_tree, ls_tree_entries, run_git
from swarmory.extensions.judge import JudgeExtension
from swarmory.launcher import AsyncLauncher, PreflightError, preflight
from swarmory.sandboxes import (
    LocalSandbox,
    ModalSandbox,
    Sandbox,
    SandboxError,
    agent_image,
    check_seat_env,
    create_modal_app,
    export_run,
    grade_tree,
    make_sandbox,
    proxy_image,
    run_modal_swarm,
    server_image,
    split_disjoint_env,
    validate_net,
    verify_tree_cmd,
)

SECRETS = {
    "secret": "sandbox-test-hmac-secret",
    "op": "sandbox-op-token",
    "view": "sandbox-view-token",
    "gateway": "sandbox-gw-auth",
}


# ---------------------------------------------------------------------------
# Mock Modal SDK (strictly offline; zero network or production Modal calls)
# ---------------------------------------------------------------------------


class _FakeImage:
    def __init__(self, steps: list[str] | None = None) -> None:
        self.steps = list(steps or [])

    @classmethod
    def debian_slim(cls, python_version: str = "3.12") -> "_FakeImage":
        return cls([f"debian_slim:{python_version}"])

    @classmethod
    def from_id(cls, image_id: str) -> "_FakeImage":
        return cls([f"from_id:{image_id}"])

    @classmethod
    def from_registry(cls, tag: str, add_python: str | None = None) -> "_FakeImage":
        return cls([f"from_registry:{tag}:{add_python}"])

    def apt_install(self, *pkgs: str) -> "_FakeImage":
        return _FakeImage([*self.steps, f"apt:{','.join(pkgs)}"])

    def pip_install(self, *pkgs: str) -> "_FakeImage":
        return _FakeImage([*self.steps, f"pip:{','.join(pkgs)}"])

    def run_commands(self, *cmds: str) -> "_FakeImage":
        return _FakeImage([*self.steps, *[f"run:{c}" for c in cmds]])

    def add_local_dir(self, local: str, remote: str, **kw: Any) -> "_FakeImage":
        return _FakeImage([*self.steps, f"dir:{remote}"])

    def env(self, mapping: dict[str, str]) -> "_FakeImage":
        return _FakeImage([*self.steps, f"env:{sorted(mapping.items())}"])


class _FakeSecret:
    def __init__(self, name: str, values: dict[str, str] | None = None) -> None:
        self.name = name
        self.values = dict(values or {})

    @classmethod
    def from_name(cls, name: str) -> "_FakeSecret":
        return cls(name)

    @classmethod
    def from_dict(cls, values: dict[str, str]) -> "_FakeSecret":
        return cls("inline", values)


class _FakeVolume:
    def __init__(self, name: str, files: dict[str, bytes] | None = None) -> None:
        self.name = name
        self.files = dict(files or {})

    @classmethod
    def from_name(cls, name: str, **kw: Any) -> "_FakeVolume":
        return cls(name)

    def batch_upload(self, force: bool = True):
        vol = self

        class _Batch:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def put_file(self, local_path: str, remote_path: str) -> None:
                vol.files[remote_path.lstrip("/")] = Path(local_path).read_bytes()

        return _Batch()

    def listdir(self, prefix: str, recursive: bool = True) -> list[str]:
        return [k for k in sorted(self.files) if k.startswith(prefix + "/")]

    def read_file(self, path: str) -> list[bytes]:
        return [self.files[path]]


class _FakeProcStdin:
    def __init__(self, drain_delay: float = 0.0) -> None:
        self.buf = bytearray()
        self.eof = False
        self.drain_calls = 0
        self._drain_delay = drain_delay

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    def write_eof(self) -> None:
        self.eof = True

    def drain(self) -> None:
        self.drain_calls += 1
        if self._drain_delay > 0:
            time.sleep(self._drain_delay)


class _FakeExecHandle:
    def __init__(self, stdout_chunks: list[bytes], rc: int = 0, drain_delay: float = 0.0) -> None:
        self.stdin = _FakeProcStdin(drain_delay=drain_delay)
        self.stdout = iter(stdout_chunks)
        self._rc = rc

    def wait(self) -> int:
        return self._rc


class _FakeSandboxHandle:
    def __init__(self, oid: str, cmd: tuple[str, ...], kwargs: dict[str, Any], on_exec: Any = None) -> None:
        self.object_id = oid
        self.cmd = cmd
        self.kwargs = dict(kwargs)
        self.terminated = False
        self.exit_code: int | None = None
        self.exec_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self._on_exec = on_exec

    def poll(self) -> int | None:
        if self.exit_code is not None:
            return self.exit_code
        return 0 if self.terminated else None

    def get_tags(self) -> dict[str, str]:
        return dict(self.kwargs.get("tags") or {})

    def terminate(self, wait: bool = True) -> None:
        self.terminated = True

    def exec(self, *cmd: str, **kwargs: Any) -> _FakeExecHandle:
        self.exec_calls.append((cmd, dict(kwargs)))
        if self._on_exec is not None:
            return self._on_exec(cmd, kwargs)
        return _FakeExecHandle([], rc=0)


class _FakeFnHandle(dict):
    def __init__(self, app_name: str, fn_name: str, fn: Any, kwargs: dict[str, Any]) -> None:
        super().__init__(fn=fn, kwargs=dict(kwargs))
        self._url = f"https://fakews--{app_name}-{fn_name}.us-east.modal.run"

        class _Url:
            @staticmethod
            async def aio() -> str:
                return f"https://fakews--{app_name}-{fn_name}.us-east.modal.run"

        self.get_web_url = _Url()


class _FakeApp:
    def __init__(self, name: str) -> None:
        self.name = name
        self.app_id = f"ap-fake-{name}"
        self.functions: dict[str, dict[str, Any]] = {}
        self.deploy_count = 0
        app = self

        class _Deploy:
            @staticmethod
            async def aio() -> None:
                app.deploy_count += 1

        self.deploy = _Deploy()

    def function(self, **kwargs: Any):
        def _dec(fn: Any) -> Any:
            fn_name = getattr(fn, "__name__", f"fn_{len(self.functions)}")
            h = _FakeFnHandle(self.name, fn_name, fn, kwargs)
            self.functions[fn_name] = h
            return h

        return _dec


class _FakeModalModule:
    def __init__(self, *, on_exec: Any = None, start_delay: float = 0.0) -> None:
        self.Image = _FakeImage
        self.Secret = _FakeSecret
        self.Volume = _FakeVolume
        self.created_apps: dict[str, _FakeApp] = {}
        self.sandboxes: dict[str, _FakeSandboxHandle] = {}
        self._counter = 0
        self._lock = threading.Lock()
        self._on_exec = on_exec
        self._start_delay = start_delay
        self.in_flight = 0
        self.peak_in_flight = 0

        mod = self

        class _AppAPI:
            def __new__(cls, name: str) -> _FakeApp:
                a = _FakeApp(name)
                mod.created_apps[name] = a
                return a

            @staticmethod
            def lookup(name: str, create_if_missing: bool = True) -> _FakeApp:
                if name not in mod.created_apps:
                    mod.created_apps[name] = _FakeApp(name)
                return mod.created_apps[name]

        class _SandboxAPI:
            @staticmethod
            def create(*cmd: str, **kwargs: Any) -> _FakeSandboxHandle:
                with mod._lock:
                    mod.in_flight += 1
                    mod.peak_in_flight = max(mod.peak_in_flight, mod.in_flight)
                try:
                    if mod._start_delay > 0:
                        time.sleep(mod._start_delay)
                    with mod._lock:
                        mod._counter += 1
                        oid = f"sb-fake-{mod._counter}"
                        sb = _FakeSandboxHandle(oid, cmd, kwargs, on_exec=mod._on_exec)
                        mod.sandboxes[oid] = sb
                        return sb
                finally:
                    with mod._lock:
                        mod.in_flight -= 1

            @staticmethod
            def list(app_id: str | None = None, tags: dict[str, str] | None = None) -> list[_FakeSandboxHandle]:
                want = tags or {}
                with mod._lock:
                    all_sbs = list(mod.sandboxes.values())
                return [
                    sb
                    for sb in all_sbs
                    if all(sb.get_tags().get(k) == v for k, v in want.items())
                ]

            @staticmethod
            def from_id(oid: str) -> _FakeSandboxHandle:
                return mod.sandboxes[oid]

        self.App = _AppAPI
        self.Sandbox = _SandboxAPI

    def asgi_app(self):
        def _dec(fn: Any) -> Any:
            fn._is_asgi = True
            return fn

        return _dec

    def concurrent(self, max_inputs: int = 100):
        def _dec(fn: Any) -> Any:
            fn._max_inputs = max_inputs
            return fn

        return _dec


# ---------------------------------------------------------------------------
# 1. LocalSandbox + Candidate Grading + verify_tree_cmd + Judge Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_sandbox_lifecycle_and_security_guards(tmp_path: Path):
    sb = make_sandbox("local")
    assert isinstance(sb, LocalSandbox)
    assert isinstance(sb, Sandbox)

    # Forbidden credential in seat env rejected fail-closed
    with pytest.raises(ValueError, match="forbidden"):
        await sb.start({"cmd": [sys.executable, "-c", "pass"], "cwd": str(tmp_path), "env": {"ANTHROPIC_API_KEY": "sk-bad"}})

    with pytest.raises(ValueError, match="net policy"):
        validate_net(["*.evil.com"])

    # Start a real long-running subprocess, verify list_live, then stop cleanly
    sid = await sb.start(
        {
            "cmd": [sys.executable, "-c", "import time; time.sleep(30)"],
            "cwd": str(tmp_path),
            "env": {"SWARMORY_TOKEN": "seat.1.abc"},
            "net": ["127.0.0.1"],
            "tags": {"run": "r1", "role": "seat", "seat": "alice"},
            "log_path": str(tmp_path / "alice.log"),
        }
    )
    live = await sb.list_live({"run": "r1", "seat": "alice"})
    assert len(live) == 1 and live[0]["id"] == sid
    await sb.stop(sid)
    assert await sb.list_live({"run": "r1"}) == []


def test_local_sandbox_grade_tree_and_verify_tree_cmd(tmp_path: Path):
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "sol.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    git_ext = GitRepoExtension(seed_path=seed_dir)
    seed_sha = git_ext.init_store(tmp_path / "run", groups=[{"name": "all", "branch": "main"}])
    seed_tree = f"{seed_sha}^{{tree}}"
    runner_py = Path(__file__).resolve().parents[1] / "swarmory" / "runner.py"
    sb = LocalSandbox()

    # Grade passing python-call target
    target = {"id": "t1", "runner": "python-call", "metric": "fraction", "seconds": 10}
    cases = [{"call": "sol:add", "args": [2, 3], "want": 5}, {"call": "sol:add", "args": [10, -4], "want": 6}]
    res = grade_tree(sb, git_ext.store_path, seed_tree, runner_py, target, cases, 32, 65536, tmp_path, seed_tree)
    assert res["ok"] is True
    assert res["score"] == 1.0

    # Grade failing candidate
    entries = {p: (m, s, sz) for m, s, sz, p in ls_tree_entries(git_ext.store_path, seed_tree)}
    bad_blob = run_git(git_ext.store_path, "hash-object", "-w", "--stdin", input=b"def add(a, b):\n    return 0\n", text=False).decode().strip()
    entries["sol.py"] = ("100644", bad_blob, 26)
    bad_tree = build_tree(git_ext.store_path, entries)
    res_bad = grade_tree(sb, git_ext.store_path, bad_tree, runner_py, target, cases, 26, 65536, tmp_path, seed_tree)
    assert res_bad["score"] == 0.0

    # verify_tree_cmd wired cleanly to LocalSandbox
    ok_pass, _ = verify_tree_cmd(sb, git_ext.store_path, seed_tree, [sys.executable, "-c", "import sol; assert sol.add(1,2)==3"])
    assert ok_pass is True
    ok_fail, _ = verify_tree_cmd(sb, git_ext.store_path, bad_tree, [sys.executable, "-c", "import sol; assert sol.add(1,2)==3"])
    assert ok_fail is False


@pytest.mark.asyncio
async def test_judge_extension_uses_v4_sandboxes_directly(tmp_path: Path):
    """Verify JudgeExtension grades cleanly through swarmory.sandboxes (zero legacy swarmory.backends)."""
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "sol.py").write_text("def f(x):\n    return x * 2\n", encoding="utf-8")

    priv = tmp_path / "mission" / "private"
    priv.mkdir(parents=True)
    (priv / "t1.gate.jsonl").write_text(json.dumps({"call": "sol:f", "args": [7], "want": 14}) + "\n", encoding="utf-8")

    git_ext = GitRepoExtension(seed_path=seed_dir)
    judge_ext = JudgeExtension(
        mission={"target": [{"id": "t1", "runner": "python-call", "metric": "pass", "paths": ["sol.py"]}]},
        mission_dir=tmp_path / "mission",
        holdout_k=0,
        sandbox_kind="local",
    )
    rt = Runtime(
        tmp_path / "judge-sb-run",
        {"groups": [{"name": "all", "branch": "main"}], "seats": [{"name": "alice"}]},
        SECRETS,
        extensions=[git_ext, judge_ext],
    )
    try:
        await git_ext.on_start(rt)
        await judge_ext.on_start(rt)
        tip = git_ext.branch_tip("main")
        assert tip
        run_git(git_ext.store_path, "update-ref", "refs/seats/alice/head", tip)
        git_ext.record_push(rt, "alice", tip, "refs/seats/alice/head", 32)
        rt.act("alice", json.dumps({"action": "judge.submit", "key": "s1", "body": {"target": "t1", "commit": tip}}).encode())
        await judge_ext.drain()
        scores = [e for e in rt.log.iter_events() if e.kind == "judge.score"]
        assert len(scores) == 1
        assert scores[0].body["ok"] is True and scores[0].body["score"] == 1.0
    finally:
        await judge_ext.on_stop(rt, "done")
        await git_ext.on_stop(rt, "done")
        rt.close()


# ---------------------------------------------------------------------------
# 2. Mocked Modal 1-App / 2-Function Disjoint Secrets + Volume-free Proxy + Ephemeral NVMe Seats
# ---------------------------------------------------------------------------


def test_modal_1_app_2_function_disjoint_topology_and_images():
    fake_modal = _FakeModalModule()
    built = create_modal_app(
        app_name="swarmory-test-ephemeral",
        volume_name="swarmory-test-vol",
        proxy_secret="sec-proxy",
        server_secret="sec-server",
        oauth_mode=False,
        proxy_max_inputs=128,
        modal_mod=fake_modal,
    )
    app = built["app"]
    assert app.name == "swarmory-test-ephemeral"
    assert len(app.functions) == 2

    # Proxy function: Volume-FREE, autoscaling (@concurrent), ONLY proxy_secret
    proxy_kw = built["proxy"]["kwargs"]
    assert proxy_kw["volumes"] == {}
    assert [s.name for s in proxy_kw["secrets"]] == ["sec-proxy"]
    assert "max_containers" not in proxy_kw  # autoscaling when not OAuth!
    assert getattr(built["proxy"]["fn"], "_is_asgi", False) is True
    assert getattr(built["proxy"]["fn"], "_max_inputs", None) == 128

    # Server function: max_containers=1, @concurrent(1000) for long-polls, mounts Volume for backups, ONLY server_secret
    server_kw = built["server"]["kwargs"]
    assert server_kw["max_containers"] == 1
    assert list(server_kw["volumes"].keys()) == ["/data"]
    assert [s.name for s in server_kw["secrets"]] == ["sec-server"]
    assert getattr(built["server"]["fn"], "_is_asgi", False) is True
    assert getattr(built["server"]["fn"], "_max_inputs", None) == 1000

    # OAuth mode pins proxy max_containers=1
    built_oauth = create_modal_app(app_name="swarmory-test-oauth", oauth_mode=True, modal_mod=fake_modal)
    assert built_oauth["proxy"]["kwargs"]["max_containers"] == 1

    # Disjoint secret partitioning
    split = split_disjoint_env(
        {
            "ANTHROPIC_API_KEY": "sk-ant-123",
            "OPENAI_API_KEY": "sk-oai-456",
            "CLAUDE_CODE_OAUTH_TOKEN": "oauth-tok",
            "SWARMORY_SECRET": "master-hmac",
            "SWARMORY_OP_TOKEN": "op-tok",
            "MODAL_TOKEN_ID": "ak-123",
            "MODAL_TOKEN_SECRET": "as-456",
            "SWARMORY_GW_AUTH": "shared-gw-auth",
        }
    )
    assert "ANTHROPIC_API_KEY" in split["proxy"]
    assert "SWARMORY_SECRET" not in split["proxy"]
    assert "MODAL_TOKEN_ID" not in split["proxy"]
    assert "SWARMORY_SECRET" in split["server"]
    assert "MODAL_TOKEN_ID" in split["server"]
    assert "ANTHROPIC_API_KEY" not in split["server"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in split["server"]
    assert split["proxy"]["SWARMORY_GW_AUTH"] == "shared-gw-auth"
    assert split["server"]["SWARMORY_GW_AUTH"] == "shared-gw-auth"

    # Agent image: claude-code, codex, agy + baked swarmory CLI (NO pi or deepagents bloat!)
    a_img = agent_image(modal_mod=fake_modal)
    joined = "\n".join(a_img.steps)
    assert "@anthropic-ai/claude-code" in joined
    assert "@openai/codex" in joined
    assert "antigravity.google/cli" in joined
    assert "/usr/local/bin/swarmory" in joined
    assert "pi-coding-agent" not in joined
    assert "deepagents" not in joined


@pytest.mark.asyncio
async def test_modal_default_proxy_and_server_asgi_entrypoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Regression: invoking default Modal proxy & server ASGI factories boots real Starlette apps with extensions."""
    import httpx
    from starlette.applications import Starlette

    fake_modal = _FakeModalModule()
    nvme_dir = tmp_path / "nvme"
    data_dir = tmp_path / "volume"
    run_id = "modal-boot-check"
    (data_dir / "runs" / run_id).mkdir(parents=True)
    (data_dir / "runs" / run_id / "design.toml").write_text(
        'kit = "chat"\n[[seat]]\nname = "alice"\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("SWARMORY_RUN_ID", run_id)
    monkeypatch.setenv("SWARMORY_SERVER_URL", "http://127.0.0.1:8080")
    monkeypatch.setenv("SWARMORY_GW_AUTH", SECRETS["gateway"])
    monkeypatch.setenv("SWARMORY_SECRET", SECRETS["secret"])
    monkeypatch.setenv("SWARMORY_OP_TOKEN", SECRETS["op"])
    monkeypatch.setenv("SWARMORY_VIEW_TOKEN", SECRETS["view"])
    monkeypatch.setenv("SWARMORY_NVME_DIR", str(nvme_dir))
    monkeypatch.setenv("SWARMORY_DATA_DIR", str(data_dir))

    built = create_modal_app(app_name="swarmory-test-default-asgi", modal_mod=fake_modal)

    # 1. Default proxy ASGI entrypoint builds a real Starlette app answering /healthz
    proxy_app = built["proxy"]["fn"]()
    assert isinstance(proxy_app, Starlette)
    async with proxy_app.router.lifespan_context(proxy_app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy") as pc:
            hr = await pc.get("/healthz")
            assert hr.status_code == 200 and hr.json() == {"ok": True}

    # 2. Default server ASGI entrypoint loads design.toml + chat kit extensions onto NVMe with Volume backup_dir
    server_app = built["server"]["fn"]()
    assert isinstance(server_app, Starlette)
    srt = server_app.state.server_runtime
    try:
        assert "channels" in srt.rt.exts.by_name
        assert "issues" in srt.rt.exts.by_name
        assert srt.backup_dir == data_dir / "runs" / run_id
        async with server_app.router.lifespan_context(server_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server_app), base_url="http://server") as sc:
                hz = await sc.get("/healthz")
                assert hz.status_code == 200 and hz.json()["ok"] is True
                sr = await sc.get("/status", headers={"Authorization": f"Bearer {SECRETS['view']}"})
                assert sr.status_code == 200
                assert "alice" in sr.json()["seats"]
                gd = await sc.get("/guide", headers={"Authorization": f"Bearer {srt.rt.seat_token('alice')}"})
                assert gd.status_code == 200 and "alice" in gd.text
    finally:
        srt.rt.close()


@pytest.mark.asyncio
async def test_modal_sandbox_ephemeral_seats_setpriv_candidates_and_bounded_batch(tmp_path: Path):
    def fake_exec(cmd: tuple[str, ...], kwargs: dict[str, Any]) -> _FakeExecHandle:
        if cmd[0] == "sh":
            return _FakeExecHandle([], rc=0)
        # Candidate command runs under setpriv --reuid=65534
        assert cmd[:5] == ("setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs")
        return _FakeExecHandle([b'{"answer":42}\n'], rc=0)

    fake_modal = _FakeModalModule(on_exec=fake_exec, start_delay=0.02)
    sb = ModalSandbox(app_name="swarmory-test-ephemeral", max_concurrency=3, modal_mod=fake_modal)

    # Seat sandbox rejects Modal Secrets and Volume mounts
    with pytest.raises(ValueError, match="Secrets"):
        await sb.start({"net": ["srv.modal.run"], "secrets": ["bad"]})
    with pytest.raises(ValueError, match="Volume"):
        await sb.start({"net": ["srv.modal.run"], "volumes": {"/data": "vol"}})

    # Bounded-concurrency batch launch of 9 ephemeral NVMe seat sandboxes (peak concurrency <= 3!)
    specs = [
        {
            "net": ["server.modal.run", "proxy.modal.run"],
            "env": {"SWARMORY_SEAT": f"s{i}", "SWARMORY_TOKEN": f"s{i}.1.sig"},
            "tags": {"run": "run-batch", "role": "seat", "seat": f"s{i}", "gen": "1"},
        }
        for i in range(9)
    ]
    ids = await sb.start_many(specs, concurrency=3)
    assert len(ids) == 9
    assert fake_modal.peak_in_flight <= 3

    # Verify EVERY created seat sandbox has zero secrets, zero volumes, strict outbound_domain_allowlist
    for oid in ids:
        handle = fake_modal.sandboxes[oid]
        assert handle.kwargs["secrets"] == []
        assert "volumes" not in handle.kwargs
        assert handle.kwargs["outbound_domain_allowlist"] == ["server.modal.run", "proxy.modal.run"]

    # Re-adoption returns existing ID for matching (run, role, seat, gen)
    re_id = await sb.start(specs[0])
    assert re_id == ids[0]

    # Sealed candidate run: block_network=True, setpriv 65534, auto-terminated after run
    work = tmp_path / "cand"
    work.mkdir()
    (work / "sol.py").write_text("x = 42\n", encoding="utf-8")
    code, res = await sb.run_candidate(
        {"cwd": str(work), "net": "none", "cmd": ["python3", "-I", "/judge/runner.py"]},
        lambda stdin, stdout: json.loads(stdout.readline().decode()),
        timeout=10.0,
    )
    assert code == 0 and res == {"answer": 42}
    cand_sb = [h for h in fake_modal.sandboxes.values() if h.cmd[0] == "sleep"][0]
    assert cand_sb.kwargs["block_network"] is True
    assert cand_sb.kwargs["secrets"] == []
    assert cand_sb.terminated is True

    # 0-leak teardown of all run sandboxes
    stopped = await sb.stop_all_for_run("run-batch", concurrency=3)
    assert stopped == 9
    assert await sb.list_live({"run": "run-batch"}) == []

    # export_run pulls backup files safely and rejects path traversal
    vol = _FakeVolume("swarmory-test-vol", {"runs/run-1/events.sqlite": b"SQLITE", "runs/run-1/sub/a.txt": b"hi"})
    fake_modal.Volume = type("V", (), {"from_name": staticmethod(lambda *a, **k: vol)})
    out_info = export_run("run-1", tmp_path / "exported", volume_name="swarmory-test-vol", modal_mod=fake_modal)
    assert out_info["files"] == 2
    assert (tmp_path / "exported" / "events.sqlite").read_bytes() == b"SQLITE"
    with pytest.raises(ValueError):
        export_run("../escape", tmp_path / "exported", modal_mod=fake_modal)


# ---------------------------------------------------------------------------
# 3. 2-Second Preflight Failure Modes (incl. OAuth > 10 seats & max_containers != 1)
# ---------------------------------------------------------------------------


def test_preflight_validation_and_oauth_guardrails():
    # Valid API key config
    ok = preflight(
        {"seats": [{"name": "a1", "harness": "claude-code", "model": "claude-haiku-4-5"}]},
        env={"ANTHROPIC_API_KEY": "sk-ant-ok"},
        sandbox_kind="local",
    )
    assert ok["ok"] is True and ok["seat_count"] == 1

    # Self-hosted vllm via --upstream-proxy needs zero cloud keys
    assert preflight(
        {"seats": [{"name": "v1", "harness": "codex", "model": "vllm/Qwen/Qwen3-Coder-30B", "provider": "vllm"}]},
        env={},
        upstream_proxy="http://127.0.0.1:8000",
    )["ok"] is True
    assert preflight(
        {"seats": [{"name": "u1", "harness": "claude-code", "model": "claude-sonnet-4-5"}]},
        env={},
        upstream_proxy="http://127.0.0.1:9999",
    )["ok"] is True
    # GOOGLE_API_KEY accepted alongside GEMINI_API_KEY
    assert preflight(
        {"seats": [{"name": "g1", "harness": "agy", "model": "gemini-2.5-pro"}]},
        env={"GOOGLE_API_KEY": "goog-test-key"},
    )["ok"] is True
    # Codex OAuth validates CODEX_AUTH_JSON JSON structure
    assert preflight(
        {"seats": [{"name": "o1", "harness": "codex", "model": "gpt-5.4"}]},
        env={"CODEX_AUTH_JSON": '{"tokens":{"access_token":"x"}}'},
        subscription=True,
    )["ok"] is True
    with pytest.raises(PreflightError, match="not valid JSON"):
        preflight(
            {"seats": [{"name": "o1", "harness": "codex", "model": "gpt-5.4"}]},
            env={"CODEX_AUTH_JSON": "not-json"},
            subscription=True,
        )

    # Missing API key fails fast
    with pytest.raises(PreflightError, match="ANTHROPIC_API_KEY"):
        preflight({"seats": [{"name": "a1", "harness": "claude-code", "model": "claude-sonnet-4-5"}]}, env={})

    # Harness/provider mismatch fails fast
    with pytest.raises(PreflightError, match="does not support provider"):
        preflight(
            {"seats": [{"name": "a1", "harness": "claude-code", "model": "gpt-5.4"}]},
            env={"OPENAI_API_KEY": "sk-oai"},
        )

    # OAuth <= 10 seats with max_containers_proxy=1 passes
    ten_seats = [{"name": f"c{i}", "harness": "claude-code", "model": "claude-sonnet-4-5"} for i in range(10)]
    assert preflight(
        {"seats": ten_seats},
        env={"CLAUDE_CODE_OAUTH_TOKEN": "oauth-valid"},
        subscription=True,
        max_containers_proxy=1,
    )["oauth_seats"] == 10

    # OAuth > 10 seats fails fast!
    eleven_seats = [{"name": f"c{i}", "harness": "claude-code", "model": "claude-sonnet-4-5"} for i in range(11)]
    with pytest.raises(PreflightError, match="at most 10 seats"):
        preflight(
            {"seats": eleven_seats},
            env={"CLAUDE_CODE_OAUTH_TOKEN": "oauth-valid"},
            subscription=True,
            max_containers_proxy=1,
        )

    # OAuth with max_containers_proxy > 1 fails fast!
    with pytest.raises(PreflightError, match="max_containers=1"):
        preflight(
            {"seats": ten_seats[:2]},
            env={"CLAUDE_CODE_OAUTH_TOKEN": "oauth-valid"},
            subscription=True,
            max_containers_proxy=4,
        )

    # Forbidden seat env & unsafe seat name fail fast
    with pytest.raises(PreflightError, match="forbidden"):
        preflight({"seats": [{"name": "m1", "harness": "mock"}]}, seat_env={"OPENAI_API_KEY": "sk-leak"})
    with pytest.raises(PreflightError, match="invalid seat name"):
        preflight({"seats": [{"name": "../evil", "harness": "mock"}]})


# ---------------------------------------------------------------------------
# 4. AsyncLauncher: Wave Concurrency, Heartbeat Liveness, and Live op.{add,remove,restart,budget,steer,stop}
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_launcher_waves_liveness_and_live_ops_modal_and_local(tmp_path: Path):
    # (A) Mocked ModalSandbox: wave concurrency cap + all live ops (add/remove/restart/budget/steer/stop)
    fake_modal = _FakeModalModule(start_delay=0.01)
    modal_sb = ModalSandbox(app_name="swarmory-test-launcher", max_concurrency=3, modal_mod=fake_modal)
    rt_m = Runtime(
        tmp_path / "modal-launcher-run",
        {
            "run_id": "run-modal-ops",
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": f"s{i}", "group": "all", "harness": "mock"} for i in range(6)],
            "budget": {"usd": 5.0},
        },
        SECRETS,
    )
    launcher_m = AsyncLauncher(
        rt_m,
        modal_sb,
        server_url="https://server.modal.run",
        proxy_url="https://proxy.modal.run",
        wave_size=3,
        wave_concurrency=2,
        heartbeat_timeout=10.0,
    )
    try:
        started = await launcher_m.start_waves()
        assert len(started) == 6
        assert fake_modal.peak_in_flight <= 2  # wave_concurrency enforced!

        # Heartbeat liveness detection
        rt_m.heartbeats["s0"] = time.time() - 30.0
        rt_m.heartbeats["s1"] = time.time()
        live_res = await launcher_m.check_liveness()
        assert "s0" in live_res["stale"]
        assert "s1" not in launcher_m.stale_seats

        # Live op.add launches new seat sandbox
        await launcher_m.apply_op({"action": "add", "key": "op-add-1", "seat": {"name": "s6", "group": "all", "harness": "mock"}})
        assert "s6" in launcher_m.sandbox_ids
        assert len(await modal_sb.list_live({"run": "run-modal-ops"})) == 7

        # Live op.restart replaces sandbox with new gen=2 + fresh_session=1
        old_s0 = launcher_m.sandbox_ids["s0"]
        await launcher_m.apply_op({"action": "restart", "key": "op-rst-1", "seat": "s0", "fresh_session": True})
        new_s0 = launcher_m.sandbox_ids["s0"]
        assert new_s0 != old_s0
        assert fake_modal.sandboxes[old_s0].terminated is True
        assert fake_modal.sandboxes[new_s0].kwargs["env"]["SWARMORY_FRESH_SESSION"] == "1"
        assert fake_modal.sandboxes[new_s0].get_tags()["gen"] == "2"

        # Live op.remove terminates sandbox cleanly
        old_s6 = launcher_m.sandbox_ids["s6"]
        await launcher_m.apply_op({"action": "remove", "key": "op-rm-1", "seat": "s6"})
        assert "s6" not in launcher_m.sandbox_ids
        assert fake_modal.sandboxes[old_s6].terminated is True

        # Live op.budget & op.steer
        await launcher_m.apply_op({"action": "budget", "key": "op-bud-1", "node": "run", "limits": {"usd": 25.0}})
        assert rt_m.budgets.limits["run"]["usd"] == 25.0
        await launcher_m.apply_op({"action": "steer", "key": "op-str-1", "text": "focus on tests"})

        # Live op.stop ends runtime and terminates all sandboxes with 0 leaks
        await launcher_m.apply_op({"action": "stop", "key": "op-stop-1", "why": "operator_done"})
        assert rt_m.ended is True
        assert await modal_sb.list_live({"run": "run-modal-ops"}) == []
    finally:
        await launcher_m.stop_all()
        rt_m.close()

    # (B) LocalSandbox: real subprocess run + op.add/op.remove + clean exit completion
    local_sb = LocalSandbox()
    rt_l = Runtime(
        tmp_path / "local-launcher-run",
        {
            "run_id": "run-local-ops",
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [
                {"name": "fast", "group": "all", "cmd": [sys.executable, "-c", "import time; time.sleep(0.05)"]},
                {"name": "sleeper", "group": "all", "cmd": [sys.executable, "-c", "import time; time.sleep(30)"]},
            ],
        },
        SECRETS,
    )
    launcher_l = AsyncLauncher(
        rt_l,
        local_sb,
        server_url="http://127.0.0.1:8080",
        proxy_url="http://127.0.0.1:8081",
        reconcile_interval=0.03,
    )
    try:
        await launcher_l.start_waves()
        assert set(launcher_l.sandbox_ids) == {"fast", "sleeper"}
        # Remove sleeper live -> terminates subprocess immediately
        await launcher_l.apply_op({"action": "remove", "key": "rm-sleep", "seat": "sleeper"})
        assert "sleeper" not in launcher_l.sandbox_ids
        # Wait for fast seat to exit 0 and launcher.run() to finish cleanly
        summary = await launcher_l.run(timeout_seconds=3.0)
        assert summary["ended"] is True
        assert "fast" in summary["exited_clean"]
        assert await local_sb.list_live({"run": "run-local-ops"}) == []
    finally:
        await launcher_l.stop_all()
        rt_l.close()


# ---------------------------------------------------------------------------
# 5. Regression Tests: poll_exit, Default agent_image, 224-Case Pipelining, Live reconcile_op, run_modal_swarm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modal_sandbox_poll_exit_and_default_agent_image(tmp_path: Path):
    """Regression: seat sandboxes default to agent_image() and crashed Modal seats restart instead of looking clean."""
    fake_modal = _FakeModalModule()
    sb = ModalSandbox(app_name="swarmory-test-poll", modal_mod=fake_modal)

    # Default seat image is agent_image() (has claude-code, codex, agy, swarmory CLI)
    seat_img = sb._resolve_image(None, for_candidate=False)
    seat_steps = "\n".join(seat_img.steps)
    assert "@anthropic-ai/claude-code" in seat_steps and "@openai/codex" in seat_steps and "/usr/local/bin/swarmory" in seat_steps
    # Default candidate image is lightweight debian_slim
    cand_img = sb._resolve_image(None, for_candidate=True)
    assert cand_img.steps == ["debian_slim:3.12"]

    rt = Runtime(
        tmp_path / "modal-poll-run",
        {
            "run_id": "run-poll-check",
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "crasher", "harness": "mock"}, {"name": "cleaner", "harness": "mock"}],
        },
        SECRETS,
    )
    launcher = AsyncLauncher(rt, sb, server_url="https://srv.modal.run", proxy_url="https://prx.modal.run")
    try:
        await launcher.start_waves()
        crash_sid = launcher.sandbox_ids["crasher"]
        clean_sid = launcher.sandbox_ids["cleaner"]
        assert sb.poll_exit(crash_sid) is None

        # Simulate OOM/crash (rc=137) on crasher and clean exit (rc=0) on cleaner
        fake_modal.sandboxes[crash_sid].exit_code = 137
        fake_modal.sandboxes[clean_sid].exit_code = 0
        assert sb.poll_exit(crash_sid) == 137
        assert sb.poll_exit(clean_sid) == 0

        res = await launcher.check_liveness()
        # crasher MUST be restarted (NOT marked exited_clean!), cleaner marked exited_clean
        assert "crasher" in res["restarted"]
        assert "crasher" not in launcher.exited_clean
        assert launcher.sandbox_ids["crasher"] != crash_sid
        assert "cleaner" in launcher.exited_clean
        assert "cleaner" not in launcher.sandbox_ids
    finally:
        await launcher.stop_all()
        rt.close()


def test_pipelined_224_case_holdout_beats_sequential_drain_latency(tmp_path: Path):
    """Regression: 224-case holdout over high-latency Modal drain() pipelines writes and finishes in <1.0s (not 5.6s+)."""
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "sol.py").write_text("def id_(x):\n    return x\n", encoding="utf-8")
    git_ext = GitRepoExtension(seed_path=seed_dir)
    seed_sha = git_ext.init_store(tmp_path / "run", groups=[{"name": "all", "branch": "main"}])
    seed_tree = f"{seed_sha}^{{tree}}"
    runner_py = Path(__file__).resolve().parents[1] / "swarmory" / "runner.py"

    drain_counts: list[int] = []

    def fake_exec(cmd: tuple[str, ...], kwargs: dict[str, Any]) -> _FakeExecHandle:
        if cmd[0] == "sh":
            return _FakeExecHandle([], rc=0)
        # Respond with 224 passing NDJSON lines; each drain() incurs 25ms simulated gRPC latency
        lines = [json.dumps({"answer": i}).encode() + b"\n" for i in range(224)]
        h = _FakeExecHandle(lines, rc=0, drain_delay=0.025)
        drain_counts.append(0)
        orig_drain = h.stdin.drain

        def _counted_drain() -> None:
            orig_drain()
            drain_counts[-1] += 1

        h.stdin.drain = _counted_drain  # type: ignore[method-assign]
        return h

    fake_modal = _FakeModalModule(on_exec=fake_exec)
    sb = ModalSandbox(app_name="swarmory-test-pipe", modal_mod=fake_modal)
    cases = [{"call": "sol:id_", "args": [i], "want": i} for i in range(224)]
    target = {"id": "t224", "runner": "python-call", "metric": "fraction", "seconds": 30}

    t0 = time.monotonic()
    res = grade_tree(sb, git_ext.store_path, seed_tree, runner_py, target, cases, 64, 65536, tmp_path, seed_tree)
    elapsed = time.monotonic() - t0
    assert res["ok"] is True and res["score"] == 1.0
    # 224 sequential drains @ 25ms = 5.6s; pipelined chunked writes use <= 3 drains and finish well under 1.0s!
    assert drain_counts and drain_counts[-1] <= 5
    assert elapsed < 1.0, f"expected pipelined 224 cases < 1.0s, took {elapsed:.2f}s"


@pytest.mark.asyncio
async def test_launcher_reconcile_op_and_run_modal_swarm_e2e_offline(tmp_path: Path):
    """Regression: live op.add/op.restart reconcile via reconcile_op & check_liveness, and run_modal_swarm resolves regional URLs."""
    fake_modal = _FakeModalModule()
    sb = ModalSandbox(app_name="swarmory-test-rec", modal_mod=fake_modal)
    rt = Runtime(
        tmp_path / "rec-run",
        {
            "run_id": "run-rec",
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "s0", "harness": "mock"}],
        },
        SECRETS,
    )
    launcher = AsyncLauncher(rt, sb, server_url="https://srv.modal.run", proxy_url="https://prx.modal.run")
    try:
        await launcher.start_waves()
        assert set(launcher.sandbox_ids) == {"s0"}

        # 1. Direct rt.op (simulating POST /op -> op_callback=launcher.reconcile_op) spawns & restarts seats
        ev_add = rt.op({"action": "add", "key": "live-add-1", "seat": {"name": "s1", "group": "all", "harness": "mock"}})
        await launcher.reconcile_op(ev_add)
        assert "s1" in launcher.sandbox_ids

        old_s0 = launcher.sandbox_ids["s0"]
        ev_rst = rt.op({"action": "restart", "key": "live-rst-1", "seat": "s0", "fresh_session": True})
        await launcher.reconcile_op(ev_rst)
        assert launcher.sandbox_ids["s0"] != old_s0
        assert fake_modal.sandboxes[old_s0].terminated is True

        # 2. check_liveness() also catches direct rt.op add + restart (session bump) even without callback
        rt.op({"action": "add", "key": "live-add-2", "seat": {"name": "s2", "group": "all", "harness": "mock"}})
        prev_s1 = launcher.sandbox_ids["s1"]
        rt.op({"action": "restart", "key": "live-rst-2", "seat": "s1"})
        res = await launcher.check_liveness()
        assert "s2" in res["restarted"] and "s2" in launcher.sandbox_ids
        assert "s1" in res["restarted"] and launcher.sandbox_ids["s1"] != prev_s1
    finally:
        await launcher.stop_all()
        rt.close()

    # 3. Offline run_modal_swarm(): regional URLs (never 127.0.0.1), SWARMORY_MODAL_APP, live.json, export, teardown
    vol_store: dict[str, _FakeVolume] = {}
    orig_from_name = _FakeVolume.from_name

    def _vol_from_name(name: str, **kw: Any) -> _FakeVolume:
        if name not in vol_store:
            vol_store[name] = _FakeVolume(name, {f"runs/modal-e2e-off/events.sqlite": b"SQLITE-OK"})
        return vol_store[name]

    fake_modal.Volume = type("V", (), {"from_name": staticmethod(_vol_from_name)})  # type: ignore[assignment]

    class _FakeHttpResp:
        def __init__(self, data: dict[str, Any], status_code: int = 200) -> None:
            self._data = data
            self.status_code = status_code
            self.text = json.dumps(data)

        def json(self) -> dict[str, Any]:
            return self._data

    class _FakeHttpClient:
        def __init__(self) -> None:
            self.polls = 0
            self.stopped = False
            self.stop_health_checks = 0

        async def get(self, url: str, **kw: Any) -> _FakeHttpResp:
            if url.endswith("/healthz"):
                if self.stopped:
                    self.stop_health_checks += 1
                    return _FakeHttpResp({"ok": True, "ended": True, "stop_done": self.stop_health_checks >= 2})
                return _FakeHttpResp({"ok": True, "ended": False, "stop_done": False})
            if "/api/status" in url:
                self.polls += 1
                return _FakeHttpResp({"ended": self.polls >= 2})
            if "/api/events" in url:
                return _FakeHttpResp({"events": []})
            return _FakeHttpResp({}, status_code=404)

        async def post(self, url: str, **kw: Any) -> _FakeHttpResp:
            if url.endswith("/op"):
                self.stopped = True
            return _FakeHttpResp({"ok": True})

    out_dir = tmp_path / "modal-e2e-out"
    http_c = _FakeHttpClient()
    seen_live: list[dict[str, Any]] = []

    def _capture_live(_st: dict[str, Any]) -> None:
        lf = out_dir / "live.json"
        if lf.is_file() and not seen_live:
            seen_live.append(json.loads(lf.read_text(encoding="utf-8")))

    result = await run_modal_swarm(
        {
            "run_id": "modal-e2e-off",
            "kit": "chat",
            "groups": [{"name": "all", "branch": "main"}],
            "seats": [{"name": "a1", "harness": "mock"}],
            "extension": [{"use": "channels"}],
        },
        run_dir=out_dir,
        env={"ANTHROPIC_API_KEY": "sk-test-only"},
        seconds=10.0,
        poll_interval=0.01,
        on_status=_capture_live,
        app_name="swarmory-off-ephem",
        volume_name="swarmory-off-vol",
        modal_mod=fake_modal,
        http_client=http_c,
    )
    assert "us-east.modal.run" in result["server_url"] and "127.0.0.1" not in result["server_url"]
    assert "us-east.modal.run" in result["proxy_url"]
    assert seen_live and seen_live[0]["app_name"] == "swarmory-off-ephem" and seen_live[0]["url"] == result["server_url"]
    assert not (out_dir / "live.json").exists()  # cleaned up in finally
    assert (out_dir / "events.sqlite").read_bytes() == b"SQLITE-OK"
    # Verify SWARMORY_MODAL_APP was injected into server secret and proxy got resolved regional SWARMORY_SERVER_URL
    app_obj = fake_modal.created_apps["swarmory-off-ephem"]
    srv_sec = app_obj.functions["server_asgi_app"]["kwargs"]["secrets"][0]
    prx_sec = app_obj.functions["proxy_asgi_app"]["kwargs"]["secrets"][0]
    assert srv_sec.values["SWARMORY_MODAL_APP"] == "swarmory-off-ephem"
    assert srv_sec.values["SWARMORY_PROXY_URL"] == result["proxy_url"]
    assert prx_sec.values["SWARMORY_SERVER_URL"] == result["server_url"]
    assert "127.0.0.1" not in prx_sec.values["SWARMORY_SERVER_URL"]
    assert http_c.stopped is True
    assert http_c.stop_health_checks >= 2
    assert await sb.list_live({"run": "modal-e2e-off"}) == []


@pytest.mark.asyncio
async def test_sandbox_stderr_capture_modal_restore_and_transient_poll_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. LocalSandbox verify_tree_cmd captures stderr output on failure
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / "a.txt").write_text("ok\n", encoding="utf-8")
    git_ext = GitRepoExtension(seed_path=seed_dir)
    seed_sha = git_ext.init_store(tmp_path / "run-stderr", groups=[{"name": "all", "branch": "main"}])
    ok, out = verify_tree_cmd(
        LocalSandbox(), git_ext.store_path, f"{seed_sha}^{{tree}}",
        [sys.executable, "-c", "import sys; sys.stderr.write('boom_stderr_msg\\n'); sys.exit(1)"],
    )
    assert ok is False and "boom_stderr_msg" in out

    # 2. Modal server_asgi_app restores store.git & traces/ from Volume on container restart
    fake_modal = _FakeModalModule()
    nvme_dir = tmp_path / "nvme-res"
    data_dir = tmp_path / "vol-res"
    run_id = "modal-restore-test"
    bkp = data_dir / "runs" / run_id
    (bkp / "store.git").mkdir(parents=True)
    (bkp / "store.git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bkp / "traces").mkdir(parents=True)
    (bkp / "traces" / "alice.jsonl").write_text('{"k":1}\n', encoding="utf-8")
    (bkp / "design.toml").write_text('kit = "chat"\n[[seat]]\nname = "alice"\n', encoding="utf-8")

    monkeypatch.setenv("SWARMORY_RUN_ID", run_id)
    monkeypatch.setenv("SWARMORY_GW_AUTH", SECRETS["gateway"])
    monkeypatch.setenv("SWARMORY_SECRET", SECRETS["secret"])
    monkeypatch.setenv("SWARMORY_OP_TOKEN", SECRETS["op"])
    monkeypatch.setenv("SWARMORY_VIEW_TOKEN", SECRETS["view"])
    monkeypatch.setenv("SWARMORY_NVME_DIR", str(nvme_dir))
    monkeypatch.setenv("SWARMORY_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SWARMORY_PROXY_URL", "https://proxy.modal.run")

    built = create_modal_app(app_name="swarmory-test-restore", modal_mod=fake_modal)
    srv_app = built["server"]["fn"]()
    srt = srv_app.state.server_runtime
    try:
        assert (nvme_dir / "runs" / run_id / "store.git" / "HEAD").is_file()
        assert (nvme_dir / "runs" / run_id / "traces" / "alice.jsonl").is_file()
        assert srt.config["proxy_url"] == "https://proxy.modal.run"
    finally:
        srt.rt.close()

    # 3. run_modal_swarm survives transient HTTP errors and exits cleanly after op.remove
    vol_store: dict[str, _FakeVolume] = {}

    def _vol_from_name(name: str, **kw: Any) -> _FakeVolume:
        if name not in vol_store:
            vol_store[name] = _FakeVolume(name, {"runs/modal-resil/events.sqlite": b"SQLITE"})
        return vol_store[name]

    fake_modal2 = _FakeModalModule()
    fake_modal2.Volume = type("V", (), {"from_name": staticmethod(_vol_from_name)})  # type: ignore[assignment]

    class _Resp:
        def __init__(self, data: dict[str, Any], status_code: int = 200) -> None:
            self._data, self.status_code, self.text = data, status_code, json.dumps(data)

        def json(self) -> dict[str, Any]:
            return self._data

    class _FlakyHttp:
        def __init__(self) -> None:
            self.status_calls = 0

        async def get(self, url: str, **kw: Any) -> _Resp:
            if url.endswith("/healthz"):
                return _Resp({"ok": True, "stop_done": True})
            if "/api/status" in url:
                self.status_calls += 1
                if self.status_calls == 1:
                    raise RuntimeError("transient network blip")
                return _Resp({"ended": False})
            if "/api/events" in url:
                if self.status_calls == 2:
                    return _Resp({"events": [{"seq": 1, "kind": "op.remove", "body": {"seat": "a1"}}]})
                return _Resp({"events": []})
            return _Resp({}, 404)

        async def post(self, url: str, **kw: Any) -> _Resp:
            return _Resp({"ok": True})

    res = await run_modal_swarm(
        {"run_id": "modal-resil", "kit": "chat", "groups": [{"name": "all"}], "seats": [{"name": "a1", "harness": "mock"}]},
        run_dir=tmp_path / "resil-out",
        env={"ANTHROPIC_API_KEY": "sk-test"},
        seconds=5.0,
        poll_interval=0.01,
        app_name="swarmory-resil",
        volume_name="swarmory-resil-vol",
        modal_mod=fake_modal2,
        http_client=_FlakyHttp(),
    )
    assert res["export"]["files"] >= 2
    assert (tmp_path / "resil-out" / "events.sqlite").read_bytes() == b"SQLITE"


def test_modal_uploads_external_py_extension_and_rewrites_config(tmp_path: Path):
    """External ./custom_ext.py:Ext entries in config are uploaded to the Modal volume and rewritten to ./ext/<idx>_<file>."""
    from swarmory.sandboxes.modal import _upload_volume_inputs

    ext_file = tmp_path / "decisions_ext.py"
    ext_file.write_text("class DecisionsExtension:\n    name = 'decisions'\n", encoding="utf-8")
    vol = _FakeVolume("swarmory-ext-vol")
    cfg = {
        "run_id": "modal-ext",
        "kit": "code",
        "seats": [{"name": "bram", "harness": "mock", "model": "mock"}],
        "extension": [
            {"use": "channels"},
            {"use": "./decisions_ext.py:DecisionsExtension", "limit": 50},
        ],
    }
    _upload_volume_inputs(vol, "modal-ext", cfg, None, None, None, ext_base_dir=tmp_path)
    assert "runs/modal-ext/ext/1_decisions_ext.py" in vol.files
    assert b"DecisionsExtension" in vol.files["runs/modal-ext/ext/1_decisions_ext.py"]
    uploaded_cfg = json.loads(vol.files["runs/modal-ext/config.json"].decode("utf-8"))
    assert uploaded_cfg["extension"][0] == {"use": "channels"}
    assert uploaded_cfg["extension"][1] == {"use": "./ext/1_decisions_ext.py:DecisionsExtension", "limit": 50}
    # Caller's original config dict is not mutated
    assert cfg["extension"][1]["use"] == "./decisions_ext.py:DecisionsExtension"


@pytest.mark.asyncio
async def test_sandbox_layering_modal_parity_local_warnings_and_codex_auth(tmp_path: Path):
    """[sandbox] image layering, cpu/memory overrides, SWARMORY_SETUP/RESUME, local warnings, Codex auth, and seed dedupe."""
    from swarmory.sandboxes.modal import SERVER_SIZE, _upload_volume_inputs, candidate_image

    fake_modal = _FakeModalModule()

    # 1. agent_image & candidate_image layering order: base -> apt -> pip -> run -> env -> bake_swarmory
    sb_cfg = {
        "image": "ubuntu:24.04",
        "apt": ["ffmpeg"],
        "pip": ["numpy", "scipy"],
        "run": ["mkdir -p /opt/data"],
        "env": {"DATA_DIR": "/opt/data"},
        "cpu": [1.0, 4.0],
        "memory": [2048, 8192],
    }
    a_img = agent_image(modal_mod=fake_modal, sandbox=sb_cfg)
    assert a_img.steps[0] == "from_registry:ubuntu:24.04:3.12"
    i_apt = a_img.steps.index("apt:ffmpeg")
    i_pip = a_img.steps.index("pip:numpy,scipy")
    i_run = a_img.steps.index("run:mkdir -p /opt/data")
    i_env = a_img.steps.index("env:[('DATA_DIR', '/opt/data')]")
    i_bake = next(i for i, s in enumerate(a_img.steps) if s.startswith("dir:/opt/swarmory"))
    assert i_apt < i_pip < i_run < i_env < i_bake

    a_prebuilt = agent_image(modal_mod=fake_modal, sandbox={"image": "im-prebaked", "pip": ["torch"]})
    assert a_prebuilt.steps[0] == "from_id:im-prebaked"
    assert "pip:torch" in a_prebuilt.steps

    c_img = candidate_image(modal_mod=fake_modal, sandbox={"image": "python:3.12-slim", "pip": ["pytest"]})
    assert c_img.steps == ["from_registry:python:3.12-slim:3.12", "pip:pytest"]

    # 2. Modal ASGI timeout=900, min_containers=1, SERVER_SIZE=(2048, 4096)
    built = create_modal_app(app_name="sw-sizing", oauth_mode=True, modal_mod=fake_modal)
    assert SERVER_SIZE["memory"] == (2048, 4096)
    assert built["server"]["kwargs"]["timeout"] == 900
    assert built["server"]["kwargs"]["min_containers"] == 1
    assert built["server"]["kwargs"]["memory"] == (2048, 4096)
    assert built["proxy"]["kwargs"]["timeout"] == 900
    assert built["proxy"]["kwargs"]["min_containers"] == 1

    # 3. Local preflight warning on Modal-only keys + sandbox.env applied in local build_seat_spec
    pf = preflight(
        {"seats": [{"name": "a1", "harness": "mock"}], "sandbox": sb_cfg},
        env={},
        sandbox_kind="local",
    )
    assert pf["ok"] is True
    assert pf["warnings"] and "image" in pf["warnings"][0] and "cpu" in pf["warnings"][0]

    # Modal preflight checks credentials when verify_keys=True (but allows unit tests with env={} and verify_keys=False)
    assert preflight({"seats": [{"name": "a1", "harness": "mock"}]}, env={}, sandbox_kind="modal")["ok"] is True
    with pytest.raises(PreflightError, match="MODAL_TOKEN_ID"):
        preflight({"seats": [{"name": "a1", "harness": "mock"}]}, env={}, sandbox_kind="modal", verify_keys=True)

    rt = Runtime(
        tmp_path / "local-sb-env",
        {"run_id": "r-sb-env", "groups": [{"name": "all"}], "seats": [{"name": "a1", "harness": "mock"}], "sandbox": sb_cfg},
        SECRETS,
    )
    try:
        launcher = AsyncLauncher(rt, LocalSandbox(), server_url="http://127.0.0.1:8080")
        spec = launcher.build_seat_spec(rt.seats["a1"])
        assert spec["env"]["DATA_DIR"] == "/opt/data"
    finally:
        rt.close()

    # 4. run_modal_swarm: SWARMORY_AGENT_IMAGE honored, cpu/memory applied, SWARMORY_SETUP/RESUME & group tag,
    #    Codex auth file loaded into proxy secret, timeout why recorded, and seed/ deduped on upload & skipped on export
    vol_store: dict[str, _FakeVolume] = {}

    def _vol_from_name(name: str, **kw: Any) -> _FakeVolume:
        if name not in vol_store:
            vol_store[name] = _FakeVolume(name, {"runs/modal-parity/events.sqlite": b"SQLITE"})
        return vol_store[name]

    fake_modal2 = _FakeModalModule()
    fake_modal2.Volume = type("V", (), {"from_name": staticmethod(_vol_from_name)})  # type: ignore[assignment]

    codex_file = tmp_path / "auth.json"
    codex_file.write_text('{"tokens":{"access_token":"tok-x","account_id":"acct-1"}}', encoding="utf-8")

    seed_dir = tmp_path / "mission" / "seed"
    seed_dir.mkdir(parents=True)
    (seed_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "mission" / "mission.toml").write_text("[[target]]\nid = 't1'\n", encoding="utf-8")

    stop_reasons: list[str] = []

    class _Resp:
        def __init__(self, data: dict[str, Any], status_code: int = 200) -> None:
            self._data, self.status_code, self.text = data, status_code, json.dumps(data)

        def json(self) -> dict[str, Any]:
            return self._data

    class _TimeoutHttp:
        async def get(self, url: str, **kw: Any) -> _Resp:
            if url.endswith("/healthz"):
                return _Resp({"ok": True, "stop_done": True})
            if "/api/status" in url:
                return _Resp({"ended": False})
            return _Resp({"events": []})

        async def post(self, url: str, **kw: Any) -> _Resp:
            if url.endswith("/op"):
                stop_reasons.append(kw.get("json", {}).get("why", ""))
            return _Resp({"ok": True})

    out_dir = tmp_path / "parity-out"
    await run_modal_swarm(
        {
            "run_id": "modal-parity",
            "groups": [{"name": "red", "branch": "red"}],
            "seats": [{"name": "a1", "group": "red", "harness": "mock", "resume": False, "setup": {"effort": "high"}}],
            "sandbox": {"cpu": [0.5, 3.0], "memory": [1024, 6144]},
        },
        run_dir=out_dir,
        seed_path=seed_dir,
        mission_dir=tmp_path / "mission",
        env={"SWARMORY_AGENT_IMAGE": "im-custom-agent", "CODEX_AUTH_JSON": str(codex_file)},
        subscription=True,
        seconds=0.05,
        poll_interval=0.02,
        app_name="sw-parity",
        volume_name="sw-parity-vol",
        modal_mod=fake_modal2,
        http_client=_TimeoutHttp(),
    )

    # Seat sandbox got custom agent image, cpu/memory override, SWARMORY_SETUP, SWARMORY_RESUME, group tag
    sb_handle = next(iter(fake_modal2.sandboxes.values()))
    assert sb_handle.kwargs["image"].steps == ["from_id:im-custom-agent"]
    assert sb_handle.kwargs["cpu"] == (0.5, 3.0)
    assert sb_handle.kwargs["memory"] == (1024, 6144)
    assert sb_handle.kwargs["env"]["SWARMORY_RESUME"] == "0"
    assert json.loads(sb_handle.kwargs["env"]["SWARMORY_SETUP"]) == {"effort": "high"}
    assert sb_handle.kwargs["tags"]["group"] == "red"

    # Codex auth file contents injected into proxy secret
    prx_sec = fake_modal2.created_apps["sw-parity"].functions["proxy_asgi_app"]["kwargs"]["secrets"][0]
    assert json.loads(prx_sec.values["CODEX_AUTH_JSON"])["tokens"]["account_id"] == "acct-1"

    # Deadline expiry sent why="timeout"
    assert stop_reasons == ["timeout"]

    # mission/seed/ was NOT duplicated in Volume, and export_run skipped seed/
    vol_files = vol_store["sw-parity-vol"].files
    assert "runs/modal-parity/seed/app.py" in vol_files
    assert "runs/modal-parity/mission/mission.toml" in vol_files
    assert "runs/modal-parity/mission/seed/app.py" not in vol_files
    assert not (out_dir / "seed").exists()
