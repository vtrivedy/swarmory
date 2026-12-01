"""Async reconcile launcher: 2s preflight, wave startup, heartbeat liveness, and live op.* reconciliation."""
from __future__ import annotations

import asyncio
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

from swarmory.core.auth import SEAT_NAME_RE
from swarmory.harnesses import BUILTIN_HARNESSES
from swarmory.proxy.credentials import MAX_OAUTH_SEATS, ROUTES
from swarmory.proxy.usage import SELF_HOSTED_PROVIDERS, model_provider
from swarmory.sandboxes.base import check_seat_env, filter_sandbox_env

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


def resolve_codex_auth(host_env: dict[str, str], *, allow_default_home: bool = True) -> tuple[str | None, str | None]:
    """Resolve and validate CODEX_AUTH_JSON env value or local ~/.codex/auth.json without logging secrets."""
    raw = (host_env.get("CODEX_AUTH_JSON") or "").strip()
    source = "CODEX_AUTH_JSON"
    if raw:
        if not raw.startswith("{") and (cand := Path(raw).expanduser()).is_file():
            try:
                raw = cand.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None, f"{cand} could not be read"
    else:
        codex_home = (host_env.get("CODEX_HOME") or "").strip()
        auth_path = (Path(codex_home).expanduser() / "auth.json") if codex_home else (
            (home / ".codex" / "auth.json") if (home := _env_home(host_env, allow_default_home=allow_default_home)) else None
        )
        if auth_path is None or not auth_path.is_file():
            return None, "OAuth subscription mode requires CODEX_AUTH_JSON or a valid ~/.codex/auth.json"
        source = str(auth_path)
        try:
            raw = auth_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None, f"{source} could not be read"
    try:
        obj = json.loads(raw)
    except ValueError:
        return None, f"{source} is not valid JSON"
    if not isinstance(obj, dict) or not obj:
        return None, f"{source} must be a non-empty JSON object"
    return raw, None


def _ping_provider_key(prov: str, key: str, timeout: float = 2.0, *, env: dict[str, str] | None = None) -> None:
    """Optional fast 2s credential ping failing immediately on 401/403."""
    import urllib.error
    import urllib.request

    src_env = os.environ if env is None else env
    ant_base = (src_env.get("SWARMORY_PROXY_ANTHROPIC") or "https://api.anthropic.com").rstrip("/")
    oai_base = (src_env.get("SWARMORY_PROXY_OPENAI") or "https://api.openai.com").rstrip("/")
    gem_base = (src_env.get("SWARMORY_PROXY_GEMINI") or "https://generativelanguage.googleapis.com").rstrip("/").removesuffix("/v1beta")
    oai_models = f"{oai_base}/models" if oai_base.endswith("/v1") else f"{oai_base}/v1/models"
    checks = {
        "anthropic": (f"{ant_base}/v1/models", {"x-api-key": key, "anthropic-version": "2023-06-01"}),
        "openai": (oai_models, {"Authorization": f"Bearer {key}"}),
        "google": (f"{gem_base}/v1beta/models", {"x-goog-api-key": key}),
    }
    item = checks.get(prov)
    if item is None:
        return
    url, hdrs = item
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


