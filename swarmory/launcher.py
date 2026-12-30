"""Async reconcile launcher: 2s preflight, wave startup, heartbeat liveness, and live op.* reconciliation."""
from __future__ import annotations

import asyncio
from collections import defaultdict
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
from swarmory.harnesses import get_harness
from swarmory.proxy.credentials import OAUTH_HARNESSES, ROUTES, resolve_codex_auth, resolve_max_oauth_agents
from swarmory.models import model_provider, strip_provider
from swarmory.proxy.usage import load_pricing_catalog, lookup_price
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
    git_enabled: bool,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, str]:
    raw_setup = dict(agent["setup"]) if isinstance(agent.get("setup"), dict) else (agent.get("setup") if agent.get("setup") is not None else None)
    if agent.get("mcp_servers"):
        base_setup = dict(raw_setup) if isinstance(raw_setup, dict) else {}
        base_mcp = dict(base_setup.get("mcp_servers")) if isinstance(base_setup.get("mcp_servers"), dict) else {}
        base_setup["mcp_servers"] = {**base_mcp, **agent["mcp_servers"]}
        raw_setup = base_setup
    env: dict[str, str] = {
        "SWARMORY_SERVER_URL": server_url, "SWARMORY_PROXY_URL": proxy_url,
        "SWARMORY_TOKEN": agent_token, "SWARMORY_PROXY_TOKEN": proxy_token,
        "SWARMORY_AGENT": agent["name"], "SWARMORY_TEAM": agent.get("team", "default"),
        "SWARMORY_BRANCH": agent.get("branch", "main"),
        "SWARMORY_HARNESS": str(agent.get("harness") or ""), "SWARMORY_MODEL": strip_provider(agent.get("model")),
        "SWARMORY_HAS_GIT": "1" if git_enabled else "0",
        "SWARMORY_GUIDE": f"{server_url}/guide",
        "SWARMORY_ARGS": json.dumps(agent.get("args") or {}),
        "SWARMORY_RESUME": "0" if agent.get("resume") is False else "1",
        "SWARMORY_SETUP": json.dumps(raw_setup) if raw_setup is not None else "",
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
    git_enabled: bool,
    compute_overrides: dict[str, Any] | None = None,
    log_path: Path | None = None,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, Any]:
    """Build a container agent spec for HarborSandbox backends."""
    container_env = build_agent_env(
        agent, cfg, server_url=server_url, proxy_url=proxy_url, agent_token=agent_token, proxy_token=proxy_token,
        deadline=deadline, git_enabled=git_enabled, reset_to=reset_to, fresh_session=fresh_session,
    )
    check_agent_env(container_env)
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
    return spec


