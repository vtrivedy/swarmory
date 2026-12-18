"""HTTP client for Swarmory agents, hooks, and operators (stdlib only)."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, TypeVar

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TRANSIENT_HTTP_CODES = frozenset({502, 503, 504})
_T = TypeVar("_T")


class Refused(Exception):
    """Raised when the Swarmory server refuses an HTTP request."""

    def __init__(self, status: int, error: str, detail: str = ""):
        msg = f"{status}: {error}" + (f" ({detail})" if detail else "")
        super().__init__(msg)
        self.status = status
        self.error = error
        self.detail = detail


def read_agent_token(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    if tf := e.get("SWARMORY_TOKEN_FILE"):
        return Path(tf).read_text(encoding="utf-8").strip()
    if tok := (e.get("SWARMORY_TOKEN") or "").strip():
        return tok
    if sdir := (e.get("SWARMORY_DIR") or "").strip():
        af = Path(sdir) / ".agent_token"
        if af.is_file():
            if tok := af.read_text(encoding="utf-8").strip():
                return tok
    raise KeyError("missing SWARMORY_TOKEN / SWARMORY_TOKEN_FILE")


class CursorStore:
    """Process-safe monotonic cursor file guarded by `fcntl.flock` + atomic `os.replace`."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    def _read_unlocked(self) -> int:
        if not self.path.is_file():
            return 0
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
            return int(raw) if raw.isdigit() else 0
        except OSError:
            return 0

    def read(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
            try:
                return self._read_unlocked()
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def advance(self, seq: int, *, reset: bool = False) -> int:
        target = max(0, int(seq))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                cur = self._read_unlocked()
                nxt = target if reset else max(cur, target)
                if nxt != cur or not self.path.is_file():
                    fd, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=str(self.path.parent))
                    try:
                        os.write(fd, f"{nxt}\n".encode("ascii"))
                        os.fsync(fd)
                        os.close(fd)
                        fd = -1
                        os.replace(tmp, self.path)
                    except Exception:
                        if fd >= 0:
                            os.close(fd)
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                        raise
                return nxt
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


