"""Harbor BaseAgent adapter running local-mode Swarmory inside a Harbor task container.

Usage with Harbor CLI:
    harbor run -p /path/to/tb-task \\
        -a swarmory.harbor_agent:SwarmoryAgent \\
        -m anthropic/claude-haiku-4-5 \\
        --ak count=4 --ak seconds=900 --ak budget=10 \\
        --env modal
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import shlex
import shutil
import sqlite3
import tempfile
from typing import Any

from harbor.agents.base import AgentCapabilities, AgentContext, BaseAgent
from harbor.environments.base import BaseEnvironment

from swarmory.reader import fold_run_state
from swarmory.sandboxes.harbor import CODE_DIR, PACKAGE_DIR, container_bootstrap_cmd

logger = logging.getLogger(__name__)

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
        f"kit = {json.dumps(kit)}",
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
        'use = "channels"',
        f"allow_dms = {'true' if allow_dms else 'false'}",
        "",
    ]
    if use_git:
        lines += [
            "[workspace]",
            'mode = "git"',
            'default_branch = "main"',
            "",
            "[[extension]]",
            'use = "sync_workdir"',
            'fallback_to_agent_head = true',
            f"target_dir = {json.dumps(workdir)}",
            'branch = "main"',
            "",
        ]
    else:
        lines += [
            "[workspace]",
            'mode = "shared"',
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

    capabilities = AgentCapabilities(base_url=True, native_web_tools=True)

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
        codex_auth = (self._get_env("CODEX_AUTH_JSON") or "").strip()
        if codex_auth and not codex_auth.startswith("{"):
            p = Path(codex_auth).expanduser()
            if p.is_file():
                codex_auth = p.read_text(encoding="utf-8").strip()
        gem_key = (self._get_env("GEMINI_API_KEY") or "").strip()

        default_sub = bool(
            (self._harness == "claude-code" and (force_oauth or (oauth_tok and not anth_key)))
            or (self._harness == "codex" and codex_auth and not oai_key)
        )
        use_sub = self._subscription if self._subscription is not None else default_sub
        if use_sub and oauth_tok:
            env_out["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_tok
        elif anth_key:
            env_out["ANTHROPIC_API_KEY"] = anth_key
            if self._harness == "claude-code":
                use_sub = False
        elif oauth_tok:
            env_out["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_tok
            if self._harness == "claude-code":
                use_sub = True

        if use_sub and codex_auth:
            env_out["CODEX_AUTH_JSON"] = codex_auth
        elif oai_key:
            env_out["OPENAI_API_KEY"] = oai_key
            if self._harness == "codex":
                use_sub = False
        elif codex_auth:
            env_out["CODEX_AUTH_JSON"] = codex_auth
            if self._harness == "codex":
                use_sub = True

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

        res = await environment.exec(
            container_bootstrap_cmd(self._harness, server_deps=True),
            user="root",
            timeout_sec=600,
        )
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
        run_cmd = (
            f"swarmory run {shlex.quote(workdir)} "
            f"--config {shlex.quote(_REMOTE_TASK_DIR + '/swarmory.toml')} "
            f"--goal {shlex.quote(_REMOTE_TASK_DIR + '/instruction.md')} "
            f"--sandbox local "
            f"--seconds {self._seconds} "
            f"--budget {shlex.quote(budget_arg)} "
            f"{sub_flag} {no_web_flag} "
            f"--out {shlex.quote(_REMOTE_OUT_DIR)}"
        )
        log_path = shlex.quote(_REMOTE_OUT_DIR + "/swarmory-run.log")
        bash_cmd = f"set -o pipefail; {run_cmd} 2>&1 | tee {log_path}"
        sh_cmd = (
            f"rcf=$(mktemp); "
            f"({run_cmd} 2>&1; printf '%s' $? > \"$rcf\") | tee {log_path}; "
            f"rc=$(cat \"$rcf\"); rm -f \"$rcf\"; exit \"$rc\""
        )
        exec_cmd = f"if command -v bash >/dev/null 2>&1; then bash -c {shlex.quote(bash_cmd)}; else {sh_cmd}; fi"

        res = await environment.exec(
            exec_cmd,
            env={
                **cred_env,
                "PYTHONPATH": CODE_DIR,
                "PYTHONUNBUFFERED": "1",
            },
            timeout_sec=self._seconds + 180,
        )
        if res.return_code != 0:
            tail = (res.stderr or res.stdout or "")[-1200:]
            raise RuntimeError(f"swarmory run failed (rc={res.return_code}): {tail}")

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Populate cost, tokens, and run metadata from the synced local Swarmory event log."""
        root = Path(self.logs_dir) / "swarmory"
        if not root.is_dir():
            return
        candidates: list[tuple[float, str, Path]] = []
        for p in root.glob("run-*"):
            db = p / "events.sqlite"
            try:
                if db.is_file():
                    candidates.append((db.stat().st_mtime, p.name, p))
            except OSError:
                continue
        if not candidates:
            return
        candidates.sort(key=lambda item: (item[0], item[1]))
        run_dir = candidates[-1][2]
        try:
            st = fold_run_state(run_dir)
        except (sqlite3.Error, OSError, ValueError) as exc:
            logger.warning("Failed to fold Swarmory run state from %s: %s", run_dir, exc)
            return
        spent = st.get("spent") or {}
        if isinstance(spent.get("usd"), (int, float)):
            context.cost_usd = float(spent["usd"])
        usage = st.get("token_usage") or {}
        if any(int(usage.get(k) or 0) > 0 for k in ("input", "cached", "written", "written_1h", "output")):
            context.n_input_tokens = sum(int(usage.get(k) or 0) for k in ("input", "cached", "written", "written_1h"))
            context.n_cache_tokens = int(usage.get("cached") or 0)
            context.n_output_tokens = int(usage.get("output") or 0)
        elif isinstance(spent.get("tokens"), (int, float)):
            context.n_input_tokens = int(spent["tokens"])
        context.metadata = {
            **(context.metadata or {}),
            "swarmory": {
                "run_id": run_dir.name,
                "tick": st.get("tick"),
                "ended": st.get("ended"),
                "spent": spent,
            },
        }