def preflight(
    design: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    sandbox_kind: str = "local",
    agent_env: dict[str, str] | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    check_cli: bool = False,
    verify_keys: bool = False,
    proxy_routes: dict[str, str] | None = None,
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
            container_only = [k for k in ("image", "apt", "pip", "run", "cpu", "memory", "gpu", "container_mode") if sandbox_cfg.get(k) not in (None, [], {})]
            if container_only:
                warnings.append(f"local sandbox ignores container-only [sandbox] keys: {', '.join(container_only)}")
        elif sandbox_cfg.get("container_mode") == "shared-container" and any(a.get("resources") for a in agents):
            warnings.append("shared-container mode uses [sandbox] resources for the shared container and ignores per-agent [agent.resources]")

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

    try:
        prices = load_pricing_catalog(design.get("prices"))
    except ValueError as exc:
        raise PreflightError(str(exc)) from None
    team_caps = {t["name"] for t in design.get("teams", []) if "usd" in t.get("budget", {})}
    oauth_by_prov: dict[str, int] = {}
    seen_names: set[str] = set()
    checked_providers: set[str] = set()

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
        try:
            h = get_harness(hname)
        except (KeyError, ValueError, FileNotFoundError, ImportError, AttributeError) as exc:
            raise PreflightError(f"agent {aname!r}: unknown harness {hname!r} ({exc})") from None

        if check_cli and norm_kind == "local" and getattr(h, "cli", None) and not shutil.which(h.cli):
            raise PreflightError(f"agent {aname!r}: CLI {h.cli!r} not found on PATH")
        if hname == "mock" or not h.providers or "mock" in h.providers:
            continue

        model = agent.get("model") or ""
        prov = agent.get("provider") or model_provider(model) or h.providers[0]
        if prov == "gemini":
            prov = "google"
        if (upstream_proxy or (proxy_routes or {}).get("openai") == "self_hosted") and "openai" in h.providers:
            if subscription:
                raise PreflightError("Codex cannot use --upstream-proxy and --subscription together")
            continue
        route = _route_for_provider(prov)
        if route is None:
            raise PreflightError(f"agent {aname!r}: unsupported model provider {prov!r} for model {model!r}")
        if prov not in h.providers or (model_provider(model) and model_provider(model) != prov):
            raise PreflightError(f"agent {aname!r}: harness {hname!r} does not support provider {prov!r} (model {model!r})")
        if lookup_price(prices, model) is None:
            msg = f"agent {aname!r}: model {model or '(harness default)'!r} has no known price"
            if ("usd" in design.get("budget", {}) or "usd" in agent.get("budget", {})
                    or agent.get("team", "default") in team_caps):
                raise PreflightError(f"{msg}. A USD limit requires a priced model or a [prices] entry")
            warnings.append(f"{msg}. Token usage will still be tracked")

        login_var = getattr(route, "login_var", None)
        if proxy_routes is not None:
            # A split coordinator only knows the modes available on the proxy.
            if proxy_routes.get(prov) == "oauth" and hname in OAUTH_HARNESSES:
                oauth_by_prov[prov] = oauth_by_prov.get(prov, 0) + 1
            elif proxy_routes.get(prov) != "api":
                raise PreflightError(f"agent {aname!r}: proxy has no route for {prov!r}")
            continue
        if subscription and login_var and hname in OAUTH_HARNESSES:
            oauth_by_prov[prov] = oauth_by_prov.get(prov, 0) + 1
            if login_var == "CODEX_AUTH_JSON":
                if err := resolve_codex_auth(host_env, allow_default_home=(env is None), require_tokens=True)[1]:
                    raise PreflightError(f"agent {aname!r}: {err}")
            elif not (host_env.get(login_var) or "").strip():
                raise PreflightError(f"agent {aname!r}: OAuth subscription mode requires {login_var} in proxy environment")
        elif route.require_key:
            if subscription and prov not in checked_providers:
                warnings.append(f"{hname} uses {prov} API credentials even with --subscription")
            env_keys = route.env_keys
            found = next(((host_env.get(k) or "").strip() for k in env_keys if (host_env.get(k) or "").strip()), "")
            if not found:
                raise PreflightError(f"agent {aname!r}: missing API key for provider {prov!r} (set {' or '.join(env_keys)})")
            if verify_keys and prov not in checked_providers:
                _ping_provider_key(prov, found, env=host_env)
            checked_providers.add(prov)

    oauth_agents = sum(oauth_by_prov.values())
    if subscription or oauth_agents:
        raw_lim = (design.get("limits") or {}).get("max_oauth_agents")
        try:
            max_oauth = resolve_max_oauth_agents(host_env, limit=raw_lim)
        except Exception as exc:
            raise PreflightError(str(exc)) from exc
        for p_name, p_cnt in oauth_by_prov.items():
            if max_oauth is not None and p_cnt > max_oauth:
                raise PreflightError(
                    f"OAuth subscription mode supports at most {max_oauth} agents per provider ({p_name} got {p_cnt}); "
                    "set [limits] max_oauth_agents, --max-oauth-agents, or SWARMORY_MAX_OAUTH_AGENTS (0 for unlimited)"
                )

    return {"ok": True, "sandbox_kind": norm_kind, "agent_count": len(agents), "oauth_agents": oauth_agents, "warnings": warnings}


def bind_roster_validation(runtime: Any, **options: Any) -> None:
    """Use launch admission for live additions with the current budget scopes."""
    def validate(agents: list[dict[str, Any]]) -> None:
        caps = runtime.budgets.limits
        teams = [{"name": name, "budget": caps.get(f"team/{name}", {})} for name in runtime.teams]
        roster = [{**a, "budget": caps.get(f"agent/{a['name']}", a.get("budget", {}))} for a in agents]
        preflight({**runtime.config, "agents": roster, "teams": teams, "budget": caps.get("run", {})}, **options)

    runtime.validate_roster = validate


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
        reconcile_interval: float = 0.25,
        run_timeout_seconds: float | None = None,
        stop_when_idle: bool | None = None,
        idle_grace_seconds: float | None = None,
    ) -> None:
        self.rt = runtime
        self.sandbox = sandbox
        self.server_url = server_url.rstrip("/")
        self.proxy_url = (proxy_url or self.server_url).rstrip("/")
        self.agents_root = Path(agents_root) if agents_root else (self.rt.folder / "agents")
        self.wave_size = max(1, int(wave_size))
        self.wave_concurrency = max(1, int(wave_concurrency))
        self.max_restarts = max(0, int(max_restarts))
        self.reconcile_interval = max(0.02, float(reconcile_interval))
        self.run_timeout_seconds = run_timeout_seconds
        self.stop_when_idle = bool(self.rt.config.get("stop_when_idle", False)) if stop_when_idle is None else bool(stop_when_idle)
        raw_grace = self.rt.config.get("idle_grace_seconds", 2.0) if idle_grace_seconds is None else idle_grace_seconds
        self.idle_grace_seconds = max(0.0, float(raw_grace))

        self.run_id: str = str(self.rt.config.get("run_id") or self.rt.folder.name)
        self._running: dict[str, tuple[int, str]] = {}
        self._closed = False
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

    def _resource_overrides(self, name: str) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for ext in self.rt.exts.list:
            if callable(fn := getattr(ext, "resources_for", None)):
                if ov := fn(name):
                    merged.update(ov)
        return merged

    def build_agent_spec(
        self,
        agent: dict[str, Any],
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> dict[str, Any]:
        name = agent["name"]
        gen = int(self.rt.sessions.get(name, 1))
        git_enabled = self.rt.ext("git") is not None
        boot_pad = 180.0 if self.sandbox.kind != "local" else 0.0
        deadline = time.time() + float(self.run_timeout_seconds or 3600.0) + boot_pad
        compute_overrides = self._resource_overrides(name)
        if self.sandbox.kind != "local":
            adir = self.agents_root / name
            adir.mkdir(parents=True, exist_ok=True)
            return build_container_agent_spec(
                agent, self.rt.config, run_id=self.run_id, gen=gen, server_url=self.server_url, proxy_url=self.proxy_url,
                agent_token=self.rt.agent_token(name), proxy_token=self.rt.proxy_token(name), deadline=deadline,
                git_enabled=git_enabled, compute_overrides=compute_overrides, log_path=adir / "worker.log",
                reset_to=reset_to, fresh_session=fresh_session,
            )

        adir, tok_file = self._write_local_agent_files(agent)
        local_env = {k: v for k, v in os.environ.items() if k in SAFE_LOCAL_ENV and k != "HOME"}
        local_env.update(filter_sandbox_env((self.rt.config.get("sandbox") or {}).get("env")))
        local_env.update(
            build_agent_env(
                agent, self.rt.config, server_url=self.server_url, proxy_url=self.proxy_url,
                agent_token=self.rt.agent_token(name), proxy_token=self.rt.proxy_token(name),
                deadline=deadline, git_enabled=git_enabled, reset_to=reset_to, fresh_session=fresh_session,
            ),
            HOME=str(adir / "home"), SWARMORY_DIR=str(adir), SWARMORY_TOKEN_FILE=str(tok_file),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        if (self.rt.config.get("sandbox") or {}).get("shared_workdir"):
            workdir = Path(self.rt.config["project_dir"])
            if not workdir.is_dir():
                raise ValueError(f"Shared project directory missing: {workdir}")
            local_env["SWARMORY_WORKDIR"] = str(workdir)
        check_agent_env(local_env)
        cmd = [str(c).replace("{python}", sys.executable) for c in agent["cmd"]] if agent.get("cmd") else [sys.executable, "-m", "swarmory.worker"]
        spec: dict[str, Any] = {
            "cmd": cmd, "cwd": local_env.get("SWARMORY_WORKDIR", str(adir)), "env": local_env,
            "net": allowlist_hosts(self.server_url, self.proxy_url),
            "tags": {"run": self.run_id, "role": "agent", "agent": name, "team": agent.get("team", "default"), "gen": str(gen)},
            "log_path": str(adir / "worker.log"),
        }
        if eff_res := merge_agent_resources(agent, compute_overrides):
            spec["resources"] = eff_res
        return spec

    def _is_runnable(self, agent: dict[str, Any]) -> bool:
        return bool(agent.get("harness") or agent.get("cmd"))

    @property
    def sandbox_ids(self) -> dict[str, str]:
        return {name: sid for name, (_, sid) in self._running.items()}

    @property
    def exited_clean(self) -> set[str]:
        return {n for n, state in self.rt.agent_states.items() if state == "exited"}

    async def _reconcile(self, name: str, missing: str | None = None) -> str | None:
        """Converge on the current session. Only this path starts a worker."""
        async with self._agent_locks[name], self._op_sem:
            while not self._stop_event.is_set() and not self.rt.ended:
                agent = self.rt.agents[name]
                generation = self.rt.sessions[name]
                running = self._running.get(name)
                if running:
                    gen, sid = running
                    if gen == generation and sid != missing:
                        return None
                    code = await asyncio.to_thread(self.sandbox.poll_exit, sid) if sid == missing else None
                    await self.sandbox.stop(sid)
                    del self._running[name]
                    if gen == self.rt.sessions[name] and not self.rt.ended and not self._stop_event.is_set():
                        attempt = self.rt.worker_exits.get(name, {}).get("attempt", 0) + 1
                        self.rt.append("core", "sys.worker_exit", {
                            "agent": name, "session": gen, "attempt": attempt, "exit_code": code,
                            "retry": code != 0 and attempt <= self.max_restarts,
                        }, key=f"#exit:{name}:{gen}", team=agent["team"])
                    missing = None
                    continue

                if not self._is_runnable(agent) or self.rt.agent_states[name] not in ("waiting", "working"):
                    return None
                spec = self.build_agent_spec(agent, **self.rt.session_options[name])
                spec["env"]["SWARMORY_LAST_TURN"] = str(self.rt.turns.get(name, 0))
                spec["env"]["SWARMORY_LAST_CURSOR"] = str(self.rt.turn_cursors.get(name, 0))
                sid = await self.sandbox.start(spec)
                self._running[name] = (generation, sid)
                if generation == self.rt.sessions[name] and not self.rt.ended and not self._stop_event.is_set():
                    return sid
                # A newer command arrived during start. Never label the old
                # process with the new generation, even for one liveness scan.
                await self.sandbox.stop(sid)
                del self._running[name]
        return None

    async def start_waves(self) -> list[str]:
        names = sorted(n for n, a in self.rt.agents.items() if self._is_runnable(a))
        started: list[str] = []
        for off in range(0, len(names), self.wave_size):
            if self.rt.ended or self._stop_event.is_set():
                break
            wave = names[off:off + self.wave_size]
            results = await asyncio.gather(*(self._reconcile(n) for n in wave))
            started.extend(sid for sid in results if sid)
        return started

    async def reconcile_op(self, ev: Any) -> None:
        if ev.kind == "op.stop":
            await self.stop_all()
        elif ev.kind in ("op.add", "op.restart", "op.remove"):
            agent = ev.body["agent"]
            await self._reconcile(agent["name"] if ev.kind == "op.add" else agent)

    async def apply_op(self, req: dict[str, Any]) -> Any:
        ev = self.rt.op(req)
        await self.reconcile_op(ev)
        return ev

    async def check_liveness(self) -> dict[str, Any]:
        async with self._op_lock:
            snapshot = self.sandbox_ids
            live = {item["id"] for item in await self.sandbox.list_live({"run": self.run_id, "role": "agent"})}
            names = [n for n in self.rt.agents if not self._agent_locks[n].locked()
                     and (snapshot.get(n) not in live or self._running.get(n, (None,))[0] != self.rt.sessions[n])]
            results = await asyncio.gather(*(self._reconcile(n, snapshot.get(n)) for n in names))
            return {
                "live": len(self._running),
                "restarted": [n for n, sid in zip(names, results) if sid],
                "exited": [n for n in names if n in snapshot and n not in self._running],
            }

    async def stop_all(self) -> None:
        self._stop_event.set()
        async with self._op_lock:
            if self._closed:
                return
            for lock in list(self._agent_locks.values()):
                async with lock:
                    pass
            self._closed = True
            errors: list[BaseException] = []
            ids = set(self.sandbox_ids.values())
            try:
                ids.update(i["id"] for i in await self.sandbox.list_live({"run": self.run_id, "role": "agent"}))
            except Exception as exc:
                errors.append(exc)  # Discovery must never gate cleanup of known IDs.

            async def stop(sid: str) -> None:
                async with self._op_sem:
                    await self.sandbox.stop(sid)

            try:
                results = await asyncio.gather(*(stop(sid) for sid in ids), return_exceptions=True)
                errors.extend(exc for exc in results if isinstance(exc, BaseException))
                self._running.clear()
            finally:
                try:
                    if aclose := getattr(self.sandbox, "aclose", None):
                        await aclose()
                    elif close := getattr(self.sandbox, "close", None):
                        close()
                except Exception as exc:
                    errors.append(exc)
                self.rt.service_errors.extend(f"worker cleanup: {type(exc).__name__}" for exc in errors)
            if errors:
                raise errors[0]

    async def run(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.run_timeout_seconds
        try:
            await self.start_waves()
            deadline = time.monotonic() + float(eff_timeout) if eff_timeout is not None else None
            idle_since: float | None = None
            while not self.rt.ended and not self._stop_event.is_set():
                remaining = deadline - time.monotonic() if deadline is not None else self.reconcile_interval
                if remaining <= 0:
                    self.rt.end("timeout")
                    break
                await asyncio.sleep(min(self.reconcile_interval, remaining))
                if deadline is not None and time.monotonic() >= deadline:
                    self.rt.end("timeout")
                    break
                await self.check_liveness()
                states = [self.rt.agent_states[n] for n, a in self.rt.agents.items()
                          if self._is_runnable(a) and self.rt.sessions[n]]
                if states and all(state in ("exited", "failed") for state in states):
                    failed = states.count("failed")
                    self.rt.end("failed" if failed == len(states) else "partial_failure" if failed else "completed")
                    break
                if self.stop_when_idle and not self.rt.ended:
                    if self.rt.idle_state()["idle"]:
                        now_m = time.monotonic()
                        if idle_since is None:
                            idle_since = now_m
                        elif (now_m - idle_since) >= self.idle_grace_seconds:
                            await self.rt.flush_commits()
                            if self.rt.try_end_idle():
                                break
                            idle_since = None
                    else:
                        idle_since = None
        except BaseException:
            self.rt.end("coordinator_failed")
            raise
        finally:
            await self.stop_all()
        return {
            "run_id": self.run_id, "ended": self.rt.ended, "tick": self.rt.tick,
            "end_reason": self.rt.end_reason, "exited_clean": sorted(self.exited_clean),
            "worker_exits": dict(self.rt.worker_exits),
            "restarts": {n: r["attempt"] - int(not r["retry"]) for n, r in self.rt.worker_exits.items()},
        }
