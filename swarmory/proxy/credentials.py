"""Provider routes, upstream credential signing, and Volume-free single-flight OAuth refresh."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

MAX_OAUTH_SEATS = 10
DEFAULT_REFRESH_MARGIN_S = 300.0
OAUTH_DEFAULTS = {
    "anthropic": (
        "SWARMORY_CLAUDE_OAUTH_REFRESH_URL",
        "https://console.anthropic.com/v1/oauth/token",
        "SWARMORY_CLAUDE_OAUTH_CLIENT_ID",
        "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
    ),
    "openai": (
        "SWARMORY_CODEX_OAUTH_REFRESH_URL",
        "https://auth.openai.com/oauth/token",
        "SWARMORY_CODEX_OAUTH_CLIENT_ID",
        "app_EMoamEEZ73f0CkXaXp7hrann",
    ),
}
GEMINI_MODEL_RE = re.compile(
    r"^(v1(?:beta)?/models/)([^/:]+)(:(?:generateContent|streamGenerateContent|countTokens))\Z"
)
GEMINI_MODEL_INFO_RE = re.compile(r"^(v1(?:beta)?/models/)([^/:]+)\Z")


class OAuthError(RuntimeError):
    """Base error for OAuth guardrails or missing/expired logins."""


class OAuthRefreshError(OAuthError):
    """Raised when an OAuth token is expired or fails single-flight refresh."""


class OAuthNonRefreshableError(OAuthRefreshError):
    """Raised when a non-refreshable OAuth token (e.g. raw `claude setup-token`) is expired or rejected."""


@dataclass(frozen=True)
class SignedRequest:
    sign: Callable[[dict[str, str], str], tuple[dict[str, str], str]]
    base_url: str
    expires_at: float | None = None
    is_oauth: bool = False
    is_codex_oauth: bool = False
    oauth_provider: str | None = None
    token_snapshot: str = ""
    self_hosted: bool = False


class Route(Protocol):
    name: str
    protocol: str
    prefixes: tuple[str, ...]
    env_key: str
    login_var: str | None
    upstream_env: str
    default_upstream: str
    self_hosted: bool

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None: ...
    def error_body(self, status: int, message: str, error_type: str = "proxy_error") -> dict[str, Any]: ...
    def static_models(self, models: list[str]) -> dict[str, Any]: ...


@dataclass
class _OAuthState:
    provider: str
    access_token: str
    refresh_token: str | None = None
    expires_at: float | None = None
    account_id: str | None = None
    raw_blob: dict[str, Any] | None = None
    persist_path: Path | None = None


def _jwt_exp(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        return float(claims["exp"]) if isinstance(claims.get("exp"), (int, float)) else None
    except Exception:
        return None


def _norm_exp(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        return f / 1000.0 if f > 1e12 else f
    return None


def _atomic_write_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_oauth_err_detail(resp: httpx.Response) -> str:
    """Extract only non-sensitive OAuth error code/description (never log or return token payloads)."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            desc = data.get("error_description")
            if isinstance(err, dict):
                err = err.get("code") or err.get("type") or err.get("message")
            parts = [str(p)[:120] for p in (err, desc) if isinstance(p, str) and p.strip()]
            if parts:
                return ": ".join(parts)
    except ValueError:
        pass
    return f"HTTP {resp.status_code}"


