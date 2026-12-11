"""Async reconcile launcher: 2s preflight, wave startup, heartbeat liveness, and live op.* reconciliation."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import contextlib
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from swarmory.core.auth import AGENT_NAME_RE
from swarmory.harnesses import BUILTIN_HARNESSES
from swarmory.proxy.credentials import MAX_OAUTH_AGENTS, ROUTES, resolve_codex_auth, resolve_max_oauth_agents
from swarmory.proxy.usage import model_provider
from swarmory.sandboxes.base import check_agent_env, filter_sandbox_env

SAFE_LOCAL_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "USER", "SHELL")
logger = logging.getLogger(__name__)


class PreflightError(ValueError):
    """Raised when 2-second preflight validation detects invalid config, routes, or credentials."""


def _route_for_provider(prov: str) -> Any | None:
    target = "google" if prov == "gemini" else prov
    return next((r for r in ROUTES if r.name == target), None)


def _env_home(host_env: dict[str, str], *, allow_default_home: bool) -> Path | None:
    if host_home := (host_env.get("HOME") or "").strip():
        return Path(host_home).expanduser()
    return Path.home() if allow_default_home else None


def _ping_provider_key(prov: str, key: str, timeout: float = 2.0, *, env: dict[str, str] | None = None) -> None:
    """Optional fast 2s credential ping failing immediately on 401/403."""
    import urllib.error
    import urllib.request

    route = _route_for_provider(prov)
    if route is None:
        return
    src_env = os.environ if env is None else env
    base = (src_env.get(route.upstream_env) or route.default_upstream).rstrip("/")
    if prov == "anthropic":
        url, hdrs = f"{base}/v1/models", {"x-api-key": key, "anthropic-version": "2023-06-01"}
    elif prov == "openai":
        url, hdrs = (f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"), {"Authorization": f"Bearer {key}"}
    elif prov == "google":
        url, hdrs = f"{base.removesuffix('/v1beta')}/v1beta/models", {"x-goog-api-key": key}
    else:
        return
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise PreflightError(f"provider {prov!r} rejected API key (HTTP {exc.code})") from None
    except Exception as exc:
        logger.warning("preflight key ping for %s failed (non-HTTP): %s", prov, exc)


def allowlist_hosts(*urls: str) -> list[str]:
    hosts = list(dict.fromkeys(h for u in urls if (h := urlsplit(u).hostname)))
    return hosts or ["127.0.0.1"]


def forbidden_proxy_env(cfg: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(
        str(s["secret_env"])
        for s in (cfg.get("proxy_service") or ())
        if isinstance(s, dict) and s.get("secret_env")
    ))


def merge_agent_resources(agent: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    eff = dict(agent.get("resources") or {})
    for rk, rv in (overrides or {}).items():
        if rv is None:
            eff.pop(rk, None)
        else:
            eff[rk] = rv
    return {rk: rv for rk, rv in eff.items() if rv is not None}


def build_agent_env(
    agent: dict[str, Any],
    cfg: dict[str, Any],
    *,
    server_url: str,
    proxy_url: str,
    agent_token: str,
    proxy_token: str,
    deadline: float,
    has_git: bool | None = None,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, str]:
    git_on = any(e.get("use") == "git" for e in (cfg.get("extension") or ())) if has_git is None else has_git
    env: dict[str, str] = {
        "SWARMORY_SERVER_URL": server_url, "SWARMORY_PROXY_URL": proxy_url,
        "SWARMORY_TOKEN": agent_token, "SWARMORY_PROXY_TOKEN": proxy_token,
        "SWARMORY_AGENT": agent["name"], "SWARMORY_TEAM": agent.get("team", "default"),
        "SWARMORY_BRANCH": agent.get("branch", "main"),
        "SWARMORY_HARNESS": str(agent.get("harness") or ""), "SWARMORY_MODEL": str(agent.get("model") or ""),
        "SWARMORY_HAS_GIT": "1" if git_on else "0", "SWARMORY_GUIDE": f"{server_url}/guide",
        "SWARMORY_ARGS": json.dumps(agent.get("args") or {}),
        "SWARMORY_RESUME": "0" if agent.get("resume") is False else "1",
        "SWARMORY_SETUP": json.dumps(agent.get("setup")) if agent.get("setup") is not None else "",
        "SWARMORY_DEADLINE": str(round(deadline, 1)),
        "SWARMORY_MIDTURN_INBOX": "1" if cfg.get("midturn_inbox") else "0",
    }
    if reset_to:
        env["SWARMORY_RESET_TO"] = reset_to
    if fresh_session:
        env["SWARMORY_FRESH_SESSION"] = "1"
    return env


def build_container_agent_spec(
    agent: dict[str, Any],
    cfg: dict[str, Any],
    *,
    run_id: str,
    gen: int,
    server_url: str,
    proxy_url: str,
    agent_token: str,
    proxy_token: str,
    deadline: float,
    has_git: bool | None = None,
    compute_overrides: dict[str, Any] | None = None,
    log_path: Path | None = None,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, Any]:
    """Build a container agent spec for HarborSandbox backends."""
    forbidden_env = forbidden_proxy_env(cfg)
    container_env = build_agent_env(
        agent, cfg, server_url=server_url, proxy_url=proxy_url, agent_token=agent_token, proxy_token=proxy_token,
        deadline=deadline, has_git=has_git, reset_to=reset_to, fresh_session=fresh_session,
    )
    check_agent_env(container_env, extra_forbidden=forbidden_env)
    spec: dict[str, Any] = {
        "cmd": list(agent.get("cmd") or ("python3", "-m", "swarmory.worker")),
        "env": container_env,
        "net": allowlist_hosts(server_url, proxy_url),
        "no_web": bool(cfg.get("no_web", False)),
        "tags": {"run": run_id, "role": "agent", "agent": agent["name"], "team": agent.get("team", "default"), "gen": str(gen)},
        "timeout": max(60, int(max(0.0, deadline - time.time())) + 300),
    }
    if log_path is not None:
        spec["log_path"] = str(log_path)
    if sb_cfg := dict(cfg.get("sandbox") or {}):
        spec["sandbox"] = sb_cfg
    if eff_res := merge_agent_resources(agent, compute_overrides):
        spec["resources"] = eff_res
    if forbidden_env:
        spec["forbidden_env"] = forbidden_env
    return spec


async def reconcile_exits(
    sandbox: Any,
    sandbox_ids: dict[str, str],
    live_ids: set[str],
    *,
    max_restarts: int,
    restart_counts: dict[str, int],
    exited_clean: set[str],
    restart_fn: Any,
    can_restart: Any,
    snapshot_ids: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Shared exit reconciliation for local and Modal agent supervisors: mark clean exits or restart up to max_restarts."""
    restarted: list[str] = []
    exited: list[str] = []
    items = list(snapshot_ids.items()) if snapshot_ids is not None else list(sandbox_ids.items())
    for name, sid in items:
        if sid in live_ids or sandbox_ids.get(name) != sid:
            continue
        del sandbox_ids[name]
        rc = await asyncio.to_thread(sandbox.poll_exit, sid) if hasattr(sandbox, "poll_exit") else 0
        if rc == 0:
            exited_clean.add(name)
            exited.append(name)
        else:
            restart_counts[name] = restart_counts.get(name, 0) + 1
            if restart_counts[name] <= max_restarts and can_restart(name):
                await restart_fn(name)
                restarted.append(name)
            else:
                exited.append(name)
    return restarted, exited


