"""Swarmory agent worker loop: conditional git, heartbeats, live trace streaming, smart resume."""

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

from swarmory.client import AgentClient, Refused
from swarmory.guide import SKILL_SEARCH_ROOTS, discover_skills, format_skills_section
from swarmory.harnesses import Endpoint, get_harness

RETRY_BASE_S, KILL_GRACE_S, STDERR_TAIL_BYTES = 60.0, 30.0, 8192
SKILL_DIRS = (".agents/skills", ".claude/skills", ".gemini/config/skills")
INTERNAL_OVERVIEW_SECTIONS = frozenset({"stagger", "stall", "wake", "winddown"})
REBASE_WARNING = (
    "Your clone is in the middle of a rebase or merge. Run `git status`, then finish it "
    "(resolve, `git add`, `git rebase --continue`) or undo it (`git rebase --abort`)."
)
BUDGET_EXCEEDED_RE = re.compile(r"(?:\b402\b|budget[_ ]exceeded|budget[_ ]spent|insufficient[_ ]budget)", re.IGNORECASE)
AUTH_ERROR_RE = re.compile(r"(?:\b401\b|invalid[_ ]api[_ ]key|authentication[_ ]error|invalid x-api-key|\bunauthorized\b)", re.IGNORECASE)
TRANSIENT_OUTAGE_RE = re.compile(
    r"(?:\b429\b|\b500\b|\b502\b|\b503\b|\b504\b|rate[ _-]?limit|overloaded|"
    r"resource_exhausted|resets in|\bquota\b|"
    r"temporarily unavailable|service unavailable|upstream unreachable|connection reset)",
    re.IGNORECASE,
)