class AgentClient:
    """HTTP client for agents, hooks, and operators."""

    def __init__(
        self,
        url: str,
        token: str,
        agent: str,
        *,
        team: str = "default",
        cursor_path: Path | str | None = None,
        timeout: float = 60.0,
        max_retries: int = 8,
    ):
        self.url = url.rstrip("/")
        self.token = token
        self.agent = agent
        self.team = team
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self._cursor_store = CursorStore(Path(cursor_path)) if cursor_path else None
        self._seen_cursor = self._cursor_store.read() if self._cursor_store else 0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AgentClient:
        e = os.environ if env is None else env
        url = e["SWARMORY_SERVER_URL"]
        token = read_agent_token(e)
        agent = e.get("SWARMORY_AGENT") or ""
        team = e.get("SWARMORY_TEAM") or "default"
        run_dir = e.get("SWARMORY_DIR")
        cursor_path = Path(run_dir) / ".seen_cursor" if run_dir else None
        return cls(url, token, agent, team=team, cursor_path=cursor_path)

    def seen_cursor(self) -> int:
        if self._cursor_store is not None:
            self._seen_cursor = max(self._seen_cursor, self._cursor_store.read())
        return self._seen_cursor

    def restore_cursor(self, seq: int) -> None:
        """Only a new worker may rewind the session's speculative reads to a committed turn."""
        self._seen_cursor = self._cursor_store.advance(seq, reset=True) if self._cursor_store else seq

    def record_cursor(self, seq: int) -> int:
        if self._cursor_store is not None:
            self._seen_cursor = self._cursor_store.advance(max(self._seen_cursor, int(seq)))
        else:
            self._seen_cursor = max(self._seen_cursor, int(seq))
        return self._seen_cursor

    def _open_with_retry(
        self,
        method: str,
        path: str,
        *,
        on_response: Callable[[Any], _T],
        data: bytes | None = None,
        content_type: str | None = None,
        timeout: float | None = None,
        token: str | None = None,
    ) -> _T:
        hdrs = {"Authorization": f"Bearer {token or self.token}"}
        if content_type:
            hdrs["Content-Type"] = content_type
        eff_timeout = self.timeout if timeout is None else float(timeout)
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(self.url + path, data=data, method=method, headers=hdrs)
            try:
                with OPENER.open(req, timeout=eff_timeout) as resp:
                    return on_response(resp)
            except urllib.error.HTTPError as err:
                raw = err.read() or b"{}"
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {"error": raw.decode("utf-8", errors="replace")}
                ref = Refused(
                    err.code,
                    str(parsed.get("error") or err.reason or "refused"),
                    str(parsed.get("detail") or ""),
                )
                if err.code in TRANSIENT_HTTP_CODES and attempt + 1 < self.max_retries:
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
                    continue
                raise ref from None
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        raise ConnectionError(f"swarmory server unreachable ({method} {path}): {last_err}")

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        data: bytes | None = None,
        content_type: str | None = None,
        timeout: float | None = None,
        token: str | None = None,
    ) -> bytes:
        return self._open_with_retry(
            method,
            path,
            on_response=lambda resp: resp.read(),
            data=data,
            content_type=content_type,
            timeout=timeout,
            token=token,
        )

    def fetch_text(self, path: str, *, timeout: float | None = None) -> str:
        return self._request_raw("GET", path, timeout=timeout).decode("utf-8", errors="replace")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        raw = self._request_raw(
            method,
            path,
            data=data,
            content_type="application/json" if data is not None else None,
            timeout=timeout,
            token=token,
        )
        return json.loads(raw) if raw else {}

    def act(
        self,
        action: str,
        body: dict[str, Any] | None = None,
        *,
        key: str | None = None,
        to: str | None = None,
        on: int | None = None,
        turn: int | None = None,
        call_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_turn = turn if turn is not None else int(os.environ.get("SWARMORY_TURN", "0") or "0")
        eff_meta: dict[str, Any] = {**(meta or {}), "seen_cursor": self.seen_cursor(), "turn": eff_turn}
        if call_id:
            eff_meta["call_id"] = call_id
        payload: dict[str, Any] = {
            "action": action,
            "key": key or f"act-{secrets.token_hex(6)}",
            "body": body or {},
            "meta": eff_meta,
        }
        if to is not None:
            payload["to"] = to
        if on is not None:
            payload["on"] = on
        return self._request_json("POST", "/act", body=payload)

    def peek(
        self,
        after: int,
        limit: int,
        *,
        tail: bool = False,
        kind: str | None = None,
        before: int | None = None,
    ) -> dict[str, Any]:
        """Read routed history without moving the worker's delivery cursor."""
        params: dict[str, Any] = {"peek": "1", "after": int(after), "limit": int(limit)}
        if tail:
            params["tail"] = "1"
        if kind:
            params["kind"] = kind
        if before is not None:
            params["before"] = int(before)
        return self._request_json("GET", f"/deliver?{urllib.parse.urlencode(params)}")

    def deliver(
        self,
        *,
        after: int | None = None,
        limit: int = 50,
        wait: float = 25.0,
        until_ready: bool = False,
    ) -> dict[str, Any]:
        """Wait for a wake or, for queued work, just for admission. Explicit cursors replay."""
        cur = self.seen_cursor() if after is None else max(0, int(after))
        qs = urllib.parse.urlencode({"after": cur, "limit": int(limit), "wait": float(wait)})
        if until_ready:
            qs += "&until_ready=1"
        res = self._request_json("GET", f"/deliver?{qs}", timeout=float(wait) + 30.0)
        new_cur = res.get("cursor")
        if after is None and isinstance(new_cur, int) and new_cur > cur:
            self.record_cursor(new_cur)
        return res

    def heartbeat(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/heartbeat", body=body or {}, timeout=10.0)

    def turn_end(
        self,
        turn: int,
        *,
        status: str = "ok",
        check_model: bool = False,
        call_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff_meta: dict[str, Any] = {**(meta or {}), "seen_cursor": self.seen_cursor()}
        if call_id:
            eff_meta["call_id"] = call_id
        payload: dict[str, Any] = {
            "turn": int(turn),
            "status": status,
            "check_model": bool(check_model),
            "meta": eff_meta,
        }
        return self._request_json("POST", "/turn-end", body=payload)

    def append_traces(self, items: str | bytes | list[dict[str, Any]]) -> dict[str, Any]:
        if isinstance(items, list):
            if not items:
                return {"ok": True, "bytes": 0}
            raw = ("\n".join(json.dumps(ev, ensure_ascii=False) for ev in items) + "\n").encode("utf-8")
        elif isinstance(items, str):
            raw = items.encode("utf-8")
        else:
            raw = items
        if not raw:
            return {"ok": True, "bytes": 0}
        res_raw = self._request_raw(
            "POST",
            "/traces/append",
            data=raw,
            content_type="application/x-ndjson",
            timeout=15.0,
        )
        return json.loads(res_raw) if res_raw else {"ok": True}

    def state(self, ext: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(ext, str) or not ext or any(c in ext for c in ("/", "\\", "..", "?", "#", "%")):
            raise ValueError("invalid state view")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be an object")
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request_json("GET", f"/state/{ext}{qs}")

    def state_overview(self) -> dict[str, Any]:
        return self.state("overview")

    def schemas(self) -> dict[str, Any]:
        return self._request_json("GET", "/schemas")

    def read_tools(self) -> list[dict[str, Any]]:
        return self._request_json("GET", "/read-tools")

    def download_seed_bundle(self, dest: Path | str) -> Path:
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)

        def _save(resp: Any) -> Path:
            fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fd = -1
                    shutil.copyfileobj(resp, fh, length=65536)
                os.replace(tmp, out)
                return out
            except Exception:
                if fd >= 0:
                    os.close(fd)
                if os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                raise

        return self._open_with_retry("GET", "/seed.bundle", on_response=_save, timeout=120.0)

    def status(self) -> dict[str, Any]:
        return self._request_json("GET", "/status")

    def op(self, payload: dict[str, Any], *, op_token: str | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/op", body=payload, token=op_token or self.token)

    def git_remote(self) -> str:
        return f"{self.url}/git"


def write_live_meta(run_dir: Path, **metadata: Any) -> None:
    """Publish operator credentials atomically, readable only by the owner."""
    fd, tmp = tempfile.mkstemp(dir=run_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"pid": os.getpid(), **metadata}, stream, indent=2)
        os.replace(tmp, run_dir / "live.json")
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_live_meta(run_dir: Path | str) -> dict[str, Any]:
    """Read live server metadata from `<run_dir>/live.json`, returning `{}` if absent/corrupt."""
    lf = Path(run_dir) / "live.json"
    if not lf.is_file():
        return {}
    try:
        data = json.loads(lf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        if type(pid := data.get("pid")) is int and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return {}
            except PermissionError:
                pass
        return data
    except (OSError, ValueError, OverflowError):
        return {}


def resolve_op_target(
    *,
    run: Path | str | None = None,
    url: str | None = None,
    token: str | None = None,
    use_env: bool = False,
) -> tuple[str, str]:
    """Resolve live operator `(url, op_token)` from explicit args, env, and/or `<run>/live.json`."""
    ambient = use_env and not run
    eff_url = (url or (os.environ.get("SWARMORY_SERVER_URL", "") if ambient else "")).strip()
    eff_tok = (token or (os.environ.get("SWARMORY_OP_TOKEN", "") if ambient else "")).strip()
    if run:
        live = read_live_meta(run)
        eff_url = eff_url or str(live.get("server_url") or "").strip()
        eff_tok = eff_tok or str(live.get("op_token") or "").strip()
    if not eff_url or not eff_tok:
        if run:
            raise ValueError(f"no live server metadata in {Path(run) / 'live.json'}")
        raise ValueError("specify --run <dir> with live.json or --url and --token")
    return eff_url.rstrip("/"), eff_tok


def build_op_payload(action: str, *, key: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """CLI and MCP share the request shape and the same idempotency semantics."""
    req: dict[str, Any] = {"action": action, "key": key if key is not None else f"{action}-{secrets.token_hex(8)}"}
    if action == "steer":
        req.update(text=kwargs["text"], to=kwargs.get("to"))
    elif action == "stop":
        req["reason"] = kwargs.get("reason") or "operator"
    elif action == "budget":
        limits = {k: kwargs[k] for k in ("usd", "tokens") if kwargs.get(k) is not None}
        if not limits:
            raise ValueError("specify --usd and/or --tokens")
        req.update(scope=kwargs.get("scope") or "run", limits=limits)
    elif action == "add":
        fields = ("harness", "model", "role", "actions", "git_access")
        req["agent"] = {"name": kwargs["name"], "team": kwargs.get("team") or "default",
                        **{k: kwargs[k] for k in fields if kwargs.get(k) is not None}}
    elif action in ("remove", "restart"):
        req["agent"] = kwargs["name"]
        if action == "restart":
            req.update(reset_to=kwargs.get("reset_to"), fresh_session=bool(kwargs.get("fresh_session")))
    else:
        raise ValueError(f"unknown operator action: {action!r}")
    return req


def post_op(url: str, token: str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """POST an operator action to `<url>/op` via stdlib AgentClient (ignores ambient HTTP_PROXY)."""
    return AgentClient(url, token, "op", timeout=timeout, max_retries=1).op(payload)
