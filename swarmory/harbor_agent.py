"""Harbor BaseAgent adapter running local-mode Swarmory inside a Harbor task container.

Usage with Harbor CLI:
    harbor run -p /path/to/tb-task \
        -a swarmory.harbor_agent:SwarmoryAgent \
        -m anthropic/claude-haiku-4-5 \
        --ak count=4 --ak seconds=900 --ak budget=10 \
        --env modal
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from typing import Any

try:
    from harbor.agents.base import AgentCapabilities, AgentContext, BaseAgent
    from harbor.environments.base import BaseEnvironment
except ImportError:  # Inside task containers where only swarmory (not harbor) is installed.
    BaseAgent = object  # type: ignore[misc,assignment]
    BaseEnvironment = Any  # type: ignore[misc,assignment]
    AgentCapabilities = None  # type: ignore[misc,assignment]
    AgentContext = Any  # type: ignore[misc,assignment]

from swarmory.core.extensions import BaseExtension, EmittedEvent, Event, RunView
from swarmory.extensions.git import run_git
from swarmory.sandboxes.harbor import CLI_SHIM_CMD, CODE_DIR, PACKAGE_DIR, _CLI_INSTALL_SNIPPETS
from swarmory.verifier import compute_commit_delta

_STAGE_SKIP = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".git"})
_REMOTE_TASK_DIR = "/tmp/swarmory-harbor-task"
_REMOTE_OUT_DIR = "/logs/agent/swarmory"


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _parse_budget(val: Any, default: float | None = 10.0) -> float | None:
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("none", "null", "off", "uncapped", "unlimited", ""):
        return None
    return float(s)


def _strip_provider(model_name: str | None) -> str:
    raw = (model_name or "").strip()
    if "/" in raw:
        prov, _, rest = raw.partition("/")
        if prov.lower() in ("anthropic", "openai", "google", "gemini"):
            return rest
    return raw or "claude-haiku-4-5"


def _infer_harness(model_name: str | None) -> str:
    raw = (model_name or "").strip().lower()
    if any(k in raw for k in ("gpt-", "o1", "o3", "o4", "codex")):
        return "codex"
    if "gemini" in raw:
        return "agy"
    return "claude-code"


def sync_commit_to_dir(store_path: Path, commit_sha: str, target_dir: Path, *, base_ref: str = "refs/seed") -> dict[str, int]:
    """Sync the delta between `base_ref` and `commit_sha` from `store_path` into `target_dir`."""
    target = Path(target_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    has_base = bool(run_git(store_path, "rev-parse", "-q", "--verify", base_ref, check=False))
    removed = uploaded = 0

    if has_base:
        remove_paths, upload_paths = compute_commit_delta(store_path, commit_sha, base_ref=base_ref)
        for rel in remove_paths:
            dst = (target / rel).resolve()
            if target not in dst.parents:
                continue
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst, ignore_errors=True)
            else:
                dst.unlink(missing_ok=True)
            removed += 1
        if not upload_paths:
            return {"removed": removed, "uploaded": 0}
        for off in range(0, len(upload_paths), 200):
            chunk = upload_paths[off : off + 200]
            proc = subprocess.Popen(
                ["git", "--git-dir", str(store_path), "archive", "--format=tar", commit_sha, "--", *chunk],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdout is not None
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    tf.extractall(target, filter="data")
            finally:
                proc.stdout.close()
                proc.wait()
            uploaded += len(chunk)
        return {"removed": removed, "uploaded": uploaded}

    proc = subprocess.Popen(
        ["git", "--git-dir", str(store_path), "archive", "--format=tar", commit_sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            members = tf.getmembers()
            tf.extractall(target, filter="data")
            uploaded = len(members)
    finally:
        proc.stdout.close()
        proc.wait()
    return {"removed": 0, "uploaded": uploaded}


def _latest_agent_head(store_path: Path) -> str | None:
    out = run_git(
        store_path,
        "for-each-ref",
        "--sort=-committerdate",
        "--format=%(objectname)",
        "refs/agents/*/head",
        check=False,
    )
    if not out:
        return None
    for line in out.splitlines():
        sha = line.strip()
        if sha:
            return sha
    return None


class SyncWorkdirExtension(BaseExtension):
    """Syncs landed `main` commits back to Harbor's live task WORKDIR (e.g. `/app`) on every land and stop."""

    name = "sync_workdir"
    needs: tuple[str, ...] = ("git",)

    def __init__(self, target_dir: str = "/app", branch: str = "main", fallback_to_agent_head: bool = True) -> None:
        self.target_dir = str(target_dir or "/app")
        self.branch = str(branch or "main")
        self.fallback_to_agent_head = bool(fallback_to_agent_head)
        self._store_path: Path | None = None
        self._last_synced: str | None = None

    def _resolve_store(self, view_or_rt: Any) -> Path | None:
        if self._store_path is not None and self._store_path.is_dir():
            return self._store_path
        rt = getattr(view_or_rt, "_rt", view_or_rt)
        if rt is not None:
            git_ext = getattr(getattr(rt, "exts", None), "by_name", {}).get("git")
            sp = getattr(git_ext, "_store_path", None) if git_ext is not None else None
            if sp and Path(sp).is_dir():
                self._store_path = Path(sp)
                return self._store_path
            folder = getattr(rt, "folder", None)
            if folder and (Path(folder) / "store.git").is_dir():
                self._store_path = Path(folder) / "store.git"
                return self._store_path
        return None

    def _do_sync(self, store: Path, sha: str) -> None:
        if not sha or sha == self._last_synced:
            return
        sync_commit_to_dir(store, sha, Path(self.target_dir))
        self._last_synced = sha

    async def on_start(self, rt_or_srv: Any) -> None:
        rt = getattr(rt_or_srv, "rt", rt_or_srv)
        self._resolve_store(rt)

    def apply_event(self, ev: Event) -> None:
        if ev.kind != "git.landed":
            return
        if str(ev.body.get("branch") or "main") != self.branch:
            return
        sha = str(ev.body.get("tip") or ev.body.get("commit") or "")
        if sha and self._store_path is not None and self._store_path.is_dir():
            self._do_sync(self._store_path, sha)

    async def on_stop(self, rt_or_srv: Any, reason: str) -> None:
        rt = getattr(rt_or_srv, "rt", rt_or_srv)
        store = self._resolve_store(rt)
        if store is None:
            return
        seed_sha = run_git(store, "rev-parse", "-q", "--verify", "refs/seed", check=False) or ""
        main_sha = run_git(store, "rev-parse", "-q", "--verify", f"refs/heads/{self.branch}", check=False) or ""
        target_sha = main_sha
        if self.fallback_to_agent_head and (not target_sha or target_sha == seed_sha):
            if cand := _latest_agent_head(store):
                if cand != seed_sha:
                    target_sha = cand
        if target_sha and target_sha != seed_sha:
            await asyncio.to_thread(self._do_sync, store, target_sha)

    def guide_section(self, agent: dict[str, Any], view: RunView | None) -> str | None:
        return "\n".join([
            f"## Task Workspace Sync (`{self.target_dir}`)",
            "",
            f"- Your current working directory is an isolated git clone of `{self.target_dir}`.",
            f"- Create and edit deliverables here using relative paths (do not write directly to `{self.target_dir}`), so teammates never overwrite each other.",
            f"- Commit, push, and run `swarmory act git.land` as soon as you have a working version or improvement. Every land onto `{self.branch}` automatically syncs into `{self.target_dir}` for final grading.",
        ])