def merge_seat_resources(seat: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    eff = dict(seat.get("resources") or {})
    for rk, rv in (overrides or {}).items():
        if rv is None:
            eff.pop(rk, None)
        else:
            eff[rk] = rv
    return {rk: rv for rk, rv in eff.items() if rv is not None}


def build_seat_env(
    seat: dict[str, Any],
    cfg: dict[str, Any],
    *,
    server_url: str,
    proxy_url: str,
    seat_token: str,
    proxy_token: str,
    guide: str,
    deadline: float,
    has_git: bool | None = None,
    tick_driver: str | None = None,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, str]:
    git_on = any(e.get("use") == "git_repo" for e in (cfg.get("extension") or ())) if has_git is None else has_git
    driver = str((cfg.get("tick") or {}).get("driver", "wall")) if tick_driver is None else tick_driver
    env: dict[str, str] = {
        "SWARMORY_URL": server_url, "SWARMORY_PROXY_URL": proxy_url,
        "SWARMORY_TOKEN": seat_token, "SWARMORY_SEAT_TOKEN": seat_token, "SWARMORY_PROXY_TOKEN": proxy_token,
        "SWARMORY_SEAT": seat["name"], "SWARMORY_GROUP": seat.get("group", "all"),
        "SWARMORY_BRANCH": seat.get("branch", "main"),
        "SWARMORY_HARNESS": str(seat.get("harness") or ""), "SWARMORY_MODEL": str(seat.get("model") or ""),
        "SWARMORY_PROVIDER": str(seat.get("provider") or ""),
        "SWARMORY_HAS_GIT": "1" if git_on else "0", "SWARMORY_GUIDE": guide,
        "SWARMORY_ARGS": json.dumps(seat.get("args") or {}),
        "SWARMORY_RESUME": "0" if seat.get("resume") is False else "1",
        "SWARMORY_SETUP": json.dumps(seat.get("setup")) if seat.get("setup") is not None else "",
        "SWARMORY_SEED": str(cfg.get("seed", "0")), "SWARMORY_TICK_DRIVER": driver,
        "SWARMORY_DEADLINE": str(round(deadline, 1)),
        "SWARMORY_HOOKS_MIDTURN": "1" if cfg.get("hooks_midturn") else "0",
    }
    if reset_to:
        env["SWARMORY_RESET_TO"] = reset_to
    if fresh_session:
        env["SWARMORY_FRESH_SESSION"] = "1"
    return env


def build_modal_seat_spec(
    seat: dict[str, Any],
    cfg: dict[str, Any],
    *,
    run_id: str,
    gen: int,
    server_url: str,
    proxy_url: str,
    seat_token: str,
    proxy_token: str,
    deadline: float,
    has_git: bool | None = None,
    tick_driver: str | None = None,
    compute_overrides: dict[str, Any] | None = None,
    reset_to: str | None = None,
    fresh_session: bool = False,
) -> dict[str, Any]:
    """Single source of truth for Modal seat sandbox specs (shared by AsyncLauncher and run_modal_swarm)."""
    forbidden_env = forbidden_proxy_env(cfg)
    modal_env = build_seat_env(
        seat, cfg, server_url=server_url, proxy_url=proxy_url, seat_token=seat_token, proxy_token=proxy_token,
        guide=f"{server_url}/guide", deadline=deadline, has_git=has_git, tick_driver=tick_driver,
        reset_to=reset_to, fresh_session=fresh_session,
    )
    check_seat_env(modal_env, extra_forbidden=forbidden_env)
    spec: dict[str, Any] = {
        "cmd": list(seat.get("cmd") or ("python3", "-m", "swarmory.worker")),
        "env": modal_env,
        "net": allowlist_hosts(server_url, proxy_url),
        "tags": {"run": run_id, "role": "seat", "seat": seat["name"], "group": seat.get("group", "all"), "gen": str(gen)},
        "timeout": max(60, int(max(0.0, deadline - time.time())) + 300),
    }
    if sb_cfg := dict(cfg.get("sandbox") or {}):
        spec["sandbox"] = sb_cfg
    if eff_res := merge_seat_resources(seat, compute_overrides):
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
) -> tuple[list[str], list[str]]:
    """Shared exit reconciliation for local and Modal seat supervisors: mark clean exits or restart up to max_restarts."""
    restarted: list[str] = []
    exited: list[str] = []
    for name, sid in list(sandbox_ids.items()):
        if sid in live_ids:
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
    seat_env: dict[str, str] | None = None,
    subscription: bool = False,
    upstream_proxy: str | None = None,
    check_cli: bool = False,
    max_containers_proxy: int | None = None,
    verify_keys: bool = False,
) -> dict[str, Any]:
    """Fast 2-second preflight check: validates sandbox, seats, harnesses, routes, credentials, and OAuth caps."""
    if seat_env:
        try:
            check_seat_env(seat_env)
        except ValueError as exc:
            raise PreflightError(str(exc)) from None

    norm_kind = "local" if sandbox_kind == "process" else sandbox_kind
    if norm_kind not in ("local", "modal"):
        raise PreflightError(f"unknown sandbox kind {sandbox_kind!r} (expected 'local' or 'modal')")

    seats = design.get("seats")
    if seats is None:
        from swarmory.config import expand_seats
        seats = expand_seats(design)
    if not seats:
        raise PreflightError("design must define at least one seat")

    host_env = dict(os.environ) if env is None else dict(env)
    warnings: list[str] = []
    sandbox_cfg = design.get("sandbox")
    if isinstance(sandbox_cfg, dict):
        if isinstance(sb_env := sandbox_cfg.get("env"), dict) and sb_env:
            try:
                check_seat_env(sb_env)
            except ValueError as exc:
                raise PreflightError(str(exc)) from None
        if norm_kind == "local":
            modal_only = [k for k in ("image", "apt", "pip", "run", "cpu", "memory", "gpu") if sandbox_cfg.get(k) not in (None, [], {})]
            if modal_only:
                warnings.append(f"local sandbox ignores Modal-only [sandbox] keys: {', '.join(modal_only)}")

    if norm_kind == "modal" and (env is None or verify_keys):
        has_modal_env = bool((host_env.get("MODAL_TOKEN_ID") or "").strip() and (host_env.get("MODAL_TOKEN_SECRET") or "").strip())
        cfg_path = (host_env.get("MODAL_CONFIG_PATH") or "").strip()
        home = _env_home(host_env, allow_default_home=(env is None))
        modal_toml = Path(cfg_path).expanduser() if cfg_path else ((home / ".modal.toml") if home else None)
        if not has_modal_env and not (modal_toml is not None and modal_toml.is_file()):
            raise PreflightError("Modal sandbox requires MODAL_TOKEN_ID/MODAL_TOKEN_SECRET or ~/.modal.toml")

    oauth_seats = 0
    seen_names: set[str] = set()
    pinged: set[str] = set()

    for seat in seats:
        sname = seat.get("name", "")
        if not isinstance(sname, str) or not SEAT_NAME_RE.match(sname) or ".." in sname:
            raise PreflightError(f"invalid seat name {sname!r}")
        if sname in seen_names:
            raise PreflightError(f"duplicate seat name {sname!r}")
        seen_names.add(sname)

        hname = seat.get("harness")
        if not hname:
            continue
        h_cls = BUILTIN_HARNESSES.get(hname)
        if h_cls is None:
            raise PreflightError(f"seat {sname!r}: unknown harness {hname!r}")
        h = h_cls() if isinstance(h_cls, type) else h_cls

        if check_cli and norm_kind == "local" and getattr(h, "cli", None) and not shutil.which(h.cli):
            raise PreflightError(f"seat {sname!r}: CLI {h.cli!r} not found on PATH")
        if hname == "mock":
            continue

        model = seat.get("model") or ""
        prov = seat.get("provider") or (model_provider(model) if model else None)
        if prov == "gemini":
            prov = "google"
        route = _route_for_provider(prov) if prov else None
        if prov:
            if route is None and not upstream_proxy and prov not in SELF_HOSTED_PROVIDERS:
                raise PreflightError(f"seat {sname!r}: unsupported model provider {prov!r} for model {model!r}")
            provs = frozenset(getattr(h, "providers", ()) or ())
            if provs and prov not in provs and not ((upstream_proxy or prov in SELF_HOSTED_PROVIDERS) and "openai" in provs):
                raise PreflightError(f"seat {sname!r}: harness {hname!r} does not support provider {prov!r} (model {model!r})")

        if upstream_proxy or (prov in SELF_HOSTED_PROVIDERS) or route is None:
            continue

        login_var = getattr(route, "login_var", None)
        if subscription and login_var:
            oauth_seats += 1
            if login_var == "CODEX_AUTH_JSON":
                if err := resolve_codex_auth(host_env, allow_default_home=(env is None))[1]:
                    raise PreflightError(f"seat {sname!r}: {err}")
            elif not (host_env.get(login_var) or "").strip():
                raise PreflightError(f"seat {sname!r}: OAuth subscription mode requires {login_var} in proxy environment")
        elif getattr(route, "require_key", True):
            env_keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY") if prov == "google" else (route.env_key,)
            found = next(((host_env.get(k) or "").strip() for k in env_keys if (host_env.get(k) or "").strip()), "")
            if not found:
                raise PreflightError(f"seat {sname!r}: missing API key for provider {prov!r} (set {' or '.join(env_keys)})")
            if verify_keys and prov not in pinged:
                pinged.add(prov)
                _ping_provider_key(prov, found, env=host_env)

    if subscription and oauth_seats > MAX_OAUTH_SEATS:
        raise PreflightError(
            f"OAuth subscription mode supports at most {MAX_OAUTH_SEATS} seats (got {oauth_seats}); "
            "use API keys or open-weight models for larger swarms"
        )
    if subscription and oauth_seats > 0 and max_containers_proxy is not None and max_containers_proxy != 1:
        raise PreflightError(f"OAuth subscription mode requires proxy max_containers=1 (got {max_containers_proxy})")

    return {"ok": True, "sandbox_kind": norm_kind, "seat_count": len(seats), "oauth_seats": oauth_seats, "warnings": warnings}