class OAuthManager:
    """Single-flight OAuth token holder & refresher (strictly <= 10 seats, Volume-free)."""

    def __init__(
        self,
        env: dict[str, str],
        *,
        http_client: httpx.AsyncClient | None = None,
        refresh_margin_s: float = DEFAULT_REFRESH_MARGIN_S,
        local_auth_files: dict[str, Path] | None = None,
        modal: bool | None = None,
    ):
        self.env = env
        self._http_client = http_client
        self.refresh_margin_s = refresh_margin_s
        self.modal = bool(env.get("MODAL_TASK_ID") or env.get("MODAL_IS_REMOTE")) if modal is None else modal
        self.local_auth_files = dict(local_auth_files or {})
        self._locks: dict[str, asyncio.Lock] = {}
        self._states: dict[str, _OAuthState] = {}

    @staticmethod
    def check_seat_limit(seat_count: int) -> None:
        if seat_count > MAX_OAUTH_SEATS:
            raise OAuthError(
                f"OAuth subscription mode is limited to <= {MAX_OAUTH_SEATS} seats "
                f"(got {seat_count}); use API keys or open-weight models for larger swarms"
            )

    def persist_path_for(self, provider: str) -> Path | None:
        if self.modal:
            return Path("/tmp/swarmory-oauth") / f"{provider}.json"
        if provider in self.local_auth_files:
            return self.local_auth_files[provider]
        val = self.env.get(f"SWARMORY_{provider.upper()}_AUTH_FILE")
        return Path(val).expanduser() if val else None

    def _default_codex_auth_path(self) -> Path | None:
        if self.modal:
            return None
        if codex_home := (self.env.get("CODEX_HOME") or "").strip():
            return Path(codex_home).expanduser() / "auth.json"
        if home := (self.env.get("HOME") or "").strip():
            return Path(home).expanduser() / ".codex" / "auth.json"
        return None

    def has_login(self, provider: str) -> bool:
        return self._load_state(provider) is not None

    def _load_state(self, provider: str) -> _OAuthState | None:
        if provider in self._states:
            return self._states[provider]
        persist = self.persist_path_for(provider)
        raw = ""
        if persist and persist.is_file():
            try:
                raw = persist.read_text(encoding="utf-8").strip()
            except OSError:
                raw = ""
        env_var = "CLAUDE_CODE_OAUTH_TOKEN" if provider == "anthropic" else ("CODEX_AUTH_JSON" if provider == "openai" else "")
        if not raw and env_var:
            raw = (self.env.get(env_var) or "").strip()
        if not raw and provider == "openai":
            default_codex = self._default_codex_auth_path()
            if default_codex and default_codex.is_file():
                try:
                    raw = default_codex.read_text(encoding="utf-8").strip()
                    if raw and persist is None:
                        persist = default_codex
                except OSError:
                    raw = ""
        if not raw:
            return None
        state = self._parse_claude(raw, persist) if provider == "anthropic" else self._parse_codex(raw, persist)
        if state is not None:
            self._states[provider] = state
        return state

    def _parse_claude(self, raw: str, persist: Path | None) -> _OAuthState | None:
        if not raw.startswith("{"):
            return _OAuthState("anthropic", raw, expires_at=_jwt_exp(raw), persist_path=persist)
        try:
            blob = json.loads(raw)
            inner = blob.get("claudeAiOauth") if isinstance(blob.get("claudeAiOauth"), dict) else blob
            access = str(inner.get("accessToken") or inner.get("access_token") or "").strip()
            if not access:
                return None
            refresh = inner.get("refreshToken") or inner.get("refresh_token")
            exp = _norm_exp(inner.get("expiresAt") or inner.get("expires_at")) or _jwt_exp(access)
            return _OAuthState("anthropic", access, str(refresh) if refresh else None, exp, raw_blob=blob, persist_path=persist)
        except (ValueError, TypeError, AttributeError):
            return None

    def _parse_codex(self, raw: str, persist: Path | None) -> _OAuthState | None:
        try:
            blob = json.loads(raw)
            toks = blob["tokens"]
            access, acct = str(toks["access_token"]).strip(), str(toks["account_id"]).strip()
            if not access or not acct:
                return None
            refresh = toks.get("refresh_token")
            exp = _norm_exp(toks.get("expires_at")) or _jwt_exp(access)
            return _OAuthState("openai", access, str(refresh) if refresh else None, exp, acct, blob, persist)
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def _needs_refresh(self, state: _OAuthState) -> bool:
        return state.expires_at is not None and state.expires_at <= time.time() + self.refresh_margin_s

    def _is_expired(self, state: _OAuthState) -> bool:
        return state.expires_at is not None and state.expires_at <= time.time()

    async def get_signed(
        self,
        provider: str,
        *,
        seat_count: int = 1,
        upstream_override: str | None = None,
        force_refresh: bool = False,
        failed_token: str | None = None,
    ) -> SignedRequest:
        self.check_seat_limit(seat_count)
        state = self._load_state(provider)
        if state is None:
            raise OAuthRefreshError(f"missing OAuth login for {provider}")
        if force_refresh or self._needs_refresh(state):
            state = await self._refresh_single_flight(provider, force=force_refresh, failed_token=failed_token or state.access_token)
        if self._is_expired(state):
            raise OAuthRefreshError(f"{provider} OAuth token expired and could not be refreshed")
        return self._build_signed(state, upstream_override)

    async def preflight(self, provider: str, *, seat_count: int = 1, min_ttl_s: float = DEFAULT_REFRESH_MARGIN_S) -> float | None:
        self.check_seat_limit(seat_count)
        state = self._load_state(provider)
        if state is None:
            raise OAuthRefreshError(f"missing OAuth login for {provider}")
        now = time.time()
        if state.expires_at is not None and state.expires_at - now < min_ttl_s:
            if state.refresh_token:
                state = await self._refresh_single_flight(provider, force=True, failed_token=state.access_token)
                now = time.time()
            if state.expires_at is not None and state.expires_at - now < min_ttl_s:
                raise OAuthRefreshError(f"{provider} OAuth token TTL too low ({max(0.0, state.expires_at - now):.0f}s < {min_ttl_s:.0f}s)")
        return (state.expires_at - now) if state.expires_at is not None else None

    async def _refresh_single_flight(self, provider: str, *, force: bool, failed_token: str | None) -> _OAuthState:
        lock = self._locks.setdefault(provider, asyncio.Lock())
        async with lock:
            state = self._load_state(provider)
            if state is None:
                raise OAuthRefreshError(f"missing OAuth login for {provider}")
            if failed_token and state.access_token != failed_token and not self._needs_refresh(state):
                return state
            if not force and not self._needs_refresh(state):
                return state
            if not state.refresh_token:
                if self._is_expired(state) or force:
                    hint = "re-run `claude setup-token`" if provider == "anthropic" else "re-authenticate `codex login`"
                    raise OAuthNonRefreshableError(
                        f"{provider} OAuth token rejected/expired and has no refresh_token; {hint} and restart"
                    )
                return state
            new_state = await self._do_refresh_http(state)
            self._states[provider] = new_state
            target = new_state.persist_path or self.persist_path_for(provider)
            if target is not None and new_state.raw_blob is not None:
                _atomic_write_0600(target, (json.dumps(new_state.raw_blob, indent=2) + "\n").encode("utf-8"))
            return new_state

    async def _do_refresh_http(self, state: _OAuthState) -> _OAuthState:
        url_env, url_def, cid_env, cid_def = OAUTH_DEFAULTS[state.provider]
        url, client_id = self.env.get(url_env) or url_def, self.env.get(cid_env) or cid_def
        own = self._http_client is None
        client = self._http_client or httpx.AsyncClient(http2=False, timeout=20.0)
        try:
            resp = await client.post(url, json={"grant_type": "refresh_token", "refresh_token": state.refresh_token, "client_id": client_id})
        except httpx.HTTPError as exc:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh network error: {type(exc).__name__}") from exc
        finally:
            if own:
                await client.aclose()
        if resp.status_code != 200:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh failed ({resp.status_code}): {_safe_oauth_err_detail(resp)}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh returned invalid JSON") from exc
        access = str(data.get("access_token") or data.get("accessToken") or "").strip()
        if not access:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh missing access_token")
        refresh = str(data.get("refresh_token") or data.get("refreshToken") or state.refresh_token or "")
        exp_in = data.get("expires_in")
        exp = (time.time() + float(exp_in)) if isinstance(exp_in, (int, float)) and not isinstance(exp_in, bool) else (
            _norm_exp(data.get("expires_at") or data.get("expiresAt")) or _jwt_exp(access)
        )
        blob = dict(state.raw_blob or {})
        if state.provider == "openai":
            toks = {**dict(blob.get("tokens") or {}), "access_token": access}
            if refresh:
                toks["refresh_token"] = refresh
            if exp is not None:
                toks["expires_at"] = exp
            if state.account_id:
                toks["account_id"] = state.account_id
            blob["tokens"] = toks
        else:
            inner = {**dict(blob.get("claudeAiOauth") or blob), "accessToken": access}
            if refresh:
                inner["refreshToken"] = refresh
            if exp is not None:
                inner["expiresAt"] = int(exp * 1000)
            blob = {"claudeAiOauth": inner} if "claudeAiOauth" in blob else inner
        return _OAuthState(state.provider, access, refresh or None, exp, state.account_id, blob, state.persist_path)

    def _build_signed(self, state: _OAuthState, upstream_override: str | None) -> SignedRequest:
        tok = state.access_token
        if state.provider == "anthropic":
            base = (upstream_override or self.env.get("SWARMORY_PROXY_ANTHROPIC") or "https://api.anthropic.com").rstrip("/")

            def sign_claude(hdrs: dict[str, str], path: str) -> tuple[dict[str, str], str]:
                betas = [b.strip() for b in hdrs.get("anthropic-beta", "").split(",") if b.strip()]
                if "oauth-2025-04-20" not in betas:
                    betas.append("oauth-2025-04-20")
                return {**hdrs, "authorization": f"Bearer {tok}", "anthropic-beta": ",".join(betas)}, path

            return SignedRequest(sign_claude, base, state.expires_at, is_oauth=True, oauth_provider="anthropic", token_snapshot=tok)

        base = (upstream_override or self.env.get("SWARMORY_PROXY_OPENAI") or "https://chatgpt.com/backend-api/codex").rstrip("/")
        acct = state.account_id or ""
        return SignedRequest(
            lambda hdrs, p: ({**hdrs, "authorization": f"Bearer {tok}", "chatgpt-account-id": acct}, p.removeprefix("v1/")),
            base,
            state.expires_at,
            is_oauth=True,
            is_codex_oauth=True,
            oauth_provider="openai",
            token_snapshot=tok,
        )