def _env_bool(env: dict[str, str], key: str, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return raw.strip().lower() not in ("", "0", "false", "no")


def _exit_code(rc: int | None) -> int:
    if rc is None:
        return 1
    return rc if rc >= 0 else 128 - rc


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
    drop = {"PYTHONPATH", "SWARMORY_TOKEN", "SWARMORY_PROXY_TOKEN"}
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
    wanted = {
        p.parent.name: str(p.parent)
        for root in roots
        if root.is_dir()
        for p in sorted(root.glob("*/SKILL.md"))
        if p.is_file()
    }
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
            if to and to not in ("all", ev.get("team")):
                lines.append(f"[#{seq} DM from {by} -> {to}{tid}] {body.get('text', '')}")
            else:
                lines.append(f"[#{seq} #{ch} from {by}{tid}] {body.get('text', '')}")
        elif kind == "op.steer" and isinstance(body, dict) and body.get("text"):
            lines.append(f"[#{seq} operator] {body['text']}")
        else:
            on_s = f" (on #{ev['on']})" if ev.get("on") else ""
            lines.append(f"[#{seq} {by} {kind}{on_s}] {json.dumps(body, ensure_ascii=False)}")
    return "\n".join(lines)


def format_overview(overview: dict[str, Any]) -> str:
    if not overview:
        return ""
    lines = [
        "## Current Swarm State",
        f"- Active agents: {len(overview.get('agents') or ())} | Tick: {overview.get('tick', 0)} | Events: {overview.get('last_seq', 0)}",
    ]
    for name, snap in sorted((overview.get("sections") or {}).items()):
        if name in INTERNAL_OVERVIEW_SECTIONS or not snap:
            continue
        if name == "issues" and isinstance(snap, dict):
            snaps = [(f" [{t}]", ts) for t, ts in sorted(snap["teams"].items()) if isinstance(ts, dict)] if isinstance(snap.get("teams"), dict) else [("", snap)]
            for tag, ts in snaps:
                c = ts.get("counts") or {}
                if not c.get("total"):
                    continue
                lines.append(
                    f"- **issues{tag}**: {c.get('open', 0)} open ({c.get('ready', 0)} ready, {c.get('claimed', 0)} claimed, "
                    f"{c.get('blocked', 0)} blocked), {c.get('closed', 0)} closed"
                )
                for iss in (ts.get("issues") or [])[:10]:
                    who = f" @{iss['assignee']}" if iss.get("assignee") else ""
                    lines.append(f"  - `{iss.get('id')}` [{iss.get('status')}{who}]: {iss.get('title')}")
        elif name == "channels" and isinstance(snap, dict):
            snaps = [(f" [{t}]", ts) for t, ts in sorted(snap["teams"].items()) if isinstance(ts, dict)] if isinstance(snap.get("teams"), dict) else [("", snap)]
            for tag, ts in snaps:
                active = [f"#{c} ({i.get('total_messages', 0)} msgs)" for c, i in sorted((ts.get("channels") or {}).items()) if isinstance(i, dict)]
                if active:
                    lines.append(f"- **channels{tag}**: {', '.join(active)}")
        elif name == "git" and isinstance(snap, dict):
            branches: dict[str, str] = {}
            if snap.get("branch") and snap.get("tip"):
                branches[str(snap["branch"])] = str(snap["tip"])
            elif isinstance(snap.get("teams"), dict):
                for tinfo in snap["teams"].values():
                    if isinstance(tinfo, dict) and tinfo.get("branch") and tinfo.get("tip"):
                        branches[str(tinfo["branch"])] = str(tinfo["tip"])
            elif isinstance(snap.get("tips"), dict):
                branches = {str(b): str(sha) for b, sha in snap["tips"].items() if sha}
            if branches:
                lines.append("- **git**: " + ", ".join(f"`{b}`@{sha[:8]}" for b, sha in sorted(branches.items())))
        elif name == "jobs" and isinstance(snap, dict):
            snaps = [(f" [{t}]", ts) for t, ts in sorted(snap["teams"].items()) if isinstance(ts, dict)] if isinstance(snap.get("teams"), dict) else [("", snap)]
            for tag, ts in snaps:
                if jobs := (ts.get("jobs") or []):
                    lines.append(f"- **jobs{tag}**: {len(jobs)} total")
        elif name == "review" and isinstance(snap, dict):
            snaps = [(f" [{t}]", ts) for t, ts in sorted(snap["teams"].items()) if isinstance(ts, dict)] if isinstance(snap.get("teams"), dict) else [("", snap)]
            for tag, ts in snaps:
                items = ts.get("items") or []
                if items or ts.get("require_review"):
                    lines.append(f"- **review{tag}**: require_review={ts.get('require_review', False)}, {len(items)} item(s)")
        else:
            lines.append(f"- **{name}**: {json.dumps(snap, ensure_ascii=False)}")
    return "\n".join(lines)


class AgentWorker:
    """Turn loop running an agent's harness against the Swarmory server and proxy."""

    def __init__(
        self,
        env: dict[str, str] | None = None,
        client: AgentClient | None = None,
        *,
        heartbeat_interval: float = 30.0,
        trace_flush_interval: float = 2.0,
        retry_base_s: float = RETRY_BASE_S,
        check_model: bool | None = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.client = client or AgentClient.from_env(self.env)
        self.agent = getattr(self.client, "agent", "") or self.env.get("SWARMORY_AGENT") or ""
        self.harness = get_harness(self.env["SWARMORY_HARNESS"])
        self.has_git = _env_bool(self.env, "SWARMORY_HAS_GIT", False)
        self.dir = Path(self.env.get("SWARMORY_DIR") or os.getcwd())
        raw_workdir = (self.env.get("SWARMORY_WORKDIR") or "").strip()
        self.in_place_work = bool(raw_workdir)
        self.work = Path(raw_workdir) if raw_workdir else (self.dir / "work")
        self.sessions, self.resumable = self.dir / "sessions", self.dir / "resumable"
        self.brief_file = self.dir / "instruction.md"
        self.conversations = (self._agent_home() / self.harness.home / self.harness.conversations) if self.harness.conversations else None
        self.model = self.env.get("SWARMORY_MODEL") or None
        self.args = parse_cli_args(self.env.get("SWARMORY_ARGS", ""))
        self.allow_resume = _env_bool(self.env, "SWARMORY_RESUME", True)
        raw_setup = (self.env.get("SWARMORY_SETUP") or "").strip()
        try:
            self.setup_cfg = json.loads(raw_setup) if raw_setup else None
        except ValueError:
            self.setup_cfg = None
        self.midturn_inbox = _env_bool(self.env, "SWARMORY_MIDTURN_INBOX", False)
        self.deadline = float(self.env.get("SWARMORY_DEADLINE") or (time.time() + 3600))
        self.proxy_url = (self.env.get("SWARMORY_PROXY_URL") or self.client.url).rstrip("/")
        self.proxy_token = self.env.get("SWARMORY_PROXY_TOKEN") or ""
        raw_guide = (self.env.get("SWARMORY_GUIDE") or "").strip()
        self.guide_url = raw_guide if raw_guide.startswith(("http://", "https://")) else None
        self.guide_path = (self.dir / "guide.md") if (not raw_guide or self.guide_url) else Path(raw_guide)
        self.reset_to = self.env.get("SWARMORY_RESET_TO") or None
        self.fresh_on_start = _env_bool(self.env, "SWARMORY_FRESH_SESSION", False)
        self.heartbeat_interval, self.trace_flush_interval, self.retry_base_s = float(heartbeat_interval), float(trace_flush_interval), float(retry_base_s)
        self.check_model = (self.harness.name != "mock") if check_model is None else bool(check_model)
        self.running: subprocess.Popen[Any] | None = None
        self._turn_counter = 0

    def left(self) -> float:
        return self.deadline - time.time()

    def nap(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, max(0.0, self.left()))))

    def _pause_wait(self, wait_s: Any, pauses: int) -> float:
        return max(1.0, float(wait_s or 5.0), min(self.retry_base_s * (2 ** pauses), 3600.0) if pauses else 0.0)

    def _agent_home(self) -> Path:
        raw = self.env.get("HOME")
        return Path(raw) if raw else Path.home()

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
                self.conversations.rename(self.dir / f"{self.conversations.name}.old-{time.time_ns()}")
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

    def _subproc_env(self, *, clean: bool = False, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **(_clean_env(self.env) if clean else self.env),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **(extra or {}),
        }
        if getattr(self.client, "url", ""):
            env.setdefault("SWARMORY_SERVER_URL", self.client.url)
        if self.agent:
            env.setdefault("SWARMORY_AGENT", self.agent)
        if getattr(self.client, "token", ""):
            env["SWARMORY_TOKEN"] = self.client.token
        bdir = str(self._ensure_cli_shim())
        cur = env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
        if cur.split(os.pathsep)[0] != bdir:
            env["PATH"] = f"{bdir}{os.pathsep}{cur}"
        return env

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        proc = subprocess.run(["git", *args], cwd=str(cwd or self.work), env=self._subproc_env(), capture_output=True, text=True)
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def _configure_git_credentials(self) -> None:
        self._git("config", "--local", "--unset-all", "credential.helper", check=False)
        self._git("config", "--local", "credential.helper", "")
        self._git("config", "--local", "--add", "credential.helper", "!swarmory git-credential")

    def _fetch_brief_md(self) -> None:
        """Fetch instruction.md into $SWARMORY_DIR/instruction.md without contaminating the git workdir."""
        if self.brief_file.is_file() and self.brief_file.read_text(encoding="utf-8", errors="replace").strip():
            return
        with contextlib.suppress(Exception):
            text = self.client.fetch_text("/instruction.md", timeout=15.0)
            if text and text.strip():
                self.dir.mkdir(parents=True, exist_ok=True)
                self.brief_file.write_text(text, encoding="utf-8")

    def _append_git_excludes(self, entries: list[str]) -> None:
        if not entries:
            return
        excl = self.work / ".git" / "info" / "exclude"
        excl.parent.mkdir(parents=True, exist_ok=True)
        existing = set(excl.read_text(encoding="utf-8", errors="replace").splitlines()) if excl.is_file() else set()
        add = [e for e in entries if e and e not in existing]
        if add:
            with excl.open("a", encoding="utf-8") as fh:
                if existing:
                    fh.write("\n")
                fh.write("\n".join(add) + "\n")

    def _setup_inplace_git(self, branch: str) -> None:
        """Attach origin and checkout `branch` inside an existing container workdir without rmtree."""
        self.work.mkdir(parents=True, exist_ok=True)
        had_git = (self.work / ".git").is_dir()
        if not had_git:
            self._git("init", "-q", "-b", branch)

        self._configure_git_credentials()
        remotes = self._git("remote", check=False).splitlines()
        if "origin" in remotes:
            self._git("remote", "set-url", "origin", self.client.git_remote())
        else:
            self._git("remote", "add", "origin", self.client.git_remote())

        bundle = self.dir / "seed.bundle"
        fetched = False
        with contextlib.suppress(Refused, ConnectionError, RuntimeError):
            self.client.download_seed_bundle(bundle)
            self._git("fetch", "-q", str(bundle), "+refs/heads/*:refs/remotes/origin/*")
            bundle.unlink(missing_ok=True)
            fetched = True
        if not fetched:
            self._git("fetch", "-q", "origin")

        target_ref = next(
            (r for r in (f"origin/{branch}", "origin/main", "FETCH_HEAD") if self._git("rev-parse", "-q", "--verify", r, check=False)),
            None,
        )
        if target_ref is None:
            raise RuntimeError(f"no seed ref found for branch {branch!r}")
        self._git("checkout", "-f", "-q", "-B", branch, target_ref)
        # Record pre-existing untracked files once (before any agent runs) so git clean -fd preserves .venv/datasets.
        marker = self.work / ".git" / ".swarmory_excluded_init"
        if not marker.exists():
            untracked = [
                ln.strip()
                for ln in self._git("ls-files", "--others", "--exclude-standard", "--directory", check=False).splitlines()
                if ln.strip()
            ]
            self._append_git_excludes(["/" + u.lstrip("/") for u in untracked])
            marker.write_text("1\n", encoding="utf-8")

    def _clone_seed(self) -> None:
        bundle, branch = self.dir / "seed.bundle", self.env.get("SWARMORY_BRANCH") or "main"
        if self.in_place_work:
            self._setup_inplace_git(branch)
            return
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
            bundle.unlink(missing_ok=True)
            return
        except (Refused, ConnectionError, RuntimeError):
            pass
        # Configure credential.helper BEFORE fetching so bearer token is never written into .git/config.
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q", "-b", branch)
        self._configure_git_credentials()
        self._git("remote", "add", "origin", self.client.git_remote())
        self._git("fetch", "-q", "origin")
        try:
            self._git("checkout", "-q", "-B", branch, f"origin/{branch}")
        except RuntimeError:
            self._git("checkout", "-q", "-B", branch, "FETCH_HEAD")

    def setup_workspace(self) -> str:
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        self._agent_home().mkdir(parents=True, exist_ok=True)
        if tok := getattr(self.client, "token", ""):
            tf = self.dir / ".agent_token"
            with os.fdopen(os.open(str(tf), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            with contextlib.suppress(OSError):
                tf.chmod(0o600)
        if not self.has_git:
            self._fetch_brief_md()
            link_skills(self.work, home=self._agent_home())
            return ""

        if not (self.work / ".git").is_dir() or (self.in_place_work and not (self.work / ".git" / ".swarmory_excluded_init").exists()):
            self._clone_seed()

        (self.work / ".git" / "index.lock").unlink(missing_ok=True)
        for k, v in (
            ("user.name", self.client.agent), ("user.email", f"{self.client.agent}@swarmory.local"),
            ("http.postBuffer", str(512 << 20)), ("pull.rebase", "true"), ("rebase.autoStash", "true"),
        ):
            self._git("config", "--local", k, v)
        agent_refspec = "+refs/agents/*:refs/remotes/origin/agents/*"
        if agent_refspec not in self._git("config", "--local", "--get-all", "remote.origin.fetch", check=False).splitlines():
            self._git("config", "--local", "--add", "remote.origin.fetch", agent_refspec)
        self._configure_git_credentials()
        if self.reset_to:
            for p in ("rebase-merge", "rebase-apply"):
                shutil.rmtree(self.work / ".git" / p, ignore_errors=True)
            (self.work / ".git" / "MERGE_HEAD").unlink(missing_ok=True)
            branch = self.env.get("SWARMORY_BRANCH") or "main"
            self._git("fetch", "-q", "origin")
            self._git("checkout", "-f", "-B", branch, self.reset_to)
            self._git("clean", "-fd")

        self._fetch_brief_md()
        link_skills(self.work, home=self._agent_home())
        if not (self.work / "setup.sh").is_file():
            return ""
        proc = self.running = subprocess.Popen(
            ["bash", "setup.sh"], cwd=str(self.work), env=_clean_env(self.env),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            out, _ = proc.communicate(timeout=max(1.0, self.left()))
        except subprocess.TimeoutExpired:
            self._terminate(proc)
            out, _ = proc.communicate()
        self.running = None
        code = _exit_code(proc.returncode)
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
        if self.guide_url and not self.guide_path.is_file():
            with contextlib.suppress(Exception):
                if text := self.client.fetch_text(self.guide_url.removeprefix(self.client.url), timeout=30.0):
                    self.guide_path.parent.mkdir(parents=True, exist_ok=True)
                    self.guide_path.write_text(text, encoding="utf-8")
        guide_text = self.guide_path.read_text(encoding="utf-8").rstrip("\n") if self.guide_path.is_file() else ""
        if guide_text:
            parts.append(guide_text)
        brief_path = self.brief_file if self.brief_file.is_file() else (self.work / "instruction.md")
        if brief_path.is_file():
            brief_body = brief_path.read_text(encoding="utf-8").rstrip("\n")
            if brief_body:
                parts.append(f"## Task Brief\n\n{brief_body}" if guide_text else brief_body)
        if "## Mission Skills" not in guide_text:
            if skills_md := format_skills_section(discover_skills(self.work)):
                parts.append(skills_md)
        with contextlib.suppress(Exception):
            if ov_txt := format_overview(self.client.state_overview()):
                parts.append(ov_txt)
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
        self.harness.setup(self.work, llm, model=self.model, midturn_inbox=self.midturn_inbox, config=self.setup_cfg)
        cmd = self.harness.cmd(prompt, resume=was_resumed, model=self.model, args=self.args)
        n = len(list(self.sessions.glob("session-*.jsonl"))) + 1
        out_f, err_f = self.sessions / f"session-{n:03d}.jsonl", self.sessions / f"session-{n:03d}.err"

        env = self._subproc_env(
            clean=True,
            extra={
                **self.harness.sandbox_env,
                **self.harness.env(llm),
                "SWARMORY_TURN": str(turn),
                "SWARMORY_SERVER_URL": self.client.url,
                "SWARMORY_AGENT": self.client.agent,
                "SWARMORY_TEAM": self.client.team,
                "SWARMORY_DIR": str(self.dir),
            },
        )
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

            rt = threading.Thread(target=_reader, name=f"trace-{self.client.agent}", daemon=True)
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

        code = _exit_code(proc.returncode)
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

    def live(self) -> None:
        failed_setup = self.setup_workspace()
        fresh_note = self.set_aside("restart requested fresh session") if self.fresh_on_start else ""
        extra = "\n\n".join(x for x in (failed_setup, fresh_note) if x)
        fails = pauses = 0
        pending_turn: int | None = None
        pending_prompt = ""
        budget_blocked = False
        blocked_snap: dict[str, Any] | None = None
        last_budget: dict[str, Any] | None = None

        stop_hb = threading.Event()

        def _hb_loop() -> None:
            while not stop_hb.wait(self.heartbeat_interval):
                try:
                    self.client.heartbeat({"turn": self._turn_counter, "state": "working" if self.running is not None else "waiting"})
                except Exception as exc:
                    self._log_diag(f"heartbeat error: {exc}")

        hb_t = threading.Thread(target=_hb_loop, name=f"hb-{self.agent}", daemon=True)
        hb_t.start()
        deferred_events: list[dict[str, Any]] = []
        stagger_wait = False
        try:
            with contextlib.suppress(Exception):
                self.client.heartbeat({"turn": 0})
            while self.left() > 0:
                if pending_turn is None:
                    poll_wait = 0.0 if (not budget_blocked and not self.started() and not stagger_wait) else min(25.0, max(0.1, self.left()))
                    res = self._call_server(self.client.deliver, wait=poll_wait)
                    st = res.get("status")
                    if st in ("ended", "removed"):
                        break
                    if st == "budget_spent":
                        self.nap(min(5.0, self.left()))
                        continue
                    if st == "paused":
                        self.nap(self._pause_wait(res.get("wait_s"), pauses))
                        pauses += 1
                        continue
                    resumed_from_budget = False
                    if budget_blocked:
                        cur_budget = res.get("budget")
                        # Only wake once budget limits actually changed (or server lacks budget snapshot & returned ok).
                        budget_raised = (
                            (blocked_snap is not None and cur_budget is not None and cur_budget != blocked_snap)
                            or (blocked_snap is None and st == "ok")
                        )
                        if not (st == "ok" and budget_raised):
                            if st == "ok":
                                if non_self := [ev for ev in (res.get("events") or ()) if ev.get("by") != self.agent]:
                                    deferred_events = (deferred_events + non_self)[-50:]
                            continue
                        budget_blocked, blocked_snap, last_budget, resumed_from_budget = False, None, cur_budget, True
                    else:
                        if "budget" in res:
                            last_budget = res.get("budget")
                        if st != "ok":
                            stagger_wait = st == "wait"
                            continue

                    stagger_wait = False
                    evs = list(res.get("events") or [])
                    ctx_md = str(res.get("context") or "").strip()
                    if not self.started():
                        if self.fresh_on_start:
                            # Drain any remaining backlog pages (e.g. fresh Modal container with cursor=0) before slicing at latest fork_flush.round
                            more = bool(res.get("has_more"))
                            while more:
                                nxt = self._call_server(self.client.deliver, wait=0.0)
                                if nxt.get("status") != "ok":
                                    break
                                evs.extend(nxt.get("events") or [])
                                if nxt.get("context"):
                                    ctx_md = str(nxt["context"]).strip()
                                more = bool(nxt.get("has_more"))
                            round_seqs = [int(e.get("seq") or 0) for e in evs if e.get("kind") == "fork_flush.round"]
                            if round_seqs:
                                cut_seq = max(round_seqs)
                                evs = [e for e in evs if int(e.get("seq") or 0) >= cut_seq]
                        first_extra = "\n\n".join(p for p in (extra, ctx_md) if p)
                        pending_prompt = self._build_first_prompt(format_events(evs), first_extra)
                    elif resumed_from_budget:
                        ev_text = format_events(deferred_events + evs)
                        deferred_events = []
                        pending_prompt = "\n\n".join(p for p in (ctx_md, ev_text) if p) or "Budget raised. Continue your work."
                    else:
                        non_self = [ev for ev in evs if ev.get("by") != self.agent]
                        has_waking = bool(res.get("wake", True)) and bool(non_self)
                        if not has_waking and not extra:
                            if non_self:
                                deferred_events = (deferred_events + non_self)[-50:]
                            continue
                        deliver_evs, deferred_events = deferred_events + non_self, []
                        ev_text = format_events(deliver_evs)
                        pending_prompt = "\n\n".join(p for p in (extra, ctx_md, ev_text) if p) or "Continue your work."
                    self._turn_counter += 1
                    pending_turn = self._turn_counter
                    extra = ""

                with contextlib.suppress(Exception):
                    self.client.heartbeat({"turn": pending_turn, "state": "working"})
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
                    blocked_snap, budget_blocked, pending_turn = last_budget, True, None
                    if blocked_snap is None:
                        with contextlib.suppress(Exception):
                            probe = self.client.deliver(wait=0.0)
                            if probe.get("status") in ("ended", "removed"):
                                return
                            blocked_snap = probe.get("budget")
                    continue
                if est == "paused" or transient:
                    self.nap(self._pause_wait(end.get("wait_s"), pauses))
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
    worker = AgentWorker()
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