def _stage_swarmory_package(dest_root: Path) -> Path:
    dst = dest_root / "swarmory"
    shutil.copytree(
        PACKAGE_DIR,
        dst,
        ignore=lambda _src, names: [n for n in names if n in _STAGE_SKIP],
    )
    return dst


def build_local_swarm_toml(
    *,
    model: str,
    harness: str,
    count: int,
    kit: str,
    use_git: bool,
    workdir: str,
    allow_dms: bool,
    midturn_inbox: bool,
    no_web: bool,
) -> str:
    """Render a minimal local-mode `swarmory.toml` for execution inside a Harbor container."""
    lines = [
        f'kit = {json.dumps(kit)}',
        f"no_web = {'true' if no_web else 'false'}",
        f"midturn_inbox = {'true' if midturn_inbox else 'false'}",
        "",
        "[tick]",
        'driver = "timer"',
        "interval_seconds = 30",
        "",
        "[[team]]",
        'name = "default"',
        'branch = "main"',
        "",
        "[[extension]]",
        'use = "ui"',
        "enabled = false",
        "",
        "[[extension]]",
        'use = "channels"',
        f"allow_dms = {'true' if allow_dms else 'false'}",
        "",
    ]
    if use_git:
        lines += [
            "[[extension]]",
            f'use = "{CODE_DIR}/swarmory/harbor_agent.py:SyncWorkdirExtension"',
            f"target_dir = {json.dumps(workdir)}",
            'branch = "main"',
            "",
        ]
    else:
        lines += [
            "[[extension]]",
            'use = "git"',
            "enabled = false",
            "",
        ]

    lines += [
        "[[agent]]",
        f"harness = {json.dumps(harness)}",
        f"model = {json.dumps(model)}",
        f"count = {int(count)}",
        "",
    ]
    return "\n".join(lines)


