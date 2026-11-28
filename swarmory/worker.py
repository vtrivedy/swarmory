"""Seat worker turn loop: next -> headless harness session -> turn-end, outage retry, git safety, skills."""
import contextlib
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from swarmory.client import Box
from swarmory.harness import get_harness
from swarmory.harness.base import Endpoint

RETRY = 60
GRACE = 30
SKILLS = (".agents/skills", ".claude/skills")
STUCK = ("Your clone is in the middle of a rebase or merge. Run `git status`, then finish it "
         "(resolve, `git add`, `git rebase --continue`) or undo it (`git rebase --abort`).")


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
        return [a for a in raw.split("\n") if a]
def _clean_env(env: dict) -> dict:
    drop = {"PYTHONPATH", "SWARMORY_TOKEN", "SWARMORY_GW_TOKEN"}
    return {k: v for k, v in env.items() if k not in drop}


def link_skills(work: Path):
    mine = work / ".agents" / "skills"
    if not mine.is_dir():
        return
    wanted = {p.parent.name: str(p.parent) for p in mine.glob("*/SKILL.md")}
    for folder in (Path.home() / d for d in SKILLS):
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


def format_facts(facts: list[dict]) -> str:
    lines = []
    for f in facts:
        ref = f" (on #{f['on']})" if f.get("on") else ""
        lines.append(f"[#{f['ordinal']} t={f['tick']} {f['reason']} {f['by']} {f['kind']}{ref}] {json.dumps(f['body'], ensure_ascii=False)}")
    return "\n".join(lines)


