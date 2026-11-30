"""HTTP client for Swarmory v4 seats, hooks, and operators (stdlib only)."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TRANSIENT_HTTP_CODES = frozenset({502, 503, 504})


class Refused(Exception):
    """Raised when the Swarmory server refuses an HTTP request."""

    def __init__(self, status: int, error: str, detail: str = ""):
        msg = f"{status}: {error}" + (f" ({detail})" if detail else "")
        super().__init__(msg)
        self.status = status
        self.error = error
        self.detail = detail


def read_seat_token(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    if tf := e.get("SWARMORY_TOKEN_FILE"):
        return Path(tf).read_text(encoding="utf-8").strip()
    default_file = Path("/run/swarmory/token")
    if default_file.is_file():
        return default_file.read_text(encoding="utf-8").strip()
    if tok := (e.get("SWARMORY_SEAT_TOKEN") or e.get("SWARMORY_TOKEN") or "").strip():
        return tok
    if sdir := (e.get("SWARMORY_DIR") or "").strip():
        sf = Path(sdir) / ".seat_token"
        if sf.is_file():
            if tok := sf.read_text(encoding="utf-8").strip():
                return tok
    raise KeyError("missing SWARMORY_SEAT_TOKEN / SWARMORY_TOKEN / SWARMORY_TOKEN_FILE")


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

    def advance(self, seq: int) -> int:
        target = max(0, int(seq))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                cur = self._read_unlocked()
                nxt = max(cur, target)
                if nxt > cur or not self.path.is_file():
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


class SeatClient:
    """Clean v4 HTTP client for seats, hooks, and operators."""

    def __init__(
        self,
        url: str,
        token: str,
        seat: str,
        *,
        group: str = "all",
        cursor_path: Path | str | None = None,
        timeout: float = 60.0,
        max_retries: int = 8,
        check_parent: bool = False,
    ):
        self.url = url.rstrip("/")
        self.token = token
        self.seat = seat
        self.group = group
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self._check_parent = check_parent
        self._parent_pid = os.getppid()
        self._cursor_store = CursorStore(Path(cursor_path)) if cursor_path else None
        self._seen_cursor = self._cursor_store.read() if self._cursor_store else 0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, *, check_parent: bool = False) -> SeatClient:
        e = os.environ if env is None else env
        url = e["SWARMORY_URL"]
        token = read_seat_token(e)
        seat = e.get("SWARMORY_SEAT") or e.get("SWARMORY_NAME") or ""
        group = e.get("SWARMORY_GROUP") or "all"
        run_dir = e.get("SWARMORY_DIR")
        cursor_path = Path(run_dir) / ".seen_cursor" if run_dir else None
        return cls(url, token, seat, group=group, cursor_path=cursor_path, check_parent=check_parent)

    def _alive(self) -> None:
        if self._check_parent and os.getppid() != self._parent_pid:
            sys.exit(0)

    def seen_cursor(self) -> int:
        if self._cursor_store is not None:
            self._seen_cursor = max(self._seen_cursor, self._cursor_store.read())
        return self._seen_cursor

    def record_cursor(self, seq: int) -> int:
        if self._cursor_store is not None:
            self._seen_cursor = self._cursor_store.advance(max(self._seen_cursor, int(seq)))
        else:
            self._seen_cursor = max(self._seen_cursor, int(seq))
        return self._seen_cursor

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
        self._alive()
        hdrs = {"Authorization": f"Bearer {token or self.token}"}
        if content_type:
            hdrs["Content-Type"] = content_type
        eff_timeout = self.timeout if timeout is None else float(timeout)
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(self.url + path, data=data, method=method, headers=hdrs)
            try:
                with OPENER.open(req, timeout=eff_timeout) as resp:
                    return resp.read()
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
                    self._alive()
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
                    continue
                raise ref from None
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                last_err = exc
                self._alive()
                if attempt + 1 < self.max_retries:
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
        raise ConnectionError(f"swarmory server unreachable ({method} {path}): {last_err}")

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

    def deliver(
        self,
        *,
        after: int | None = None,
        limit: int = 50,
        wait: float = 25.0,
    ) -> dict[str, Any]:
        cur = self.seen_cursor() if after is None else max(0, int(after))
        qs = urllib.parse.urlencode({"after": cur, "limit": int(limit), "wait": float(wait)})
        res = self._request_json("GET", f"/deliver?{qs}", timeout=float(wait) + 30.0)
        new_cur = res.get("cursor")
        if isinstance(new_cur, int) and new_cur > cur:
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
        payload: dict[str, Any] = {
            "turn": int(turn),
            "status": status,
            "check_model": bool(check_model),
            "seen_cursor": self.seen_cursor(),
        }
        if call_id:
            payload["call_id"] = call_id
        if meta:
            payload["meta"] = dict(meta)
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

    def view(self, ext: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request_json("GET", f"/view/{ext}{qs}")

    def view_brief(self) -> dict[str, Any]:
        return self._request_json("GET", "/view/brief")

    def download_seed_bundle(self, dest: Path | str) -> Path:
        self._alive()
        out = Path(dest)
        out.parent.mkdir(parents=True, exist_ok=True)
        hdrs = {"Authorization": f"Bearer {self.token}"}
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(self.url + "/seed.bundle", method="GET", headers=hdrs)
            fd, tmp = -1, ""
            try:
                with OPENER.open(req, timeout=120.0) as resp:
                    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
                    with os.fdopen(fd, "wb") as fh:
                        fd = -1
                        shutil.copyfileobj(resp, fh, length=65536)
                    os.replace(tmp, out)
                    return out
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
                    self._alive()
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
                    continue
                raise ref from None
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                last_err = exc
                self._alive()
                if attempt + 1 < self.max_retries:
                    time.sleep(min(0.05 * (2 ** min(attempt, 5)), 1.0))
            finally:
                if fd >= 0:
                    os.close(fd)
                if tmp and os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
        raise ConnectionError(f"swarmory server unreachable (GET /seed.bundle): {last_err}")

    def status(self) -> dict[str, Any]:
        return self._request_json("GET", "/status")

    def op(self, payload: dict[str, Any], *, op_token: str | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/op", body=payload, token=op_token or self.token)

    def git_remote(self) -> str:
        return f"{self.url}/git"

    def git(self, repo: Path | str, *args: str, check: bool = True) -> str | None:
        self._alive()
        proc = subprocess.run(
            ["git", "-c", f"http.extraHeader=Authorization: Bearer {self.token}", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {proc.stderr.strip()}")
        return proc.stdout.strip() if proc.returncode == 0 else None
