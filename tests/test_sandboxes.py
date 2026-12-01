from __future__ import annotations

import asyncio, json, sys, threading, time
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from swarmory.core import Runtime
from swarmory.extensions.compute import ComputeExtension
from swarmory.extensions.git import GitExtension, build_tree, ls_tree_entries, run_git
from swarmory.launcher import AsyncLauncher, PreflightError, preflight
from swarmory.sandboxes import (
    LocalSandbox, ModalSandbox, Sandbox, check_agent_env, create_modal_app,
    export_run, grade_tree, make_sandbox, split_disjoint_env, validate_net, verify_tree_cmd,
)
from swarmory.server import create_app as create_server_app

SECRETS = {"secret": "sb-hmac-secret", "op": "sb-op-tok", "view": "sb-view-tok", "proxy": "sb-px-auth"}


class _FakeImage:
    def __init__(self, steps: list[str] | None = None) -> None: self.steps = list(steps or [])
    @classmethod
    def debian_slim(cls, python_version: str = "3.12") -> "_FakeImage": return cls([f"debian_slim:{python_version}"])
    @classmethod
    def from_id(cls, image_id: str) -> "_FakeImage": return cls([f"from_id:{image_id}"])
    @classmethod
    def from_registry(cls, image: str, add_python: str = "3.12") -> "_FakeImage": return cls([f"from_registry:{image}:{add_python}"])
    def apt_install(self, *pkgs: str) -> "_FakeImage": return _FakeImage([*self.steps, f"apt:{','.join(pkgs)}"])
    def pip_install(self, *pkgs: str) -> "_FakeImage": return _FakeImage([*self.steps, f"pip:{','.join(pkgs)}"])
    def run_commands(self, *cmds: str) -> "_FakeImage": return _FakeImage([*self.steps, *cmds])
    def add_local_dir(self, local: str, remote: str, **kw: Any) -> "_FakeImage": return _FakeImage([*self.steps, f"dir:{remote}"])
    def env(self, mapping: dict[str, str]) -> "_FakeImage": return _FakeImage([*self.steps, f"env:{sorted(mapping.items())}"])


class _FakeSecret:
    def __init__(self, name: str, values: dict[str, str] | None = None) -> None: self.name, self.values = name, dict(values or {})
    @classmethod
    def from_name(cls, name: str) -> "_FakeSecret": return cls(name)
    @classmethod
    def from_dict(cls, values: dict[str, str]) -> "_FakeSecret": return cls("inline", values)


class _FakeVolume:
    def __init__(self, name: str, files: dict[str, bytes] | None = None) -> None: self.name, self.files = name, dict(files or {})
    @classmethod
    def from_name(cls, name: str, **kw: Any) -> "_FakeVolume": return cls(name)
    def listdir(self, prefix: str, recursive: bool = True) -> list[str]: return [k for k in sorted(self.files) if k.startswith(prefix + "/")]
    def read_file(self, path: str) -> list[bytes]: return [self.files[path]]


class _FakeExecHandle:
    class _Stdin:
        def write(self, data: bytes) -> None: pass
        def write_eof(self) -> None: pass
        def drain(self) -> None: pass

    def __init__(self, stdout_chunks: list[bytes], rc: int = 0) -> None:
        self.stdin, self.stdout, self._rc = self._Stdin(), iter(stdout_chunks), rc
    def wait(self) -> int: return self._rc


class _FakeSandboxHandle:
    def __init__(self, oid: str, cmd: tuple[str, ...], kwargs: dict[str, Any], on_exec: Any = None) -> None:
        self.object_id, self.cmd, self.kwargs, self.terminated, self.exit_code, self._on_exec = oid, cmd, dict(kwargs), False, None, on_exec
    def poll(self) -> int | None: return self.exit_code if self.exit_code is not None else (0 if self.terminated else None)
    def get_tags(self) -> dict[str, str]: return dict(self.kwargs.get("tags") or {})
    def terminate(self, wait: bool = True) -> None: self.terminated = True
    def exec(self, *cmd: str, **kwargs: Any) -> _FakeExecHandle: return self._on_exec(cmd, kwargs) if self._on_exec else _FakeExecHandle([], rc=0)