class SwarmoryAgent(BaseAgent):
    """Runs a local multi-agent Swarmory swarm inside a single Harbor task container."""

    capabilities = (
        AgentCapabilities(base_url=True, native_web_tools=True)
        if AgentCapabilities is not None
        else None
    )

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        *,
        count: int | str = 4,
        harness: str | None = None,
        kit: str = "message-board",
        git: bool | str = True,
        allow_dms: bool | str = False,
        midturn_inbox: bool | str = True,
        no_web: bool | str = True,
        seconds: int | str = 900,
        budget: float | str | None = 10.0,
        subscription: bool | str | None = None,
        config_path: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self._count = max(1, int(count))
        self._model = _strip_provider(model_name)
        self._harness = (harness or _infer_harness(model_name)).strip()
        self._kit = str(kit or "message-board")
        self._use_git = _parse_bool(git, True)
        self._allow_dms = _parse_bool(allow_dms, False)
        self._midturn_inbox = _parse_bool(midturn_inbox, True)
        self._no_web = _parse_bool(no_web, True)
        self._seconds = max(30, int(seconds))
        self._budget = _parse_budget(budget, 10.0)
        self._subscription = None if subscription is None else _parse_bool(subscription, False)
        self._config_path = Path(config_path).expanduser().resolve() if config_path else None

    @staticmethod
    def name() -> str:
        return "swarmory"

    def version(self) -> str | None:
        return "0.1.0"

    def _resolve_credentials(self) -> tuple[dict[str, str], bool]:
        env_out: dict[str, str] = {}
        force_oauth = _parse_bool(self._get_env("CLAUDE_FORCE_OAUTH"), False)
        oauth_tok = (self._get_env("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
        anth_key = (self._get_env("ANTHROPIC_API_KEY") or "").strip()
        oai_key = (self._get_env("OPENAI_API_KEY") or "").strip()
        gem_key = (self._get_env("GEMINI_API_KEY") or "").strip()

        use_sub = self._subscription if self._subscription is not None else bool(force_oauth or (oauth_tok and not anth_key))
        if use_sub and oauth_tok:
            env_out["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_tok
        elif anth_key:
            env_out["ANTHROPIC_API_KEY"] = anth_key
            use_sub = False
        elif oauth_tok:
            env_out["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_tok
            use_sub = True

        if oai_key:
            env_out["OPENAI_API_KEY"] = oai_key
        if gem_key:
            env_out["GEMINI_API_KEY"] = gem_key
        return env_out, use_sub

    async def setup(self, environment: BaseEnvironment) -> None:
        with tempfile.TemporaryDirectory(prefix="sw-harbor-pkg-") as td:
            staged = _stage_swarmory_package(Path(td))
            await environment.exec(
                f"mkdir -p {shlex.quote(CODE_DIR)}/swarmory {shlex.quote(_REMOTE_TASK_DIR)} {shlex.quote(_REMOTE_OUT_DIR)} && "
                f"chmod 1777 {shlex.quote(_REMOTE_TASK_DIR)} {shlex.quote(_REMOTE_OUT_DIR)}",
                user="root",
                timeout_sec=30,
            )
            await environment.upload_dir(staged, f"{CODE_DIR}/swarmory")

        cli_install = " && ".join(_CLI_INSTALL_SNIPPETS.get(self._harness, ()))
        install_cmd = " && ".join(
            part
            for part in (
                "if command -v apt-get >/dev/null 2>&1; then "
                "export DEBIAN_FRONTEND=noninteractive && apt-get update && "
                "apt-get install -y --no-install-recommends git ca-certificates curl procps && "
                "(command -v python3 >/dev/null 2>&1 || apt-get install -y --no-install-recommends python3) && "
                "rm -rf /var/lib/apt/lists/*; "
                "elif command -v dnf >/dev/null 2>&1; then dnf install -y git ca-certificates curl procps-ng python3 && dnf clean all; "
                "elif command -v apk >/dev/null 2>&1; then apk add --no-cache git ca-certificates curl procps python3; fi",
                cli_install,
                "python3 -c 'import starlette, uvicorn, httpx' >/dev/null 2>&1 || "
                "(python3 -m pip install --no-cache-dir --break-system-packages 'starlette>=0.40' 'uvicorn>=0.30' 'httpx>=0.27' || "
                "python3 -m pip install --no-cache-dir 'starlette>=0.40' 'uvicorn>=0.30' 'httpx>=0.27')",
                CLI_SHIM_CMD,
            )
            if part
        )
        res = await environment.exec(install_cmd, user="root", timeout_sec=600)
        if res.return_code != 0:
            raise RuntimeError(f"SwarmoryAgent setup failed (rc={res.return_code}): {(res.stderr or res.stdout or '')[-1200:]}")

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        pwd_res = await environment.exec("pwd", timeout_sec=15)
        raw_wd = (pwd_res.stdout or "").strip().splitlines()
        workdir = raw_wd[-1].strip() if raw_wd else "/app"
        if not workdir or workdir == "/":
            workdir = "/app"

        if self._config_path is not None:
            toml_text = self._config_path.read_text(encoding="utf-8")
        else:
            toml_text = build_local_swarm_toml(
                model=self._model,
                harness=self._harness,
                count=self._count,
                kit=self._kit,
                use_git=self._use_git,
                workdir=workdir,
                allow_dms=self._allow_dms,
                midturn_inbox=self._midturn_inbox,
                no_web=self._no_web,
            )

        with tempfile.TemporaryDirectory(prefix="sw-harbor-cfg-") as td:
            tdir = Path(td)
            (tdir / "swarmory.toml").write_text(toml_text, encoding="utf-8")
            (tdir / "instruction.md").write_text(instruction.rstrip() + "\n", encoding="utf-8")
            await environment.upload_dir(tdir, _REMOTE_TASK_DIR)

        cred_env, use_sub = self._resolve_credentials()
        budget_arg = "none" if self._budget is None else str(self._budget)
        sub_flag = "--subscription" if use_sub else ""
        no_web_flag = "--no-web" if self._no_web else ""
        cmd = (
            f"swarmory run {shlex.quote(workdir)} "
            f"--config {shlex.quote(_REMOTE_TASK_DIR + '/swarmory.toml')} "
            f"--goal {shlex.quote(_REMOTE_TASK_DIR + '/instruction.md')} "
            f"--sandbox local "
            f"--seconds {self._seconds} "
            f"--budget {shlex.quote(budget_arg)} "
            f"{sub_flag} {no_web_flag} "
            f"--out {shlex.quote(_REMOTE_OUT_DIR)} "
            f"2>&1 | tee {shlex.quote(_REMOTE_OUT_DIR + '/swarmory-run.log')}"
        )

        try:
            await environment.exec(
                cmd,
                env={
                    **cred_env,
                    "PYTHONPATH": CODE_DIR,
                    "PYTHONUNBUFFERED": "1",
                },
                timeout_sec=self._seconds + 180,
            )
        finally:
            await self._populate_from_container(environment, context)

    async def _populate_from_container(self, environment: BaseEnvironment, context: AgentContext) -> None:
        script = "\n".join([
            "import json, pathlib, sys",
            f"root = pathlib.Path({_REMOTE_OUT_DIR!r})",
            "runs = sorted(p for p in root.glob('run-*') if (p / 'events.sqlite').is_file())",
            "if not runs:",
            "    print('{}')",
            "    raise SystemExit(0)",
            f"sys.path.insert(0, {CODE_DIR!r})",
            "from swarmory.reader import fold_run_state",
            "r = runs[-1]",
            "st = fold_run_state(r)",
            "print(json.dumps({'run_id': r.name, 'tick': st.get('tick'), 'ended': st.get('ended'), 'spent': st.get('spent')}))",
        ])
        res = await environment.exec(f"python3 -c {shlex.quote(script)}", timeout_sec=30)
        if res.return_code != 0 or not res.stdout:
            return
        for line in reversed(res.stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            spent = data.get("spent") or {}
            if isinstance(spent.get("usd"), (int, float)):
                context.cost_usd = float(spent["usd"])
            if isinstance(spent.get("tokens"), (int, float)):
                context.n_input_tokens = int(spent["tokens"])
            context.metadata = {**(context.metadata or {}), "swarmory": data}
            break