class AsyncLauncher:
    """Async reconcile launcher: bounded-concurrency waves, heartbeat liveness, and live op.* reconciliation."""

    def __init__(
        self,
        runtime: Any,
        sandbox: Any,
        *,
        server_url: str,
        proxy_url: str | None = None,
        seats_root: Path | None = None,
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
        self.seats_root = Path(seats_root) if seats_root else (self.rt.folder / "seats")
        self.wave_size = max(1, int(wave_size))
        self.wave_concurrency = max(1, int(wave_concurrency))
        self.max_restarts = max(0, int(max_restarts))
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.reconcile_interval = max(0.02, float(reconcile_interval))
        self.run_timeout_seconds = run_timeout_seconds

        self.run_id: str = str(self.rt.config.get("run_id") or self.rt.folder.name)
        self.sandbox_ids: dict[str, str] = {}
        self.seat_gens: dict[str, int] = {}
        self.restart_counts: dict[str, int] = {}
        self.exited_clean: set[str] = set()
        self.stale_seats: set[str] = set()
        self._stop_event = asyncio.Event()
        self._op_lock = asyncio.Lock()

    def _write_local_seat_files(self, seat: dict[str, Any]) -> tuple[Path, Path, Path | None]:
        name = seat["name"]
        sdir = self.seats_root / name
        shome = sdir / "home"
        sdir.mkdir(parents=True, exist_ok=True)
        shome.mkdir(parents=True, exist_ok=True)
        os.chmod(shome, 0o700)
        tok_file = sdir / ".seat_token"
        with os.fdopen(os.open(tok_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(self.rt.seat_token(name))
        os.chmod(tok_file, 0o600)
        guide_file: Path | None = None
        if (src := self.rt.folder / "guides" / f"{name}.md").is_file():
            guide_file = sdir / "guide.md"
            shutil.copyfile(src, guide_file)
        return sdir, tok_file, guide_file

    def _compute_overrides(self, name: str) -> dict[str, Any]:
        ext = self.rt.exts.by_name.get("compute")
        return dict(ext.resources_for(name) or {}) if ext is not None and callable(getattr(ext, "resources_for", None)) else {}

    def build_seat_spec(
        self,
        seat: dict[str, Any],
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> dict[str, Any]:
        name = seat["name"]
        gen = int(self.rt.sessions.get(name, 1))
        has_git = "git_repo" in self.rt.exts.by_name
        deadline = time.time() + float(self.run_timeout_seconds or 3600.0)
        compute_overrides = self._compute_overrides(name)
        if self.sandbox.kind == "modal":
            return build_modal_seat_spec(
                seat, self.rt.config, run_id=self.run_id, gen=gen, server_url=self.server_url, proxy_url=self.proxy_url,
                seat_token=self.rt.seat_token(name), proxy_token=self.rt.proxy_token(name), deadline=deadline,
                has_git=has_git, tick_driver=self.rt.tick_driver, compute_overrides=compute_overrides,
                reset_to=reset_to, fresh_session=fresh_session,
            )

        forbidden_env = forbidden_proxy_env(self.rt.config)
        sdir, tok_file, guide_file = self._write_local_seat_files(seat)
        local_env = {k: v for k, v in os.environ.items() if k in SAFE_LOCAL_ENV and k != "HOME"}
        local_env.update(filter_sandbox_env((self.rt.config.get("sandbox") or {}).get("env"), extra_forbidden=forbidden_env))
        local_env.update(
            build_seat_env(
                seat, self.rt.config, server_url=self.server_url, proxy_url=self.proxy_url,
                seat_token=self.rt.seat_token(name), proxy_token=self.rt.proxy_token(name),
                guide=str(guide_file) if guide_file else f"{self.server_url}/guide", deadline=deadline,
                has_git=has_git, tick_driver=self.rt.tick_driver, reset_to=reset_to, fresh_session=fresh_session,
            ),
            HOME=str(sdir / "home"), SWARMORY_DIR=str(sdir), SWARMORY_TOKEN_FILE=str(tok_file),
            PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        )
        check_seat_env(local_env, extra_forbidden=forbidden_env)
        cmd = [str(c).format(python=sys.executable) for c in seat["cmd"]] if seat.get("cmd") else [sys.executable, "-m", "swarmory.worker"]
        spec: dict[str, Any] = {
            "cmd": cmd, "cwd": str(sdir), "env": local_env,
            "net": allowlist_hosts(self.server_url, self.proxy_url),
            "tags": {"run": self.run_id, "role": "seat", "seat": name, "group": seat.get("group", "all"), "gen": str(gen)},
            "log_path": str(sdir / "worker.log"),
        }
        if eff_res := merge_seat_resources(seat, compute_overrides):
            spec["resources"] = eff_res
        return spec

    def _is_runnable(self, seat: dict[str, Any]) -> bool:
        return bool(seat.get("harness") or seat.get("cmd"))

    async def start_seat(self, name: str, *, reset_to: str | None = None, fresh_session: bool = False) -> str | None:
        seat = self.rt.seats.get(name)
        if seat is None or not self._is_runnable(seat) or self.rt.seat_states.get(name) == "removed" or self.rt.ended:
            return None
        sid = await self.sandbox.start(self.build_seat_spec(seat, reset_to=reset_to, fresh_session=fresh_session))
        self.sandbox_ids[name] = sid
        self.seat_gens[name] = int(self.rt.sessions.get(name, 1))
        self.stale_seats.discard(name)
        return sid

    async def stop_seat(self, name: str) -> None:
        if sid := self.sandbox_ids.pop(name, None):
            with contextlib.suppress(Exception):
                await self.sandbox.stop(sid)
        for item in await self.sandbox.list_live({"run": self.run_id, "role": "seat", "seat": name}):
            with contextlib.suppress(Exception):
                await self.sandbox.stop(item["id"])

    async def restart_seat(self, name: str, *, reset_to: str | None = None, fresh_session: bool = False) -> str | None:
        await self.stop_seat(name)
        self.exited_clean.discard(name)
        self.stale_seats.discard(name)
        return await self.start_seat(name, reset_to=reset_to, fresh_session=fresh_session)

    async def start_waves(self) -> list[str]:
        runnable = [
            n for n, s in sorted(self.rt.seats.items())
            if self._is_runnable(s) and self.rt.seat_states.get(n) != "removed" and n not in self.sandbox_ids
        ]
        started: list[str] = []
        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _launch(n: str) -> str | None:
            async with sem:
                return await self.start_seat(n)

        for off in range(0, len(runnable), self.wave_size):
            if self.rt.ended or self._stop_event.is_set():
                break
            res = await asyncio.gather(*(_launch(n) for n in runnable[off : off + self.wave_size]))
            started.extend(sid for sid in res if sid)
        return started

    async def reconcile_op(self, ev: Any) -> None:
        """Reconcile a committed `op.*` event (callback hook for `server.py:handle_op`)."""
        async with self._op_lock:
            kind, body = ev.kind, ev.body
            if kind == "op.add":
                await self.start_seat(body["seat"]["name"])
            elif kind == "op.remove":
                await self.stop_seat(body["seat"])
            elif kind == "op.restart":
                await self.restart_seat(body["seat"], reset_to=body.get("reset_to"), fresh_session=bool(body.get("fresh_session")))
            elif kind == "op.stop":
                self._stop_event.set()
                await self.stop_all()

    async def apply_op(self, req: dict[str, Any]) -> Any:
        """Apply an operator command (`add`, `remove`, `restart`, `budget`, `steer`, `stop`) and reconcile sandboxes."""
        ev = self.rt.op(req)
        await self.reconcile_op(ev)
        return ev

    async def check_liveness(self, now: float | None = None) -> dict[str, Any]:
        """Reconcile sandbox exits, live op.add/op.restart session bumps, and heartbeat staleness."""
        cur = time.time() if now is None else float(now)
        live_ids = {item["id"] for item in await self.sandbox.list_live({"run": self.run_id, "role": "seat"})}
        restarted: list[str] = []
        exited: list[str] = []
        newly_stale: list[str] = []

        for name, seat in list(self.rt.seats.items()):
            if not self._is_runnable(seat) or self.rt.ended:
                continue
            if self.rt.seat_states.get(name, "waiting") == "removed":
                if name in self.sandbox_ids:
                    await self.stop_seat(name)
                continue
            cur_gen = int(self.rt.sessions.get(name, 1))
            if name in self.sandbox_ids and cur_gen > self.seat_gens.get(name, 0):
                await self.restart_seat(name)
                restarted.append(name)
            elif name not in self.sandbox_ids and name not in self.exited_clean and self.restart_counts.get(name, 0) <= self.max_restarts:
                if name not in self.seat_gens or cur_gen > self.seat_gens.get(name, 0):
                    await self.start_seat(name)
                    restarted.append(name)

        exit_restarted, exited = await reconcile_exits(
            self.sandbox, self.sandbox_ids, live_ids,
            max_restarts=self.max_restarts, restart_counts=self.restart_counts, exited_clean=self.exited_clean,
            restart_fn=self.start_seat, can_restart=lambda _n: not self.rt.ended,
        )
        restarted.extend(exit_restarted)
        if self.heartbeat_timeout > 0:
            for name in list(self.sandbox_ids):
                hb = self.rt.heartbeats.get(name, self.rt.started_at)
                if (cur - hb) >= self.heartbeat_timeout:
                    if name not in self.stale_seats:
                        self.stale_seats.add(name)
                        newly_stale.append(name)
                else:
                    self.stale_seats.discard(name)

        return {"live": len(self.sandbox_ids), "restarted": restarted, "exited": exited, "stale": newly_stale}

    async def stop_all(self) -> None:
        ids = list(dict.fromkeys([*self.sandbox_ids.values(), *(i["id"] for i in await self.sandbox.list_live({"run": self.run_id, "role": "seat"}))]))
        self.sandbox_ids.clear()
        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _stop(sid: str) -> None:
            async with sem:
                with contextlib.suppress(Exception):
                    await self.sandbox.stop(sid)

        if ids:
            await asyncio.gather(*(_stop(sid) for sid in ids))

    async def run(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.run_timeout_seconds
        deadline = (time.monotonic() + float(eff_timeout)) if eff_timeout is not None else None
        tick_period = float(self.rt.tick_cfg.get("period", 30))
        last_tick = time.monotonic()
        last_seen_tick = self.rt.tick
        try:
            await self.start_waves()
            while not self.rt.ended and not self._stop_event.is_set():
                await asyncio.sleep(self.reconcile_interval)
                if self.rt.tick != last_seen_tick:
                    last_seen_tick = self.rt.tick
                    last_tick = time.monotonic()
                elif self.rt.tick_driver == "wall" and not self.rt.ended and (time.monotonic() - last_tick) >= tick_period:
                    last_tick = time.monotonic()
                    self.rt.step_tick()
                    last_seen_tick = self.rt.tick
                await self.check_liveness()
                active = [n for n, s in self.rt.seats.items() if self._is_runnable(s) and self.rt.seat_states.get(n) != "removed"]
                if active and all(n not in self.sandbox_ids and (n in self.exited_clean or self.restart_counts.get(n, 0) > self.max_restarts) for n in active):
                    self.rt.end("completed")
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    self.rt.end("timeout")
                    break
        finally:
            await self.stop_all()
        return {"run_id": self.run_id, "ended": self.rt.ended, "tick": self.rt.tick, "exited_clean": sorted(self.exited_clean), "restarts": dict(self.restart_counts)}