class _FakeApp:
    def __init__(self, name: str) -> None: self.name, self.app_id, self.functions = name, f"ap-{name}", {}
    def function(self, **kwargs: Any):
        def _dec(fn: Any) -> dict[str, Any]:
            entry = {"fn": fn, "kwargs": dict(kwargs)}
            self.functions[getattr(fn, "__name__", f"fn_{len(self.functions)}")] = entry
            return entry
        return _dec


class _FakeModalModule:
    def __init__(self, *, on_exec: Any = None, start_delay: float = 0.0) -> None:
        self.Image, self.Secret, self.Volume = _FakeImage, _FakeSecret, _FakeVolume
        self.created_apps: dict[str, _FakeApp] = {}
        self.sandboxes: dict[str, _FakeSandboxHandle] = {}
        self._counter, self._lock, self._on_exec, self._start_delay = 0, threading.Lock(), on_exec, start_delay
        self.in_flight = self.peak_in_flight = 0
        mod = self

        class _AppAPI:
            def __new__(cls, name: str) -> _FakeApp:
                a = _FakeApp(name); mod.created_apps[name] = a; return a
            @staticmethod
            def lookup(name: str, create_if_missing: bool = True) -> _FakeApp: return mod.created_apps.setdefault(name, _FakeApp(name))

        class _SandboxAPI:
            @staticmethod
            def create(*cmd: str, **kwargs: Any) -> _FakeSandboxHandle:
                with mod._lock:
                    mod.in_flight += 1; mod.peak_in_flight = max(mod.peak_in_flight, mod.in_flight)
                try:
                    if mod._start_delay > 0: time.sleep(mod._start_delay)
                    with mod._lock:
                        mod._counter += 1; oid = f"sb-{mod._counter}"
                        sb = _FakeSandboxHandle(oid, cmd, kwargs, on_exec=mod._on_exec)
                        mod.sandboxes[oid] = sb; return sb
                finally:
                    with mod._lock: mod.in_flight -= 1

            @staticmethod
            def list(app_id: str | None = None, tags: dict[str, str] | None = None) -> list[_FakeSandboxHandle]:
                want = tags or {}
                with mod._lock: sbs = list(mod.sandboxes.values())
                return [sb for sb in sbs if all(sb.get_tags().get(k) == v for k, v in want.items())]

            @staticmethod
            def from_id(oid: str) -> _FakeSandboxHandle: return mod.sandboxes[oid]

        self.App, self.Sandbox = _AppAPI, _SandboxAPI

    def asgi_app(self): return lambda fn: fn
    def concurrent(self, max_inputs: int = 100): return lambda fn: fn


@pytest.mark.asyncio
async def test_local_sandbox_lifecycle_env_and_net_guards(tmp_path: Path):
    sb = make_sandbox("local")
    assert isinstance(sb, LocalSandbox) and isinstance(sb, Sandbox)

    check_agent_env({"SWARMORY_TOKEN": "a.1.s", "SWARMORY_PROXY_TOKEN": "a.1.p", "PATH": "/usr/bin"})
    for bad_env, extra in [({"ANTHROPIC_API_KEY": "sk-bad"}, ()), ({"MODAL_TOKEN_ID": "ak-1"}, ()), ({"CUSTOM_API_KEY": "k"}, ()), ({"STRIPE_SECRET": "whsec"}, ("STRIPE_SECRET",))]:
        with pytest.raises(ValueError, match="forbidden"): check_agent_env(bad_env, extra_forbidden=extra)

    assert validate_net("none") == "none" and validate_net(["127.0.0.1", "proxy.test", "127.0.0.1"]) == ["127.0.0.1", "proxy.test"]
    for bad_net in ([], ["*.evil.com"], ["bad/path"], ["has space"], "all"):
        with pytest.raises(ValueError, match="net policy"): validate_net(bad_net)

    with pytest.raises(ValueError, match="forbidden"):
        await sb.start({"cmd": [sys.executable, "-c", "pass"], "cwd": str(tmp_path), "env": {"ANTHROPIC_API_KEY": "sk-bad"}})

    sid = await sb.start({"cmd": [sys.executable, "-c", "import time; time.sleep(30)"], "cwd": str(tmp_path), "env": {"SWARMORY_TOKEN": "agent.1.abc"}, "net": ["127.0.0.1"], "tags": {"run": "r1", "role": "agent", "agent": "alice"}, "log_path": str(tmp_path / "alice.log")})
    live = await sb.list_live({"run": "r1", "agent": "alice"})
    assert len(live) == 1 and live[0]["id"] == sid
    await sb.stop(sid)
    assert await sb.list_live({"run": "r1"}) == []


