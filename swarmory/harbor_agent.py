"""Harbor BaseAgent adapter running local-mode Swarmory inside a Harbor task container.

Usage with Harbor CLI:
    harbor run -p /path/to/tb-task \\
        -a swarmory.harbor_agent:SwarmoryAgent \\
        -m anthropic/claude-haiku-4-5 \\
        --ak count=4 --ak seconds=900 --ak budget=10 \\
        --env modal
"""
from __future__ import annotations

from dataclasses import asdict
import asyncio
import contextlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import secrets
import shlex
import shutil
import sqlite3
import sys
import tempfile
import tomllib
from typing import Any

from harbor.agents.base import AgentCapabilities, AgentContext, BaseAgent
from harbor.environments.base import BaseEnvironment

from swarmory.config import KITS_DIR, has_git, load_design, parse_agents_spec
from swarmory.harnesses import get_harness
from swarmory.proxy.credentials import ROUTES
from swarmory.models import model_provider, strip_provider
from swarmory.reader import fold_run_state
from swarmory.run import RunOptions, _start_local_uvicorn, new_run_id
from swarmory.sandboxes.harbor import (
    CODE_DIR,
    DOCKER_LIKE_BACKENDS,
    PACKAGE_DIR,
    HarborSandbox,
    container_bootstrap_cmd,
    rewrite_loopback_url,
    snapshot_env_workdir,
)

logger = logging.getLogger(__name__)

_STAGE_SKIP = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".git"})
_SERVER_DIST_ROOTS = ("starlette", "uvicorn", "httpx")
_REMOTE_TASK_DIR = "/tmp/swarmory-harbor-task"
_REMOTE_OUT_DIR = "/logs/agent/swarmory"


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


_UNSET = object()


def _parse_budget(val: Any, default: float | None = 10.0) -> float | None:
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("none", "null", "off", "uncapped", "unlimited", ""):
        return None
    return float(s)


def _parse_budget_override(val: Any) -> float | None | object:
    if val is _UNSET:
        return _UNSET
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in ("none", "null", "off", "uncapped", "unlimited", ""):
        return None
    return float(s)


