"""Tests for ComputeExtension direct hardware pass-through, AsyncLauncher wiring, and ServerRuntime.apply_op."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
from typing import Any

import httpx
import pytest

from swarmory.core import Refusal, Runtime
from swarmory.extensions.compute import ComputeExtension
from swarmory.launcher import AsyncLauncher
from swarmory.server import ServerRuntime, create_app


def _make_secrets() -> dict[str, str]:
    return {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(16),
        "view": secrets.token_hex(16),
        "gateway": secrets.token_hex(16),
    }


def _act_bytes(action: str, key: str, body: dict[str, Any]) -> bytes:
    return json.dumps({"action": action, "key": key, "body": body}).encode("utf-8")


class _FakeSandbox:
    """Minimal async Sandbox fake recording start(spec) and stop(sid) calls."""

    def __init__(self, kind: str = "modal") -> None:
        self.kind = kind
        self.sealed = kind == "modal"
        self.started: list[tuple[str, dict[str, Any]]] = []
        self.stopped: list[str] = []
        self.live: dict[str, dict[str, str]] = {}
        self.start_event = asyncio.Event()
        self._counter = 0

    async def start(self, spec: dict[str, Any]) -> str:
        self._counter += 1
        sid = f"sb-{self._counter}"
        self.started.append((sid, spec))
        self.live[sid] = dict(spec.get("tags") or {})
        self.start_event.set()
        return sid

    async def stop(self, sandbox_id: str) -> None:
        self.stopped.append(sandbox_id)
        self.live.pop(sandbox_id, None)

    async def list_live(self, tags: dict[str, str] | None = None) -> list[dict[str, Any]]:
        want = {str(k): str(v) for k, v in (tags or {}).items()}
        return [
            {"id": sid, "tags": dict(stags)}
            for sid, stags in self.live.items()
            if all(stags.get(k) == v for k, v in want.items())
        ]


def test_compute_init_validation():
    for bad in (
        {"max_cpu": 0},
        {"max_cpu": -2.0},
        {"max_cpu": True},
        {"max_cpu": float("nan")},
        {"max_memory": 0},
        {"max_memory": -512},
        {"max_memory": True},
        {"max_memory": 1024.5},
        {"max_resizes_per_seat": -1},
        {"max_resizes_per_seat": False},
        {"allowed_gpus": "T4"},
        {"allowed_gpus": [""]},
        {"allowed_gpus": [123]},
    ):
        with pytest.raises(ValueError):
            ComputeExtension(**bad)

    ext = ComputeExtension(allowed_gpus=["t4", "A10G"])
    assert ext.allowed_gpus == frozenset({"T4", "A10G"})
    assert ComputeExtension(allowed_gpus=[]).allowed_gpus == frozenset()
    assert ComputeExtension(allowed_gpus=None).allowed_gpus is None


def test_compute_resize_direct_passthrough_and_gpu_clear(tmp_path: Path):
    ext = ComputeExtension(max_cpu=16.0, max_memory=32768, allow_gpu=True)
    cfg = {
        "run_id": "compute-basic",
        "groups": [{"name": "all"}],
        "seats": [{"name": "a1", "group": "all", "harness": "mock", "resources": {"cpu": 2.0, "gpu": "T4"}}],
    }
    rt = Runtime(tmp_path / "run", cfg, _make_secrets(), extensions=[ext])
    try:
        # Partial update: cpu + memory preserves initial GPU when merged
        rt.act("a1", _act_bytes("compute.resize", "r1", {"cpu": 4.0, "memory": 8192, "reason": "compile faster"}))
        assert ext.resources_for("a1") == {"cpu": 4.0, "memory": 8192}

        # Upgrade GPU directly (no tiers)
        rt.act("a1", _act_bytes("compute.resize", "r2", {"gpu": "H100:2"}))
        assert ext.resources_for("a1") == {"cpu": 4.0, "memory": 8192, "gpu": "H100:2"}

        # Clear GPU explicitly via "none"
        rt.act("a1", _act_bytes("compute.resize", "r3", {"gpu": "NONE", "reason": "done training"}))
        assert ext.resources_for("a1") == {"cpu": 4.0, "memory": 8192, "gpu": None}

        snap = ext.snapshot({}, rt.view())
        assert snap["max_cpu"] == 16.0
        assert snap["max_memory"] == 32768
        assert snap["allow_gpu"] is True
        assert snap["allowed_gpus"] is None
        seat_snap = snap["seats"]["a1"]
        assert seat_snap["resources"] == {"cpu": 4.0, "memory": 8192}
        assert "gpu" not in seat_snap["resources"]
        assert seat_snap["resizes"] == 3
        assert len(seat_snap["history"]) == 3
        assert seat_snap["history"][0]["reason"] == "compile faster"
        assert seat_snap["history"][1]["gpu"] == "H100:2"
        assert seat_snap["history"][2]["gpu"] is None
    finally:
        rt.close()


def test_compute_resize_refusals(tmp_path: Path):
    # 1. Ceiling, invalid GPU, allowed_gpus, empty request, and max_resizes_per_seat
    ext = ComputeExtension(max_cpu=4.0, max_memory=4096, allow_gpu=True, allowed_gpus=["T4", "L4"], max_resizes_per_seat=2)
    cfg = {
        "run_id": "compute-refusals",
        "groups": [{"name": "all"}],
        "seats": [{"name": "a1", "group": "all", "harness": "mock"}],
    }
    rt = Runtime(tmp_path / "run1", cfg, _make_secrets(), extensions=[ext])
    try:
        # Empty request (no cpu/memory/gpu)
        with pytest.raises(Refusal) as exc_empty:
            rt.act("a1", _act_bytes("compute.resize", "k-empty", {"reason": "nothing"}))
        assert exc_empty.value.kind == "bad_schema" and exc_empty.value.status == 400

        # Exceeds max_cpu
        with pytest.raises(Refusal) as exc_cpu:
            rt.act("a1", _act_bytes("compute.resize", "k-cpu", {"cpu": 8.0}))
        assert exc_cpu.value.kind == "limit_exceeded" and exc_cpu.value.status == 403

        # Exceeds max_memory
        with pytest.raises(Refusal) as exc_mem:
            rt.act("a1", _act_bytes("compute.resize", "k-mem", {"memory": 8192}))
        assert exc_mem.value.kind == "limit_exceeded" and exc_mem.value.status == 403

        # GPU not in allowed_gpus
        with pytest.raises(Refusal) as exc_gpu:
            rt.act("a1", _act_bytes("compute.resize", "k-gpu-bad", {"gpu": "H100"}))
        assert exc_gpu.value.kind == "gpu_not_allowed" and exc_gpu.value.status == 403

        # Invalid GPU string syntax
        with pytest.raises(Refusal) as exc_gpu_syntax:
            rt.act("a1", _act_bytes("compute.resize", "k-gpu-syn", {"gpu": "bad gpu!"}))
        assert exc_gpu_syntax.value.kind == "bad_schema" and exc_gpu_syntax.value.status == 400

        # Case-insensitive match on allowed_gpus succeeds (resize #1)
        rt.act("a1", _act_bytes("compute.resize", "k-ok-1", {"gpu": "t4"}))
        assert ext.resources_for("a1") == {"gpu": "t4"}

        # Resize #2 succeeds
        rt.act("a1", _act_bytes("compute.resize", "k-ok-2", {"cpu": 4.0, "memory": 4096}))

        # Resize #3 exceeds max_resizes_per_seat=2
        with pytest.raises(Refusal) as exc_rate:
            rt.act("a1", _act_bytes("compute.resize", "k-rate", {"cpu": 2.0}))
        assert exc_rate.value.kind == "too_many_resizes" and exc_rate.value.status == 429
    finally:
        rt.close()

    # 2. allow_gpu=False blocks GPU requests but still permits gpu="none" clearing
    ext_no_gpu = ComputeExtension(allow_gpu=False)
    rt2 = Runtime(
        tmp_path / "run2",
        {"run_id": "no-gpu", "groups": [{"name": "all"}], "seats": [{"name": "a1", "group": "all", "resources": {"gpu": "T4"}}]},
        _make_secrets(),
        extensions=[ext_no_gpu],
    )
    try:
        with pytest.raises(Refusal) as exc_dis:
            rt2.act("a1", _act_bytes("compute.resize", "k-dis", {"gpu": "T4"}))
        assert exc_dis.value.kind == "gpu_disabled" and exc_dis.value.status == 403

        # Clearing GPU is still allowed
        rt2.act("a1", _act_bytes("compute.resize", "k-clr", {"gpu": "none"}))
        assert ext_no_gpu.resources_for("a1") == {"gpu": None}
    finally:
        rt2.close()

    # 3. Empty allowed_gpus=[] rejects any GPU string
    ext_empty_allow = ComputeExtension(allow_gpu=True, allowed_gpus=[])
    rt3 = Runtime(
        tmp_path / "run3",
        {"run_id": "empty-allow", "groups": [{"name": "all"}], "seats": [{"name": "a1", "group": "all"}]},
        _make_secrets(),
        extensions=[ext_empty_allow],
    )
    try:
        with pytest.raises(Refusal) as exc_empty_gpu:
            rt3.act("a1", _act_bytes("compute.resize", "k-ea", {"gpu": "T4"}))
        assert exc_empty_gpu.value.kind == "gpu_not_allowed" and exc_empty_gpu.value.status == 403
    finally:
        rt3.close()


@pytest.mark.asyncio
async def test_compute_deterministic_replay_no_spurious_restarts(tmp_path: Path):
    sec = _make_secrets()
    cfg = {
        "run_id": "compute-replay",
        "groups": [{"name": "all"}],
        "seats": [{"name": "a1", "group": "all", "harness": "mock", "resources": {"cpu": 1.0, "gpu": "T4"}}],
    }
    ext1 = ComputeExtension(max_cpu=16.0, max_memory=32768)
    rt1 = Runtime(tmp_path / "run", cfg, sec, extensions=[ext1])
    try:
        rt1.act("a1", _act_bytes("compute.resize", "r1", {"cpu": 6.0, "memory": 12288, "reason": "step1"}))
        rt1.act("a1", _act_bytes("compute.resize", "r2", {"gpu": "none", "reason": "step2"}))
        snap1 = ext1.snapshot({}, rt1.view())
        res1 = ext1.resources_for("a1")
        seq_before = rt1.log.last_seq()
    finally:
        rt1.close()

    # Reopen on the same folder with a fresh ComputeExtension
    restarted_ops: list[Any] = []
    ext2 = ComputeExtension(max_cpu=16.0, max_memory=32768)
    rt2 = Runtime(tmp_path / "run", cfg, sec, extensions=[ext2])
    app = create_app(rt2, op_callback=lambda ev: restarted_ops.append(ev))
    try:
        assert ext2.resources_for("a1") == res1 == {"cpu": 6.0, "memory": 12288, "gpu": None}
        assert ext2.snapshot({}, rt2.view()) == snap1
        assert rt2.log.last_seq() == seq_before

        # Starting the server after replay must not re-trigger old restarts
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.05)
            assert restarted_ops == []
            assert rt2.log.last_seq() == seq_before
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_live_compute_resize_triggers_restart_with_updated_spec(tmp_path: Path):
    sec = _make_secrets()
    cfg = {
        "run_id": "compute-live",
        "groups": [{"name": "all"}],
        "seats": [
            {"name": "a1", "group": "all", "harness": "mock", "resources": {"cpu": 2.0, "gpu": "T4"}},
        ],
    }
    ext = ComputeExtension(max_cpu=16.0, max_memory=32768, allow_gpu=True)
    rt = Runtime(tmp_path / "run", cfg, sec, extensions=[ext])
    fake_sb = _FakeSandbox(kind="modal")
    launcher = AsyncLauncher(rt, fake_sb, server_url="http://127.0.0.1:8080")
    app = create_app(rt, op_callback=launcher.reconcile_op)
    try:
        await launcher.start_waves()
        assert len(fake_sb.started) == 1
        sid1, spec1 = fake_sb.started[0]
        assert spec1["resources"] == {"cpu": 2.0, "gpu": "T4"}
        assert spec1["tags"]["gen"] == "1"

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 1. Resize up via /act -> triggers op.restart -> sandbox restarted with new resources
                fake_sb.start_event.clear()
                h1 = {"Authorization": f"Bearer {rt.seat_token('a1')}"}
                r1 = await client.post(
                    "/act",
                    headers=h1,
                    json={"action": "compute.resize", "key": "live-1", "body": {"cpu": 8.0, "memory": 16384, "gpu": "A100"}},
                )
                assert r1.status_code == 200
                await asyncio.wait_for(fake_sb.start_event.wait(), timeout=2.0)

                assert sid1 in fake_sb.stopped
                assert len(fake_sb.started) == 2
                sid2, spec2 = fake_sb.started[1]
                assert spec2["resources"] == {"cpu": 8.0, "memory": 16384, "gpu": "A100"}
                assert spec2["tags"]["gen"] == "2"

                # 2. Clear GPU via /act (using refreshed session-2 token) -> GPU stripped from restarted spec
                fake_sb.start_event.clear()
                h2 = {"Authorization": f"Bearer {rt.seat_token('a1')}"}
                r2 = await client.post(
                    "/act",
                    headers=h2,
                    json={"action": "compute.resize", "key": "live-2", "body": {"gpu": "none"}},
                )
                assert r2.status_code == 200
                await asyncio.wait_for(fake_sb.start_event.wait(), timeout=2.0)

                assert sid2 in fake_sb.stopped
                assert len(fake_sb.started) == 3
                _sid3, spec3 = fake_sb.started[2]
                assert spec3["resources"] == {"cpu": 8.0, "memory": 16384}
                assert "gpu" not in spec3["resources"]
                assert spec3["tags"]["gen"] == "3"

                # Verify op.restart events are in the log
                restarts = [e for e in rt.log.iter_events() if e.kind == "op.restart"]
                assert len(restarts) == 2
                assert all(e.body["seat"] == "a1" for e in restarts)
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_server_runtime_apply_op_and_handle_op_parity(tmp_path: Path):
    sec = _make_secrets()
    cfg = {
        "run_id": "apply-op-test",
        "groups": [{"name": "all"}],
        "seats": [{"name": "a1", "group": "all", "harness": "mock"}],
    }
    ext = ComputeExtension()
    rt = Runtime(tmp_path / "run", cfg, sec, extensions=[ext])
    seen_ops: list[str] = []

    async def _cb(ev: Any) -> None:
        seen_ops.append(ev.kind)

    app = create_app(rt, op_callback=_cb)
    srt: ServerRuntime = app.state.server_runtime
    try:
        async with app.router.lifespan_context(app):
            # Direct ServerRuntime.apply_op
            ev = await srt.apply_op({"action": "restart", "seat": "a1", "key": "direct-rst"})
            assert ev.kind == "op.restart"
            assert seen_ops == ["op.restart"]

            # HTTP /op delegates to ServerRuntime.apply_op (including stop_extensions on stop)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.post(
                    "/op",
                    headers={"Authorization": f"Bearer {rt.op_token}"},
                    json={"action": "stop", "key": "http-stop", "why": "done"},
                )
                assert r.status_code == 200
                assert r.json()["kind"] == "op.stop"
                assert seen_ops == ["op.restart", "op.stop"]
                if srt._stop_tasks:
                    await asyncio.gather(*srt._stop_tasks)
                assert srt._stop_done is True
    finally:
        rt.close()


def test_build_seat_spec_merges_resources_and_forbidden_env(tmp_path: Path):
    ext = ComputeExtension()
    cfg = {
        "run_id": "spec-merge",
        "groups": [{"name": "all"}],
        "seats": [
            {"name": "a1", "group": "all", "harness": "mock", "resources": {"cpu": 2.0, "memory": 2048, "gpu": "T4"}},
            {"name": "a2", "group": "all", "harness": "mock"},
        ],
        "proxy_service": [
            {"name": "gh", "upstream": "https://api.github.com", "secret_env": "GITHUB_TOKEN"},
            {"name": "pub", "upstream": "https://public.example.com", "auth": "none"},
            {"name": "stripe", "upstream": "https://api.stripe.com", "secret_env": "STRIPE_SECRET"},
        ],
    }
    rt = Runtime(tmp_path / "run", cfg, _make_secrets(), extensions=[ext])
    try:
        modal_launcher = AsyncLauncher(rt, _FakeSandbox("modal"), server_url="http://127.0.0.1:8080")
        local_launcher = AsyncLauncher(rt, _FakeSandbox("local"), server_url="http://127.0.0.1:8080")

        # Initial spec merges seat["resources"] + forbidden_env
        sp1 = modal_launcher.build_seat_spec(rt.seats["a1"])
        assert sp1["resources"] == {"cpu": 2.0, "memory": 2048, "gpu": "T4"}
        assert sp1["forbidden_env"] == ["GITHUB_TOKEN", "STRIPE_SECRET"]

        # Seat without resources omits "resources" key
        sp2 = modal_launcher.build_seat_spec(rt.seats["a2"])
        assert "resources" not in sp2
        assert sp2["forbidden_env"] == ["GITHUB_TOKEN", "STRIPE_SECRET"]

        # After resize + GPU clear, build_seat_spec merges override and drops cleared GPU
        rt.act("a1", _act_bytes("compute.resize", "m1", {"cpu": 4.0, "gpu": "none"}))
        sp1_after = modal_launcher.build_seat_spec(rt.seats["a1"])
        assert sp1_after["resources"] == {"cpu": 4.0, "memory": 2048}
        assert "gpu" not in sp1_after["resources"]

        sp1_local = local_launcher.build_seat_spec(rt.seats["a1"])
        assert sp1_local["resources"] == {"cpu": 4.0, "memory": 2048}
        assert "forbidden_env" not in sp1_local

        # Verify extra_forbidden from proxy_service actually blocks matching env vars on both Modal and local paths
        rt.config["proxy_service"].append({"name": "leak", "upstream": "https://x.example.com", "secret_env": "SWARMORY_SEAT"})
        with pytest.raises(ValueError, match="forbidden credential/variable"):
            modal_launcher.build_seat_spec(rt.seats["a1"])
        with pytest.raises(ValueError, match="forbidden credential/variable"):
            local_launcher.build_seat_spec(rt.seats["a1"])
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_compute_sutva_isolation_under_embargo(tmp_path: Path):
    sec = _make_secrets()
    cfg = {
        "run_id": "compute-sutva",
        "embargo": True,
        "groups": [{"name": "red"}, {"name": "blue"}],
        "seats": [
            {"name": "r1", "group": "red", "harness": "mock", "resources": {"cpu": 2.0}},
            {"name": "b1", "group": "blue", "harness": "mock", "resources": {"cpu": 2.0}},
        ],
    }
    ext = ComputeExtension(max_cpu=16.0, max_memory=32768)
    rt = Runtime(tmp_path / "run", cfg, sec, extensions=[ext])
    app = create_app(rt)
    try:
        rt.act("r1", _act_bytes("compute.resize", "red-1", {"cpu": 8.0, "gpu": "L4"}))
        rt.act("b1", _act_bytes("compute.resize", "blue-1", {"cpu": 4.0, "memory": 4096}))

        # Direct snapshot SUTVA checks
        r_snap = ext.snapshot({}, rt.view(viewer_seat="r1"))
        assert r_snap["group"] == "red"
        assert set(r_snap["seats"]) == {"r1"}
        assert r_snap["seats"]["r1"]["resources"] == {"cpu": 8.0, "gpu": "L4"}
        assert "b1" not in json.dumps(r_snap)

        with pytest.raises(PermissionError):
            ext.snapshot({"group": "blue"}, rt.view(viewer_seat="r1"))

        # HTTP /view/compute SUTVA checks
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                h_red = {"Authorization": f"Bearer {rt.seat_token('r1')}"}
                h_blue = {"Authorization": f"Bearer {rt.seat_token('b1')}"}
                h_view = {"Authorization": f"Bearer {rt.view_token}"}

                rr = await client.get("/view/compute", headers=h_red)
                assert rr.status_code == 200
                assert set(rr.json()["seats"]) == {"r1"}
                assert "b1" not in rr.text

                rr_cross = await client.get("/view/compute?group=blue", headers=h_red)
                assert rr_cross.status_code == 403

                rb = await client.get("/view/compute", headers=h_blue)
                assert rb.status_code == 200
                assert set(rb.json()["seats"]) == {"b1"}
                assert "r1" not in rb.text

                rv = await client.get("/view/compute", headers=h_view)
                assert rv.status_code == 200
                rv_json = rv.json()
                assert set(rv_json["seats"]) == {"r1", "b1"}
                assert {"red", "blue"} <= set(rv_json["groups"])
                assert set(rv_json["groups"]["red"]["seats"]) == {"r1"}
                assert set(rv_json["groups"]["blue"]["seats"]) == {"b1"}
    finally:
        rt.close()