class Worker:
    def __init__(self, env: dict = None, box: Box = None):
        self.env = dict(os.environ if env is None else env)
        self.box = box or Box()
        spec = json.loads(self.env["SWARMORY_HARNESS_SPEC"]) if self.env.get("SWARMORY_HARNESS_SPEC") else None
        self.harness = get_harness(self.env["SWARMORY_HARNESS"], spec)
        self.dir = Path(self.env.get("SWARMORY_DIR") or os.getcwd())
        self.work = self.dir / "work"
        self.sessions = self.dir / "sessions"
        self.resumable = self.dir / "resumable"
        self.conversations = (Path.home() / self.harness.home / self.harness.conversations) if self.harness.conversations else None
        self.model = self.env.get("SWARMORY_MODEL") or None
        self.model_meta = json.loads(self.env["SWARMORY_MODEL_META"]) if self.env.get("SWARMORY_MODEL_META") else {}
        self.args = parse_cli_args(self.env.get("SWARMORY_ARGS", ""))
        self.hooks_midturn = self.env.get("SWARMORY_HOOKS_MIDTURN", "0") in ("1", "true", "True")
        self.deadline = float(self.env.get("SWARMORY_DEADLINE") or (time.time() + 3600))
        self.gateway_url = (self.env.get("SWARMORY_GATEWAY_URL") or self.box.url.rstrip("/") + "/model").rstrip("/")
        self.gw_token = self.env.get("SWARMORY_GW_TOKEN") or ""
        self.guide_path = Path(self.env["SWARMORY_GUIDE"]) if self.env.get("SWARMORY_GUIDE") else (self.dir / "guide.md")
        self.reset_to = self.env.get("SWARMORY_RESET_TO") or None
        self.fresh_on_start = self.env.get("SWARMORY_FRESH_SESSION", "0") in ("1", "true", "True")
        self.running = None
        self._trace_off: dict[str, int] = {}

    def upload_trace(self, path: Path, turn: int = 0):
        with contextlib.suppress(Exception):
            if not path.is_file():
                return
            off = self._trace_off.get(path.name, 0)
            raw = path.read_bytes()[off:]
            if not raw:
                return
            for i in range(0, len(raw), 12000):
                self.box.upload_trace(path.name, raw[i:i + 12000].decode("utf-8", errors="replace"), turn=turn)
            self._trace_off[path.name] = off + len(raw)

    def left(self) -> float:
        return self.deadline - time.time()

    def nap(self, seconds: float):
        time.sleep(max(0.0, min(seconds, max(0.0, self.left()))))

    def started(self) -> bool:
        if self.conversations:
            return self.conversations.is_dir() and any(p.is_file() for p in self.conversations.rglob("*"))
        return self.resumable.exists()

    def set_aside(self, reason: str) -> str:
        try:
            if self.conversations and self.conversations.exists():
                self.conversations.rename(self.dir / f"{self.conversations.name}.old-{int(time.time())}")
            self.resumable.unlink(missing_ok=True)
        except OSError:
            pass
        return f"Starting a fresh conversation ({reason}). Check `git status` and `git log` for your clone state."

    def _git_env(self) -> dict:
        return {**self.env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def _git(self, *args, cwd=None, check=True) -> str:
        p = subprocess.run(["git", *args], cwd=str(cwd or self.work), env=self._git_env(),
                           capture_output=True, text=True)
        if check and p.returncode:
            raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
        return p.stdout.strip()

    def setup_repo(self) -> str:
        self.sessions.mkdir(parents=True, exist_ok=True)
        if not (self.work / ".git").is_dir():
            self.work.parent.mkdir(parents=True, exist_ok=True)
            self._git("clone", "-q", "-c", "credential.helper=!swarmory git-credential",
                      self.box.remote(), str(self.work), cwd=self.dir)
        (self.work / ".git" / "index.lock").unlink(missing_ok=True)
        for k, v in (
            ("user.name", self.box.name),
            ("user.email", f"{self.box.name}@swarmory.local"),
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
        code, out = self.run_cmd(["bash", "setup.sh"], cwd=str(self.work), env=_clean_env(self.env),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if code == 0:
            return ""
        tail = "\n".join(out.rstrip("\n").splitlines()[-20:])
        return f"setup.sh failed (exit {code}):\n{tail}"

    def run_cmd(self, cmd: list[str], **kw) -> tuple[int, str]:
        p = self.running = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, **kw)
        try:
            out, _ = p.communicate(timeout=max(1.0, self.left()))
        except subprocess.TimeoutExpired:
            p.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(GRACE)
            p.kill()
            out, _ = p.communicate()
        self.running = None
        return (p.returncode if p.returncode >= 0 else 128 - p.returncode), out or ""

    def _first_prompt(self, facts_text: str, extra: str) -> str:
        parts = []
        brief = self.work / "BRIEF.md"
        if brief.is_file():
            parts.append(brief.read_text().rstrip("\n"))
        if self.guide_path.is_file():
            parts.append(self.guide_path.read_text().rstrip("\n"))
        if extra:
            parts.append(extra)
        if facts_text:
            parts.append("## Delivered facts\n" + facts_text)
        return "\n\n".join(p for p in parts if p)

    def run_session(self, turn: int, prompt: str) -> int:
        resumed = self.started()
        git_dir = self.work / ".git"
        if any((git_dir / p).exists() for p in ("rebase-merge", "rebase-apply", "MERGE_HEAD")):
            prompt = f"{STUCK}\n\n{prompt}"
        llm = Endpoint(self.gateway_url, self.gw_token)
        self.harness.prepare(str(self.work), llm, self.model, self.model_meta, hooks_midturn=self.hooks_midturn)
        cmd = self.harness.command(prompt, resumed, self.model, self.args)
        n = len(list(self.sessions.glob("session-*.jsonl"))) + 1
        out_f, err_f = self.sessions / f"session-{n:03d}.jsonl", self.sessions / f"session-{n:03d}.err"
        env = {**_clean_env(self.env), **self.harness.sandboxed, **self.harness.env(llm),
               "SWARMORY_TURN": str(turn), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        with out_f.open("wb") as out, err_f.open("wb") as err:
            code, _ = self.run_cmd(cmd, cwd=str(self.work), env=env, stdout=out, stderr=err)
        if code == 0 and not self.conversations:
            self.resumable.touch()
        self.upload_trace(out_f, turn=turn)
        return code

    def live(self):
        failed_setup = self.setup_repo()
        fresh_note = self.set_aside("kernel restart requested fresh session") if self.fresh_on_start else ""
        extra = "\n\n".join(x for x in (failed_setup, fresh_note) if x)
        fails = pauses = 0
        pending_turn = None
        pending_prompt = ""
        while self.left() > 0:
            if pending_turn is None:
                res = self.box.next(wait=30)
                st = res.get("status")
                if st == "ended":
                    break
                if st == "paused":
                    wait_s = max(1.0, float(res.get("wait_s", 5.0)), min(RETRY * (2 ** pauses), 3600) if pauses else 0.0)
                    self.nap(wait_s)
                    pauses += 1
                    continue
                if st != "ok":
                    continue
                pending_turn = int(res.get("turn", 1))
                ftext = format_facts(res.get("facts") or [])
                pending_prompt = self._first_prompt(ftext, extra) if not self.started() else (
                    f"{extra}\n\n{ftext}".strip() if extra else (ftext or "Continue your work.")
                )
                extra = ""
            code = self.run_session(pending_turn, pending_prompt)
            if self.left() <= 0:
                break
            end = self.box.turn_end(pending_turn, status="ok" if code == 0 else f"exit:{code}", check_model=True)
            est = end.get("status", "ok")
            if est == "paused":
                wait_s = max(1.0, float(end.get("wait_s", 5.0)), min(RETRY * (2 ** pauses), 3600) if pauses else 0.0)
                self.nap(wait_s)
                pauses += 1
                pending_prompt = "Provider outage/limit has passed. Continue your turn."
                continue
            if est == "budget_spent":
                pending_turn = None
                while self.left() > 0:
                    nxt = self.box.next(wait=30)
                    if nxt.get("status") == "ended":
                        return
                    self.nap(min(30.0, self.left()))
                    if nxt.get("status") == "ok":
                        pending_turn = int(nxt.get("turn", 1))
                        pending_prompt = format_facts(nxt.get("facts") or []) or "Continue your work."
                        break
                continue
            if est == "ok" and code == 0:
                fails = pauses = 0
                pending_turn = None
                continue
            if code == 0 and not self.conversations:
                self.resumable.unlink(missing_ok=True)
            fails += 1
            self.nap(min(RETRY, self.left()))
            if fails >= 2:
                extra = self.set_aside(f"{fails} consecutive failures ({est}, exit={code})")
                fails = 0
                pending_prompt = self._first_prompt("", extra)
            else:
                pending_prompt = f"Previous session failed ({est}, exit={code}). Retry."


def main():
    def stop(sig, _):
        raise SystemExit(128 + sig)

    with contextlib.suppress(OSError):
        os.setpgid(0, 0)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    worker = Worker()
    try:
        worker.live()
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGTERM)
        if worker.running:
            with contextlib.suppress(subprocess.TimeoutExpired):
                worker.running.wait(10)
        with contextlib.suppress(OSError):
            os.killpg(0, signal.SIGKILL)


if __name__ == "__main__":
    main()
