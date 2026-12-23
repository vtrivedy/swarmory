"""Harbor BaseAgent adapter running local-mode Swarmory inside a Harbor task container.

Usage with Harbor CLI:
    harbor run -p /path/to/tb-task \\
        -a swarmory.harbor_agent:SwarmoryAgent \\
        -m anthropic/claude-haiku-4-5 \\
        --ak count=4 --ak seconds=900 --ak budget=10 \\
        --env modal
"""
from __future__ import annotations

from dataclasses import asdict
import json
import logging
from pathlib import Path
import shlex
import shutil
import sqlite3
import tempfile
import tomllib
from typing import Any

from harbor.agents.base import AgentCapabilities, AgentContext, BaseAgent
from harbor.environments.base import BaseEnvironment

from swarmory.config import kit_call, load_design
from swarmory.harnesses import get_harness
from swarmory.proxy.credentials import ROUTES
from swarmory.models import model_provider, strip_provider
from swarmory.reader import fold_run_state
from swarmory.run import RunOptions, new_run_id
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


def _stage_swarmory_package(dest_root: Path) -> Path:
    dst = dest_root / "swarmory"
    shutil.copytree(
        PACKAGE_DIR,
        dst,
        ignore=lambda _src, names: [n for n in names if n in _STAGE_SKIP],
    )
    return dst


def _toml(value: Any) -> str:
    """JSON is already TOML, except for tables."""
    return "{ " + ", ".join(f"{k} = {_toml(v)}" for k, v in value.items()) + " }" if isinstance(value, dict) else json.dumps(value)