@pytest.mark.asyncio
async def test_local_sandbox_candidate_grade_tree_and_verify_tree_cmd(tmp_path: Path):
    sb = LocalSandbox()
    code, payload = await sb.run_candidate({"cwd": str(tmp_path), "net": "none", "cmd": [sys.executable, "-c", "import json; print(json.dumps({'ok': True}))"]}, lambda _in, out: json.loads(out.readline().decode()), timeout=5.0)
    assert code == 0 and payload == {"ok": True}

    seed = tmp_path / "seed"; seed.mkdir()
    (seed / "sol.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git_ext = GitExtension(seed_path=seed)
    seed_sha = git_ext.init_store(tmp_path / "run", teams=[{"name": "default", "branch": "main"}])
    seed_tree, runner_py = f"{seed_sha}^{{tree}}", Path(__file__).resolve().parents[1] / "swarmory" / "runner.py"
    target = {"id": "t1", "runner": "python-call", "metric": "fraction", "seconds": 10}
    cases = [{"call": "sol:add", "args": [2, 3], "want": 5}, {"call": "sol:add", "args": [10, -4], "want": 6}]
    assert grade_tree(sb, git_ext.store_path, seed_tree, runner_py, target, cases, 32, 65536, tmp_path, seed_tree)["score"] == 1.0

    entries = {p: (m, s, sz) for m, s, sz, p in ls_tree_entries(git_ext.store_path, seed_tree)}
    bad_blob = run_git(git_ext.store_path, "hash-object", "-w", "--stdin", input=b"def add(a, b):\n    return 0\n", text=False).decode().strip()
    entries["sol.py"] = ("100644", bad_blob, 26)
    bad_tree = build_tree(git_ext.store_path, entries)
    assert grade_tree(sb, git_ext.store_path, bad_tree, runner_py, target, cases, 26, 65536, tmp_path, seed_tree)["score"] == 0.0

    assert verify_tree_cmd(sb, git_ext.store_path, seed_tree, [sys.executable, "-c", "import sol; assert sol.add(1,2)==3"])[0] is True
    ok_err, out_err = verify_tree_cmd(sb, git_ext.store_path, bad_tree, [sys.executable, "-c", "import sys; sys.stderr.write('boom_err\\n'); sys.exit(1)"])
    assert ok_err is False and "boom_err" in out_err


def test_preflight_valid_configs():
    assert preflight({"agents": [{"name": "a1", "harness": "claude-code", "model": "claude-haiku-4-5"}]}, env={"ANTHROPIC_API_KEY": "sk-ok"})["agent_count"] == 1
    assert preflight({"agents": [{"name": "v1", "harness": "codex", "model": "vllm/Qwen/Qwen3-Coder-30B", "provider": "vllm"}]}, env={}, upstream_proxy="http://127.0.0.1:8000")["ok"] is True
    assert preflight({"agents": [{"name": "g1", "harness": "agy", "model": "gemini-2.5-pro"}]}, env={"GOOGLE_API_KEY": "goog-key"})["ok"] is True
    assert preflight({"agents": [{"name": "o1", "harness": "codex", "model": "gpt-5.4"}]}, env={"CODEX_AUTH_JSON": '{"tokens":{"access_token":"x"}}'}, subscription=True)["ok"] is True
    ten = [{"name": f"c{i}", "harness": "claude-code", "model": "claude-sonnet-4-5"} for i in range(10)]
    assert preflight({"agents": ten}, env={"CLAUDE_CODE_OAUTH_TOKEN": "oauth-ok"}, subscription=True, max_containers_proxy=1)["oauth_agents"] == 10


@pytest.mark.parametrize(
    ("design", "kwargs", "match"),
    [
        ({"agents": [{"name": "a1", "harness": "claude-code", "model": "claude-sonnet-4-5"}]}, {"env": {}}, "ANTHROPIC_API_KEY"),
        ({"agents": [{"name": "a1", "harness": "claude-code", "model": "gpt-5.4"}]}, {"env": {"OPENAI_API_KEY": "sk"}}, "does not support provider"),
        ({"agents": [{"name": "o1", "harness": "codex", "model": "gpt-5.4"}]}, {"env": {"CODEX_AUTH_JSON": "not-json"}, "subscription": True}, "not valid JSON"),
        ({"agents": [{"name": f"c{i}", "harness": "claude-code", "model": "claude-sonnet-4-5"} for i in range(11)]}, {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "ok"}, "subscription": True, "max_containers_proxy": 1}, "at most 10 agents"),
        ({"agents": [{"name": "c0", "harness": "claude-code", "model": "claude-sonnet-4-5"}]}, {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "ok"}, "subscription": True, "max_containers_proxy": 4}, "max_containers=1"),
        ({"agents": [{"name": "m1", "harness": "mock"}]}, {"agent_env": {"OPENAI_API_KEY": "sk-leak"}}, "forbidden"),
        ({"agents": [{"name": "../evil", "harness": "mock"}]}, {}, "invalid agent name"),
    ],
)
def test_preflight_failures(design: dict[str, Any], kwargs: dict[str, Any], match: str):
    with pytest.raises(PreflightError, match=match): preflight(design, **kwargs)


