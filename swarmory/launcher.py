"""Async reconcile launcher: 2s preflight, wave startup, heartbeat liveness, and live op.* reconciliation."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from swarmory.core.auth import SEAT_NAME_RE
from swarmory.proxy.credentials import MAX_OAUTH_SEATS, ROUTES
from swarmory.proxy.usage import SELF_HOSTED_PROVIDERS, model_provider
from swarmory.sandboxes.base import check_seat_env

SAFE_LOCAL_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "USER", "SHELL")

# Built-in harness specs (used as fast fallback if swarmory.harnesses is not yet imported)
_HARNESS_DEFAULTS: dict[str, dict[str, Any]] = {
    "claude-code": {"providers": frozenset({"anthropic"}), "cli": "claude", "oauth_var": "CLAUDE_CODE_OAUTH_TOKEN"},
    "codex": {"providers": frozenset({"openai"}), "cli": "codex", "oauth_var": "CODEX_AUTH_JSON"},
    "agy": {"providers": frozenset({"google", "anthropic", "openai"}), "cli": "agy", "oauth_var": None},
    "antigravity": {"providers": frozenset({"google", "anthropic", "openai"}), "cli": "agy", "oauth_var": None},
    "mock": {"providers": frozenset(), "cli": None, "oauth_var": None},
}

_PROVIDER_KEY_VARS: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "hf": ("HF_TOKEN",),
}


class PreflightError(ValueError):
    """Raised when 2-second preflight validation detects invalid config, routes, or credentials."""


def _lookup_harness_meta(name: str) -> dict[str, Any] | None:
    try:
        from swarmory.harnesses import BUILTIN_HARNESSES

        h_cls = BUILTIN_HARNESSES.get(name)
        if h_cls is not None:
            h = h_cls() if isinstance(h_cls, type) else h_cls
            provs = getattr(h, "providers", None) or ()
            default_meta = _HARNESS_DEFAULTS.get(name) or {}
            return {
                "providers": frozenset(provs),
                "cli": getattr(h, "cli", None),
                "oauth_var": getattr(h, "login", None) or getattr(h, "oauth_var", None) or default_meta.get("oauth_var"),
            }
    except ImportError:
        pass
    return _HARNESS_DEFAULTS.get(name)


def _known_route_providers() -> set[str]:
    out = set(SELF_HOSTED_PROVIDERS) | {"anthropic", "openai", "google", "gemini"}
    for r in ROUTES:
        out.add(r.name)
    return out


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
) -> dict[str, Any]:
    """Fast 2-second preflight check: validates sandbox, seats, harnesses, model routes, credentials, and OAuth caps."""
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
    known_providers = _known_route_providers()
    oauth_seats = 0
    seen_names: set[str] = set()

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
        meta = _lookup_harness_meta(hname)
        if meta is None:
            raise PreflightError(f"seat {sname!r}: unknown harness {hname!r}")

        if check_cli and norm_kind == "local" and meta.get("cli") and not shutil.which(meta["cli"]):
            raise PreflightError(f"seat {sname!r}: CLI {meta['cli']!r} not found on PATH")

        if hname == "mock":
            continue

        model = seat.get("model") or ""
        prov = seat.get("provider") or (model_provider(model) if model else None)
        if prov:
            if prov == "gemini":
                prov = "google"
            if prov not in known_providers:
                raise PreflightError(f"seat {sname!r}: unsupported model provider {prov!r} for model {model!r}")
            if meta["providers"] and prov not in meta["providers"]:
                if not (prov in SELF_HOSTED_PROVIDERS and "openai" in meta["providers"]):
                    raise PreflightError(
                        f"seat {sname!r}: harness {hname!r} does not support provider {prov!r} (model {model!r})"
                    )

        # Credential checks (skipped when self-hosted or routed via --upstream-proxy)
        if upstream_proxy or (prov in SELF_HOSTED_PROVIDERS):
            continue

        if subscription and meta.get("oauth_var"):
            oauth_seats += 1
            login_var = meta["oauth_var"]
            if not (host_env.get(login_var) or "").strip():
                raise PreflightError(
                    f"seat {sname!r}: OAuth subscription mode requires {login_var} in proxy environment"
                )
        elif prov in _PROVIDER_KEY_VARS:
            key_vars = _PROVIDER_KEY_VARS[prov]
            if not any((host_env.get(k) or "").strip() for k in key_vars):
                raise PreflightError(
                    f"seat {sname!r}: missing API key for provider {prov!r} (set {' or '.join(key_vars)})"
                )

    if subscription and oauth_seats > MAX_OAUTH_SEATS:
        raise PreflightError(
            f"OAuth subscription mode supports at most {MAX_OAUTH_SEATS} seats (got {oauth_seats}); "
            "use API keys or open-weight models for larger swarms"
        )
    if subscription and oauth_seats > 0 and max_containers_proxy is not None and max_containers_proxy != 1:
        raise PreflightError(
            f"OAuth subscription mode requires proxy max_containers=1 (got {max_containers_proxy})"
        )

    return {
        "ok": True,
        "sandbox_kind": norm_kind,
        "seat_count": len(seats),
        "oauth_seats": oauth_seats,
    }


def load_or_create_secrets(state_dir: Path) -> dict[str, str]:
    """Load or atomically create per-run secrets (secret, op, view, gateway) with 0600/0640 permissions."""
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o750)
    out: dict[str, str] = {}
    for name, mode in (("secret", 0o600), ("op", 0o600), ("view", 0o600), ("gateway", 0o640)):
        p = state_dir / name
        if not p.exists():
            with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as fh:
                fh.write(secrets.token_hex(32))
        os.chmod(p, mode)
        out[name] = p.read_text(encoding="utf-8").strip()
    return out


class AsyncLauncher:
    """Async reconcile launcher: bounded-concurrency wave startup, heartbeat liveness, and live op.* reconciliation."""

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
        wave_delay_seconds: float = 0.0,
        max_restarts: int = 5,
        heartbeat_timeout: float = 120.0,
        reconcile_interval: float = 0.25,
        run_timeout_seconds: float | None = None,
        guide_fn: Callable[[dict[str, Any], Any], str] | None = None,
    ) -> None:
        self.rt = runtime
        self.sandbox = sandbox
        self.server_url = server_url.rstrip("/")
        self.proxy_url = (proxy_url or f"{self.server_url}/model").rstrip("/")
        self.seats_root = Path(seats_root) if seats_root else (self.rt.folder / "seats")
        self.wave_size = max(1, int(wave_size))
        self.wave_concurrency = max(1, int(wave_concurrency))
        self.wave_delay_seconds = max(0.0, float(wave_delay_seconds))
        self.max_restarts = max(0, int(max_restarts))
        self.heartbeat_timeout = float(heartbeat_timeout)
        self.reconcile_interval = max(0.02, float(reconcile_interval))
        self.run_timeout_seconds = run_timeout_seconds
        self.guide_fn = guide_fn

        self.run_id: str = str(self.rt.config.get("run_id") or self.rt.folder.name)
        self.sandbox_ids: dict[str, str] = {}
        self.restart_counts: dict[str, int] = {}
        self.exited_clean: set[str] = set()
        self.stale_seats: set[str] = set()
        self._stop_event = asyncio.Event()
        self._op_lock = asyncio.Lock()

    def _allowlist_hosts(self) -> list[str]:
        hosts: list[str] = []
        for url in (self.server_url, self.proxy_url):
            h = urlsplit(url).hostname
            if h and h not in hosts:
                hosts.append(h)
        return hosts or ["127.0.0.1"]

    def _has_git(self) -> bool:
        return "git_repo" in self.rt.exts.by_name

    def _write_local_seat_files(self, seat: dict[str, Any]) -> tuple[Path, Path, Path]:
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
        guide_file = sdir / "guide.md"
        if self.guide_fn is not None:
            guide_file.write_text(self.guide_fn(seat, self.rt), encoding="utf-8")
        else:
            src_guide = self.rt.folder / "guides" / f"{name}.md"
            if src_guide.is_file():
                shutil.copyfile(src_guide, guide_file)
        return sdir, tok_file, guide_file

    def build_seat_spec(
        self,
        seat: dict[str, Any],
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> dict[str, Any]:
        """Build a clean, fail-closed sandbox spec for `seat` (works for both LocalSandbox and ModalSandbox)."""
        name = seat["name"]
        grp = seat.get("group", "all")
        branch = seat.get("branch", "main")
        gen = str(self.rt.sessions.get(name, 1))
        has_git = "1" if self._has_git() else "0"
        deadline = str(round(time.time() + float(self.run_timeout_seconds or 3600.0), 1))

        seat_tok = self.rt.seat_token(name)
        common_env: dict[str, str] = {
            "SWARMORY_URL": self.server_url,
            "SWARMORY_PROXY_URL": self.proxy_url,
            "SWARMORY_TOKEN": seat_tok,
            "SWARMORY_SEAT_TOKEN": seat_tok,
            "SWARMORY_PROXY_TOKEN": self.rt.proxy_token(name),
            "SWARMORY_SEAT": name,
            "SWARMORY_GROUP": grp,
            "SWARMORY_BRANCH": branch,
            "SWARMORY_HARNESS": str(seat.get("harness") or ""),
            "SWARMORY_MODEL": str(seat.get("model") or ""),
            "SWARMORY_PROVIDER": str(seat.get("provider") or ""),
            "SWARMORY_HAS_GIT": has_git,
            "SWARMORY_ARGS": json.dumps(seat.get("args") or {}),
            "SWARMORY_SEED": str(self.rt.config.get("seed", "0")),
            "SWARMORY_TICK_DRIVER": self.rt.tick_driver,
            "SWARMORY_DEADLINE": deadline,
            "SWARMORY_HOOKS_MIDTURN": "1" if self.rt.config.get("hooks_midturn") else "0",
        }
        if reset_to:
            common_env["SWARMORY_RESET_TO"] = reset_to
        if fresh_session:
            common_env["SWARMORY_FRESH_SESSION"] = "1"

        tags = {"run": self.run_id, "role": "seat", "seat": name, "group": grp, "gen": gen}

        if self.sandbox.kind == "modal":
            cmd = list(seat.get("cmd") or ("python3", "-m", "swarmory.worker"))
            modal_env = {**common_env, "SWARMORY_GUIDE": f"{self.server_url}/guide"}
            check_seat_env(modal_env)
            return {
                "cmd": cmd,
                "env": modal_env,
                "net": self._allowlist_hosts(),
                "tags": tags,
                "timeout": int((self.run_timeout_seconds or 3600.0) + 300),
            }

        # Local subprocess sandbox
        sdir, tok_file, guide_file = self._write_local_seat_files(seat)
        local_env = {k: v for k, v in os.environ.items() if k in SAFE_LOCAL_ENV and k != "HOME"}
        local_env.update(common_env)
        local_env["HOME"] = str(sdir / "home")
        local_env["SWARMORY_DIR"] = str(sdir)
        local_env["SWARMORY_TOKEN_FILE"] = str(tok_file)
        local_env["SWARMORY_GUIDE"] = str(guide_file)
        local_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        check_seat_env(local_env)

        if seat.get("cmd"):
            cmd = [str(c).format(python=sys.executable) for c in seat["cmd"]]
        else:
            cmd = [sys.executable, "-m", "swarmory.worker"]
        return {
            "cmd": cmd,
            "cwd": str(sdir),
            "env": local_env,
            "net": self._allowlist_hosts(),
            "tags": tags,
            "log_path": str(sdir / "worker.log"),
        }

    def _is_runnable(self, seat: dict[str, Any]) -> bool:
        return bool(seat.get("harness") or seat.get("cmd"))

    async def start_seat(
        self,
        name: str,
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> str | None:
        seat = self.rt.seats.get(name)
        if seat is None or not self._is_runnable(seat):
            return None
        if self.rt.seat_states.get(name) == "removed" or self.rt.ended:
            return None
        spec = self.build_seat_spec(seat, reset_to=reset_to, fresh_session=fresh_session)
        sid = await self.sandbox.start(spec)
        self.sandbox_ids[name] = sid
        self.stale_seats.discard(name)
        return sid

    async def stop_seat(self, name: str) -> None:
        sid = self.sandbox_ids.pop(name, None)
        if sid:
            with contextlib.suppress(Exception):
                await self.sandbox.stop(sid)
        # Reap any straggler sandboxes for this seat (0-leak guarantee)
        live = await self.sandbox.list_live({"run": self.run_id, "role": "seat", "seat": name})
        for item in live:
            with contextlib.suppress(Exception):
                await self.sandbox.stop(item["id"])

    async def restart_seat(
        self,
        name: str,
        *,
        reset_to: str | None = None,
        fresh_session: bool = False,
    ) -> str | None:
        await self.stop_seat(name)
        self.exited_clean.discard(name)
        self.stale_seats.discard(name)
        if self.rt.seat_states.get(name) != "removed" and not self.rt.ended:
            return await self.start_seat(name, reset_to=reset_to, fresh_session=fresh_session)
        return None

    async def start_waves(self) -> list[str]:
        """Launch all active runnable seats in waves with bounded concurrency."""
        runnable = [
            name
            for name, seat in sorted(self.rt.seats.items())
            if self._is_runnable(seat)
            and self.rt.seat_states.get(name) != "removed"
            and name not in self.sandbox_ids
        ]
        started: list[str] = []
        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _launch_one(seat_name: str) -> str | None:
            async with sem:
                return await self.start_seat(seat_name)

        for offset in range(0, len(runnable), self.wave_size):
            if self.rt.ended or self._stop_event.is_set():
                break
            batch = runnable[offset : offset + self.wave_size]
            res = await asyncio.gather(*(_launch_one(n) for n in batch))
            started.extend(sid for sid in res if sid)
            if self.wave_delay_seconds > 0 and offset + self.wave_size < len(runnable):
                await asyncio.sleep(self.wave_delay_seconds)
        return started

    async def apply_op(self, req: dict[str, Any]) -> Any:
        """Apply a live operator command (`add`, `remove`, `restart`, `budget`, `steer`, `stop`) and reconcile sandboxes."""
        async with self._op_lock:
            ev = self.rt.op(req)
            verb = req.get("verb")
            if verb == "add":
                seat_name = ev.body["seat"]["name"]
                await self.start_seat(seat_name)
            elif verb == "remove":
                seat_name = ev.body["seat"]
                await self.stop_seat(seat_name)
            elif verb == "restart":
                seat_name = ev.body["seat"]
                await self.restart_seat(
                    seat_name,
                    reset_to=ev.body.get("reset_to"),
                    fresh_session=bool(ev.body.get("fresh_session")),
                )
            elif verb == "stop":
                self._stop_event.set()
                await self.stop_all()
            return ev

    async def check_liveness(self, now: float | None = None) -> dict[str, Any]:
        """Reconcile sandbox exits and agent heartbeat staleness once."""
        cur = time.time() if now is None else float(now)
        live_items = await self.sandbox.list_live({"run": self.run_id, "role": "seat"})
        live_ids = {item["id"] for item in live_items}

        restarted: list[str] = []
        exited: list[str] = []
        newly_stale: list[str] = []

        for name, sid in list(self.sandbox_ids.items()):
            if self.rt.seat_states.get(name) == "removed":
                await self.stop_seat(name)
                continue
            if sid not in live_ids:
                del self.sandbox_ids[name]
                rc = self.sandbox.poll_exit(sid) if hasattr(self.sandbox, "poll_exit") else 0
                if rc == 0:
                    self.exited_clean.add(name)
                    exited.append(name)
                else:
                    count = self.restart_counts.get(name, 0) + 1
                    self.restart_counts[name] = count
                    if count <= self.max_restarts and not self.rt.ended:
                        await self.start_seat(name)
                        restarted.append(name)
                    else:
                        exited.append(name)
                continue

            if self.heartbeat_timeout > 0:
                hb = self.rt.heartbeats.get(name, self.rt.started_at)
                if (cur - hb) >= self.heartbeat_timeout:
                    if name not in self.stale_seats:
                        self.stale_seats.add(name)
                        newly_stale.append(name)
                else:
                    self.stale_seats.discard(name)

        return {"live": len(self.sandbox_ids), "restarted": restarted, "exited": exited, "stale": newly_stale}

    async def stop_all(self) -> None:
        """Gracefully terminate all supervised and tagged sandboxes with bounded concurrency (0-leak teardown)."""
        ids = list(dict.fromkeys(self.sandbox_ids.values()))
        self.sandbox_ids.clear()
        live = await self.sandbox.list_live({"run": self.run_id, "role": "seat"})
        for item in live:
            if item["id"] not in ids:
                ids.append(item["id"])

        sem = asyncio.Semaphore(self.wave_concurrency)

        async def _stop_one(sid: str) -> None:
            async with sem:
                with contextlib.suppress(Exception):
                    await self.sandbox.stop(sid)

        if ids:
            await asyncio.gather(*(_stop_one(sid) for sid in ids))

    async def run(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Supervise the full run lifecycle: wave launch, wall ticks, liveness reconciliation, and 0-leak teardown."""
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.run_timeout_seconds
        deadline = (time.monotonic() + float(eff_timeout)) if eff_timeout is not None else None
        tick_period = float(self.rt.tick_cfg.get("period", 30))
        last_tick_mono = time.monotonic()

        try:
            await self.start_waves()
            while not self.rt.ended and not self._stop_event.is_set():
                await asyncio.sleep(self.reconcile_interval)
                if self.rt.tick_driver == "wall" and not self.rt.ended:
                    now_m = time.monotonic()
                    if (now_m - last_tick_mono) >= tick_period:
                        last_tick_mono = now_m
                        self.rt.step_tick()

                await self.check_liveness()

                active_seats = [
                    n
                    for n, s in self.rt.seats.items()
                    if self._is_runnable(s) and self.rt.seat_states.get(n) != "removed"
                ]
                all_done = bool(active_seats) and all(
                    n not in self.sandbox_ids and (n in self.exited_clean or self.restart_counts.get(n, 0) > self.max_restarts)
                    for n in active_seats
                )
                if all_done:
                    self.rt.end("completed")
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    self.rt.end("timeout")
                    break
        finally:
            await self.stop_all()

        return {
            "run_id": self.run_id,
            "ended": self.rt.ended,
            "tick": self.rt.tick,
            "exited_clean": sorted(self.exited_clean),
            "restarts": dict(self.restart_counts),
        }