def build_local_swarm_toml(
    *,
    model: str,
    harness: str,
    count: int,
    kit: str | dict[str, Any],
    use_git: bool,
    workdir: str,
    allow_dms: bool,
    midturn_inbox: bool,
    no_web: bool,
) -> str:
    """Render a minimal local-mode `swarmory.toml` for execution inside a Harbor container."""
    lines = [
        f"kit = {_toml(kit)}",
        f"no_web = {'true' if no_web else 'false'}",
        f"midturn_inbox = {'true' if midturn_inbox else 'false'}",
        "",
        "[tick]",
        'driver = "timer"',
        "interval_seconds = 30",
        "",
    ]
    if allow_dms:
        lines += ["[[extension]]", 'use = "message-board"', "allow_dms = true", ""]
    if use_git:
        lines += [
            "[[extension]]",
            'use = "git"',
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
            "[[extension]]",
            'use = "git"',
            "enabled = false",
            "",
            "[sandbox]",
            "shared_workdir = true",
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
        kit: str | dict[str, Any] | None = None,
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
        self._model = strip_provider(model_name) or "claude-haiku-4-5"
        default = {"openai": "codex", "google": "agy"}.get(model_provider(model_name), "claude-code")
        self._harness = (harness or default).strip()
        self._use_git = _parse_bool(git, True)
        self._allow_dms = _parse_bool(allow_dms, False)
        self._midturn_inbox = _parse_bool(midturn_inbox, True)
        self._no_web = _parse_bool(no_web, True)
        self._seconds = max(30, int(seconds))
        self._budget = _parse_budget(budget, 10.0)
        self._subscription = None if subscription is None else _parse_bool(subscription, False)
        self._design_text = Path(config_path).expanduser().read_text(encoding="utf-8") if config_path else None
        self._harnesses = (self._harness,)
        self._kit = kit if config_path else kit or "team"
        text = self._design_text if self._design_text is not None else self._local_toml("/app")
        data = tomllib.loads(text)
        if (call := kit_call(data.get("kit") if self._kit is None else self._kit)) and ":" in call[0]:
            raise ValueError(f"kit {call[0]!r}: only packaged kits run inside a Harbor container, since the file is not uploaded")
        design = load_design(data, kit=self._kit)  # Report mistakes here, not after the container is built.
        if self._design_text is not None:
            self._harnesses = tuple(sorted({a["harness"] for a in design["agents"] if a.get("harness")}))

    def _local_toml(self, workdir: str) -> str:
        return build_local_swarm_toml(
            model=self._model, harness=self._harness, count=self._count, kit=self._kit, use_git=self._use_git, workdir=workdir,
            allow_dms=self._allow_dms, midturn_inbox=self._midturn_inbox, no_web=self._no_web,
        )

    @staticmethod
    def name() -> str:
        return "swarmory"

    def version(self) -> str | None:
        return "0.1.0"

    def _resolve_credentials(self) -> tuple[dict[str, str], bool]:
        """Forward only the selected roster's credentials, respecting explicit billing mode."""
        providers = {get_harness(h).providers[0] for h in self._harnesses if h != "mock"}
        routes = [r for r in ROUTES if r.name in providers]

        def value(key: str) -> str:
            return (self._get_env(key) or "").strip()

        use_sub = self._subscription
        if use_sub is None:
            forced = "claude-code" in self._harnesses and _parse_bool(value("CLAUDE_FORCE_OAUTH"), False)
            use_sub = forced or any(
                r.login_var and value(r.login_var) and not any(map(value, r.env_keys)) for r in routes
            )

        env_out: dict[str, str] = {}
        for route in routes:
            keys = (route.login_var,) if use_sub and route.login_var else route.env_keys
            key = next((k for k in keys if value(k)), None)
            if not key:
                raise ValueError(f"missing {' or '.join(keys)} for the selected Swarmory billing mode")
            credential = value(key)
            if key == "CODEX_AUTH_JSON" and not credential.startswith("{"):
                credential = Path(credential).expanduser().read_text(encoding="utf-8").strip()
            env_out[key] = credential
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
            container_bootstrap_cmd(self._harnesses, server_deps=True),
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

        toml_text = self._local_toml(workdir) if self._design_text is None else self._design_text

        run_id = new_run_id()
        context.metadata = {**(context.metadata or {}), "swarmory": {"run_id": run_id}}
        task_dir = f"{_REMOTE_TASK_DIR}/{run_id}"
        cred_env, use_sub = self._resolve_credentials()
        options = RunOptions(
            path=workdir, config=f"{task_dir}/swarmory.toml", kit=self._kit if self._design_text is not None else None, goal=f"{task_dir}/instruction.md",
            seconds=self._seconds, budget="none" if self._budget is None else self._budget,
            subscription=use_sub, no_web=self._no_web, out=_REMOTE_OUT_DIR,
        )
        with tempfile.TemporaryDirectory(prefix="sw-harbor-cfg-") as td:
            tdir = Path(td)
            (tdir / "swarmory.toml").write_text(toml_text, encoding="utf-8")
            (tdir / "instruction.md").write_text(instruction.rstrip() + "\n", encoding="utf-8")
            (tdir / "launch.json").write_text(json.dumps(asdict(options), allow_nan=False), encoding="utf-8")
            await environment.upload_dir(tdir, task_dir)

        log_path = shlex.quote(f"{_REMOTE_OUT_DIR}/{run_id}.log")
        exec_cmd = (
            f"rc=0; python3 -m swarmory.run {run_id} < {shlex.quote(task_dir + '/launch.json')} "
            f'> {log_path} 2>&1 || rc=$?; cat {log_path}; exit "$rc"'
        )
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
        run_id = ((context.metadata or {}).get("swarmory") or {}).get("run_id")
        matches = [d for d in root.glob("run-*") if (run_id is None or d.name == run_id)
                   and (d / "events.sqlite").is_file()]
        if len(matches) != 1:
            logger.warning("Expected one Swarmory log for %s, found %d", run_id or root, len(matches))
            return
        [run_dir] = matches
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
                "end_reason": st.get("end_reason"),
                "subscription_usage": st.get("subscription_usage"),
                "spent": spent,
            },
        }
