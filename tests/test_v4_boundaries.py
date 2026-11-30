"""Observable boundary tests for direct compute resources and proxied external service configs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarmory.config import ConfigError, load_design, load_proxy_services
from swarmory.core import Runtime
from swarmory.sandboxes import ModalSandbox, check_seat_env, parse_resources, split_disjoint_env
from swarmory.sandboxes.modal import AGENT_SIZE


class _FakeImage:
    @classmethod
    def debian_slim(cls, python_version: str = "3.12") -> "_FakeImage":
        return cls()

    @classmethod
    def from_id(cls, image_id: str) -> "_FakeImage":
        return cls()

    def apt_install(self, *pkgs: str) -> "_FakeImage":
        return self

    def run_commands(self, *cmds: str) -> "_FakeImage":
        return self

    def add_local_dir(self, local: str, remote: str, **kw: Any) -> "_FakeImage":
        return self

    def env(self, mapping: dict[str, str]) -> "_FakeImage":
        return self


class _FakeSandboxHandle:
    def __init__(self, oid: str, cmd: tuple[str, ...], kwargs: dict[str, Any]) -> None:
        self.object_id = oid
        self.cmd = cmd
        self.kwargs = dict(kwargs)

    def poll(self) -> int | None:
        return None

    def get_tags(self) -> dict[str, str]:
        return dict(self.kwargs.get("tags") or {})


class _FakeModal:
    def __init__(self) -> None:
        self.Image = _FakeImage
        self.sandboxes: dict[str, _FakeSandboxHandle] = {}
        self._n = 0
        mod = self

        class _App:
            def __init__(self, name: str) -> None:
                self.name = name
                self.app_id = f"ap-{name}"

            @classmethod
            def lookup(cls, name: str, create_if_missing: bool = True) -> "_App":
                return cls(name)

        class _Sandbox:
            @staticmethod
            def create(*cmd: str, **kwargs: Any) -> _FakeSandboxHandle:
                mod._n += 1
                oid = f"sb-{mod._n}"
                h = _FakeSandboxHandle(oid, cmd, kwargs)
                mod.sandboxes[oid] = h
                return h

            @staticmethod
            def list(app_id: str | None = None, tags: dict[str, str] | None = None) -> list[_FakeSandboxHandle]:
                return []

        self.App = _App
        self.Sandbox = _Sandbox


def test_parse_resources_valid_shapes_and_normalization():
    assert parse_resources(None) == {}
    assert parse_resources({}) == {}

    full = parse_resources({"cpu": 4, "memory": 8192, "gpu": "A100-80GB"})
    assert full == {"cpu": 4.0, "memory": 8192, "gpu": "A100-80GB"}
    assert type(full["cpu"]) is float
    assert type(full["memory"]) is int

    ranges = parse_resources({"cpu": [0.25, 64], "memory": (256, 262144), "gpu": "H100:2"})
    assert ranges == {"cpu": (0.25, 64.0), "memory": (256, 262144), "gpu": "H100:2"}
    assert type(ranges["cpu"][0]) is float and type(ranges["cpu"][1]) is float

    for none_val in (None, "", "none", "None", "NONE"):
        assert parse_resources({"gpu": none_val}) == {"gpu": None}


@pytest.mark.parametrize(
    "bad",
    [
        "4cpu",
        [1, 2],
        {"disk": 100},
        {"cpu": True},
        {"cpu": (1, False)},
        {"cpu": float("nan")},
        {"cpu": float("inf")},
        {"cpu": (0.5, float("inf"))},
        {"cpu": 0.24},
        {"cpu": 64.1},
        {"cpu": (4.0, 2.0)},
        {"cpu": [1.0]},
        {"cpu": [1.0, 2.0, 3.0]},
        {"cpu": None},
        {"memory": True},
        {"memory": 1024.0},
        {"memory": 255},
        {"memory": 262145},
        {"memory": (4096, 2048)},
        {"memory": (512, True)},
        {"memory": [1024]},
        {"memory": None},
        {"gpu": 1},
        {"gpu": "H100 80GB"},
        {"gpu": "gpu/bad"},
        {"gpu": "x" * 33},
    ],
)
def test_parse_resources_rejects_invalid_inputs(bad: Any):
    with pytest.raises(ValueError):
        parse_resources(bad)


def test_load_design_seat_resources_and_proxy_services(tmp_path: Path):
    design_toml = tmp_path / "design.toml"
    design_toml.write_text(
        """
[[seat]]
name = "gpu-worker"
count = 2
harness = "mock"
resources = { cpu = [2, 8], memory = [4096, 16384], gpu = "L4" }

[[seat]]
name = "plain"
harness = "mock"

[[proxy_service]]
name = "github"
upstream = "https://api.github.com/"
secret_env = "GITHUB_TOKEN"
allow_methods = ["GET", "POST", "HEAD"]
allow_paths = ["/repos/*", "/user"]
seats = ["gpu-worker-1", "plain"]