def preflight(
    design: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    sandbox_kind: str = "local",
    agent_env: dict[str, str] | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    check_cli: bool = False,
    max_containers_proxy: int | None = None,
    verify_keys: bool = False,
) -> dict[str, Any]:
    """Fast 2-second preflight check: validates sandbox, agents, harnesses, routes, credentials, and OAuth caps."""
    if agent_env:
        try:
            check_agent_env(agent_env)
        except ValueError as exc:
            raise PreflightError(str(exc)) from None

    if sandbox_kind != "local":
        from swarmory.sandboxes.harbor import harbor_env_names

        valid_harbor = harbor_env_names()
        if sandbox_kind not in valid_harbor:
            raise PreflightError(f"unknown sandbox kind {sandbox_kind!r} (expected 'local' or a Harbor backend such as 'docker' or 'modal')")
    norm_kind = sandbox_kind

    agents = design.get("agents")
    if agents is None:
        from swarmory.config import expand_agents
        agents = expand_agents(design)
    if not agents:
        raise PreflightError("design must define at least one agent")

    host_env = dict(os.environ) if env is None else dict(env)
    warnings: list[str] = []
    sandbox_cfg = design.get("sandbox")
    if isinstance(sandbox_cfg, dict):
        if isinstance(sb_env := sandbox_cfg.get("env"), dict) and sb_env:
            try:
                check_agent_env(sb_env)
            except ValueError as exc:
                raise PreflightError(str(exc)) from None
        if norm_kind == "local":
            container_only = [k for k in ("image", "apt", "pip", "run", "cpu", "memory", "gpu") if sandbox_cfg.get(k) not in (None, [], {})]
            if container_only:
                warnings.append(f"local sandbox ignores container-only [sandbox] keys: {', '.join(container_only)}")

    if norm_kind == "docker" and (env is None or verify_keys):
        if not shutil.which("docker"):
            raise PreflightError("docker sandbox requires 'docker' on PATH")

    if norm_kind == "modal" and (env is None or verify_keys):
        has_modal_env = bool((host_env.get("MODAL_TOKEN_ID") or "").strip() and (host_env.get("MODAL_TOKEN_SECRET") or "").strip())
        cfg_path = (host_env.get("MODAL_CONFIG_PATH") or "").strip()
        home = _env_home(host_env, allow_default_home=(env is None))
        modal_toml = Path(cfg_path).expanduser() if cfg_path else ((home / ".modal.toml") if home else None)
        if not has_modal_env and not (modal_toml is not None and modal_toml.is_file()):
            raise PreflightError("Modal sandbox requires MODAL_TOKEN_ID/MODAL_TOKEN_SECRET or ~/.modal.toml")

    oauth_agents = 0
    seen_names: set[str] = set()
    pinged: set[str] = set()

    for agent in agents:
        aname = agent.get("name", "")
        if not isinstance(aname, str) or not AGENT_NAME_RE.match(aname) or ".." in aname:
            raise PreflightError(f"invalid agent name {aname!r}")
        if aname in seen_names:
            raise PreflightError(f"duplicate agent name {aname!r}")
        seen_names.add(aname)

        hname = agent.get("harness")
        if not hname:
            continue
        h_cls = BUILTIN_HARNESSES.get(hname)
        if h_cls is None:
            raise PreflightError(f"agent {aname!r}: unknown harness {hname!r}")
        h = h_cls() if isinstance(h_cls, type) else h_cls

        if check_cli and norm_kind == "local" and getattr(h, "cli", None) and not shutil.which(h.cli):
            raise PreflightError(f"agent {aname!r}: CLI {h.cli!r} not found on PATH")
        if hname == "mock":
            continue

        model = agent.get("model") or ""
        prov = agent.get("provider") or (model_provider(model) if model else None)
        if prov == "gemini":
            prov = "google"
        route = _route_for_provider(prov) if prov else None
        if prov:
            if route is None and not upstream_proxy:
                raise PreflightError(f"agent {aname!r}: unsupported model provider {prov!r} for model {model!r}")
            provs = frozenset(getattr(h, "providers", ()) or ())
            if provs and prov not in provs and not (upstream_proxy and "openai" in provs):
                raise PreflightError(f"agent {aname!r}: harness {hname!r} does not support provider {prov!r} (model {model!r})")

        if upstream_proxy or route is None:
            continue

        login_var = getattr(route, "login_var", None)
        if subscription and login_var:
            oauth_agents += 1
            if login_var == "CODEX_AUTH_JSON":
                if err := resolve_codex_auth(host_env, allow_default_home=(env is None))[1]:
                    raise PreflightError(f"agent {aname!r}: {err}")
            elif not (host_env.get(login_var) or "").strip():
                raise PreflightError(f"agent {aname!r}: OAuth subscription mode requires {login_var} in proxy environment")
        elif getattr(route, "require_key", True):
            env_keys = route.env_keys
            found = next(((host_env.get(k) or "").strip() for k in env_keys if (host_env.get(k) or "").strip()), "")
            if not found:
                raise PreflightError(f"agent {aname!r}: missing API key for provider {prov!r} (set {' or '.join(env_keys)})")
            if verify_keys and prov not in pinged:
                pinged.add(prov)
                _ping_provider_key(prov, found, env=host_env)

    if subscription:
        raw_lim = (design.get("limits") or {}).get("max_oauth_agents")
        try:
            max_oauth = resolve_max_oauth_agents(host_env, limit=raw_lim)
        except Exception as exc:
            raise PreflightError(str(exc)) from exc
        if max_oauth is not None and oauth_agents > max_oauth:
            raise PreflightError(
                f"OAuth subscription mode supports at most {max_oauth} agents (got {oauth_agents}); "
                "set [limits] max_oauth_agents, --max-oauth-agents, or SWARMORY_MAX_OAUTH_AGENTS (0 for unlimited)"
            )
    if subscription and oauth_agents > 0 and max_containers_proxy is not None and max_containers_proxy != 1:
        raise PreflightError(f"OAuth subscription mode requires proxy max_containers=1 (got {max_containers_proxy})")

    return {"ok": True, "sandbox_kind": norm_kind, "agent_count": len(agents), "oauth_agents": oauth_agents, "warnings": warnings}


