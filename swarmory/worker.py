"""Swarmory v4 seat worker loop: conditional git, heartbeats, live trace streaming, smart resume."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from swarmory.client import Refused, SeatClient
from swarmory.guide import SKILL_SEARCH_ROOTS, discover_skills, format_skills_section
from swarmory.harnesses import Endpoint, get_harness

RETRY_BASE_S, KILL_GRACE_S, STDERR_TAIL_BYTES = 60.0, 30.0, 8192
SKILL_DIRS = (".agents/skills", ".claude/skills", ".gemini/config/skills")
INTERNAL_BRIEF_SECTIONS = frozenset({"stagger", "stall", "wake", "winddown"})
REBASE_WARNING = (
    "Your clone is in the middle of a rebase or merge. Run `git status`, then finish it "
    "(resolve, `git add`, `git rebase --continue`) or undo it (`git rebase --abort`)."
)
BUDGET_EXCEEDED_RE = re.compile(
    r"(?:\b402\b|budget[_ ]exceeded|budget[_ ]spent|insufficient[_ ]budget)", re.IGNORECASE
)
AUTH_ERROR_RE = re.compile(
    r"(?:\b401\b|invalid[_ ]api[_ ]key|authentication[_ ]error|invalid x-api-key|\bunauthorized\b)", re.IGNORECASE
)
TRANSIENT_OUTAGE_RE = re.compile(
    r"(?:\b429\b|\b500\b|\b502\b|\b503\b|\b504\b|rate[ _-]?limit|overloaded|"
    r"resource_exhausted|resets in|\bquota\b|"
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
        if isinstance(parsed, dict) and isinstance(parsed.get("cli_args"), list):
            return [str(x) for x in parsed["cli_args"] if str(x)]
        return []
    except ValueError:
        return [a for a in raw.splitlines() if a]


def _clean_env(env: dict[str, str]) -> dict[str, str]:
    drop = {"PYTHONPATH", "SWARMORY_TOKEN", "SWARMORY_SEAT_TOKEN", "SWARMORY_PROXY_TOKEN", "SWARMORY_GW_TOKEN"}
    return {k: v for k, v in env.items() if k not in drop}


def _is_budget_exceeded(term_err: str | None, stderr_tail: str) -> bool:
    blob = f"{term_err or ''}\n{stderr_tail}"
    return bool(blob.strip() and BUDGET_EXCEEDED_RE.search(blob))


def _is_transient_outage(term_err: str | None, stderr_tail: str) -> bool:
    if _is_budget_exceeded(term_err, stderr_tail):
        return False
    blob = f"{term_err or ''}\n{stderr_tail}"
    return bool(blob.strip() and TRANSIENT_OUTAGE_RE.search(blob))


def link_skills(work: Path, *, home: Path | None = None) -> None:
    """Symlink mission skills from `work/skills/*` and `work/.agents/skills/*` into all 3 harness skill dirs."""
    roots = [work / rel for rel in SKILL_SEARCH_ROOTS]
    wanted: dict[str, str] = {}
    for root in roots:
        if root.is_dir():
            for p in sorted(root.glob("*/SKILL.md")):
                if p.is_file():
                    wanted[p.parent.name] = str(p.parent)
    root_set = set(roots)
    base_home = Path(home) if home is not None else Path.home()
    for folder in (base_home / d for d in SKILL_DIRS):
        if not wanted and not folder.is_dir():
            continue
        folder.mkdir(parents=True, exist_ok=True)
        for link in folder.iterdir():
            if link.is_symlink() and Path(os.readlink(link)).parent in root_set and link.name not in wanted:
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
        seq, by, kind = ev.get("seq"), ev.get("by"), ev.get("kind") or ""
        body = ev.get("body") or {}
        if kind == "a.channels.send" and isinstance(body, dict):
            ch = body.get("channel") or "general"
            tid = f" thread={body['thread_id']}" if body.get("thread_id") else ""
            to = ev.get("to")
            if to and to not in ("all", ev.get("group")):
                lines.append(f"[#{seq} DM from {by} -> {to}{tid}] {body.get('text', '')}")
            else:
                lines.append(f"[#{seq} #{ch} from {by}{tid}] {body.get('text', '')}")
        elif kind == "op.steer" and isinstance(body, dict) and body.get("text"):
            lines.append(f"[#{seq} operator] {body['text']}")
        else:
            on_s = f" (on #{ev['on']})" if ev.get("on") else ""
            lines.append(f"[#{seq} {by} {kind}{on_s}] {json.dumps(body, ensure_ascii=False)}")
    return "\n".join(lines)


def format_brief(brief: dict[str, Any]) -> str:
    if not brief:
        return ""
    sections = {
        k: v for k, v in sorted((brief.get("sections") or {}).items())
        if k not in INTERNAL_BRIEF_SECTIONS and v
    }
    seats = brief.get("seats") or ()
    lines = [
        "## Current Swarm State",
        f"- Active seats: {len(seats)} | Tick: {brief.get('tick', 0)} | Events: {brief.get('last_seq', 0)}",
    ]
    for name, snap in sections.items():
        if name == "issues" and isinstance(snap, dict):
            counts = snap.get("counts") or {}
            if not counts.get("total"):
                continue
            lines.append(
                f"- **issues**: {counts.get('open', 0)} open "
                f"({counts.get('ready', 0)} ready, {counts.get('claimed', 0)} claimed, "
                f"{counts.get('blocked', 0)} blocked), {counts.get('closed', 0)} closed"
            )
            for iss in (snap.get("issues") or [])[:10]:
                who = f" @{iss['assignee']}" if iss.get("assignee") else ""
                lines.append(f"  - `{iss.get('id')}` [{iss.get('status')}{who}]: {iss.get('title')}")
        elif name == "channels" and isinstance(snap, dict):
            chans = snap.get("channels") or {}
            active = [
                f"#{c} ({info.get('total_messages', 0)} msgs)"
                for c, info in sorted(chans.items())
                if isinstance(info, dict)
            ]
            if active:
                lines.append(f"- **channels**: {', '.join(active)}")
        elif name == "git_repo" and isinstance(snap, dict):
            branches = snap.get("branches") or snap.get("tips") or {}
            if branches:
                btxt = ", ".join(f"`{b}`@{str(sha)[:8]}" for b, sha in sorted(branches.items()))
                lines.append(f"- **git**: {btxt}")
        elif name == "jobs" and isinstance(snap, dict):
            jobs = snap.get("jobs") or []
            if not jobs:
                continue
            lines.append(f"- **jobs**: {len(jobs)} total")
        elif name == "review" and isinstance(snap, dict):
            items = snap.get("items") or []
            if not items and not snap.get("require_review"):
                continue
            lines.append(f"- **review**: require_review={snap.get('require_review', False)}, {len(items)} item(s)")
        else:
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
        idle_nudge_seconds: float | None = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.client = client or SeatClient.from_env(self.env)
        self.seat = getattr(self.client, "seat", "") or self.env.get("SWARMORY_SEAT") or self.env.get("SWARMORY_NAME") or ""
        self.harness = get_harness(self.env["SWARMORY_HARNESS"])
        self.has_git = self.env.get("SWARMORY_HAS_GIT", "0") in ("1", "true", "True")
        self.dir = Path(self.env.get("SWARMORY_DIR") or os.getcwd())
        self.work, self.sessions, self.resumable = self.dir / "work", self.dir / "sessions", self.dir / "resumable"
        self.conversations = (Path.home() / self.harness.home / self.harness.conversations) if self.harness.conversations else None
        self.model = self.env.get("SWARMORY_MODEL") or None
        self.args = parse_cli_args(self.env.get("SWARMORY_ARGS", ""))
        self.allow_resume = self.env.get("SWARMORY_RESUME", "1") not in ("0", "false", "False")
        raw_setup = (self.env.get("SWARMORY_SETUP") or "").strip()
        try:
            self.setup_cfg = json.loads(raw_setup) if raw_setup else None
        except ValueError:
            self.setup_cfg = None
        self.hooks_midturn = self.env.get("SWARMORY_HOOKS_MIDTURN", "0") in ("1", "true", "True")
        self.deadline = float(self.env.get("SWARMORY_DEADLINE") or (time.time() + 3600))
        self.proxy_url = (self.env.get("SWARMORY_PROXY_URL") or self.env.get("SWARMORY_GATEWAY_URL") or self.client.url).rstrip("/")
        self.proxy_token = self.env.get("SWARMORY_PROXY_TOKEN") or self.env.get("SWARMORY_GW_TOKEN") or ""
        raw_guide = (self.env.get("SWARMORY_GUIDE") or "").strip()
        self.guide_url = raw_guide if raw_guide.startswith(("http://", "https://")) else None
        self.guide_path = (self.dir / "guide.md") if (not raw_guide or self.guide_url) else Path(raw_guide)
        self.reset_to = self.env.get("SWARMORY_RESET_TO") or None
        self.fresh_on_start = self.env.get("SWARMORY_FRESH_SESSION", "0") in ("1", "true", "True")
        self.heartbeat_interval, self.trace_flush_interval, self.retry_base_s = float(heartbeat_interval), float(trace_flush_interval), float(retry_base_s)
        raw_nudge = self.env.get("SWARMORY_IDLE_NUDGE_SECONDS", "")
        self.idle_nudge_seconds = max(0.0, float(raw_nudge or 0.0) if idle_nudge_seconds is None else float(idle_nudge_seconds))
        self.check_model = (self.harness.name != "mock") if check_model is None else bool(check_model)
        self.running: subprocess.Popen[Any] | None = None
        self._turn_counter = 0

    def left(self) -> float:
        return self.deadline - time.time()

    def nap(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, max(0.0, self.left()))))

    def _log_diag(self, msg: str) -> None:
        with contextlib.suppress(OSError):
            self.dir.mkdir(parents=True, exist_ok=True)
            with (self.dir / "worker.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")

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

    def _ensure_cli_shim(self) -> Path:
        """Ensure `swarmory` CLI (act/read/inbox/git-credential) resolves even in venvs or hidden worktree dirs."""
        bdir = self.dir / "bin"
        shim = bdir / "swarmory"
        if not shim.is_file():
            bdir.mkdir(parents=True, exist_ok=True)
            pkg_root = str(Path(__file__).resolve().parents[1])
            shim.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c "
                f"{shlex.quote(f'import sys; sys.path.insert(0, {pkg_root!r}); from swarmory.cli import main; raise SystemExit(main())')} \"$@\"\n",
                encoding="utf-8",
            )
            shim.chmod(0o755)
        return bdir

    def _with_cli_path(self, env: dict[str, str]) -> dict[str, str]:
        bdir = str(self._ensure_cli_shim())
        cur = env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
        if cur.split(os.pathsep)[0] != bdir:
            env["PATH"] = f"{bdir}{os.pathsep}{cur}"
        return env

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        env = self._with_cli_path({**self.env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        if getattr(self.client, "token", ""):
            env.setdefault("SWARMORY_TOKEN", self.client.token)
            env.setdefault("SWARMORY_SEAT_TOKEN", self.client.token)
        if getattr(self.client, "url", ""):
            env.setdefault("SWARMORY_URL", self.client.url)
        if self.seat:
            env.setdefault("SWARMORY_SEAT", self.seat)
        proc = subprocess.run(["git", *args], cwd=str(cwd or self.work), env=env, capture_output=True, text=True)
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def _fetch_brief_md(self) -> None:
        """Ensure `work/BRIEF.md` is populated from `GET /brief.md` when missing or in chat mode."""
        brief_md = self.work / "BRIEF.md"
        if brief_md.is_file() and brief_md.read_text(encoding="utf-8", errors="replace").strip():
            return
        with contextlib.suppress(Exception):
            raw = self.client._request_raw("GET", "/brief.md", timeout=15.0)
            if raw and raw.strip():
                self.work.mkdir(parents=True, exist_ok=True)
                brief_md.write_bytes(raw)

    def _seat_home(self) -> Path:
        raw = self.env.get("HOME")
        return Path(raw) if raw else Path.home()

    def setup_workspace(self) -> str:
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        self._seat_home().mkdir(parents=True, exist_ok=True)
        if tok := getattr(self.client, "token", ""):
            tf = self.dir / ".seat_token"
            fd = os.open(str(tf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            with contextlib.suppress(OSError):
                tf.chmod(0o600)
        if not self.has_git:
            self._fetch_brief_md()
            link_skills(self.work, home=self._seat_home())
            return ""

        if not (self.work / ".git").is_dir():
            bundle = self.dir / "seed.bundle"
            branch = self.env.get("SWARMORY_BRANCH") or "main"
            cloned = False
            try:
                self.client.download_seed_bundle(bundle)
                shutil.rmtree(self.work, ignore_errors=True)
                try:
                    self._git("clone", "-q", "-b", branch, str(bundle), str(self.work), cwd=self.dir)
                except RuntimeError:
                    shutil.rmtree(self.work, ignore_errors=True)
                    self._git("clone", "-q", str(bundle), str(self.work), cwd=self.dir)
                    for ref in (f"origin/{branch}", "origin/main", "origin/HEAD"):
                        if self._git("rev-parse", "-q", "--verify", ref, check=False):
                            self._git("checkout", "-q", "-B", branch, ref)
                            break
                self._git("rev-parse", "-q", "--verify", "HEAD")
                self._git("remote", "set-url", "origin", self.client.git_remote())
                cloned = True
                bundle.unlink(missing_ok=True)
            except (Refused, ConnectionError, RuntimeError):
                cloned = False
            if not cloned:
                # S5: Configure credential.helper BEFORE fetching so bearer token is never written into .git/config.
                shutil.rmtree(self.work, ignore_errors=True)
                self.work.mkdir(parents=True, exist_ok=True)
                self._git("init", "-q", "-b", branch)
                self._git("config", "--local", "credential.helper", "")
                self._git("config", "--local", "--add", "credential.helper", "!swarmory git-credential")
                self._git("remote", "add", "origin", self.client.git_remote())
                self._git("fetch", "-q", "origin")
                try:
                    self._git("checkout", "-q", "-B", branch, f"origin/{branch}")
                except RuntimeError:
                    self._git("checkout", "-q", "-B", branch, "FETCH_HEAD")

        (self.work / ".git" / "index.lock").unlink(missing_ok=True)
        for k, v in (
            ("user.name", self.client.seat), ("user.email", f"{self.client.seat}@swarmory.local"),
            ("http.postBuffer", str(512 << 20)), ("pull.rebase", "true"), ("rebase.autoStash", "true"),
        ):
            self._git("config", "--local", k, v)
        seat_refspec = "+refs/seats/*:refs/remotes/origin/seats/*"
        existing_fetches = self._git("config", "--local", "--get-all", "remote.origin.fetch", check=False).splitlines()
        if seat_refspec not in existing_fetches:
            self._git("config", "--local", "--add", "remote.origin.fetch", seat_refspec)
        self._git("config", "--local", "--unset-all", "credential.helper", check=False)
        self._git("config", "--local", "credential.helper", "")
        self._git("config", "--local", "--add", "credential.helper", "!swarmory git-credential")
        if self.reset_to:
            self._git("fetch", "-q", "origin")
            self._git("checkout", "-f", self.reset_to)
            self._git("clean", "-fd")

        self._fetch_brief_md()
        link_skills(self.work, home=self._seat_home())
        setup_sh = self.work / "setup.sh"
        if not setup_sh.is_file():
            return ""
        proc = self.running = subprocess.Popen(["bash", "setup.sh"], cwd=str(self.work), env=_clean_env(self.env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = proc.communicate(timeout=max(1.0, self.left()))
        except subprocess.TimeoutExpired:
            self._terminate(proc)
            out, _ = proc.communicate()
        self.running = None
        code = proc.returncode if (proc.returncode is not None and proc.returncode >= 0) else 128 - (proc.returncode or -1)
        return "" if code == 0 else f"setup.sh failed (exit {code}):\n" + "\n".join((out or "").rstrip("\n").splitlines()[-20:])

    def _terminate(self, proc: subprocess.Popen[Any]) -> None:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(KILL_GRACE_S)
        if proc.poll() is None:
            proc.kill()

    def _build_first_prompt(self, events_text: str, extra: str) -> str:
        self._fetch_brief_md()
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
            guide_text = self.guide_path.read_text(encoding="utf-8").rstrip("\n")
            parts.append(guide_text)
        else:
            guide_text = ""
        if "## Mission Skills" not in guide_text:
            if skills_md := format_skills_section(discover_skills(self.work)):
                parts.append(skills_md)
        with contextlib.suppress(Exception):
            if btxt := format_brief(self.client.view_brief()):
                parts.append(btxt)
        if extra:
            parts.append(extra)
        if events_text:
            parts.append("## Delivered events\n" + events_text)
        return "\n\n".join(p for p in parts if p)

    def run_session(self, turn: int, prompt: str) -> tuple[int, list[dict[str, Any]], str | None, str]:
        """Run one harness turn with live normalized trace streaming and stderr capture."""
        was_resumed = self.allow_resume and self.started()
        if self.has_git and any((self.work / ".git" / p).exists() for p in ("rebase-merge", "rebase-apply", "MERGE_HEAD")):
            prompt = f"{REBASE_WARNING}\n\n{prompt}"

        llm = Endpoint(self.proxy_url, self.proxy_token)
        try:
            self.harness.setup(self.work, llm, model=self.model, hooks_midturn=self.hooks_midturn, config=self.setup_cfg)
        except TypeError:
            self.harness.setup(self.work, llm, model=self.model, hooks_midturn=self.hooks_midturn)
        cmd = self.harness.cmd(prompt, resume=was_resumed, model=self.model, args=self.args)
        n = len(list(self.sessions.glob("session-*.jsonl"))) + 1
        out_f, err_f = self.sessions / f"session-{n:03d}.jsonl", self.sessions / f"session-{n:03d}.err"

        env = self._with_cli_path({
            **_clean_env(self.env), **self.harness.sandboxed, **self.harness.env(llm),
            "SWARMORY_TURN": str(turn), "SWARMORY_URL": self.client.url,
            "SWARMORY_SEAT": self.client.seat, "SWARMORY_GROUP": self.client.group, "SWARMORY_DIR": str(self.dir),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        })
        if self.client.token:
            env["SWARMORY_TOKEN"] = env["SWARMORY_SEAT_TOKEN"] = self.client.token

        parser, all_events, pending, last_flush = self.harness.make_parser(), [], [], time.monotonic()

        def _flush(force: bool = False) -> None:
            nonlocal last_flush
            if not pending or (not force and (time.monotonic() - last_flush) < self.trace_flush_interval):
                return
            batch = list(pending)
            pending.clear()
            last_flush = time.monotonic()
            with contextlib.suppress(Exception):
                self.client.append_traces(batch)

        with out_f.open("w", encoding="utf-8") as raw_out, err_f.open("wb") as raw_err:
            proc = self.running = subprocess.Popen(
                cmd, cwd=str(self.work), env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=raw_err, text=True, encoding="utf-8", errors="replace", bufsize=1,
            )

            def _reader() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    raw_out.write(line)
                    raw_out.flush()
                    if parsed := parser(line):
                        ts = round(time.time(), 3)
                        for ev in parsed:
                            norm = {"ts": ts, "turn": turn, **ev}
                            all_events.append(norm)
                            pending.append(norm)
                    _flush(force=False)

            rt = threading.Thread(target=_reader, name=f"trace-{self.client.seat}", daemon=True)
            rt.start()
            try:
                proc.wait(timeout=max(1.0, self.left()))
            except subprocess.TimeoutExpired:
                self._terminate(proc)
                proc.wait()
            finally:
                rt.join(timeout=5.0)
                if proc.stdout is not None:
                    with contextlib.suppress(Exception):
                        proc.stdout.close()
                self.running = None

        rc = proc.returncode if proc.returncode is not None else 1
        code = rc if rc >= 0 else 128 - rc
        term_err, tokens = self.harness.terminal_error(all_events), self.harness.used_tokens(all_events)

        err_tail = ""
        if code != 0 or term_err is not None:
            with contextlib.suppress(OSError):
                raw_err_bytes = err_f.read_bytes()
                err_tail = raw_err_bytes[-STDERR_TAIL_BYTES:].decode("utf-8", errors="replace").strip() if raw_err_bytes else ""
            if term_err and term_err not in err_tail:
                err_tail = f"{err_tail}\n{term_err}".strip() if err_tail else term_err
                with contextlib.suppress(OSError), err_f.open("a", encoding="utf-8") as ef:
                    ef.write(term_err + "\n")
            if err_tail:
                tag = "auth_error" if AUTH_ERROR_RE.search(err_tail) else "session_error"
                self._log_diag(f"turn={turn} {tag} exit={code}: {err_tail.splitlines()[-1][:240]}")
                pending.append({"ts": round(time.time(), 3), "turn": turn, "kind": "stderr", "file": err_f.name, "text": err_tail})

        _flush(force=True)
        if code == 0 and term_err is None and tokens > 0:
            if self.conversations is None:
                self.resumable.touch()
        elif not was_resumed and tokens == 0 and (code != 0 or term_err is not None):
            self._clear_empty_conversations()
        return code, all_events, term_err, err_tail

    def _call_server(self, fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        backoff = 1.0
        while True:
            try:
                return fn(*args, **kwargs)
            except Refused as exc:
                if exc.status not in (502, 503, 504) or self.left() <= 0:
                    raise
                self._log_diag(f"transient server HTTP {exc.status}; retrying in {backoff:.1f}s")
            except ConnectionError as exc:
                if self.left() <= 0:
                    raise
                self._log_diag(f"transient server connection error: {exc}; retrying in {backoff:.1f}s")
            self.nap(backoff)
            if self.left() <= 0:
                return {"status": "ended"}
            backoff = min(backoff * 2.0, 15.0)

    def _wait_budget_raise(self, blocked_budget: dict[str, Any] | None = None, extra: str = "") -> tuple[int | None, str]:
        snap = blocked_budget
        if snap is None:
            with contextlib.suppress(Exception):
                probe = self.client.deliver(wait=0.0)
                if probe.get("status") in ("ended", "removed"):
                    return None, ""
                snap = probe.get("budget")
        while self.left() > 0:
            nxt = self._call_server(self.client.deliver, wait=min(25.0, max(0.1, self.left())))
            st = nxt.get("status")
            if st in ("ended", "removed"):
                return None, ""
            cur_budget = nxt.get("budget")
            # Only wake once budget limits actually changed (or server lacks budget snapshot & transitioned out of budget_spent).
            budget_raised = (snap is not None and cur_budget is not None and cur_budget != snap) or (snap is None and st == "ok")
            if st == "ok" and budget_raised:
                self._turn_counter += 1
                ev_text = format_events(nxt.get("events") or [])
                if not self.started():
                    return self._turn_counter, self._build_first_prompt(ev_text, extra)
                return self._turn_counter, (ev_text or "Budget raised. Continue your work.")
            if st == "budget_spent":
                self.nap(min(5.0, self.left()))
        return None, ""

    def live(self) -> None:
        failed_setup = self.setup_workspace()
        fresh_note = self.set_aside("restart requested fresh session") if self.fresh_on_start else ""
        extra = "\n\n".join(x for x in (failed_setup, fresh_note) if x)
        fails = pauses = 0
        pending_turn: int | None = None
        pending_prompt = ""

        stop_hb = threading.Event()

        def _hb_loop() -> None:
            while not stop_hb.wait(self.heartbeat_interval):
                try:
                    self.client.heartbeat({"turn": self._turn_counter})
                except Exception as exc:
                    self._log_diag(f"heartbeat error: {exc}")

        hb_t = threading.Thread(target=_hb_loop, name=f"hb-{self.seat}", daemon=True)
        hb_t.start()
        last_turn_at = time.monotonic()
        deferred_events: list[dict[str, Any]] = []
        stagger_wait = False
        last_budget: dict[str, Any] | None = None
        try:
            with contextlib.suppress(Exception):
                self.client.heartbeat({"turn": 0})
            while self.left() > 0:
                if pending_turn is None:
                    poll_wait = 0.0 if (not self.started() and not stagger_wait) else min(25.0, max(0.1, self.left()))
                    res = self._call_server(self.client.deliver, wait=poll_wait)
                    if "budget" in res:
                        last_budget = res.get("budget")
                    st = res.get("status")
                    if st in ("ended", "removed"):
                        break
                    if st == "budget_spent":
                        self.nap(min(5.0, self.left()))
                        continue
                    if st == "paused":
                        self.nap(max(1.0, float(res.get("wait_s", 5.0)), min(self.retry_base_s * (2 ** pauses), 3600.0) if pauses else 0.0))
                        pauses += 1
                        continue
                    if st != "ok":
                        stagger_wait = (st == "wait")
                        continue
                    stagger_wait = False
                    evs = res.get("events") or []
                    wake_flag = res.get("wake", True)
                    if self.started():
                        non_self = [ev for ev in evs if ev.get("by") != self.seat]
                        has_waking = bool(wake_flag) and bool(non_self)
                        if not has_waking and not extra:
                            if non_self:
                                deferred_events = (deferred_events + non_self)[-50:]
                            if self.idle_nudge_seconds <= 0.0 or (time.monotonic() - last_turn_at) < self.idle_nudge_seconds:
                                continue
                            deliver_evs = deferred_events
                            deferred_events = []
                            nudge = f"No new team events for {int(self.idle_nudge_seconds)}s. Check open issues or git status if anything remains, otherwise wait."
                            ev_text = format_events(deliver_evs)
                            pending_prompt = f"{ev_text}\n\n{nudge}".strip() if ev_text else nudge
                        else:
                            deliver_evs = deferred_events + non_self
                            deferred_events = []
                            ev_text = format_events(deliver_evs)
                            pending_prompt = f"{extra}\n\n{ev_text}".strip() if extra else (ev_text or "Continue your work.")
                    else:
                        ev_text = format_events(evs)
                        pending_prompt = self._build_first_prompt(ev_text, extra)
                    self._turn_counter += 1
                    pending_turn = self._turn_counter
                    extra = ""
                    last_turn_at = time.monotonic()

                code, events, term_err, err_tail = self.run_session(pending_turn, pending_prompt)
                if self.left() <= 0:
                    break

                budget_hit = _is_budget_exceeded(term_err, err_tail)
                transient = _is_transient_outage(term_err, err_tail)
                turn_status = (
                    "budget_spent" if budget_hit
                    else ("paused" if transient else ("ok" if (code == 0 and term_err is None) else f"error:{term_err or f'exit:{code}'}"))
                )
                end = self._call_server(self.client.turn_end, pending_turn, status=turn_status, check_model=self.check_model)
                est = end.get("status", "ok")
                if est == "no_model_answer" and self.harness.used_tokens(events) > 0 and self.left() > 0:
                    self.nap(0.5)
                    end = self._call_server(self.client.turn_end, pending_turn, status=turn_status, check_model=self.check_model)
                    est = end.get("status", "ok")

                if est == "budget_spent" or budget_hit:
                    self._log_diag(f"turn={pending_turn} budget_spent; waiting for budget raise")
                    pending_turn, pending_prompt = self._wait_budget_raise(last_budget, extra)
                    if pending_turn is None:
                        return
                    last_budget = None
                    continue
                if est == "paused" or transient:
                    self.nap(max(1.0, float(end.get("wait_s", 5.0)), min(self.retry_base_s * (2 ** pauses), 3600.0) if pauses else 0.0))
                    pauses += 1
                    if self.started():
                        pending_prompt = "Provider outage/rate-limit has passed. Continue your turn."
                    continue
                if est == "ok" and code == 0 and term_err is None:
                    fails = pauses = 0
                    pending_turn = None
                    continue

                fails += 1
                self.nap(min(self.retry_base_s, self.left()))
                if fails >= 2:
                    extra = self.set_aside(f"{fails} consecutive failures ({est}, exit={code}, err={term_err})")
                    fails, pending_prompt = 0, self._build_first_prompt("", extra)
                elif self.started():
                    pending_prompt = f"Previous session failed ({est}, exit={code}{f', {term_err}' if term_err else ''}). Retry."
        finally:
            stop_hb.set()
            hb_t.join(timeout=2.0)


def main() -> None:
    with contextlib.suppress(OSError):
        os.setpgid(0, 0)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda s, _f: (_ for _ in ()).throw(SystemExit(128 + s)))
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