class AnthropicRoute:
    name, protocol = "anthropic", "anthropic"
    prefixes = ("anthropic/", "")
    env_key, login_var = "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"
    upstream_env, default_upstream = "SWARMORY_PROXY_ANTHROPIC", "https://api.anthropic.com"
    self_hosted = False
    _routes = {("POST", "v1/messages"): True, ("POST", "v1/messages/count_tokens"): False, ("GET", "v1/models"): False}

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        return (self._routes[(method, subpath)], subpath, None) if (method, subpath) in self._routes else None

    def sign_api_key(self, env: dict[str, str], upstream_override: str | None = None, **_kw: Any) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        if not key:
            return None
        base = (upstream_override or env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        return SignedRequest(lambda hdrs, p: ({**hdrs, "x-api-key": key}, p), base)

    def error_body(self, status: int, message: str, error_type: str = "proxy_error") -> dict[str, Any]:
        return {"type": "error", "error": {"type": error_type, "message": message}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"data": [{"id": m, "type": "model"} for m in models]}


class GeminiRoute:
    name, protocol = "google", "gemini"
    prefixes = ("gemini/", "google/")
    env_key, login_var = "GEMINI_API_KEY", None
    env_keys: tuple[str, ...] = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    upstream_env, default_upstream = "SWARMORY_PROXY_GEMINI", "https://generativelanguage.googleapis.com"
    self_hosted = False

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        if method == "GET":
            if subpath in ("v1beta/models", "v1/models"):
                return False, subpath, None
            if m := GEMINI_MODEL_INFO_RE.match(subpath):
                return False, f"{m[1]}*", m[2]
        if method == "POST" and (m := GEMINI_MODEL_RE.match(subpath)):
            return m[3] != ":countTokens", f"{m[1]}*{m[3]}", m[2]
        return None

    def sign_api_key(self, env: dict[str, str], upstream_override: str | None = None, **_kw: Any) -> SignedRequest | None:
        key = next(((env.get(k) or "").strip() for k in self.env_keys if (env.get(k) or "").strip()), "")
        if not key:
            return None
        base = (upstream_override or env.get(self.upstream_env) or self.default_upstream).rstrip("/").removesuffix("/v1beta")
        return SignedRequest(lambda hdrs, p: ({**hdrs, "x-goog-api-key": key}, p), base)

    def error_body(self, status: int, message: str, error_type: str = "proxy_error") -> dict[str, Any]:
        return {"error": {"code": status, "message": message, "status": error_type.upper(), "type": error_type}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"models": [{"name": f"models/{m}"} for m in models]}


class OpenAICompatRoute:
    """OpenAI route with optional `--upstream-proxy` override for self-hosted vLLM/LiteLLM servers."""

    protocol = "openai"
    _routes = {
        ("POST", "v1/chat/completions"): (True, "v1/chat/completions"),
        ("POST", "chat/completions"): (True, "v1/chat/completions"),
        ("POST", "v1/responses"): (True, "v1/responses"),
        ("POST", "responses"): (True, "v1/responses"),
        ("POST", "v1/responses/compact"): (True, "v1/responses/compact"),
        ("POST", "responses/compact"): (True, "v1/responses/compact"),
        ("GET", "v1/models"): (False, "v1/models"),
        ("GET", "models"): (False, "v1/models"),
    }

    def __init__(
        self,
        name: str,
        prefixes: tuple[str, ...],
        env_key: str,
        upstream_env: str,
        default_upstream: str,
        *,
        require_key: bool = True,
        self_hosted: bool = False,
        login_var: str | None = None,
    ):
        self.name, self.prefixes, self.env_key = name, prefixes, env_key
        self.upstream_env, self.default_upstream = upstream_env, default_upstream
        self.require_key, self.self_hosted, self.login_var = require_key, self_hosted, login_var

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        hit = self._routes.get((method, subpath))
        return (hit[0], hit[1], None) if hit is not None else None

    def sign_api_key(
        self,
        env: dict[str, str],
        upstream_override: str | None = None,
        *,
        upstream_proxy: str | None = None,
    ) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        up_key = (env.get("SWARMORY_UPSTREAM_PROXY_KEY") or "").strip()
        use_up = bool(upstream_proxy)
        # Never leak OPENAI_API_KEY to a custom --upstream-proxy; use SWARMORY_UPSTREAM_PROXY_KEY or keyless.
        eff_key = up_key if use_up else key
        if self.require_key and not eff_key and not use_up:
            return None
        raw_base = (upstream_override or (upstream_proxy if use_up else None) or env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        base_has_v1 = raw_base.endswith("/v1")
        is_self = self.self_hosted or use_up

        def sign(hdrs: dict[str, str], path: str) -> tuple[dict[str, str], str]:
            out_hdrs = {**hdrs, "authorization": f"Bearer {eff_key}"} if eff_key else dict(hdrs)
            np = path.lstrip("/")
            if base_has_v1 and np.startswith("v1/"):
                np = np[3:]
            elif not base_has_v1 and not np.startswith("v1/"):
                np = f"v1/{np}"
            return out_hdrs, np

        return SignedRequest(sign, raw_base, self_hosted=is_self)

    def error_body(self, status: int, message: str, error_type: str = "proxy_error") -> dict[str, Any]:
        return {"error": {"message": message, "type": error_type, "code": error_type}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}


ROUTES: tuple[Any, ...] = (
    OpenAICompatRoute("openai", ("openai/",), "OPENAI_API_KEY", "SWARMORY_PROXY_OPENAI", "https://api.openai.com", login_var="CODEX_AUTH_JSON"),
    GeminiRoute(),
    AnthropicRoute(),
)


def resolve_route(method: str, raw_path: str) -> tuple[Any, bool, str, str, str | None] | None:
    p = raw_path.strip("/")
    if p.startswith("model/"):
        p = p[len("model/"):]
    for route in ROUTES:
        for pref in route.prefixes:
            if pref and not p.startswith(pref):
                continue
            sub = p[len(pref):] if pref else p
            if matched := route.match(method, sub):
                return route, matched[0], matched[1], sub, matched[2]
    return None
