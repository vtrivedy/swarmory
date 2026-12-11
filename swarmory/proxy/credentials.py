"""Provider routes, upstream credential signing, and single-flight OAuth refresh."""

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
from typing import Any, Callable

import httpx

MAX_OAUTH_AGENTS = 10
OAUTH_HARNESS_PROVIDER: dict[str, str] = {"claude-code": "anthropic", "codex": "openai"}
OAUTH_HARNESSES: frozenset[str] = frozenset(OAUTH_HARNESS_PROVIDER)


def resolve_max_oauth_agents(env: dict[str, str] | None = None, *, limit: int | None = None) -> int | None:
    """Resolve effective OAuth agent limit (`None` means unlimited).

    Precedence: explicit `limit` > `SWARMORY_MAX_OAUTH_AGENTS` env var > `MAX_OAUTH_AGENTS` default.
    """
    if limit is not None:
        if isinstance(limit, bool):
            raise OAuthError(f"invalid max_oauth_agents={limit!r}: expected int or None")
        val = int(limit)
        return None if val <= 0 else val
    raw_env = ((env if env is not None else os.environ).get("SWARMORY_MAX_OAUTH_AGENTS") or "").strip().lower()
    if not raw_env:
        return MAX_OAUTH_AGENTS
    if raw_env in ("none", "unlimited", "inf", "off", "0"):
        return None
    try:
        parsed = int(raw_env)
    except ValueError as exc:
        raise OAuthError(f"invalid SWARMORY_MAX_OAUTH_AGENTS={raw_env!r}: expected int or 'none'") from exc
    return None if parsed <= 0 else parsed


DEFAULT_REFRESH_MARGIN_S = 300.0
_OAUTH_SPECS = {
    "anthropic": {
        "url_env": "SWARMORY_CLAUDE_OAUTH_REFRESH_URL",
        "url_default": "https://console.anthropic.com/v1/oauth/token",
        "client_id_env": "SWARMORY_CLAUDE_OAUTH_CLIENT_ID",
        "client_id_default": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
        "upstream_env": "SWARMORY_ANTHROPIC_URL",
        "upstream_default": "https://api.anthropic.com",
        "reauth_hint": "re-run `claude setup-token`",
    },
    "openai": {
        "url_env": "SWARMORY_CODEX_OAUTH_REFRESH_URL",
        "url_default": "https://auth.openai.com/oauth/token",
        "client_id_env": "SWARMORY_CODEX_OAUTH_CLIENT_ID",
        "client_id_default": "app_EMoamEEZ73f0CkXaXp7hrann",
        "upstream_env": "SWARMORY_OPENAI_URL",
        "upstream_default": "https://chatgpt.com/backend-api/codex",
        "reauth_hint": "re-authenticate `codex login`",
    },
}
GEMINI_MODEL_RE = re.compile(
    r"^(v1(?:beta)?/models/)([^/:]+)(:(?:generateContent|streamGenerateContent|countTokens))\Z"
)
GEMINI_MODEL_INFO_RE = re.compile(r"^(v1(?:beta)?/models/)([^/:]+)\Z")
_OPENAI_ROUTES = {
    ("POST", "v1/chat/completions"): (True, "v1/chat/completions"),
    ("POST", "chat/completions"): (True, "v1/chat/completions"),
    ("POST", "v1/responses"): (True, "v1/responses"),
    ("POST", "responses"): (True, "v1/responses"),
    ("POST", "v1/responses/compact"): (True, "v1/responses/compact"),
    ("POST", "responses/compact"): (True, "v1/responses/compact"),
    ("GET", "v1/models"): (False, "v1/models"),
    ("GET", "models"): (False, "v1/models"),
}
_ANTHROPIC_ROUTES = {
    ("POST", "v1/messages"): True,
    ("POST", "v1/messages/count_tokens"): False,
    ("GET", "v1/models"): False,
}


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
    oauth_provider: str | None = None
    token_snapshot: str = ""
    self_hosted: bool = False

    @property
    def is_oauth(self) -> bool:
        return self.oauth_provider is not None

    @property
    def is_codex_oauth(self) -> bool:
        return self.oauth_provider == "openai"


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


def _codex_auth_path(env: dict[str, str], *, allow_default_home: bool) -> Path | None:
    if codex_home := (env.get("CODEX_HOME") or "").strip():
        return Path(codex_home).expanduser() / "auth.json"
    if host_home := (env.get("HOME") or "").strip():
        return Path(host_home).expanduser() / ".codex" / "auth.json"
    return (Path.home() / ".codex" / "auth.json") if allow_default_home else None