@pytest.mark.asyncio
async def test_modal_topology_disjoint_env_and_asgi_entrypoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    split = split_disjoint_env(
        {"ANTHROPIC_API_KEY": "sk-ant", "CLAUDE_CODE_OAUTH_TOKEN": "oauth", "EXA_TOKEN": "exa", "SWARMORY_SECRET": "master", "MODAL_TOKEN_ID": "ak-1", "SWARMORY_PROXY_AUTH": "px"},
        extra_proxy_keys=["EXA_TOKEN", "SWARMORY_SECRET"],
    )
    assert set(split["proxy"]) == {"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "EXA_TOKEN", "SWARMORY_PROXY_AUTH"}
    assert set(split["server"]) == {"SWARMORY_SECRET", "MODAL_TOKEN_ID", "SWARMORY_PROXY_AUTH"}

    fake_modal = _FakeModalModule()
    built = create_modal_app(app_name="swarmory-topo", proxy_secret="sec-proxy", server_secret="sec-server", subscription=False, modal_mod=fake_modal)
    assert len(built["app"].functions) == 2
    assert built["proxy"]["kwargs"]["volumes"] == {} and [s.name for s in built["proxy"]["kwargs"]["secrets"]] == ["sec-proxy"] and "max_containers" not in built["proxy"]["kwargs"]
    assert built["server"]["kwargs"]["max_containers"] == 1 and list(built["server"]["kwargs"]["volumes"]) == ["/data"] and [s.name for s in built["server"]["kwargs"]["secrets"]] == ["sec-server"]
    assert create_modal_app(app_name="swarmory-oauth", subscription=True, modal_mod=fake_modal)["proxy"]["kwargs"]["max_containers"] == 1

    work_dir, backup_dir, run_id = tmp_path / "work", tmp_path / "vol", "modal-boot"
    (backup_dir / "runs" / run_id).mkdir(parents=True)
    (backup_dir / "runs" / run_id / "design.toml").write_text('kit = "default"\n[[extension]]\nuse = "git"\nenabled = false\n[[agent]]\nname = "alice"\n', encoding="utf-8")
    for k, v in {"SWARMORY_RUN_ID": run_id, "SWARMORY_SERVER_URL": "http://127.0.0.1:8080", "SWARMORY_PROXY_AUTH": SECRETS["proxy"], "SWARMORY_SECRET": SECRETS["secret"], "SWARMORY_OP_TOKEN": SECRETS["op"], "SWARMORY_VIEW_TOKEN": SECRETS["view"], "SWARMORY_WORK_DIR": str(work_dir), "SWARMORY_BACKUP_DIR": str(backup_dir)}.items():
        monkeypatch.setenv(k, v)

    proxy_app = built["proxy"]["fn"]()
    assert isinstance(proxy_app, Starlette)
    async with proxy_app.router.lifespan_context(proxy_app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=proxy_app), base_url="http://proxy") as pc:
            assert (await pc.get("/healthz")).json() == {"ok": True}

    server_app = built["server"]["fn"]()
    srt = server_app.state.server_runtime
    try:
        async with server_app.router.lifespan_context(server_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server_app), base_url="http://server") as sc:
                assert (await sc.get("/healthz")).json()["ok"] is True
                assert "alice" in (await sc.get("/status", headers={"Authorization": f"Bearer {SECRETS['view']}"})).json()["agents"]
                assert "alice" in (await sc.get("/guide", headers={"Authorization": f"Bearer {srt.rt.agent_token('alice')}"})).text
    finally:
        srt.rt.close()


