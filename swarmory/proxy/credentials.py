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
DEFAULT_CLAUDE_REFRESH_URL = "https://console.anthropic.com/v1/oauth/token"
DEFAULT_CODEX_REFRESH_URL = "https://auth.openai.com/oauth/token"
DEFAULT_CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
DEFAULT_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

GEMINI_MODEL_RE = re.compile(
    r"^(v1(?:beta)?/models/)([^/:]+)(:(?:generateContent|streamGenerateContent|countTokens))\Z"
)


class OAuthError(RuntimeError):
    """Base error for OAuth guardrails or missing/expired logins."""


class OAuthRefreshError(OAuthError):
    """Raised when an OAuth token is expired or fails single-flight refresh."""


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
    def error_body(self, status: int, message: str) -> dict[str, Any]: ...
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
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        exp = claims.get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None
    except Exception:
        return None


def _normalize_exp(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        return f / 1000.0 if f > 1e12 else f
    return None


def _is_modal_env(env: dict[str, str]) -> bool:
    return bool(env.get("MODAL_TASK_ID") or env.get("MODAL_IS_REMOTE"))


def _atomic_write_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
        self.modal = _is_modal_env(env) if modal is None else modal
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

    def _lock_for(self, provider: str) -> asyncio.Lock:
        lock = self._locks.get(provider)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[provider] = lock
        return lock

    def persist_path_for(self, provider: str) -> Path | None:
        if self.modal:
            return Path("/tmp/swarmory-oauth") / f"{provider}.json"
        if provider in self.local_auth_files:
            return self.local_auth_files[provider]
        env_key = f"SWARMORY_{provider.upper()}_AUTH_FILE"
        if self.env.get(env_key):
            return Path(self.env[env_key])
        return None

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

        if provider == "anthropic":
            raw = raw or (self.env.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
            if not raw:
                return None
            state = self._parse_claude(raw, persist)
        elif provider == "openai":
            raw = raw or (self.env.get("CODEX_AUTH_JSON") or "").strip()
            if not raw:
                return None
            state = self._parse_codex(raw, persist)
        else:
            return None

        if state is not None:
            self._states[provider] = state
        return state

    def _parse_claude(self, raw: str, persist: Path | None) -> _OAuthState | None:
        if raw.startswith("{"):
            try:
                blob = json.loads(raw)
                inner = blob.get("claudeAiOauth") if isinstance(blob.get("claudeAiOauth"), dict) else blob
                access = str(inner.get("accessToken") or inner.get("access_token") or "").strip()
                if not access:
                    return None
                refresh = inner.get("refreshToken") or inner.get("refresh_token")
                exp = _normalize_exp(inner.get("expiresAt") or inner.get("expires_at")) or _jwt_exp(access)
                return _OAuthState(
                    provider="anthropic",
                    access_token=access,
                    refresh_token=str(refresh) if refresh else None,
                    expires_at=exp,
                    raw_blob=blob,
                    persist_path=persist,
                )
            except (ValueError, TypeError, AttributeError):
                return None
        return _OAuthState(
            provider="anthropic",
            access_token=raw,
            expires_at=_jwt_exp(raw),
            persist_path=persist,
        )

    def _parse_codex(self, raw: str, persist: Path | None) -> _OAuthState | None:
        try:
            blob = json.loads(raw)
            tokens = blob["tokens"]
            access = str(tokens["access_token"]).strip()
            account_id = str(tokens["account_id"]).strip()
            if not access or not account_id:
                return None
            refresh = tokens.get("refresh_token")
            exp = _normalize_exp(tokens.get("expires_at")) or _jwt_exp(access)
            return _OAuthState(
                provider="openai",
                access_token=access,
                refresh_token=str(refresh) if refresh else None,
                expires_at=exp,
                account_id=account_id,
                raw_blob=blob,
                persist_path=persist,
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def _needs_refresh(self, state: _OAuthState, now: float | None = None) -> bool:
        if state.expires_at is None:
            return False
        t = time.time() if now is None else now
        return state.expires_at <= t + self.refresh_margin_s

    def _is_expired(self, state: _OAuthState, now: float | None = None) -> bool:
        if state.expires_at is None:
            return False
        t = time.time() if now is None else now
        return state.expires_at <= t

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
            state = await self._refresh_single_flight(
                provider, force=force_refresh, failed_token=failed_token or state.access_token
            )

        if self._is_expired(state):
            raise OAuthRefreshError(f"{provider} OAuth token expired and could not be refreshed")

        return self._build_signed(state, upstream_override)

    async def preflight(
        self,
        provider: str,
        *,
        seat_count: int = 1,
        min_ttl_s: float = DEFAULT_REFRESH_MARGIN_S,
    ) -> float | None:
        """Verify seat count <= 10 and ensure OAuth token has at least `min_ttl_s` remaining."""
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
                raise OAuthRefreshError(
                    f"{provider} OAuth token TTL too low ({max(0.0, state.expires_at - now):.0f}s < {min_ttl_s:.0f}s)"
                )
        return (state.expires_at - now) if state.expires_at is not None else None

    async def _refresh_single_flight(
        self,
        provider: str,
        *,
        force: bool,
        failed_token: str | None,
    ) -> _OAuthState:
        lock = self._lock_for(provider)
        async with lock:
            state = self._load_state(provider)
            if state is None:
                raise OAuthRefreshError(f"missing OAuth login for {provider}")

            # Double-check after acquiring lock: another coroutine may have already rotated the token!
            if failed_token and state.access_token != failed_token and not self._needs_refresh(state):
                return state
            if not force and not self._needs_refresh(state):
                return state

            if not state.refresh_token:
                if self._is_expired(state) or force:
                    raise OAuthRefreshError(f"{provider} OAuth token expired with no refresh_token")
                return state

            new_state = await self._do_refresh_http(state)
            self._states[provider] = new_state
            self._persist_state(new_state)
            return new_state

    async def _do_refresh_http(self, state: _OAuthState) -> _OAuthState:
        if state.provider == "anthropic":
            url = self.env.get("SWARMORY_CLAUDE_OAUTH_REFRESH_URL") or DEFAULT_CLAUDE_REFRESH_URL
            client_id = self.env.get("SWARMORY_CLAUDE_OAUTH_CLIENT_ID") or DEFAULT_CLAUDE_CLIENT_ID
        else:
            url = self.env.get("SWARMORY_CODEX_OAUTH_REFRESH_URL") or DEFAULT_CODEX_REFRESH_URL
            client_id = self.env.get("SWARMORY_CODEX_OAUTH_CLIENT_ID") or DEFAULT_CODEX_CLIENT_ID

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": state.refresh_token,
            "client_id": client_id,
        }
        own_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(http2=False, timeout=20.0)
        try:
            resp = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh network error: {exc}") from exc
        finally:
            if own_client:
                await client.aclose()

        if resp.status_code != 200:
            raise OAuthRefreshError(
                f"{state.provider} OAuth refresh failed ({resp.status_code}): {resp.text[:200]}"
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh returned invalid JSON") from exc

        access = str(data.get("access_token") or data.get("accessToken") or "").strip()
        if not access:
            raise OAuthRefreshError(f"{state.provider} OAuth refresh missing access_token")
        refresh = str(data.get("refresh_token") or data.get("refreshToken") or state.refresh_token or "")
        expires_in = data.get("expires_in")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            exp = time.time() + float(expires_in)
        else:
            exp = _normalize_exp(data.get("expires_at") or data.get("expiresAt")) or _jwt_exp(access)

        blob = dict(state.raw_blob or {})
        if state.provider == "openai":
            tokens = dict(blob.get("tokens") or {})
            tokens["access_token"] = access
            if refresh:
                tokens["refresh_token"] = refresh
            if exp is not None:
                tokens["expires_at"] = exp
            if state.account_id:
                tokens["account_id"] = state.account_id
            blob["tokens"] = tokens
        else:
            inner = dict(blob.get("claudeAiOauth") or {}) if "claudeAiOauth" in blob else dict(blob)
            inner["accessToken"] = access
            if refresh:
                inner["refreshToken"] = refresh
            if exp is not None:
                inner["expiresAt"] = int(exp * 1000)
            blob = {"claudeAiOauth": inner} if "claudeAiOauth" in blob else inner

        return _OAuthState(
            provider=state.provider,
            access_token=access,
            refresh_token=refresh or None,
            expires_at=exp,
            account_id=state.account_id,
            raw_blob=blob,
            persist_path=state.persist_path,
        )

    def _persist_state(self, state: _OAuthState) -> None:
        target = state.persist_path or self.persist_path_for(state.provider)
        if target is None or state.raw_blob is None:
            return
        _atomic_write_0600(target, (json.dumps(state.raw_blob, indent=2) + "\n").encode("utf-8"))

    def _build_signed(self, state: _OAuthState, upstream_override: str | None) -> SignedRequest:
        tok = state.access_token
        if state.provider == "anthropic":
            base = (upstream_override or self.env.get("SWARMORY_PROXY_ANTHROPIC") or "https://api.anthropic.com").rstrip("/")

            def sign_claude(headers: dict[str, str], path: str) -> tuple[dict[str, str], str]:
                beta = headers.get("anthropic-beta", "").strip()
                betas = [b.strip() for b in beta.split(",") if b.strip()]
                if "oauth-2025-04-20" not in betas:
                    betas.append("oauth-2025-04-20")
                return {
                    **headers,
                    "authorization": f"Bearer {tok}",
                    "anthropic-beta": ",".join(betas),
                }, path

            return SignedRequest(
                sign=sign_claude,
                base_url=base,
                expires_at=state.expires_at,
                is_oauth=True,
                oauth_provider="anthropic",
                token_snapshot=tok,
            )

        base = (
            upstream_override
            or self.env.get("SWARMORY_PROXY_OPENAI")
            or "https://chatgpt.com/backend-api/codex"
        ).rstrip("/")
        acct = state.account_id or ""

        def sign_codex(headers: dict[str, str], path: str) -> tuple[dict[str, str], str]:
            out_path = path.removeprefix("v1/")
            return {
                **headers,
                "authorization": f"Bearer {tok}",
                "chatgpt-account-id": acct,
            }, out_path

        return SignedRequest(
            sign=sign_codex,
            base_url=base,
            expires_at=state.expires_at,
            is_oauth=True,
            is_codex_oauth=True,
            oauth_provider="openai",
            token_snapshot=tok,
        )


class AnthropicRoute:
    name = "anthropic"
    protocol = "anthropic"
    prefixes = ("anthropic/", "")
    env_key = "ANTHROPIC_API_KEY"
    login_var = "CLAUDE_CODE_OAUTH_TOKEN"
    upstream_env = "SWARMORY_PROXY_ANTHROPIC"
    default_upstream = "https://api.anthropic.com"
    self_hosted = False
    _routes = {
        ("POST", "v1/messages"): True,
        ("POST", "v1/messages/count_tokens"): False,
        ("GET", "v1/models"): False,
    }

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        if (method, subpath) in self._routes:
            return self._routes[(method, subpath)], subpath, None
        return None

    def sign_api_key(self, env: dict[str, str], upstream_override: str | None = None) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        if not key:
            return None
        base = (upstream_override or env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        return SignedRequest(
            sign=lambda hdrs, p: ({**hdrs, "x-api-key": key}, p),
            base_url=base,
        )

    def error_body(self, status: int, message: str) -> dict[str, Any]:
        return {"type": "error", "error": {"type": "proxy_error", "message": message}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"data": [{"id": m, "type": "model"} for m in models]}


class OpenAIRoute:
    name = "openai"
    protocol = "openai"
    prefixes = ("openai/",)
    env_key = "OPENAI_API_KEY"
    login_var = "CODEX_AUTH_JSON"
    upstream_env = "SWARMORY_PROXY_OPENAI"
    default_upstream = "https://api.openai.com"
    self_hosted = False
    _routes = {
        ("POST", "v1/responses"): True,
        ("POST", "v1/chat/completions"): True,
        ("GET", "v1/models"): False,
    }

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        if (method, subpath) in self._routes:
            return self._routes[(method, subpath)], subpath, None
        return None

    def sign_api_key(
        self,
        env: dict[str, str],
        upstream_override: str | None = None,
        *,
        upstream_proxy: str | None = None,
    ) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        if not key:
            if upstream_proxy:
                up_key = (env.get("SWARMORY_UPSTREAM_PROXY_KEY") or "").strip()
                base = (upstream_override or upstream_proxy).rstrip("/")
                base_has_v1 = base.endswith("/v1")

                def sign_up(hdrs: dict[str, str], p: str) -> tuple[dict[str, str], str]:
                    out_hdrs = {**hdrs, "authorization": f"Bearer {up_key}"} if up_key else dict(hdrs)
                    np = p.lstrip("/")
                    if base_has_v1 and np.startswith("v1/"):
                        np = np[3:]
                    return out_hdrs, np

                return SignedRequest(sign=sign_up, base_url=base, self_hosted=True)
            return None
        base = (upstream_override or env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        return SignedRequest(
            sign=lambda hdrs, p: ({**hdrs, "authorization": f"Bearer {key}"}, p),
            base_url=base,
        )

    def error_body(self, status: int, message: str) -> dict[str, Any]:
        return {"error": {"message": message, "type": "proxy_error", "code": "proxy_error"}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}


class GeminiRoute:
    name = "google"
    protocol = "gemini"
    prefixes = ("gemini/", "google/")
    env_key = "GEMINI_API_KEY"
    login_var = None
    upstream_env = "SWARMORY_PROXY_GEMINI"
    default_upstream = "https://generativelanguage.googleapis.com"
    self_hosted = False

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        if method == "GET" and subpath in ("v1beta/models", "v1/models"):
            return False, subpath, None
        if method == "POST" and (m := GEMINI_MODEL_RE.match(subpath)):
            is_call = m[3] != ":countTokens"
            return is_call, f"{m[1]}*{m[3]}", m[2]
        return None

    def sign_api_key(self, env: dict[str, str], upstream_override: str | None = None) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        if not key:
            return None
        base = (
            (upstream_override or env.get(self.upstream_env) or self.default_upstream)
            .rstrip("/")
            .removesuffix("/v1beta")
        )
        return SignedRequest(
            sign=lambda hdrs, p: ({**hdrs, "x-goog-api-key": key}, p),
            base_url=base,
        )

    def error_body(self, status: int, message: str) -> dict[str, Any]:
        return {"error": {"code": status, "message": message, "status": "PROXY_ERROR"}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"models": [{"name": f"models/{m}"} for m in models]}


class OpenAICompatRoute:
    """Parameterized OpenAI-compatible route for DeepSeek, OpenRouter, HF Router, and keyless vLLM/compat."""

    protocol = "openai"
    login_var = None
    _routes = {
        ("POST", "v1/chat/completions"): (True, "v1/chat/completions"),
        ("POST", "chat/completions"): (True, "v1/chat/completions"),
        ("POST", "v1/responses"): (True, "v1/responses"),
        ("POST", "responses"): (True, "v1/responses"),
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
    ):
        self.name = name
        self.prefixes = prefixes
        self.env_key = env_key
        self.upstream_env = upstream_env
        self.default_upstream = default_upstream
        self.require_key = require_key
        self.self_hosted = self_hosted

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        hit = self._routes.get((method, subpath))
        if hit is not None:
            is_call, canonical = hit
            return is_call, canonical, None
        return None

    def sign_api_key(
        self,
        env: dict[str, str],
        upstream_override: str | None = None,
        *,
        upstream_proxy: str | None = None,
    ) -> SignedRequest | None:
        key = (env.get(self.env_key) or "").strip()
        up_key = (env.get("SWARMORY_UPSTREAM_PROXY_KEY") or "").strip()
        effective_key = key or (up_key if (upstream_proxy or self.self_hosted) else "")

        if self.require_key and not effective_key and not upstream_proxy:
            return None

        use_upstream_proxy = bool(upstream_proxy) and (self.self_hosted or not key)
        raw_base = (
            upstream_override
            or (upstream_proxy if use_upstream_proxy else None)
            or env.get(self.upstream_env)
            or self.default_upstream
        ).rstrip("/")
        # Avoid double `/v1/v1/...` if the configured base URL already ends with `/v1`.
        base_has_v1 = raw_base.endswith("/v1")
        is_self = self.self_hosted or use_upstream_proxy

        def sign(hdrs: dict[str, str], path: str) -> tuple[dict[str, str], str]:
            out_hdrs = {**hdrs, "authorization": f"Bearer {effective_key}"} if effective_key else dict(hdrs)
            norm_path = path.lstrip("/")
            if base_has_v1 and norm_path.startswith("v1/"):
                norm_path = norm_path[3:]
            elif not base_has_v1 and not norm_path.startswith("v1/"):
                norm_path = f"v1/{norm_path}"
            return out_hdrs, norm_path

        return SignedRequest(sign=sign, base_url=raw_base, self_hosted=is_self)

    def error_body(self, status: int, message: str) -> dict[str, Any]:
        return {"error": {"message": message, "type": "proxy_error", "code": "proxy_error"}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}


ROUTES: tuple[Any, ...] = (
    OpenAIRoute(),
    GeminiRoute(),
    OpenAICompatRoute(
        "deepseek",
        ("deepseek/",),
        "DEEPSEEK_API_KEY",
        "SWARMORY_PROXY_DEEPSEEK",
        "https://api.deepseek.com",
        require_key=True,
        self_hosted=False,
    ),
    OpenAICompatRoute(
        "openrouter",
        ("openrouter/",),
        "OPENROUTER_API_KEY",
        "SWARMORY_PROXY_OPENROUTER",
        "https://openrouter.ai/api",
        require_key=True,
        self_hosted=False,
    ),
    OpenAICompatRoute(
        "hf",
        ("hf/",),
        "HF_TOKEN",
        "SWARMORY_PROXY_HF",
        "https://router.huggingface.co",
        require_key=True,
        self_hosted=False,
    ),
    OpenAICompatRoute(
        "vllm",
        ("vllm/",),
        "VLLM_API_KEY",
        "SWARMORY_PROXY_VLLM",
        "http://127.0.0.1:8000",
        require_key=False,
        self_hosted=True,
    ),
    OpenAICompatRoute(
        "compat",
        ("compat/",),
        "OPENAI_COMPAT_API_KEY",
        "SWARMORY_PROXY_COMPAT",
        "http://127.0.0.1:8000",
        require_key=False,
        self_hosted=True,
    ),
    AnthropicRoute(),
)


def resolve_route(method: str, raw_path: str) -> tuple[Any, bool, str, str, str | None] | None:
    """Resolve HTTP method + path -> `(route, is_model_call, route_key, subpath, path_model)`."""
    p = raw_path.strip("/")
    if p.startswith("model/"):
        p = p[len("model/"):]
    for route in ROUTES:
        for pref in route.prefixes:
            if pref and not p.startswith(pref):
                continue
            sub = p[len(pref):] if pref else p
            if matched := route.match(method, sub):
                is_call, rkey, pmodel = matched
                return route, is_call, rkey, sub, pmodel
    return None