def resolve_codex_auth(
    env: dict[str, str] | None = None,
    *,
    allow_default_home: bool = True,
    require_tokens: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve and validate Codex OAuth JSON from `CODEX_AUTH_JSON` (inline or file) or `auth.json`."""
    e = os.environ if env is None else env

    def _validate(raw_str: str, label: str) -> tuple[str | None, str | None]:
        try:
            obj = json.loads(raw_str)
        except ValueError:
            return None, f"{label} is not valid JSON"
        if not isinstance(obj, dict) or not obj:
            return None, f"{label} must be a non-empty JSON object"
        if require_tokens:
            toks = obj.get("tokens")
            if (
                not isinstance(toks, dict)
                or not str(toks.get("access_token") or "").strip()
                or not str(toks.get("account_id") or "").strip()
            ):
                return None, f"{label} missing tokens.access_token or tokens.account_id"
        return raw_str, None

    if raw := (e.get("CODEX_AUTH_JSON") or "").strip():
        if not raw.startswith("{"):
            cand = Path(raw).expanduser()
            if cand.is_file():
                try:
                    raw = cand.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    pass
        return _validate(raw, "CODEX_AUTH_JSON")

    if (auth_path := _codex_auth_path(e, allow_default_home=allow_default_home)) is not None and auth_path.is_file():
        try:
            raw = auth_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None, f"{auth_path} is not valid JSON"
        return _validate(raw, str(auth_path))

    return None, "OAuth subscription mode requires CODEX_AUTH_JSON or a valid ~/.codex/auth.json"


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
            if isinstance(err, dict):
                err = err.get("code") or err.get("type") or err.get("message")
            parts = [str(p)[:120] for p in (err, data.get("error_description")) if isinstance(p, str) and p.strip()]
            if parts:
                return ": ".join(parts)
    except ValueError:
        pass
    return f"HTTP {resp.status_code}"


class OAuthManager:
    """Single-flight OAuth token holder & refresher."""

    def __init__(
        self,
        env: dict[str, str],
        *,
        http_client: httpx.AsyncClient | None = None,
        refresh_margin_s: float = DEFAULT_REFRESH_MARGIN_S,
        oauth_dir: Path | str | None = None,
        local_auth_files: dict[str, Path] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.env = env
        self._http_client = http_client
        self.refresh_margin_s = refresh_margin_s
        raw_dir = oauth_dir if oauth_dir is not None else (env.get("SWARMORY_OAUTH_DIR") or "").strip() or None
        self.oauth_dir = Path(raw_dir).expanduser() if raw_dir is not None else None
        self.local_auth_files = dict(local_auth_files or {})
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._states: dict[str, _OAuthState] = {}

    def check_agent_limit(self, agent_count: int, *, max_agents: int | None = None) -> None:
        eff = resolve_max_oauth_agents(self.env, limit=max_agents)
        if eff is not None and agent_count > eff:
            raise OAuthError(
                f"OAuth subscription mode is limited to <= {eff} agents "
                f"(got {agent_count}); set [limits] max_oauth_agents, --max-oauth-agents, or SWARMORY_MAX_OAUTH_AGENTS (0 for unlimited)"
            )

    def persist_path_for(self, provider: str) -> Path | None:
        if provider in self.local_auth_files:
            return self.local_auth_files[provider]
        if val := (self.env.get(f"SWARMORY_{provider.upper()}_AUTH_FILE") or "").strip():
            return Path(val).expanduser()
        if self.oauth_dir is not None:
            return self.oauth_dir / f"{provider}.json"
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
        if not raw and provider == "anthropic":
            raw = (self.env.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
        elif not raw and provider == "openai":
            resolved, _err = resolve_codex_auth(self.env, allow_default_home=False, require_tokens=True)
            if resolved:
                raw = resolved
                if not (self.env.get("CODEX_AUTH_JSON") or "").strip() and persist is None:
                    persist = _codex_auth_path(self.env, allow_default_home=False)
        if not raw:
            return None
        state = self._parse_token(provider, raw, persist)
        if state is not None:
            self._states[provider] = state
        return state

    def _parse_token(self, provider: str, raw: str, persist: Path | None) -> _OAuthState | None:
        if provider == "anthropic" and not raw.startswith("{"):
            return _OAuthState("anthropic", raw, expires_at=_jwt_exp(raw), persist_path=persist)
        try:
            blob = json.loads(raw)
            if provider == "openai":
                toks = blob["tokens"]
                access, acct = str(toks["access_token"]).strip(), str(toks["account_id"]).strip()
                if not access or not acct:
                    return None
                refresh = toks.get("refresh_token")
                exp = _norm_exp(toks.get("expires_at")) or _jwt_exp(access)
                return _OAuthState("openai", access, str(refresh) if refresh else None, exp, acct, blob, persist)
            inner = blob.get("claudeAiOauth") if isinstance(blob.get("claudeAiOauth"), dict) else blob
            access = str(inner.get("accessToken") or inner.get("access_token") or "").strip()
            if not access:
                return None
            refresh = inner.get("refreshToken") or inner.get("refresh_token")
            exp = _norm_exp(inner.get("expiresAt") or inner.get("expires_at")) or _jwt_exp(access)
            return _OAuthState("anthropic", access, str(refresh) if refresh else None, exp, raw_blob=blob, persist_path=persist)
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def _needs_refresh(self, state: _OAuthState) -> bool:
        return state.expires_at is not None and state.expires_at <= self._clock() + self.refresh_margin_s

    def _is_expired(self, state: _OAuthState) -> bool:
        return state.expires_at is not None and state.expires_at <= self._clock()

    async def get_signed(
        self,
        provider: str,
        *,
        agent_count: int = 1,
        max_agents: int | None = None,
        force_refresh: bool = False,
        failed_token: str | None = None,
    ) -> SignedRequest:
        self.check_agent_limit(agent_count, max_agents=max_agents)
        state = self._load_state(provider)
        if state is None:
            raise OAuthRefreshError(f"missing OAuth login for {provider}")
        if force_refresh or self._needs_refresh(state):
            state = await self._refresh_single_flight(provider, force=force_refresh, failed_token=failed_token or state.access_token)
        if self._is_expired(state):
            raise OAuthRefreshError(f"{provider} OAuth token expired and could not be refreshed")
        return self._build_signed(state)

    async def _refresh_single_flight(self, provider: str, *, force: bool, failed_token: str | None) -> _OAuthState:
        async with self._locks.setdefault(provider, asyncio.Lock()):
            state = self._load_state(provider)
            if state is None:
                raise OAuthRefreshError(f"missing OAuth login for {provider}")
            if (failed_token and state.access_token != failed_token or not force) and not self._needs_refresh(state):
                return state
            if not state.refresh_token:
                if self._is_expired(state) or force:
                    hint = _OAUTH_SPECS[provider]["reauth_hint"]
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
        spec = _OAUTH_SPECS[state.provider]
        url = self.env.get(spec["url_env"]) or spec["url_default"]
        client_id = self.env.get(spec["client_id_env"]) or spec["client_id_default"]
        own = self._http_client is None
        client = self._http_client or httpx.AsyncClient(http2=False, timeout=20.0)
        try:
            resp = await client.post(
                url, json={"grant_type": "refresh_token", "refresh_token": state.refresh_token, "client_id": client_id}
            )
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
        exp = (
            self._clock() + float(exp_in)
            if isinstance(exp_in, (int, float)) and not isinstance(exp_in, bool)
            else (_norm_exp(data.get("expires_at") or data.get("expiresAt")) or _jwt_exp(access))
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

    def _build_signed(self, state: _OAuthState) -> SignedRequest:
        spec = _OAUTH_SPECS[state.provider]
        base = (self.env.get(spec["upstream_env"]) or spec["upstream_default"]).rstrip("/")
        tok = state.access_token
        if state.provider == "anthropic":

            def sign_claude(hdrs: dict[str, str], path: str) -> tuple[dict[str, str], str]:
                betas = [b.strip() for b in hdrs.get("anthropic-beta", "").split(",") if b.strip()]
                if "oauth-2025-04-20" not in betas:
                    betas.append("oauth-2025-04-20")
                return {**hdrs, "authorization": f"Bearer {tok}", "anthropic-beta": ",".join(betas)}, path

            return SignedRequest(sign_claude, base, oauth_provider="anthropic", token_snapshot=tok)

        acct = state.account_id or ""
        return SignedRequest(
            lambda hdrs, p: ({**hdrs, "authorization": f"Bearer {tok}", "chatgpt-account-id": acct}, p.removeprefix("v1/")),
            base,
            oauth_provider="openai",
            token_snapshot=tok,
        )


@dataclass(frozen=True)
class Route:
    """Declarative LLM provider route (Anthropic, OpenAI, or Gemini)."""

    name: str
    protocol: str
    prefixes: tuple[str, ...]
    env_keys: tuple[str, ...]
    upstream_env: str
    default_upstream: str
    login_var: str | None = None
    self_hosted: bool = False
    require_key: bool = True

    @property
    def env_key(self) -> str:
        return self.env_keys[0]

    def match(self, method: str, subpath: str) -> tuple[bool, str, str | None] | None:
        if self.protocol == "openai":
            hit = _OPENAI_ROUTES.get((method, subpath))
            return (hit[0], hit[1], None) if hit is not None else None
        if self.protocol == "anthropic":
            return (_ANTHROPIC_ROUTES[(method, subpath)], subpath, None) if (method, subpath) in _ANTHROPIC_ROUTES else None
        if method == "GET":
            if subpath in ("v1beta/models", "v1/models"):
                return False, subpath, None
            if m := GEMINI_MODEL_INFO_RE.match(subpath):
                return False, f"{m[1]}*", m[2]
        if method == "POST" and (m := GEMINI_MODEL_RE.match(subpath)):
            return m[3] != ":countTokens", f"{m[1]}*{m[3]}", m[2]
        return None

    def sign_api_key(self, env: dict[str, str], *, upstream_proxy: str | None = None) -> SignedRequest | None:
        if self.protocol == "openai":
            use_up = bool(upstream_proxy)
            # Never leak OPENAI_API_KEY to a custom --upstream-proxy; use SWARMORY_UPSTREAM_PROXY_KEY or keyless.
            eff_key = (env.get("SWARMORY_UPSTREAM_PROXY_KEY") or "").strip() if use_up else (env.get(self.env_key) or "").strip()
            if self.require_key and not eff_key and not use_up:
                return None
            raw_base = ((upstream_proxy if use_up else None) or env.get(self.upstream_env) or self.default_upstream).rstrip("/")
            base_has_v1 = raw_base.endswith("/v1")

            def sign_openai(hdrs: dict[str, str], path: str) -> tuple[dict[str, str], str]:
                out_hdrs = {**hdrs, "authorization": f"Bearer {eff_key}"} if eff_key else dict(hdrs)
                np = path.lstrip("/")
                if base_has_v1 and np.startswith("v1/"):
                    np = np[3:]
                elif not base_has_v1 and not np.startswith("v1/"):
                    np = f"v1/{np}"
                return out_hdrs, np

            return SignedRequest(sign_openai, raw_base, self_hosted=self.self_hosted or use_up)

        key = next(((env.get(k) or "").strip() for k in self.env_keys if (env.get(k) or "").strip()), "")
        if not key:
            return None
        base = (env.get(self.upstream_env) or self.default_upstream).rstrip("/")
        if self.protocol == "gemini":
            return SignedRequest(lambda hdrs, p: ({**hdrs, "x-goog-api-key": key}, p), base.removesuffix("/v1beta"))
        return SignedRequest(lambda hdrs, p: ({**hdrs, "x-api-key": key}, p), base)

    def error_body(self, status: int, message: str, error_type: str = "proxy_error") -> dict[str, Any]:
        if self.protocol == "anthropic":
            return {"type": "error", "error": {"type": error_type, "message": message}}
        if self.protocol == "gemini":
            return {"error": {"code": status, "message": message, "status": error_type.upper(), "type": error_type}}
        return {"error": {"message": message, "type": error_type, "code": error_type}}

    def static_models(self, models: list[str]) -> dict[str, Any]:
        if self.protocol == "anthropic":
            return {"data": [{"id": m, "type": "model"} for m in models]}
        if self.protocol == "gemini":
            return {"models": [{"name": f"models/{m}"} for m in models]}
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models]}


ROUTES: tuple[Route, ...] = (
    Route("openai", "openai", ("openai/",), ("OPENAI_API_KEY",), "SWARMORY_OPENAI_URL", "https://api.openai.com", login_var="CODEX_AUTH_JSON"),
    Route("google", "gemini", ("gemini/", "google/"), ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "SWARMORY_GEMINI_URL", "https://generativelanguage.googleapis.com"),
    Route("anthropic", "anthropic", ("anthropic/", ""), ("ANTHROPIC_API_KEY",), "SWARMORY_ANTHROPIC_URL", "https://api.anthropic.com", login_var="CLAUDE_CODE_OAUTH_TOKEN"),
)


def resolve_route(method: str, raw_path: str) -> tuple[Route, bool, str, str, str | None] | None:
    p = raw_path.strip("/").removeprefix("model/")
    for route in ROUTES:
        for pref in route.prefixes:
            if pref and not p.startswith(pref):
                continue
            sub = p[len(pref):] if pref else p
            if matched := route.match(method, sub):
                return route, matched[0], matched[1], sub, matched[2]
    return None