@pytest.mark.asyncio
async def test_modal_ephemeral_agents_resources_and_setpriv_candidates(tmp_path: Path):
    def fake_exec(cmd: tuple[str, ...], kwargs: dict[str, Any]) -> _FakeExecHandle:
        if cmd[0] == "sh": return _FakeExecHandle([], rc=0)
        assert cmd[:5] == ("setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--no-new-privs")
        return _FakeExecHandle([b'{"answer":42}\n'], rc=0)

    fake_modal = _FakeModalModule(on_exec=fake_exec, start_delay=0.015)
    sb = ModalSandbox(app_name="swarmory-agents", max_concurrency=3, modal_mod=fake_modal)

    for bad_spec, match in [({"net": ["srv.modal.run"], "secrets": ["bad"]}, "Secrets"), ({"net": ["srv.modal.run"], "volumes": {"/data": "vol"}}, "Volume"), ({"net": ["srv.modal.run"], "env": {"EXA_TOKEN": "leak"}, "forbidden_env": ["EXA_TOKEN"]}, "forbidden")]:
        with pytest.raises(ValueError, match=match): await sb.start(bad_spec)

    gpu_kw = fake_modal.sandboxes[await sb.start({"net": ["srv.modal.run"], "tags": {"run": "r-res", "role": "agent", "agent": "g1", "gen": "1"}, "resources": {"cpu": 4.0, "memory": 8192, "gpu": "A10G"}})].kwargs
    assert (gpu_kw["cpu"], gpu_kw["memory"], gpu_kw["gpu"]) == (4.0, 8192, "A10G")
    nogpu_kw = fake_modal.sandboxes[await sb.start({"net": ["srv.modal.run"], "tags": {"run": "r-res", "role": "agent", "agent": "g2", "gen": "1"}, "resources": {"cpu": 2.0, "memory": 2048, "gpu": None}})].kwargs
    assert (nogpu_kw["cpu"], nogpu_kw["memory"]) == (2.0, 2048) and "gpu" not in nogpu_kw

    specs = [{"net": ["srv.modal.run", "prx.modal.run"], "env": {"SWARMORY_AGENT": f"a{i}"}, "tags": {"run": "r-batch", "role": "agent", "agent": f"a{i}", "gen": "1"}} for i in range(6)]
    ids = await sb.start_many(specs, concurrency=3)
    assert len(ids) == 6 and fake_modal.peak_in_flight <= 3 and await sb.start(specs[0]) == ids[0]
    assert all(fake_modal.sandboxes[oid].kwargs["secrets"] == [] and "volumes" not in fake_modal.sandboxes[oid].kwargs and fake_modal.sandboxes[oid].kwargs["outbound_domain_allowlist"] == ["srv.modal.run", "prx.modal.run"] for oid in ids)

    work = tmp_path / "cand"; work.mkdir(); (work / "sol.py").write_text("x = 42\n", encoding="utf-8")
    code, res = await sb.run_candidate({"cwd": str(work), "net": "none", "cmd": ["python3", "-I", "/judge/runner.py"]}, lambda _in, out: json.loads(out.readline().decode()), timeout=10.0)
    cand_sb = next(h for h in fake_modal.sandboxes.values() if h.cmd[0] == "sleep")
    assert code == 0 and res == {"answer": 42} and cand_sb.kwargs["block_network"] is True and cand_sb.kwargs["secrets"] == [] and cand_sb.terminated is True

    assert await sb.stop_all_for_run("r-batch", concurrency=3) == 6 and await sb.list_live({"run": "r-batch"}) == []
    vol = _FakeVolume("v-exp", {"runs/run-1/events.sqlite": b"SQLITE"})
    fake_modal.Volume = type("V", (), {"from_name": staticmethod(lambda *a, **k: vol)})
    assert export_run("run-1", tmp_path / "exp", volume_name="v-exp", modal_mod=fake_modal)["files"] == 1 and (tmp_path / "exp" / "events.sqlite").read_bytes() == b"SQLITE"
    with pytest.raises(ValueError): export_run("../escape", tmp_path / "exp", modal_mod=fake_modal)


