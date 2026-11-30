"""Phase 3 integration tests for built-in pages/compute registry, /guide rendering, and live app routes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
from typing import Any

import httpx
import pytest

from swarmory.config import load_design
from swarmory.core import Runtime
from swarmory.extensions import BUILTIN_EXTENSIONS, ComputeExtension, PagesExtension, create_extension
from swarmory.guide import generate_guide
from swarmory.registry import load_extensions
from swarmory.server import create_app


def _make_secrets() -> dict[str, str]:
    return {
        "secret": secrets.token_hex(32),
        "op": secrets.token_hex(16),
        "view": secrets.token_hex(16),
        "gateway": secrets.token_hex(16),
    }


def _act_payload(action: str, key: str, body: dict[str, Any]) -> dict[str, Any]:
    return {"action": action, "key": key, "body": body}


def test_load_design_and_load_extensions_loads_builtin_pages_and_compute():
    design = load_design(
        {
            "seat": [{"name": "ada"}, {"name": "bram"}],
            "extension": [
                {"use": "pages", "max_pages": 8, "max_page_bytes": 65536},
                {"use": "compute", "max_cpu": 8.0, "max_memory": 16384, "allowed_gpus": ["T4"]},
            ],
        }
    )
    exts, hashes = load_extensions(design["extension"])
    by_name = {ext.name: ext for ext in exts}

    assert set(by_name) == {"pages", "compute"}
    assert isinstance(by_name["pages"], PagesExtension)
    assert by_name["pages"].max_pages == 8
    assert by_name["pages"].max_page_bytes == 65536
    assert isinstance(by_name["compute"], ComputeExtension)
    assert by_name["compute"].max_cpu == 8.0
    assert by_name["compute"].max_memory == 16384
    assert by_name["compute"].allowed_gpus == frozenset({"T4"})
    assert set(hashes) == {"pages", "compute"}
    assert "pages" in BUILTIN_EXTENSIONS and "compute" in BUILTIN_EXTENSIONS
    assert isinstance(create_extension("pages"), PagesExtension)
    assert isinstance(create_extension("compute"), ComputeExtension)


def test_generate_guide_includes_and_omits_pages_compute_and_scoped_proxy_services():
    design = load_design(
        {
            "seat": [
                {"name": "ada", "group": "all"},
                {"name": "bram", "group": "all"},
            ],
            "extension": [
                {"use": "channels"},
                {"use": "pages"},
                {"use": "compute"},
            ],
            "proxy_service": [
                {
                    "name": "github",
                    "upstream": "https://api.github.com",
                    "secret_env": "GITHUB_TOKEN",
                    "allow_methods": ["GET"],
                    "allow_paths": ["/repos/my-org/*"],
                },
                {
                    "name": "stripe",
                    "upstream": "https://api.stripe.com",
                    "secret_env": "STRIPE_SECRET",
                    "allow_methods": ["GET", "POST"],
                    "allow_paths": ["/v1/charges/*"],
                    "seats": ["ada"],
                },
            ],
        }
    )
    exts, _ = load_extensions(design["extension"])
    seats = design["seat"]

    ada_guide = generate_guide(seats[0], extensions=exts, design=design, seats=seats)
    bram_guide = generate_guide(seats[1], extensions=exts, design=design, seats=seats)

    for guide in (ada_guide, bram_guide):
        assert "`swarmory read pages`" in guide
        assert "`swarmory read compute`" in guide
        assert "## Review Pages" in guide
        assert 'swarmory act pages.publish --slug <slug> --title "<Title>" --format html|markdown (--body "..." | --path <repo-file>) [--summary "..."] [--pin]' in guide
        assert "## Hardware" in guide
        assert 'swarmory act compute.resize [--cpu <n>] [--memory <MiB>] [--gpu <spec|none>] [--reason "..."]' in guide
        assert "Push all git work before resizing" in guide
        assert "$SWARMORY_PROXY_URL/svc/<name>" in guide
        assert "## Proxied Services" in guide
        assert "Authorization: Bearer $SWARMORY_PROXY_TOKEN" in guide
        assert "$SWARMORY_PROXY_URL/svc/github" in guide
        assert "/repos/my-org/*" in guide
        assert "## Additional Actions" not in guide

    # Seat-scoped service appears only for allowed seat
    assert "$SWARMORY_PROXY_URL/svc/stripe" in ada_guide
    assert "/v1/charges/*" in ada_guide
    assert "stripe" not in bram_guide
    assert "/v1/charges/*" not in bram_guide

    # When not configured (or restricted to other seats), all three sections are omitted
    minimal_design = load_design(
        {
            "seat": [{"name": "ada"}, {"name": "bram"}],
            "extension": [{"use": "channels"}],
            "proxy_service": [
                {
                    "name": "ada_only",
                    "upstream": "https://private.example.com",
                    "auth": "none",
                    "seats": ["ada"],
                }
            ],
        }
    )
    minimal_exts, _ = load_extensions(minimal_design["extension"])
    bram_minimal = generate_guide(
        minimal_design["seat"][1],
        extensions=minimal_exts,
        design=minimal_design,
        seats=minimal_design["seat"],
    )
    assert "## Review Pages" not in bram_minimal
    assert "## Hardware" not in bram_minimal
    assert "## Proxied Services" not in bram_minimal
    assert "swarmory read pages" not in bram_minimal
    assert "swarmory read compute" not in bram_minimal
    assert "$SWARMORY_PROXY_URL/svc/" not in bram_minimal
    assert "ada_only" not in bram_minimal


@pytest.mark.asyncio
async def test_runtime_and_app_end_to_end_pages_compute_guide_and_summary(tmp_path: Path):
    design = load_design(
        {
            "seat": [
                {"name": "ada", "group": "all", "resources": {"cpu": 2.0, "memory": 4096}},
                {"name": "bram", "group": "all"},
            ],
            "extension": [
                {"use": "channels"},
                {"use": "pages"},
                {"use": "compute", "max_cpu": 8.0, "max_memory": 16384, "allowed_gpus": ["T4"]},
            ],
            "proxy_service": [
                {
                    "name": "github",
                    "upstream": "https://api.github.com",
                    "secret_env": "GITHUB_TOKEN",
                    "allow_methods": ["GET", "HEAD"],
                    "allow_paths": ["/repos/swarmory/*"],
                },
                {
                    "name": "secret_api",
                    "upstream": "https://internal.example.com",
                    "secret_env": "INTERNAL_KEY",
                    "seats": ["ada"],
                },
            ],
        }
    )
    exts, _ = load_extensions(design["extension"])
    restarts: list[str] = []
    restart_ev = asyncio.Event()

    def _on_op(ev: Any) -> None:
        if ev.kind == "op.restart":
            restarts.append(str(ev.body.get("seat")))
            restart_ev.set()

    rt = Runtime(tmp_path / "run", {**design, "run_id": "v4-int"}, _make_secrets(), extensions=exts)
    app = create_app(rt, op_callback=_on_op)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                h_ada = {"Authorization": f"Bearer {rt.seat_token('ada')}"}
                h_bram = {"Authorization": f"Bearer {rt.seat_token('bram')}"}
                h_view = {"Authorization": f"Bearer {rt.view_token}"}

                # 1. /guide renders built-in pages, compute, and seat-scoped proxy services
                r_guide_ada = await client.get("/guide", headers=h_ada)
                assert r_guide_ada.status_code == 200
                assert "## Review Pages" in r_guide_ada.text
                assert "## Hardware" in r_guide_ada.text
                assert "## Proxied Services" in r_guide_ada.text
                assert "$SWARMORY_PROXY_URL/svc/github" in r_guide_ada.text
                assert "$SWARMORY_PROXY_URL/svc/secret_api" in r_guide_ada.text

                r_guide_bram = await client.get("/guide", headers=h_bram)
                assert r_guide_bram.status_code == 200
                assert "$SWARMORY_PROXY_URL/svc/github" in r_guide_bram.text
                assert "secret_api" not in r_guide_bram.text

                # 2. /act publishes a review page and resizes hardware
                r_page = await client.post(
                    "/act",
                    headers=h_ada,
                    content=json.dumps(
                        _act_payload(
                            "pages.publish",
                            "pub-1",
                            {
                                "slug": "demo",
                                "title": "Demo Review",
                                "format": "html",
                                "body": "<h1>Ready</h1><p>Benchmarks passed.</p>",
                                "summary": "Initial demo page",
                                "pin": True,
                            },
                        )
                    ),
                )
                assert r_page.status_code == 200

                r_resize = await client.post(
                    "/act",
                    headers=h_ada,
                    content=json.dumps(
                        _act_payload(
                            "compute.resize",
                            "rsz-1",
                            {"cpu": 4.0, "memory": 8192, "gpu": "T4", "reason": "run eval"},
                        )
                    ),
                )
                assert r_resize.status_code == 200
                await asyncio.wait_for(restart_ev.wait(), timeout=2.0)
                assert restarts == ["ada"]

                # 3. /view/pages and /view/compute return live snapshots
                r_vp = await client.get("/view/pages", headers=h_bram)
                assert r_vp.status_code == 200
                vp = r_vp.json()
                assert vp["count"] == 1
                assert vp["pinned"] == "demo"
                assert vp["_html"] == "<h1>Ready</h1><p>Benchmarks passed.</p>"
                assert vp["_pages"][0]["slug"] == "demo"

                r_vc = await client.get("/view/compute", headers=h_view)
                assert r_vc.status_code == 200
                vc = r_vc.json()
                assert vc["max_cpu"] == 8.0
                assert vc["seats"]["ada"]["resources"] == {"cpu": 4.0, "memory": 8192, "gpu": "T4"}
                assert vc["seats"]["ada"]["resizes"] == 1
                assert vc["seats"]["bram"]["resizes"] == 0

                # 4. /api/summary surfaces both pages and compute sections for the viewer
                r_sum = await client.get("/api/summary", headers=h_view)
                assert r_sum.status_code == 200
                summary = r_sum.json()
                assert summary["sections"]["pages"]["pinned"] == "demo"
                assert summary["sections"]["pages"]["_html"] == "<h1>Ready</h1><p>Benchmarks passed.</p>"
                assert summary["sections"]["compute"]["seats"]["ada"]["resources"] == {
                    "cpu": 4.0,
                    "memory": 8192,
                    "gpu": "T4",
                }
    finally:
        rt.close()