class AsyncLauncher:
    """Async reconcile launcher: bounded-concurrency waves, heartbeat liveness, and live op.* reconciliation."""

    def __init__(
        self,
        runtime: Any,
        sandbox: Any,
        *,
        server_url: str,
        proxy_url: str | None = None,
        agents_root: Path | None = None,
        wave_size: int = 16,
        wave_concurrency: int = 8,
        max_restarts: int = 5,
        heartbeat_timeout: float = 120.0,
        reconcile_interval: float = 0.25,
        run_timeout_seconds: float | None = None,
    ) -> None:
        self.rt = runtime
        self.sandbox = sandbox
        self.server_url = server_url.rstrip("/")
        self.proxy_url = (proxy_url or f"{self.server_url}/model").rstrip("/")
        self.agents_root = Path(agents_root) if agents_root else (self.rt.folder / "agents")
        self.wave_size = max(1, int(wave_size))
        self.wave_concurrency = max(1, int(wave_concurrency))
        self.max_restarts = max(0, int(max_restarts))
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.reconcile_interval = max(0.02, float(reconcile_interval))
        self.run_timeout_seconds = run_timeout_seconds

        self.run_id: str = str(self.rt.config.get("run_id") or self.rt.folder.name)
        self.sandbox_ids: dict[str, str] = {}
        self.agent_gens: dict[str, int] = {}
        self.restart_counts: dict[str, int] = {}
        self.exited_clean: set[str] = set()
        self.stale_agents: set[str] = set()
        self._stop_event = asyncio.Event()
        self._op_lock = asyncio.Lock()
        self._agent_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._op_sem = asyncio.Semaphore(self.wave_concurrency)

    def _write_local_agent_files(self, agent: dict[str, Any]) -> tuple[Path, Path]:
        name = agent["name"]
        adir = self.agents_root / name
        ahome = adir / "home"
        adir.mkdir(parents=True, exist_ok=True)
        ahome.mkdir(parents=True, exist_ok=True)
        os.chmod(ahome, 0o700)
        tok_file = adir / ".agent_token"
        with os.fdopen(os.open(tok_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(self.rt.agent_token(name))
        os.chmod(tok_file, 0o600)
        return adir, tok_file

    def _compute_overrides(self, name: str) -> dict[str, Any]:
        ext = self.rt.exts.by_name.get("compute")
        return dict(ext.resources_for(name) or {}) if ext is not None and callable(getattr(ext, "resources_for", None)) else {}

    def _epilogue_agents(self) -> tuple[set[str], float]:
        agents: set[str] = set()
        max_sec = 0.0
        for ext in self.rt.exts.list:
            fn = getattr(ext, "epilogue_agents", None)
            if callable(fn):
                agents.update(str(a) for a in (fn(self.rt) or ()))
            sfn = getattr(ext, "epilogue_seconds", None)
            if callable(sfn):
                max_sec = max(max_sec, float(sfn(self.rt) or 0.0))
        return agents, max_sec

    def build_agent_spec(
        self,
        agent: dict[str, Any],
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> dict[str, Any]:
        name = agent["name"]
        gen = int(self.rt.sessions.get(name, 1))
        has_git = "git" in self.rt.exts.by_name
        ep_agents, ep_sec = self._epilogue_agents()
        boot_pad = 180.0 if self.sandbox.kind != "local" else 0.0
        extra_pad = (ep_sec + 60.0) if (name in ep_agents and ep_sec > 0) else 0.0
        deadline = time.time() + float(self.run_timeout_seconds or 3600.0) + boot_pad + extra_pad
        compute_overrides = self._compute_overrides(name)
        if self.sandbox.kind != "local":
            adir = self.agents_root / name
            adir.mkdir(parents=True, exist_ok=True)
            return build_container_agent_spec(
                agent, self.rt.config, run_id=self.run_id, gen=gen, server_url=self.server_url, proxy_url=self.proxy_url,
                agent_token=self.rt.agent_token(name), proxy_token=self.rt.proxy_token(name), deadline=deadline,
                has_git=has_git, compute_overrides=compute_overrides, log_path=adir / "worker.log",
                reset_to=reset_to, fresh_session=fresh_session,
            )

        forbidden_env = forbidden_proxy_env(self.rt.config)
        adir, tok_file = self._write_local_agent_files(agent)
        local_env = {k: v for k, v in os.environ.items() if k in SAFE_LOCAL_ENV and k != "HOME"}
        local_env.update(filter_sandbox_env((self.rt.config.get("sandbox") or {}).get("env"), extra_forbidden=forbidden_env))
        local_env.update(
            build_agent_env(
                agent, self.rt.config, server_url=self.server_url, proxy_url=self.proxy_url,
                agent_token=self.rt.agent_token(name), proxy_token=self.rt.proxy_token(name),
                deadline=deadline, has_git=has_git, reset_to=reset_to, fresh_session=fresh_session,
            ),
            HOME=str(adir / "home"), SWARMORY_DIR=str(adir), SWARMORY_TOKEN_FILE=str(tok_file),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        if not has_git and (raw_seed := self.rt.config.get("seed_path")) and Path(str(raw_seed)).is_dir():
            local_env.setdefault("SWARMORY_WORKDIR", str(Path(str(raw_seed)).resolve()))
        check_agent_env(local_env, extra_forbidden=forbidden_env)
        cmd = [str(c).format(python=sys.executable) for c in agent["cmd"]] if agent.get("cmd") else [sys.executable, "-m", "swarmory.worker"]
        spec: dict[str, Any] = {
            "cmd": cmd, "cwd": str(adir), "env": local_env,
            "net": allowlist_hosts(self.server_url, self.proxy_url),
            "tags": {"run": self.run_id, "role": "agent", "agent": name, "team": agent.get("team", "default"), "gen": str(gen)},
            "log_path": str(adir / "worker.log"),
        }
        if eff_res := merge_agent_resources(agent, compute_overrides):
            spec["resources"] = eff_res
        return spec

    def _is_runnable(self, agent: dict[str, Any]) -> bool:
        return bool(agent.get("harness") or agent.get("cmd"))

    async def start_agent(self, name: str, *, reset_to: str | None = None, fresh_session: bool = False) -> str | None:
        agent = self.rt.agents.get(name)
        if agent is None or not self._is_runnable(agent) or self.rt.agent_states.get(name) == "removed" or self.rt.ended or self._stop_event.is_set():
            return None
        sid = await self.sandbox.start(self.build_agent_spec(agent, reset_to=reset_to, fresh_session=fresh_session))
        if self.rt.ended or self._stop_event.is_set() or self.rt.agent_states.get(name) == "removed":
            with contextlib.suppress(Exception):
                await self.sandbox.stop(sid)
            return None
        self.sandbox_ids[name] = sid
        self.agent_gens[name] = int(self.rt.sessions.get(name, 1))
        self.stale_agents.discard(name)
        return sid

    async def stop_agent(self, name: str) -> None:
        if sid := self.sandbox_ids.pop(name, None):
            with contextlib.suppress(Exception):
                await self.sandbox.stop(sid)
        for item in await self.sandbox.list_live({"run": self.run_id, "role": "agent", "agent": name}):
            with contextlib.suppress(Exception):
                await self.sandbox.stop(item["id"])

    async def restart_agent(self, name: str, *, reset_to: str | None = None, fresh_session: bool = False) -> str | None:
        await self.stop_agent(name)
        self.exited_clean.discard(name)
        self.stale_agents.discard(name)
        return await self.start_agent(name, reset_to=reset_to, fresh_session=fresh_session)

    async def start_waves(self) -> list[str]:
        runnable = [
            n for n, a in sorted(self.rt.agents.items())
            if self._is_runnable(a) and self.rt.agent_states.get(n) != "removed" and n not in self.sandbox_ids
        ]
        started: list[str] = []
        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _launch(n: str) -> str | None:
            async with self._agent_locks[n]:
                async with sem:
                    return await self.start_agent(n)

        for off in range(0, len(runnable), self.wave_size):
            if self.rt.ended or self._stop_event.is_set():
                break
            res = await asyncio.gather(*(_launch(n) for n in runnable[off : off + self.wave_size]))
            started.extend(sid for sid in res if sid)
        return started

    async def reconcile_op(self, ev: Any) -> None:
        """Reconcile a committed `op.*` event (callback hook for `server.py:handle_op`)."""
        kind, body = ev.kind, ev.body
        if kind == "op.stop":
            await self.stop_all()
            return
        if kind == "op.add":
            name = body["agent"]["name"]
            if self._stop_event.is_set() or self.rt.ended:
                return
            async with self._agent_locks[name]:
                async with self._op_sem:
                    await self.start_agent(name)
        elif kind == "op.remove":
            name = body["agent"]
            async with self._agent_locks[name]:
                await self.stop_agent(name)
        elif kind == "op.restart":
            name = body["agent"]
            if self._stop_event.is_set() or self.rt.ended:
                return
            async with self._agent_locks[name]:
                async with self._op_sem:
                    await self.restart_agent(name, reset_to=body.get("reset_to"), fresh_session=bool(body.get("fresh_session")))

    async def apply_op(self, req: dict[str, Any]) -> Any:
        """Apply an operator command (`add`, `remove`, `restart`, `budget`, `steer`, `stop`) and reconcile sandboxes."""
        ev = self.rt.op(req)
        await self.reconcile_op(ev)
        return ev

    async def check_liveness(self, now: float | None = None) -> dict[str, Any]:
        """Reconcile sandbox exits, live op.add/op.restart session bumps, and heartbeat staleness."""
        async with self._op_lock:
            return await self._check_liveness_locked(now)

    async def _check_liveness_locked(self, now: float | None = None) -> dict[str, Any]:
        cur = time.time() if now is None else float(now)
        snap_ids = {n: s for n, s in self.sandbox_ids.items() if not self._agent_locks[n].locked()}
        live_ids = {item["id"] for item in await self.sandbox.list_live({"run": self.run_id, "role": "agent"})}
        restarted: list[str] = []
        exited: list[str] = []
        newly_stale: list[str] = []

        for name, agent in list(self.rt.agents.items()):
            if not self._is_runnable(agent) or self.rt.ended or self._stop_event.is_set() or self._agent_locks[name].locked():
                continue
            async with self._agent_locks[name]:
                if self.rt.ended or self._stop_event.is_set():
                    break
                if self.rt.agent_states.get(name, "waiting") == "removed":
                    if name in self.sandbox_ids:
                        await self.stop_agent(name)
                    continue
                cur_gen = int(self.rt.sessions.get(name, 1))
                if name in self.sandbox_ids and cur_gen > self.agent_gens.get(name, 0):
                    await self.restart_agent(name)
                    restarted.append(name)
                elif name not in self.sandbox_ids and name not in self.exited_clean and self.restart_counts.get(name, 0) <= self.max_restarts:
                    if name not in self.agent_gens or cur_gen > self.agent_gens.get(name, 0):
                        await self.start_agent(name)
                        restarted.append(name)

        check_ids = {n: s for n, s in snap_ids.items() if not self._agent_locks[n].locked() and self.sandbox_ids.get(n) == s}

        async def _locked_restart(n: str) -> str | None:
            async with self._agent_locks[n]:
                return await self.start_agent(n)

        exit_restarted, exited = await reconcile_exits(
            self.sandbox, self.sandbox_ids, live_ids,
            max_restarts=self.max_restarts, restart_counts=self.restart_counts, exited_clean=self.exited_clean,
            restart_fn=_locked_restart,
            can_restart=lambda n: not self.rt.ended and not self._stop_event.is_set() and not self._agent_locks[n].locked(),
            snapshot_ids=check_ids,
        )
        restarted.extend(exit_restarted)
        if self.heartbeat_timeout > 0:
            for name in list(self.sandbox_ids):
                hb = self.rt.heartbeats.get(name, self.rt.started_at)
                if (cur - hb) >= self.heartbeat_timeout:
                    if name not in self.stale_agents:
                        self.stale_agents.add(name)
                        newly_stale.append(name)
                else:
                    self.stale_agents.discard(name)

        return {"live": len(self.sandbox_ids), "restarted": restarted, "exited": exited, "stale": newly_stale}

    async def _stop_all_locked(self) -> None:
        ids = list(dict.fromkeys([*self.sandbox_ids.values(), *(i["id"] for i in await self.sandbox.list_live({"run": self.run_id, "role": "agent"}))]))
        self.sandbox_ids.clear()
        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _stop(sid: str) -> None:
            async with sem:
                with contextlib.suppress(Exception):
                    await self.sandbox.stop(sid)

        if ids:
            await asyncio.gather(*(_stop(sid) for sid in ids))
        if callable(getattr(self.sandbox, "close", None)):
            with contextlib.suppress(Exception):
                self.sandbox.close()

    async def stop_all(self) -> None:
        self._stop_event.set()
        async with self._op_lock:
            for lock in list(self._agent_locks.values()):
                async with lock:
                    pass
            await self._stop_all_locked()

    async def _run_extension_epilogues(self) -> None:
        ep_exts = [ext for ext in self.rt.exts.list if callable(getattr(ext, "run_epilogue", None))]
        if not ep_exts:
            return
        ep_agents, _ = self._epilogue_agents()
        non_ep = [n for n in list(self.sandbox_ids) if n not in ep_agents]
        if non_ep:
            await asyncio.gather(*(self.stop_agent(n) for n in non_ep), return_exceptions=True)
        for ext in ep_exts:
            try:
                await ext.run_epilogue(self, self.rt)
            except Exception:
                logger.exception("extension %s run_epilogue failed", getattr(ext, "name", ext))

    async def run(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.run_timeout_seconds
        tick_interval = float(self.rt.tick_cfg.get("interval_seconds", 30))
        last_tick = time.monotonic()
        last_seen_tick = self.rt.tick
        try:
            await self.start_waves()
            deadline = (time.monotonic() + float(eff_timeout)) if eff_timeout is not None else None
            while not self.rt.ended and not self._stop_event.is_set():
                await asyncio.sleep(self.reconcile_interval)
                if self.rt.tick != last_seen_tick:
                    last_seen_tick = self.rt.tick
                    last_tick = time.monotonic()
                elif self.rt.tick_driver == "timer" and not self.rt.ended and (time.monotonic() - last_tick) >= tick_interval:
                    last_tick = time.monotonic()
                    self.rt.step_tick()
                    last_seen_tick = self.rt.tick
                await self.check_liveness()
                active = [n for n, a in self.rt.agents.items() if self._is_runnable(a) and self.rt.agent_states.get(n) != "removed"]
                if active and all(n not in self.sandbox_ids and (n in self.exited_clean or self.restart_counts.get(n, 0) > self.max_restarts) for n in active):
                    self.rt.end("completed")
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    await self._run_extension_epilogues()
                    self.rt.end("timeout")
                    break
        finally:
            await self.stop_all()
        return {"run_id": self.run_id, "ended": self.rt.ended, "tick": self.rt.tick, "exited_clean": sorted(self.exited_clean), "restarts": dict(self.restart_counts)}