[[proxy_service]]
name = "docs-public"
upstream = "https://docs.example.com/v1/"
auth = "none"

[[proxy_service]]
name = "custom-hdr"
upstream = "https://svc.example.com"
secret_env = "SVC_KEY"
auth = "header:X-Service-Key"

[[proxy_service]]
name = "search-q"
upstream = "https://search.example.com"
secret_env = "SEARCH_TOKEN"
auth = "query:api_key"
""",
        encoding="utf-8",
    )

    cfg = load_design(design_toml)
    seats_by_name = {s["name"]: s for s in cfg["seats"]}
    assert seats_by_name["gpu-worker-1"]["resources"] == {"cpu": (2.0, 8.0), "memory": (4096, 16384), "gpu": "L4"}
    assert seats_by_name["gpu-worker-2"]["resources"] == {"cpu": (2.0, 8.0), "memory": (4096, 16384), "gpu": "L4"}
    assert seats_by_name["gpu-worker-1"]["resources"] is not seats_by_name["gpu-worker-2"]["resources"]
    assert "resources" not in seats_by_name["plain"]

    svcs = {s["name"]: s for s in cfg["proxy_service"]}
    assert svcs["github"] == {
        "name": "github",
        "upstream": "https://api.github.com",
        "secret_env": "GITHUB_TOKEN",
        "auth": "bearer",
        "allow_methods": ["GET", "POST", "HEAD"],
        "allow_paths": ["/repos/*", "/user"],
        "seats": ["gpu-worker-1", "plain"],
    }
    assert svcs["docs-public"] == {
        "name": "docs-public",
        "upstream": "https://docs.example.com/v1",
        "secret_env": None,
        "auth": "none",
        "allow_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
        "allow_paths": ["/*"],
        "seats": None,
    }
    assert svcs["custom-hdr"]["auth"] == "header:X-Service-Key"
    assert svcs["search-q"]["auth"] == "query:api_key"

    # Absent proxy_service normalizes to empty list
    assert load_design({"seat": [{"name": "a1"}]})["proxy_service"] == []


@pytest.mark.parametrize(
    "bad_design",
    [
        {"seat": [{"name": "a1", "resources": {"cpu": 0.1}}]},
        {"seat": [{"name": "a1", "resources": {"tier": "gpu"}}]},
        {"proxy_service": "not-a-list"},
        {
            "proxy_service": [
                {"name": "dup", "upstream": "https://a.example.com", "auth": "none"},
                {"name": "dup", "upstream": "https://b.example.com", "auth": "none"},
            ]
        },
        {"proxy_service": [{"name": "BadName", "upstream": "https://a.example.com", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "ftp://a.example.com", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://user:pass@a.example.com", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://user@a.example.com", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com?k=v", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com#frag", "auth": "none"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com"}]},  # missing secret_env for bearer
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "basic"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "header:Host"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "header:content-length"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "header:Transfer-Encoding"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "header:Connection"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "header:Bad Header"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "query:"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "OK", "auth": "query:bad=param"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "1BAD"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "SWARMORY_SECRET"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "SWARMORY_OP_TOKEN"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "SWARMORY_VIEW_TOKEN"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "SWARMORY_GW_AUTH"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "MODAL_TOKEN_ID"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "secret_env": "MODAL_SECRET_KEY"}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_methods": []}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_methods": ["get"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_methods": ["CONNECT"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": []}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": ["relative/path"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": ["/v1/../secret"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": ["/v1/\x00"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": ["/v1/\r\n"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "allow_paths": ["/v1\\bad"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "seats": ["../evil"]}]},
        {"proxy_service": [{"name": "s1", "upstream": "https://a.example.com", "auth": "none", "extra": True}]},
    ],
)
def test_load_design_rejects_invalid_resources_and_proxy_services(bad_design: dict[str, Any]):
    with pytest.raises(ConfigError):
        load_design(bad_design)


def test_load_proxy_services_none_returns_empty():
    assert load_proxy_services(None) == []


def test_check_seat_env_extra_forbidden():
    check_seat_env({"SAFE_VAR": "1", "SWARMORY_TOKEN": "seat.1.sig"}, extra_forbidden=["GITHUB_TOKEN"])

    with pytest.raises(ValueError):
        check_seat_env({"GITHUB_TOKEN": "ghp_secret"}, extra_forbidden=["GITHUB_TOKEN"])

    with pytest.raises(ValueError):
        check_seat_env({"github_token": "ghp_secret"}, extra_forbidden=["GITHUB_TOKEN"])

    # ALLOWED_SEAT_TOKENS take precedence even if passed in extra_forbidden
    check_seat_env(
        {"SWARMORY_TOKEN": "seat.1.sig", "SWARMORY_PROXY_TOKEN": "seat.1.px"},
        extra_forbidden=["SWARMORY_TOKEN", "SWARMORY_PROXY_TOKEN"],
    )


def test_split_disjoint_env_extra_proxy_keys_and_server_secret_isolation():
    env = {
        "GITHUB_TOKEN": "ghp_123",
        "custom_svc_cred": "cred_456",
        "ANTHROPIC_API_KEY": "sk-ant",
        "SWARMORY_SECRET": "master-secret",
        "SWARMORY_OP_TOKEN": "op-secret",
        "MODAL_TOKEN_ID": "ak-123",
        "MODAL_SECRET_FOO": "ms-456",
        "SWARMORY_GW_AUTH": "gw-shared",
        "UNRELATED": "ignored",
    }
    split = split_disjoint_env(
        env,
        extra_proxy_keys=["github_token", "CUSTOM_SVC_CRED", "SWARMORY_SECRET", "MODAL_TOKEN_ID", "MODAL_SECRET_FOO"],
    )
    assert split["proxy"]["GITHUB_TOKEN"] == "ghp_123"
    assert split["proxy"]["custom_svc_cred"] == "cred_456"
    assert split["proxy"]["ANTHROPIC_API_KEY"] == "sk-ant"
    assert split["proxy"]["SWARMORY_GW_AUTH"] == "gw-shared"

    assert "GITHUB_TOKEN" not in split["server"]
    assert "custom_svc_cred" not in split["server"]
    assert "UNRELATED" not in split["proxy"] and "UNRELATED" not in split["server"]

    # Server/Modal secrets never leak into proxy even if requested via extra_proxy_keys
    for srv_key in ("SWARMORY_SECRET", "SWARMORY_OP_TOKEN", "MODAL_TOKEN_ID", "MODAL_SECRET_FOO"):
        assert srv_key not in split["proxy"]
        assert srv_key in split["server"]
    assert split["server"]["SWARMORY_GW_AUTH"] == "gw-shared"


def test_modal_sandbox_start_sync_resources_and_forbidden_env():
    fake = _FakeModal()
    sb = ModalSandbox(app_name="test-app", modal_mod=fake)

    # Default spec uses AGENT_SIZE and omits gpu
    sid_default = sb._start_sync({"net": ["srv.modal.run"], "env": {"SWARMORY_TOKEN": "s.1.x"}})
    kw_default = fake.sandboxes[sid_default].kwargs
    assert kw_default["cpu"] == AGENT_SIZE["cpu"]
    assert kw_default["memory"] == AGENT_SIZE["memory"]
    assert "gpu" not in kw_default

    # Custom cpu, memory, gpu passed directly to Sandbox.create
    sid_gpu = sb._start_sync({
        "net": ["srv.modal.run"],
        "resources": {"cpu": 8, "memory": (4096, 16384), "gpu": "H100"},
    })
    kw_gpu = fake.sandboxes[sid_gpu].kwargs
    assert kw_gpu["cpu"] == 8.0
    assert kw_gpu["memory"] == (4096, 16384)
    assert kw_gpu["gpu"] == "H100"

    # Partial resources overlay onto AGENT_SIZE defaults and gpu="none" omits gpu
    sid_nogpu = sb._start_sync({
        "net": ["srv.modal.run"],
        "resources": {"cpu": (1, 4), "gpu": "none"},
    })
    kw_nogpu = fake.sandboxes[sid_nogpu].kwargs
    assert kw_nogpu["cpu"] == (1.0, 4.0)
    assert kw_nogpu["memory"] == AGENT_SIZE["memory"]
    assert "gpu" not in kw_nogpu

    # Invalid resources rejected before Sandbox.create
    before = len(fake.sandboxes)
    with pytest.raises(ValueError):
        sb._start_sync({"net": ["srv.modal.run"], "resources": {"cpu": 0.1}})
    assert len(fake.sandboxes) == before

    # forbidden_env blocks matching seat env var
    with pytest.raises(ValueError):
        sb._start_sync({
            "net": ["srv.modal.run"],
            "env": {"GITHUB_TOKEN": "ghp_leak"},
            "forbidden_env": ["GITHUB_TOKEN"],
        })
    assert len(fake.sandboxes) == before


def test_runtime_internal_boot_exposes_proxy_services(tmp_path: Path):
    secrets_cfg = {"secret": "s" * 32, "op": "op-1", "view": "view-1", "gateway": "gw-1"}
    design = load_design({
        "seat": [{"name": "a1"}],
        "proxy_service": [
            {"name": "gh", "upstream": "https://api.github.com/", "secret_env": "GITHUB_TOKEN"},
        ],
    })
    rt = Runtime(tmp_path / "with-svc", design, secrets_cfg)
    try:
        boot = rt.internal_boot()
        assert boot["proxy_services"] == design["proxy_service"]
        assert boot["proxy_services"][0]["name"] == "gh"
        assert boot["proxy_services"][0]["upstream"] == "https://api.github.com"
    finally:
        rt.close()

    rt_empty = Runtime(tmp_path / "no-svc", {"seats": [{"name": "a1"}], "groups": [{"name": "all"}]}, secrets_cfg)
    try:
        assert rt_empty.internal_boot()["proxy_services"] == []
    finally:
        rt_empty.close()