@pytest.mark.asyncio
async def test_async_launcher_waves_liveness_ops_and_local_run(tmp_path: Path):
    fake_modal = _FakeModalModule(start_delay=0.01)
    modal_sb = ModalSandbox(app_name="swarmory-launch", max_concurrency=3, modal_mod=fake_modal)
    rt = Runtime(tmp_path / "modal-run", {"run_id": "run-ops", "teams": [{"name": "default", "branch": "main"}], "agents": [{"name": f"a{i}", "team": "default", "harness": "mock"} for i in range(4)], "budget": {"usd": 5.0}}, SECRETS)
    launcher = AsyncLauncher(rt, modal_sb, server_url="https://srv.modal.run", proxy_url="https://prx.modal.run", wave_size=2, wave_concurrency=2, heartbeat_timeout=10.0)
    try:
        assert len(await launcher.start_waves()) == 4 and fake_modal.peak_in_flight <= 2
        crash_sid, clean_sid = launcher.sandbox_ids["a0"], launcher.sandbox_ids["a1"]
        fake_modal.sandboxes[crash_sid].exit_code, fake_modal.sandboxes[clean_sid].exit_code = 137, 0
        rt.heartbeats["a2"], rt.heartbeats["a3"] = time.time() - 30.0, time.time()
        live = await launcher.check_liveness()
        assert "a0" in live["restarted"] and launcher.sandbox_ids["a0"] != crash_sid and "a0" not in launcher.exited_clean
        assert "a1" in launcher.exited_clean and "a1" not in launcher.sandbox_ids and "a2" in live["stale"] and "a3" not in launcher.stale_agents

        await launcher.apply_op({"action": "add", "key": "k-add", "agent": {"name": "a4", "team": "default", "harness": "mock"}})
        assert "a4" in launcher.sandbox_ids
        old_a2 = launcher.sandbox_ids["a2"]
        await launcher.apply_op({"action": "restart", "key": "k-rst", "agent": "a2", "fresh_session": True})
        new_a2 = launcher.sandbox_ids["a2"]
        assert new_a2 != old_a2 and fake_modal.sandboxes[old_a2].terminated is True and fake_modal.sandboxes[new_a2].kwargs["env"]["SWARMORY_FRESH_SESSION"] == "1" and fake_modal.sandboxes[new_a2].get_tags()["gen"] == "2"

        old_a4 = launcher.sandbox_ids["a4"]
        await launcher.apply_op({"action": "remove", "key": "k-rm", "agent": "a4"})
        assert "a4" not in launcher.sandbox_ids and fake_modal.sandboxes[old_a4].terminated is True
        await launcher.apply_op({"action": "stop", "key": "k-stop", "reason": "done"})
        assert rt.ended is True and await modal_sb.list_live({"run": "run-ops"}) == []
    finally:
        await launcher.stop_all(); rt.close()

    local_sb = LocalSandbox()
    rt_l = Runtime(tmp_path / "local-run", {"run_id": "run-local", "teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "fast", "team": "default", "cmd": [sys.executable, "-c", "import time; time.sleep(0.03)"]}]}, SECRETS)
    launcher_l = AsyncLauncher(rt_l, local_sb, server_url="http://127.0.0.1:8080", proxy_url="http://127.0.0.1:8081", reconcile_interval=0.03)
    try:
        summary = await launcher_l.run(timeout_seconds=3.0)
        assert summary["ended"] is True and "fast" in summary["exited_clean"] and await local_sb.list_live({"run": "run-local"}) == []
    finally:
        await launcher_l.stop_all(); rt_l.close()


@pytest.mark.asyncio
async def test_async_launcher_live_compute_resize_restarts_with_updated_resources(tmp_path: Path):
    fake_modal = _FakeModalModule()
    sb = ModalSandbox(app_name="swarmory-resize", modal_mod=fake_modal)
    rt = Runtime(
        tmp_path / "resize-run",
        {"run_id": "run-resize", "teams": [{"name": "default", "branch": "main"}], "agents": [{"name": "gpu-1", "team": "default", "harness": "mock", "resources": {"cpu": 2.0, "memory": 2048, "gpu": "T4"}}], "proxy_service": [{"name": "docs", "upstream": "https://docs.test", "secret_env": "DOCS_KEY"}]},
        SECRETS, extensions=[ComputeExtension(max_cpu=16.0, max_memory=32768, allow_gpu=True)],
    )
    launcher = AsyncLauncher(rt, sb, server_url="https://srv.modal.run", proxy_url="https://prx.modal.run")
    app = create_server_app(rt, op_callback=launcher.reconcile_op)
    try:
        async with app.router.lifespan_context(app):
            await launcher.start_waves()
            sid0 = launcher.sandbox_ids["gpu-1"]
            assert (fake_modal.sandboxes[sid0].kwargs["cpu"], fake_modal.sandboxes[sid0].kwargs["memory"], fake_modal.sandboxes[sid0].kwargs["gpu"]) == (2.0, 2048, "T4")
            assert launcher.build_agent_spec(rt.agents["gpu-1"])["forbidden_env"] == ["DOCS_KEY"]

            rt.act("gpu-1", json.dumps({"action": "compute.resize", "key": "rs-1", "body": {"cpu": 4.0, "memory": 8192, "gpu": "A10G"}}).encode())
            for _ in range(50):
                if launcher.sandbox_ids.get("gpu-1") != sid0: break
                await asyncio.sleep(0.01)
            sid1 = launcher.sandbox_ids["gpu-1"]
            assert sid1 != sid0 and fake_modal.sandboxes[sid0].terminated is True
            assert (fake_modal.sandboxes[sid1].kwargs["cpu"], fake_modal.sandboxes[sid1].kwargs["memory"], fake_modal.sandboxes[sid1].kwargs["gpu"]) == (4.0, 8192, "A10G")

            rt.act("gpu-1", json.dumps({"action": "compute.resize", "key": "rs-2", "body": {"gpu": "none"}}).encode())
            for _ in range(50):
                if launcher.sandbox_ids.get("gpu-1") != sid1: break
                await asyncio.sleep(0.01)
            sid2 = launcher.sandbox_ids["gpu-1"]
            assert sid2 != sid1 and fake_modal.sandboxes[sid1].terminated is True
            assert (fake_modal.sandboxes[sid2].kwargs["cpu"], fake_modal.sandboxes[sid2].kwargs["memory"]) == (4.0, 8192) and "gpu" not in fake_modal.sandboxes[sid2].kwargs
    finally:
        await launcher.stop_all(); rt.close()


def test_sandbox_local_warnings_and_env_forwarding(tmp_path: Path):
    sb_cfg = {"image": "ubuntu:24.04", "env": {"DATA_DIR": "/opt/data"}, "cpu": [1.0, 4.0]}
    pf = preflight({"agents": [{"name": "a1", "harness": "mock"}], "sandbox": sb_cfg}, env={}, sandbox_kind="local")
    assert pf["ok"] is True and pf["warnings"] and "image" in pf["warnings"][0]
    rt = Runtime(tmp_path / "sb-env", {"run_id": "r-sb", "teams": [{"name": "default"}], "agents": [{"name": "a1", "harness": "mock"}], "sandbox": sb_cfg}, SECRETS)
    try:
        spec = AsyncLauncher(rt, LocalSandbox(), server_url="http://127.0.0.1:8080").build_agent_spec(rt.agents["a1"])
        assert spec["env"]["DATA_DIR"] == "/opt/data"
    finally:
        rt.close()


def test_modal_server_image_honors_sandbox_pip_and_harbor_override():
    from swarmory.sandboxes.modal import server_image

    fake = _FakeModalModule()
    default_pips = ",".join(s for s in server_image(modal_mod=fake).steps if s.startswith("pip:"))
    assert "harbor[modal]" not in default_pips and "starlette>=0.40" in default_pips

    jobs_pips = ",".join(s for s in server_image(modal_mod=fake, include_harbor=True).steps if s.startswith("pip:"))
    assert "harbor[modal]==0.27.0" in jobs_pips and "starlette>=0.40" in jobs_pips

    sb = {"pip": ["harbor[modal]==0.23.0", "modal==1.6.1", "dockerfile-parse==2.0.1", "Pillow==12.3.0"]}
    built = create_modal_app(sandbox=sb, include_harbor=True, modal_mod=fake)
    srv_img = built["server"]["kwargs"]["image"]
    srv_pips = ",".join(s for s in srv_img.steps if s.startswith("pip:"))
    assert "harbor[modal]==0.23.0" in srv_pips and "harbor[modal]==0.27.0" not in srv_pips
    assert "modal==1.6.1" in srv_pips and "modal>=1.0" not in srv_pips
    assert "starlette>=0.40" in srv_pips and "dockerfile-parse==2.0.1" in srv_pips and "Pillow==12.3.0" in srv_pips


def test_modal_agent_image_resolution_local_large_stderr_and_codex_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarmory.launcher import resolve_codex_auth
    from swarmory.sandboxes.modal import _resolve_sandbox_image

    fake = _FakeModalModule()
    # Registry SWARMORY_AGENT_IMAGE must still install agent CLIs and bake swarmory
    reg_img = _resolve_sandbox_image(fake, env_img="ubuntu:24.04", sandbox={})
    assert reg_img.steps[0] == "from_registry:ubuntu:24.04:3.12"
    assert any(s.startswith("apt:") and "git" in s for s in reg_img.steps)
    assert "dir:/opt/swarmory/swarmory" in reg_img.steps

    # Prebuilt im-* without layers stays fast; with layers skips CLI install but applies layers + bakes swarmory
    fast_img = _resolve_sandbox_image(fake, env_img="im-prebuilt123", sandbox={})
    assert fast_img.steps == ["from_id:im-prebuilt123"]
    layered_img = _resolve_sandbox_image(fake, env_img="im-prebuilt123", sandbox={"pip": ["scipy"]})
    assert layered_img.steps[0] == "from_id:im-prebuilt123" and "pip:scipy" in layered_img.steps
    assert "dir:/opt/swarmory/swarmory" in layered_img.steps and not any("nodejs" in s for s in layered_img.steps)

    # LocalSandbox.run must not deadlock when stderr exceeds pipe buffer (>128KB) and merge_stderr is False
    code, payload = LocalSandbox().run(
        {"cwd": str(tmp_path), "net": "none", "cmd": [sys.executable, "-c", "import json, sys; sys.stderr.write('E' * 200000); sys.stderr.flush(); print(json.dumps({'ok': True}))"]},
        lambda _in, out: json.loads(out.readline().decode()),
        timeout=5.0,
    )
    assert code == 0 and payload == {"ok": True}

    # resolve_codex_auth supports file path in CODEX_AUTH_JSON, CODEX_HOME, and explicit HOME
    auth_file = tmp_path / "custom_auth.json"
    auth_file.write_text('{"tokens":{"access_token":"tok"}}', encoding="utf-8")
    assert resolve_codex_auth({"CODEX_AUTH_JSON": str(auth_file)}, allow_default_home=False)[1] is None
    codex_dir = tmp_path / "home" / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "auth.json").write_text('{"tokens":{"access_token":"tok2"}}', encoding="utf-8")
    assert resolve_codex_auth({"HOME": str(tmp_path / "home")}, allow_default_home=False)[1] is None
    assert resolve_codex_auth({"CODEX_HOME": str(codex_dir)}, allow_default_home=False)[1] is None

    # Local AsyncLauncher always points SWARMORY_GUIDE to the server /guide endpoint
    rt = Runtime(tmp_path / "guide-fb", {"run_id": "r-g", "teams": [{"name": "default"}], "agents": [{"name": "a1", "harness": "mock"}]}, SECRETS)
    try:
        spec = AsyncLauncher(rt, LocalSandbox(), server_url="http://127.0.0.1:8080").build_agent_spec(rt.agents["a1"])
        assert spec["env"]["SWARMORY_GUIDE"] == "http://127.0.0.1:8080/guide"
        assert "SWARMORY_AGENT_TOKEN" not in spec["env"] and spec["env"]["SWARMORY_TOKEN"] == rt.agent_token("a1")
    finally:
        rt.close()