def _stage_pure_python_server_deps(dest_root: Path) -> None:
    """Copy pure-Python server dependencies (`starlette`, `uvicorn`, `httpx`, transitive) from the host env."""
    seen: set[str] = set()

    def _walk(pkg: str) -> None:
        key = pkg.lower().replace("_", "-")
        if not key or key in seen:
            return
        seen.add(key)
        try:
            dist = importlib.metadata.distribution(pkg)
        except importlib.metadata.PackageNotFoundError:
            return
        for rel in dist.files or ():
            parts = rel.parts
            if not parts or parts[0].endswith((".dist-info", ".data")) or ".." in parts or "__pycache__" in parts:
                continue
            if rel.suffix in (".so", ".pyd", ".dylib", ".pyc", ".pyo"):
                continue
            src = Path(dist.locate_file(rel))
            if not src.is_file():
                continue
            dst = dest_root / Path(*parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        for req in dist.requires or ():
            if "extra ==" in req or "extra==" in req:
                continue
            name = req.split(";")[0].split()[0].split(">")[0].split("<")[0].split("=")[0].split("!")[0].split("[")[0]
            if name:
                _walk(name)

    for root in _SERVER_DIST_ROOTS:
        _walk(root)


def _stage_swarmory_package(dest_root: Path, *, include_server_deps: bool = False) -> Path:
    dst = dest_root / "swarmory"
    shutil.copytree(
        PACKAGE_DIR,
        dst,
        ignore=lambda _src, names: [n for n in names if n in _STAGE_SKIP],
    )
    if include_server_deps:
        _stage_pure_python_server_deps(dest_root)
    return dest_root if include_server_deps else dst


def _env_kind(environment: Any) -> str:
    try:
        t = environment.type()
        return str(getattr(t, "value", t)).strip().lower()
    except Exception:
        return ""


def build_local_swarm_toml(
    *,
    model: str,
    harness: str,
    count: int,
    kit: str,
    use_git: bool,
    workdir: str,
    allow_dms: bool,
    midturn_inbox: bool,
    no_web: bool,
    tasks: bool = False,
    agents_spec: str | None = None,
) -> str:
    """Render a minimal local-mode `swarmory.toml` for execution inside a Harbor container."""
    lines = [
        f"kit = {json.dumps(kit)}",
        f"no_web = {'true' if no_web else 'false'}",
        f"midturn_inbox = {'true' if midturn_inbox else 'false'}",
        "",
        "[[team]]",
        'name = "default"',
        'branch = "main"',
        "",
        "[[extension]]",
        'use = "message-board"',
        f"allow_dms = {'true' if allow_dms else 'false'}",
        "channels = false",
        "",
    ]
    if tasks:
        lines += [
            "[[extension]]",
            'use = "task-board"',
            "",
        ]
    if use_git:
        lines += [
            "[[extension]]",
            'use = "git"',
            'default_branch = "main"',
            "",
            "[[extension]]",
            'use = "sync_workdir"',
            'fallback_to_agent_head = true',
            f"target_dir = {json.dumps(workdir)}",
            'branch = "main"',
            "",
        ]
    else:
        lines += [
            "[[extension]]",
            'use = "git"',
            "enabled = false",
            "",
            "[sandbox]",
            "shared_workdir = true",
            "",
        ]

    if agents_spec:
        parsed = parse_agents_spec(agents_spec, kit=kit)
        for ag in parsed["agent"]:
            lines += [
                "[[agent]]",
                f"name = {json.dumps(ag['name'])}",
                f"harness = {json.dumps(ag['harness'])}",
                f"model = {json.dumps(ag['model'])}",
                "",
            ]
    else:
        lines += [
            "[[agent]]",
            f"harness = {json.dumps(harness)}",
            f"model = {json.dumps(model)}",
            f"count = {int(count)}",
            "",
        ]
    return "\n".join(lines)


def _ensure_sync_workdir_toml(toml_text: str, *, workdir: str) -> str:
    """Append `sync_workdir` to a custom Harbor TOML if git is enabled and `sync_workdir` is absent."""
    design = load_design(tomllib.loads(toml_text))
    if not has_git(design):
        return toml_text
    exts = design.get("extension") or ()
    disabled = set(design.get("disabled_extensions") or ())
    if "sync_workdir" in disabled or any(isinstance(e, dict) and e.get("use") == "sync_workdir" for e in exts):
        return toml_text
    git_entry = next((e for e in exts if isinstance(e, dict) and e.get("use") == "git"), {})
    branch = str(git_entry.get("default_branch") or "main")
    extra = "\n".join([
        "",
        "[[extension]]",
        'use = "sync_workdir"',
        "fallback_to_agent_head = true",
        f"target_dir = {json.dumps(workdir)}",
        f"branch = {json.dumps(branch)}",
        "",
    ])
    return toml_text.rstrip() + "\n" + extra


class SwarmoryAgent(BaseAgent):
    """Runs a local multi-agent Swarmory swarm inside a single Harbor task container."""

    capabilities = AgentCapabilities(base_url=True, native_web_tools=True)

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *,
        count: int | str = 4,
        harness: str | None = None,
        agents: str | None = None,
        kit: str = "team",
        plugins: str | list[Any] | None = None,
        delivery: str | None = None,
        git: bool | str = True,
        tasks: bool | str = False,
        allow_dms: bool | str = True,
        midturn_inbox: bool | str = True,
        no_web: bool | str = True,
        seconds: int | str = 900,
        budget: Any = _UNSET,
        subscription: bool | str | None = None,
        record_llm: bool | str = True,
        stop_when_idle: bool | str = False,
        in_container: bool | str = False,
        config_path: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        if agents and config_path:
            raise ValueError("specify either agents or config_path, not both")
        self._count = max(1, int(count))
        self._model = strip_provider(model_name) or "claude-haiku-4-5"
        default = {"openai": "codex", "google": "agy"}.get(model_provider(model_name), "claude-code")
        self._harness = (harness or default).strip()
        self._agents_spec = str(agents).strip() if agents else None
        self._kit = str(kit or "team")
        self._plugins: list[Any] | None = (
            [p.strip() for p in plugins.split(",") if p.strip()]
            if isinstance(plugins, str)
            else (list(plugins) if isinstance(plugins, list) else None)
        )
        self._delivery = str(delivery).strip() if delivery else None
        self._use_git = _parse_bool(git, True)
        self._use_tasks = _parse_bool(tasks, False)
        self._allow_dms = _parse_bool(allow_dms, True)
        self._midturn_inbox = _parse_bool(midturn_inbox, True)
        self._no_web = _parse_bool(no_web, True)
        self._seconds = max(30, int(seconds))
        self._budget_override = _parse_budget_override(budget)
        self._budget = None if self._budget_override is _UNSET else self._budget_override
        self._subscription = None if subscription is None else _parse_bool(subscription, False)
        self._record_llm = _parse_bool(record_llm, True)
        self._stop_when_idle = _parse_bool(stop_when_idle, False)
        self._in_container = _parse_bool(in_container, False)
        self._config_path = Path(config_path).expanduser().resolve() if config_path else None
        self._design_text = self._config_path.read_text(encoding="utf-8") if self._config_path else None
        self._harnesses = (self._harness,)
        if self._config_path is not None:
            design = load_design(self._config_path, kits_dir=KITS_DIR)
            self._harnesses = tuple(sorted({a["harness"] for a in design["agents"] if a.get("harness")}))
        elif self._agents_spec is not None:
            parsed = parse_agents_spec(self._agents_spec, kit=self._kit, plugins=self._plugins)
            self._harnesses = tuple(sorted({a["harness"] for a in parsed["agent"] if a.get("harness")}))

    @staticmethod
    def name() -> str:
        return "swarmory"

    def version(self) -> str | None:
        return "0.1.0"

    async def set_web_tools_disabled(self, disabled: bool, environment: BaseEnvironment) -> None:
        if disabled:
            self._no_web = True

    def _resolve_credentials(self) -> tuple[dict[str, str], bool]:
        """Forward only the selected roster's credentials, respecting explicit billing mode."""
        providers = {get_harness(h).providers[0] for h in self._harnesses if h != "mock"}
        routes = [r for r in ROUTES if r.name in providers]

        def value(key: str) -> str:
            return (self._get_env(key) or "").strip()

        use_sub = self._subscription
        if use_sub is None:
            forced = "claude-code" in self._harnesses and _parse_bool(value("CLAUDE_FORCE_OAUTH"), False)
            use_sub = forced or any(
                r.login_var and value(r.login_var) and not any(map(value, r.env_keys)) for r in routes
            )

        env_out: dict[str, str] = {}
        for route in routes:
            keys = (route.login_var,) if use_sub and route.login_var else route.env_keys
            key = next((k for k in keys if value(k)), None)
            if not key:
                raise ValueError(f"missing {' or '.join(keys)} for the selected Swarmory billing mode")
            credential = value(key)
            if key == "CODEX_AUTH_JSON" and not credential.startswith("{"):
                credential = Path(credential).expanduser().read_text(encoding="utf-8").strip()
            env_out[key] = credential
        return env_out, use_sub

    async def setup(self, environment: BaseEnvironment) -> None:
        with tempfile.TemporaryDirectory(prefix="sw-harbor-pkg-") as td:
            staged_root = _stage_swarmory_package(Path(td), include_server_deps=True)
            await environment.exec(
                f"mkdir -p {shlex.quote(CODE_DIR)} {shlex.quote(_REMOTE_TASK_DIR)} {shlex.quote(_REMOTE_OUT_DIR)} && "
                f"chmod 1777 {shlex.quote(_REMOTE_TASK_DIR)} {shlex.quote(_REMOTE_OUT_DIR)}",
                user="root",
                timeout_sec=30,
            )
            await environment.upload_dir(staged_root, CODE_DIR)

        res = await environment.exec(
            f"{container_bootstrap_cmd(self._harnesses, server_deps=False, need_git=self._use_git)} && chmod -R a+rX {shlex.quote(CODE_DIR)}",
            user="root",
            timeout_sec=600,
        )
        if res.return_code != 0:
            raise RuntimeError(f"SwarmoryAgent setup failed (rc={res.return_code}): {(res.stderr or res.stdout or '')[-1200:]}")

    async def _export_commit_to_container(
        self,
        environment: BaseEnvironment,
        store_path: Path,
        seed_sha: str | None,
        target_sha: str,
        workdir: str,
        current_user: str | None,
    ) -> None:
        from swarmory.extensions.sync_workdir import sync_commit_to_dir
        from swarmory.gitutil import run_git

        if seed_sha and target_sha != seed_sha:
            deleted = [
                ln.strip()
                for ln in (run_git(store_path, "diff", "--name-only", "--diff-filter=D", f"{seed_sha}..{target_sha}", check=False) or "").splitlines()
                if ln.strip()
            ]
            if deleted:
                rm_args = " ".join(shlex.quote(f"{workdir.rstrip('/')}/{p.lstrip('/')}") for p in deleted)
                await environment.exec(f"rm -rf -- {rm_args}", user="root", timeout_sec=30)

        with tempfile.TemporaryDirectory(prefix="sw-harbor-export-") as td:
            export_dir = Path(td) / "tree"
            export_dir.mkdir(parents=True, exist_ok=True)
            sync_commit_to_dir(store_path, target_sha, export_dir)
            await environment.upload_dir(export_dir, workdir)
        if current_user and current_user not in ("root", "0"):
            await environment.exec(f"chown -R {shlex.quote(current_user)} {shlex.quote(workdir)}", user="root", timeout_sec=30)

    def _build_design_dict(self, *, workdir: str, include_export: bool = True) -> dict[str, Any]:
        """Build a structured design dict (no TOML string rewriting), attaching Git export on stop when needed."""
        if self._config_path is not None:
            raw_txt = self._design_text or self._config_path.read_text(encoding="utf-8")
            raw: dict[str, Any] = (
                json.loads(raw_txt) if self._config_path.suffix.lower() == ".json" else tomllib.loads(raw_txt)
            )
            norm = load_design(raw, kits_dir=KITS_DIR)
            if include_export and has_git(norm):
                exts = list(raw.get("extension") or ())
                disabled = set(norm.get("disabled_extensions") or ())
                has_sync = "sync_workdir" in disabled or any(
                    isinstance(e, dict) and e.get("use") == "sync_workdir" for e in norm.get("extension") or ()
                )
                git_norm = next((e for e in norm.get("extension") or () if isinstance(e, dict) and e.get("use") == "git"), {})
                if not has_sync and not git_norm.get("export_dir"):
                    exts.append({
                        "use": "git",
                        "default_branch": str(git_norm.get("default_branch") or "main"),
                        "export_dir": workdir,
                        "fallback_to_agent_head": True,
                    })
                    raw = {**raw, "extension": exts}
            if self._delivery is not None:
                raw = {**raw, "delivery": self._delivery}
                raw.pop("midturn_inbox", None)
            if self._stop_when_idle:
                raw = {**raw, "stop_when_idle": True}
            return raw

        raw_out: dict[str, Any] = {
            "no_web": self._no_web,
            "stop_when_idle": self._stop_when_idle,
            "team": [{"name": "default", "branch": "main"}],
        }
        if self._delivery is not None:
            raw_out["delivery"] = self._delivery
        else:
            raw_out["midturn_inbox"] = self._midturn_inbox

        if self._plugins is not None:
            plugins_list: list[Any] = [
                {"use": "message-board", "allow_dms": self._allow_dms, "channels": False},
                *self._plugins,
            ]
            raw_out["plugins"] = plugins_list
            probe_norm = load_design({**raw_out, "agent": [{"harness": "mock", "model": "mock"}]}, kits_dir=KITS_DIR)
            if has_git(probe_norm):
                if include_export:
                    raw_out.setdefault("extension", []).append({
                        "use": "git", "export_dir": workdir, "fallback_to_agent_head": True,
                    })
            else:
                raw_out["sandbox"] = {"shared_workdir": True}
        else:
            raw_out["kit"] = self._kit
            exts_list: list[dict[str, Any]] = [
                {"use": "message-board", "allow_dms": self._allow_dms, "channels": False},
            ]
            if self._use_tasks:
                exts_list.append({"use": "task-board"})
            if self._use_git:
                git_cfg: dict[str, Any] = {"use": "git", "default_branch": "main"}
                if include_export:
                    git_cfg.update(export_dir=workdir, fallback_to_agent_head=True)
                exts_list.append(git_cfg)
            else:
                exts_list.append({"use": "git", "enabled": False})
                raw_out["sandbox"] = {"shared_workdir": True}
            raw_out["extension"] = exts_list

        if self._agents_spec:
            raw_out["agent"] = parse_agents_spec(self._agents_spec, kit=self._kit)["agent"]
        else:
            raw_out["agent"] = [{"harness": self._harness, "model": self._model, "count": self._count}]
        return raw_out

    def _effective_budget_for_options(
        self,
        *,
        use_sub: bool,
        toml_text: str | None = None,
        raw_design: dict[str, Any] | None = None,
    ) -> float | str | None:
        """Resolve budget override: explicit override > custom config budget > uncapped (OAuth) / $10 (API)."""
        if self._budget_override is not _UNSET:
            return "none" if self._budget_override is None else float(self._budget_override)  # type: ignore[arg-type]
        raw = raw_design if raw_design is not None else (tomllib.loads(toml_text) if toml_text else {})
        if isinstance(raw.get("budget"), dict) and "usd" in raw["budget"]:
            return None
        return "none" if use_sub else 10.0

    async def _run_host_coordinated(
        self,
        *,
        run_id: str,
        instruction: str,
        raw_design: dict[str, Any],
        workdir: str,
        env_kind: str,
        environment: BaseEnvironment,
        cred_env: dict[str, str],
        use_sub: bool,
    ) -> bool:
        """Run Coordinator + Proxy on the Harbor host and spawn stdlib-only workers in Harbor's container.

        Returns False if the container cannot reach the host coordinator (e.g. strict `network_mode: none`),
        allowing clean fallback to in-container execution.
        """
        from swarmory.client import write_live_meta
        from swarmory.core import Runtime
        from swarmory.launcher import AsyncLauncher, bind_roster_validation
        from swarmory.proxy.server import InProcessMeter, ProxyServer
        from swarmory.registry import compute_config_hash, load_extensions
        from swarmory.run import _bundle_local_extensions, _canonical_hash_design
        from swarmory.server import create_app

        design = load_design(raw_design, kits_dir=KITS_DIR)
        design["no_web"] = bool(self._no_web or design.get("no_web"))
        eff_budget = self._effective_budget_for_options(use_sub=use_sub, raw_design=raw_design)
        if eff_budget == "none":
            if isinstance(design.get("budget"), dict):
                design["budget"].pop("usd", None)
        elif isinstance(eff_budget, (int, float)):
            design.setdefault("budget", {})["usd"] = float(eff_budget)

        # Strip sync_workdir and host-side export_dir from host Runtime (container /app is synced via upload_dir on exit).
        host_exts_cfg = []
        for e in design.get("extension") or ():
            if isinstance(e, dict) and e.get("use") == "sync_workdir":
                continue
            if isinstance(e, dict) and e.get("use") == "git":
                host_exts_cfg.append({k: v for k, v in e.items() if k != "export_dir"})
            else:
                host_exts_cfg.append(e)
        git_enabled = any(isinstance(e, dict) and e.get("use") == "git" for e in host_exts_cfg)
        git_branch = next(
            (str(e.get("default_branch") or "main") for e in host_exts_cfg if isinstance(e, dict) and e.get("use") == "git"),
            "main",
        )

        run_dir = Path(self.logs_dir).resolve() / "swarmory" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "instruction.md").write_text(instruction.rstrip() + "\n", encoding="utf-8")

        ext_base = self._config_path.parent if self._config_path else None
        exts, hashes = load_extensions(host_exts_cfg, base_dir=ext_base)
        saved_exts = _bundle_local_extensions(run_dir, host_exts_cfg, ext_base)

        sb_cfg = {**(design.get("sandbox") or {}), "container_mode": "shared-container"}
        cfg: dict[str, Any] = {
            **design,
            "run_id": run_id,
            "sandbox_kind": env_kind,
            "sandbox": sb_cfg,
            "seconds": self._seconds,
            "record_llm": self._record_llm,
            "stop_when_idle": bool(self._stop_when_idle or design.get("stop_when_idle", False)),
            "brief": instruction.rstrip() + "\n",
            "extension": saved_exts,
        }
        cfg["config_hash"] = compute_config_hash(_canonical_hash_design(cfg), hashes)

        seed_tmp: Path | None = None
        try:
            bind_host = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"
            sec = {k: secrets.token_hex(32 if k == "secret" else 16) for k in ("secret", "op", "view", "proxy")}
            if git_enabled:
                seed_tmp = Path(tempfile.mkdtemp(prefix="sw-harbor-seed-"))
                snap = await snapshot_env_workdir(environment, workdir, seed_tmp)
                if snap.get("bundle_path"):
                    cfg["seed_bundle_path"] = str(snap["bundle_path"])
                elif snap.get("seed_path"):
                    cfg["seed_path"] = str(snap["seed_path"])

            (run_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            rt = Runtime(run_dir, cfg, sec, extensions=exts)
            try:
                proxy_env = {**os.environ, **cred_env}
                bind_roster_validation(rt, sandbox_kind=env_kind, env=proxy_env, subscription=use_sub, check_cli=False)
                proxy = ProxyServer(
                    env=proxy_env,
                    meter=InProcessMeter(rt),
                    default_run=run_id,
                    subscription=use_sub,
                    record_llm_dir=(run_dir / "llm_calls") if self._record_llm else False,
                )
                app = create_app(rt, proxy=proxy)
                srv, srv_task, url = await _start_local_uvicorn(app, host=bind_host)
                live_file = run_dir / "live.json"
                try:
                    probe_url = rewrite_loopback_url(url, sandbox_kind=env_kind).rstrip("/") + "/healthz"
                    probe_cmd = (
                        f"python3 -c \"import urllib.request; "
                        f"r=urllib.request.urlopen({probe_url!r}, timeout=3); "
                        f"assert r.status == 200\""
                    )
                    probe = await environment.exec(probe_cmd, timeout_sec=10)
                    if probe.return_code != 0:
                        return False

                    who_res = await environment.exec("id -un", timeout_sec=10)
                    current_user = (who_res.stdout or "").strip().splitlines()[-1].strip() if (who_res.stdout or "").strip() else None

                    rt.config["proxy_url"] = url
                    sb = HarborSandbox(
                        env_kind,
                        sandbox_cfg=sb_cfg,
                        harnesses=self._harnesses,
                        container_mode="shared-container",
                        existing_env=environment,
                        existing_workdir=workdir,
                        existing_agent_user=None,
                    )
                    launcher = AsyncLauncher(
                        rt, sb, server_url=url, proxy_url=url, run_timeout_seconds=self._seconds,
                    )
                    app.state.server_runtime.op_callback = launcher.reconcile_op
                    write_live_meta(
                        run_dir, run_id=run_id, server_url=url, proxy_url=url,
                        op_token=rt.op_token, view_token=rt.view_token,
                    )
                    await launcher.run(timeout_seconds=self._seconds)

                    if git_enabled and (git_ext := rt.ext("git")) is not None:
                        seed_sha = git_ext.seed_sha()
                        target_sha = git_ext.branch_tip(git_branch)
                        if not target_sha or target_sha == seed_sha:
                            # Fallback to latest pushed agent head, matching sync_workdir fallback_to_agent_head=True.
                            st_git = git_ext._team("default")
                            if st_git.last_push and st_git.last_push != seed_sha:
                                target_sha = st_git.last_push
                        if target_sha and target_sha != seed_sha:
                            await self._export_commit_to_container(
                                environment, git_ext.store_path, seed_sha, target_sha, workdir, current_user,
                            )
                finally:
                    srv.should_exit = True
                    try:
                        await srv_task
                    finally:
                        live_file.unlink(missing_ok=True)
                if rt.failed or not rt.finalized:
                    raise RuntimeError(f"swarmory host-coordinated run failed (reason={rt.end_reason})")
                return True
            finally:
                rt.close()
        finally:
            if seed_tmp is not None:
                shutil.rmtree(seed_tmp, ignore_errors=True)

    async def _run_in_container(
        self,
        *,
        run_id: str,
        instruction: str,
        raw_design: dict[str, Any],
        workdir: str,
        environment: BaseEnvironment,
        cred_env: dict[str, str],
        use_sub: bool,
    ) -> None:
        task_dir = f"{_REMOTE_TASK_DIR}/{run_id}"
        eff_budget = self._effective_budget_for_options(use_sub=use_sub, raw_design=raw_design)
        options = RunOptions(
            path=workdir, config=f"{task_dir}/design.json", goal=f"{task_dir}/instruction.md",
            seconds=self._seconds, budget=eff_budget,
            subscription=use_sub, no_web=self._no_web, record_llm=self._record_llm,
            stop_when_idle=self._stop_when_idle, out=_REMOTE_OUT_DIR,
        )
        with tempfile.TemporaryDirectory(prefix="sw-harbor-cfg-") as td:
            tdir = Path(td)
            tdir.chmod(0o755)
            (tdir / "design.json").write_text(json.dumps(raw_design, indent=2, allow_nan=False), encoding="utf-8")
            (tdir / "instruction.md").write_text(instruction.rstrip() + "\n", encoding="utf-8")
            (tdir / "launch.json").write_text(json.dumps(asdict(options), allow_nan=False), encoding="utf-8")
            if self._config_path is not None:
                ext_entries = [
                    *(raw_design.get("extension") or ()),
                    *(
                        {"use": p} if isinstance(p, str) else p
                        for p in (raw_design.get("plugins") or ())
                    ),
                ]
                for ex in ext_entries:
                    if isinstance(ex, dict) and ":" in str(ex.get("use", "")):
                        mod_part = str(ex["use"]).rsplit(":", 1)[0]
                        if mod_part.endswith(".py") and not Path(mod_part).is_absolute():
                            src_ext = (self._config_path.parent / mod_part).resolve()
                            if src_ext.is_file():
                                dst_ext = (tdir / mod_part).resolve()
                                if dst_ext.is_relative_to(tdir.resolve()):
                                    dst_ext.parent.mkdir(parents=True, exist_ok=True)
                                    shutil.copy2(src_ext, dst_ext)
            await environment.upload_dir(tdir, task_dir)
            await environment.exec(f"chmod -R a+rX {shlex.quote(task_dir)}", user="root", timeout_sec=15)

        log_path = shlex.quote(f"{_REMOTE_OUT_DIR}/{run_id}.log")
        exec_cmd = (
            f"rc=0; python3 -m swarmory.run {run_id} < {shlex.quote(task_dir + '/launch.json')} "
            f'> {log_path} 2>&1 || rc=$?; cat {log_path}; exit "$rc"'
        )
        res = await environment.exec(
            exec_cmd,
            env={
                **cred_env,
                "PYTHONPATH": CODE_DIR,
                "PYTHONUNBUFFERED": "1",
                "SWARMORY_IN_CONTAINER": "1",
            },
            timeout_sec=self._seconds + 180,
        )
        if res.return_code != 0:
            tail = (res.stderr or res.stdout or "")[-1200:]
            raise RuntimeError(f"swarmory run failed (rc={res.return_code}): {tail}")

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        pwd_res = await environment.exec("pwd", timeout_sec=15)
        raw_wd = (pwd_res.stdout or "").strip().splitlines()
        workdir = raw_wd[-1].strip() if raw_wd else "/app"
        if not workdir or workdir == "/":
            workdir = "/app"

        raw_design = self._build_design_dict(workdir=workdir, include_export=True)
        run_id = new_run_id()
        context.metadata = {**(context.metadata or {}), "swarmory": {"run_id": run_id}}
        cred_env, use_sub = self._resolve_credentials()

        env_kind = _env_kind(environment)
        if not self._in_container and env_kind in DOCKER_LIKE_BACKENDS:
            used_host = await self._run_host_coordinated(
                run_id=run_id,
                instruction=instruction,
                raw_design=raw_design,
                workdir=workdir,
                env_kind=env_kind,
                environment=environment,
                cred_env=cred_env,
                use_sub=use_sub,
            )
            if used_host:
                return
            # Clean up unused host run folder before falling back to in-container execution.
            shutil.rmtree(Path(self.logs_dir).resolve() / "swarmory" / run_id, ignore_errors=True)

        await self._run_in_container(
            run_id=run_id,
            instruction=instruction,
            raw_design=raw_design,
            workdir=workdir,
            environment=environment,
            cred_env=cred_env,
            use_sub=use_sub,
        )

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Populate cost, tokens, and run metadata from the synced local Swarmory event log."""
        root = Path(self.logs_dir) / "swarmory"
        if not root.is_dir():
            return
        run_id = ((context.metadata or {}).get("swarmory") or {}).get("run_id")
        matches = [d for d in root.glob("run-*") if (run_id is None or d.name == run_id)
                   and (d / "events.sqlite").is_file()]
        if len(matches) != 1:
            logger.warning("Expected one Swarmory log for %s, found %d", run_id or root, len(matches))
            return
        [run_dir] = matches
        try:
            st = fold_run_state(run_dir)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("Failed to fold Swarmory run state from %s: %s", run_dir, exc)
            return
        spent = st.get("spent") or {}
        if isinstance(spent.get("usd"), (int, float)):
            context.cost_usd = float(spent["usd"])
        usage = st.get("token_usage") or {}
        if any(int(usage.get(k) or 0) > 0 for k in ("input", "cached", "written", "written_1h", "output")):
            context.n_input_tokens = sum(int(usage.get(k) or 0) for k in ("input", "cached", "written", "written_1h"))
            context.n_cache_tokens = int(usage.get("cached") or 0)
            context.n_output_tokens = int(usage.get("output") or 0)
        elif isinstance(spent.get("tokens"), (int, float)):
            context.n_input_tokens = int(spent["tokens"])
        context.metadata = {
            **(context.metadata or {}),
            "swarmory": {
                "run_id": run_dir.name,
                "tick": st.get("tick"),
                "ended": st.get("ended"),
                "end_reason": st.get("end_reason"),
                "subscription_usage": st.get("subscription_usage"),
                "spent": spent,
            },
        }
