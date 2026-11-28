"""Swarmory v4 seat worker loop: conditional git, heartbeats, live trace streaming, smart resume."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from swarmory.client import Refused, SeatClient
from swarmory.harnesses import Endpoint, get_harness

RETRY_BASE_S = 60.0
KILL_GRACE_S = 30.0
STDERR_TAIL_BYTES = 8192
SKILL_DIRS = (".agents/skills", ".claude/skills")
REBASE_WARNING = (
    "Your clone is in the middle of a rebase or merge. Run `git status`, then finish it "
    "(resolve, `git add`, `git rebase --continue`) or undo it (`git rebase --abort`)."
)
TRANSIENT_OUTAGE_RE = re.compile(
    r"(?:\b429\b|\b500\b|\b502\b|\b503\b|\b504\b|rate[ _-]?limit|overloaded|"
    r"temporarily unavailable|service unavailable|upstream unreachable|connection reset)",
    re.IGNORECASE,
)


def parse_cli_args(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x)]
        if isinstance(parsed, dict):
            val = parsed.get("cli_args")
            return [str(x) for x in val if str(x)] if isinstance(val, list) else []
        return []
    except ValueError:
        return [a for a in raw.splitlines() if a]


def _clean_env(env: dict[str, str]) -> dict[str, str]:
    drop = {"PYTHONPATH", "SWARMORY_TOKEN", "SWARMORY_SEAT_TOKEN", "SWARMORY_PROXY_TOKEN", "SWARMORY_GW_TOKEN"}
    return {k: v for k, v in env.items() if k not in drop}


def _is_transient_outage(term_err: str | None, stderr_tail: str) -> bool:
    blob = f"{term_err or ''}\n{stderr_tail}"
    return bool(blob.strip() and TRANSIENT_OUTAGE_RE.search(blob))


def link_skills(work: Path) -> None:
    mine = work / ".agents" / "skills"
    if not mine.is_dir():
        return
    wanted = {p.parent.name: str(p.parent) for p in mine.glob("*/SKILL.md")}
    for folder in (Path.home() / d for d in SKILL_DIRS):
        folder.mkdir(parents=True, exist_ok=True)
        for link in folder.iterdir():
            if link.is_symlink() and Path(os.readlink(link)).parent == mine and link.name not in wanted:
                link.unlink()
        for name, target in wanted.items():
            link = folder / name
            if link.is_symlink() and os.readlink(link) != target:
                link.unlink()
            if not link.exists() and not link.is_symlink():
                link.symlink_to(target)


def format_events(events: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for ev in events:
        seq = ev.get("seq")
        ref = f" (on #{ev['on']})" if ev.get("on") else ""
        lines.append(
            f"[#{seq} t={ev.get('tick', 0)} {ev.get('by')} {ev.get('kind')}{ref}] "
            f"{json.dumps(ev.get('body') or {}, ensure_ascii=False)}"
        )
    return "\n".join(lines)


def format_brief(brief: dict[str, Any]) -> str:
    if not brief:
        return ""
    sections = brief.get("sections") or {}
    lines = [
        "## Current Swarm Brief",
        f"- tick={brief.get('tick', 0)} last_seq={brief.get('last_seq', 0)} seats={len(brief.get('seats') or ())}",
    ]
    for name, snap in sorted(sections.items()):
        lines.append(f"- **{name}**: {json.dumps(snap, ensure_ascii=False)}")
    return "\n".join(lines)


class SeatWorker:
    """Turn loop running a seat's harness against the v4 Swarmory server and proxy."""

    def __init__(
        self,
        env: dict[str, str] | None = None,
        client: SeatClient | None = None,
        *,
        heartbeat_interval: float = 30.0,
        trace_flush_interval: float = 2.0,
        retry_base_s: float = RETRY_BASE_S,
        check_model: bool | None = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.client = client or SeatClient.from_env(self.env)
        self.harness = get_harness(self.env["SWARMORY_HARNESS"])
        self.has_git = self.env.get("SWARMORY_HAS_GIT", "0") in ("1", "true", "True")
        self.dir = Path(self.env.get("SWARMORY_DIR") or os.getcwd())
        self.work = self.dir / "work"
        self.sessions = self.dir / "sessions"
        self.resumable = self.dir / "resumable"
        self.conversations = (
            Path.home() / self.harness.home / self.harness.conversations
            if self.harness.conversations
            else None
        )
        self.model = self.env.get("SWARMORY_MODEL") or None
        self.model_meta = json.loads(self.env["SWARMORY_MODEL_META"]) if self.env.get("SWARMORY_MODEL_META") else {}
        self.args = parse_cli_args(self.env.get("SWARMORY_ARGS", ""))
        self.hooks_midturn = self.env.get("SWARMORY_HOOKS_MIDTURN", "0") in ("1", "true", "True")
        self.deadline = float(self.env.get("SWARMORY_DEADLINE") or (time.time() + 3600))
        self.proxy_url = (
            self.env.get("SWARMORY_PROXY_URL")
            or self.env.get("SWARMORY_GATEWAY_URL")
            or self.client.url.rstrip("/")
        ).rstrip("/")
        self.proxy_token = self.env.get("SWARMORY_PROXY_TOKEN") or self.env.get("SWARMORY_GW_TOKEN") or ""
        raw_guide = (self.env.get("SWARMORY_GUIDE") or "").strip()
        self.guide_url = raw_guide if raw_guide.startswith(("http://", "https://")) else None
        self.guide_path = (
            (self.dir / "guide.md") if (not raw_guide or self.guide_url) else Path(raw_guide)
        )
        self.reset_to = self.env.get("SWARMORY_RESET_TO") or None
        self.fresh_on_start = self.env.get("SWARMORY_FRESH_SESSION", "0") in ("1", "true", "True")
        self.heartbeat_interval = float(heartbeat_interval)
        self.trace_flush_interval = float(trace_flush_interval)
        self.retry_base_s = float(retry_base_s)
        self.check_model = (self.harness.name != "mock") if check_model is None else bool(check_model)
        self.running: subprocess.Popen[Any] | None = None
        self._turn_counter = 0

    def left(self) -> float:
        return self.deadline - time.time()

    def nap(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, max(0.0, self.left()))))

    def started(self) -> bool:
        if self.conversations is not None:
            return self.conversations.is_dir() and any(p.is_file() for p in self.conversations.rglob("*"))
        return self.resumable.exists()

    def set_aside(self, reason: str) -> str:
        with contextlib.suppress(OSError):
            if self.conversations and self.conversations.exists():
                self.conversations.rename(self.dir / f"{self.conversations.name}.old-{int(time.time())}")
            self.resumable.unlink(missing_ok=True)
        hint = " Check `git status` and `git log` for your clone state." if self.has_git else ""
        return f"Starting a fresh conversation ({reason}).{hint}"

    def _clear_empty_conversations(self) -> None:
        with contextlib.suppress(OSError):
            if self.conversations and self.conversations.exists():
                shutil.rmtree(self.conversations, ignore_errors=True)
            self.resumable.unlink(missing_ok=True)

    def _git_env(self) -> dict[str, str]:
        return {**self.env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.work),
            env=self._git_env(),
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def setup_workspace(self) -> str:
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        if not self.has_git:
            link_skills(self.work)
            return ""

        if not (self.work / ".git").is_dir():
            bundle = self.dir / "seed.bundle"
            cloned = False
            try:
                self.client.download_seed_bundle(bundle)
                if self.work.exists():
                    shutil.rmtree(self.work)
                branch = self.env.get("SWARMORY_BRANCH") or "main"
                try:
                    self._git("clone", "-q", "-b", branch, str(bundle), str(self.work), cwd=self.dir)
                except RuntimeError:
                    if self.work.exists():
                        shutil.rmtree(self.work)
                    self._git("clone", "-q", str(bundle), str(self.work), cwd=self.dir)
                    self._git("checkout", "-q", "-B", branch, f"origin/{branch}", check=False)
                self._git("remote", "set-url", "origin", self.client.git_remote())
                cloned = True
            except (Refused, ConnectionError, RuntimeError):
                cloned = False
            if not cloned:
                if self.work.exists():
                    shutil.rmtree(self.work)
                self._git(
                    "clone",
                    "-q",
                    "-c",
                    f"http.extraHeader=Authorization: Bearer {self.client.token}",
                    self.client.git_remote(),
                    str(self.work),
                    cwd=self.dir,
                )

        (self.work / ".git" / "index.lock").unlink(missing_ok=True)
        for k, v in (
            ("user.name", self.client.seat),
            ("user.email", f"{self.client.seat}@swarmory.local"),
            ("http.postBuffer", str(512 << 20)),
            ("pull.rebase", "true"),
            ("rebase.autoStash", "true"),
            ("credential.helper", ""),
        ):
            self._git("config", "--local", k, v)
        self._git("config", "--local", "--add", "credential.helper", "!swarmory git-credential")

        if self.reset_to:
            self._git("fetch", "-q", "origin")
            self._git("checkout", "-f", self.reset_to)
            self._git("clean", "-fd")

        link_skills(self.work)
        setup_sh = self.work / "setup.sh"
        if not setup_sh.is_file():
            return ""
        code, out = self._run_simple(["bash", "setup.sh"], cwd=self.work, env=_clean_env(self.env))
        if code == 0:
            return ""
        tail = "\n".join(out.rstrip("\n").splitlines()[-20:])
        return f"setup.sh failed (exit {code}):\n{tail}"

    def _run_simple(self, cmd: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[int, str]:
        proc = self.running = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            out, _ = proc.communicate(timeout=max(1.0, self.left()))
        except subprocess.TimeoutExpired:
            self._terminate(proc)
            out, _ = proc.communicate()
        self.running = None
        rc = proc.returncode if proc.returncode is not None else 1
        return (rc if rc >= 0 else 128 - rc), out or ""

    def _terminate(self, proc: subprocess.Popen[Any]) -> None:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(KILL_GRACE_S)
        if proc.poll() is None:
            proc.kill()

    def _build_first_prompt(self, events_text: str, extra: str) -> str:
        parts: list[str] = []
        brief_md = self.work / "BRIEF.md"
        if brief_md.is_file():
            parts.append(brief_md.read_text(encoding="utf-8").rstrip("\n"))
        if self.guide_url and not self.guide_path.is_file():
            with contextlib.suppress(Exception):
                raw = self.client._request_raw("GET", self.guide_url.removeprefix(self.client.url), timeout=30.0)
                if raw:
                    self.guide_path.parent.mkdir(parents=True, exist_ok=True)
                    self.guide_path.write_bytes(raw)
        if self.guide_path.is_file():
            parts.append(self.guide_path.read_text(encoding="utf-8").rstrip("\n"))
        with contextlib.suppress(Exception):
            brief_data = self.client.view_brief()
            brief_text = format_brief(brief_data)
            if brief_text:
                parts.append(brief_text)
        if extra:
            parts.append(extra)
        if events_text:
            parts.append("## Delivered events\n" + events_text)
        return "\n\n".join(p for p in parts if p)

    def _start_heartbeat_thread(self, stop_ev: threading.Event) -> threading.Thread:
        def _loop() -> None:
            while not stop_ev.wait(self.heartbeat_interval):
                with contextlib.suppress(Exception):
                    self.client.heartbeat({"turn": self._turn_counter})

        t = threading.Thread(target=_loop, name=f"hb-{self.client.seat}", daemon=True)
        t.start()
        return t

    def run_session(self, turn: int, prompt: str) -> tuple[int, list[dict[str, Any]], str | None, str]:
        """Run one harness turn with live normalized trace streaming and stderr capture."""
        was_resumed = self.started()
        if self.has_git:
            git_dir = self.work / ".git"
            if any((git_dir / p).exists() for p in ("rebase-merge", "rebase-apply", "MERGE_HEAD")):
                prompt = f"{REBASE_WARNING}\n\n{prompt}"

        llm = Endpoint(self.proxy_url, self.proxy_token)
        self.harness.setup(
            self.work,
            llm,
            model=self.model,
            meta=self.model_meta,
            hooks_midturn=self.hooks_midturn,
        )
        cmd = self.harness.cmd(prompt, resume=was_resumed, model=self.model, args=self.args)
        n = len(list(self.sessions.glob("session-*.jsonl"))) + 1
        out_f = self.sessions / f"session-{n:03d}.jsonl"
        err_f = self.sessions / f"session-{n:03d}.err"

        env = {
            **_clean_env(self.env),
            **self.harness.sandboxed,
            **self.harness.env(llm),
            "SWARMORY_TURN": str(turn),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        # Allow harness child CLI tools (e.g. `swarmory act`) to speak to server with seat token.
        if self.client.token:
            env["SWARMORY_TOKEN"] = self.client.token
            env["SWARMORY_SEAT_TOKEN"] = self.client.token
        env["SWARMORY_URL"] = self.client.url
        env["SWARMORY_SEAT"] = self.client.seat
        env["SWARMORY_GROUP"] = self.client.group
        env["SWARMORY_DIR"] = str(self.dir)

        parser = self.harness.make_parser()
        all_events: list[dict[str, Any]] = []
        pending_batch: list[dict[str, Any]] = []
        last_flush = time.monotonic()

        def _flush(force: bool = False) -> None:
            nonlocal last_flush
            if not pending_batch:
                return
            now = time.monotonic()
            if not force and (now - last_flush) < self.trace_flush_interval:
                return
            batch = list(pending_batch)
            pending_batch.clear()
            last_flush = now
            with contextlib.suppress(Exception):
                self.client.append_traces(batch)

        with out_f.open("w", encoding="utf-8") as raw_out, err_f.open("wb") as raw_err:
            proc = self.running = subprocess.Popen(
                cmd,
                cwd=str(self.work),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=raw_err,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )

            def _reader() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    raw_out.write(line)
                    raw_out.flush()
                    parsed = parser(line)
                    if parsed:
                        ts = round(time.time(), 3)
                        for ev in parsed:
                            norm = {"ts": ts, "turn": turn, **ev}
                            all_events.append(norm)
                            pending_batch.append(norm)
                    _flush(force=False)

            reader_t = threading.Thread(target=_reader, name=f"trace-{self.client.seat}", daemon=True)
            reader_t.start()
            try:
                proc.wait(timeout=max(1.0, self.left()))
            except subprocess.TimeoutExpired:
                self._terminate(proc)
                proc.wait()
            finally:
                reader_t.join(timeout=5.0)
                if proc.stdout is not None:
                    with contextlib.suppress(Exception):
                        proc.stdout.close()
                self.running = None

        rc = proc.returncode if proc.returncode is not None else 1
        code = rc if rc >= 0 else 128 - rc
        term_err = self.harness.terminal_error(all_events)
        tokens = self.harness.used_tokens(all_events)

        err_tail = ""
        if code != 0 or term_err is not None:
            with contextlib.suppress(OSError):
                raw_err_bytes = err_f.read_bytes()
                if raw_err_bytes:
                    err_tail = raw_err_bytes[-STDERR_TAIL_BYTES:].decode("utf-8", errors="replace").strip()
                    if err_tail:
                        pending_batch.append({
                            "ts": round(time.time(), 3),
                            "turn": turn,
                            "kind": "stderr",
                            "file": err_f.name,
                            "text": err_tail,
                        })

        _flush(force=True)

        # Smart resume: NEVER mark 0-token crashed sessions resumable!
        if code == 0 and term_err is None and tokens > 0:
            if self.conversations is None:
                self.resumable.touch()
        elif not was_resumed and tokens == 0 and (code != 0 or term_err is not None):
            self._clear_empty_conversations()

        return code, all_events, term_err, err_tail

    def live(self) -> None:
        failed_setup = self.setup_workspace()
        fresh_note = self.set_aside("restart requested fresh session") if self.fresh_on_start else ""
        extra = "\n\n".join(x for x in (failed_setup, fresh_note) if x)
        fails = pauses = 0
        pending_turn: int | None = None
        pending_prompt = ""

        stop_hb = threading.Event()
        hb_thread = self._start_heartbeat_thread(stop_hb)
        try:
            with contextlib.suppress(Exception):
                self.client.heartbeat({"turn": 0})

            while self.left() > 0:
                if pending_turn is None:
                    res = self.client.deliver(wait=min(25.0, max(0.1, self.left())))
                    st = res.get("status")
                    if st in ("ended", "removed"):
                        break
                    if st == "paused":
                        wait_s = max(
                            1.0,
                            float(res.get("wait_s", 5.0)),
                            min(self.retry_base_s * (2 ** pauses), 3600.0) if pauses else 0.0,
                        )
                        self.nap(wait_s)
                        pauses += 1
                        continue
                    if st != "ok":
                        continue

                    self._turn_counter += 1
                    pending_turn = self._turn_counter
                    ev_text = format_events(res.get("events") or [])
                    if not self.started():
                        pending_prompt = self._build_first_prompt(ev_text, extra)
                    else:
                        pending_prompt = (
                            f"{extra}\n\n{ev_text}".strip()
                            if extra
                            else (ev_text or "Continue your work.")
                        )
                    extra = ""

                code, _events, term_err, err_tail = self.run_session(pending_turn, pending_prompt)
                if self.left() <= 0:
                    break

                transient = _is_transient_outage(term_err, err_tail)
                turn_status = (
                    "paused"
                    if transient
                    else ("ok" if (code == 0 and term_err is None) else f"error:{term_err or f'exit:{code}'}")
                )
                end = self.client.turn_end(
                    pending_turn,
                    status=turn_status,
                    check_model=self.check_model,
                )
                est = end.get("status", "ok")

                # Never wipe conversation context on transient 429/5xx outages!
                if est == "paused" or transient:
                    wait_s = max(
                        1.0,
                        float(end.get("wait_s", 5.0)),
                        min(self.retry_base_s * (2 ** pauses), 3600.0) if pauses else 0.0,
                    )
                    self.nap(wait_s)
                    pauses += 1
                    pending_prompt = "Provider outage/rate-limit has passed. Continue your turn."
                    continue

                if est == "budget_spent":
                    pending_turn = None
                    while self.left() > 0:
                        nxt = self.client.deliver(wait=min(25.0, max(0.1, self.left())))
                        if nxt.get("status") in ("ended", "removed"):
                            return
                        self.nap(min(30.0, self.left()))
                        if nxt.get("status") == "ok":
                            self._turn_counter += 1
                            pending_turn = self._turn_counter
                            pending_prompt = format_events(nxt.get("events") or []) or "Continue your work."
                            break
                    continue

                if est == "ok" and code == 0 and term_err is None:
                    fails = pauses = 0
                    pending_turn = None
                    continue

                fails += 1
                self.nap(min(self.retry_base_s, self.left()))
                if fails >= 2:
                    extra = self.set_aside(f"{fails} consecutive failures ({est}, exit={code}, err={term_err})")
                    fails = 0
                    pending_prompt = self._build_first_prompt("", extra)
                else:
                    pending_prompt = (
                        f"Previous session failed ({est}, exit={code}"
                        + (f", {term_err}" if term_err else "")
                        + "). Retry."
                    )
        finally:
            stop_hb.set()
            hb_thread.join(timeout=2.0)


def main() -> None:
    def stop(sig: int, _frame: Any) -> None:
        raise SystemExit(128 + sig)

    with contextlib.suppress(OSError):
        os.setpgid(0, 0)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)

    worker = SeatWorker()
    try:
        worker.live()
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGTERM)
        if worker.running is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                worker.running.wait(10)
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGKILL)


if __name__ == "__main__":
    main()
