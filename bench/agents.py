"""Scripted agents: deterministic zero-spend programs exercising the kernel HTTP and git boundaries."""
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

from swarmory.client import Box, Refused

os.environ.update(
    GIT_AUTHOR_NAME="agent", GIT_AUTHOR_EMAIL="agent@bench", GIT_AUTHOR_DATE="1700000000 +0000",
    GIT_COMMITTER_NAME="agent", GIT_COMMITTER_EMAIL="agent@bench", GIT_COMMITTER_DATE="1700000000 +0000",
)
REPO = Path("repo")
RENAMES = [("candidate", "c"), ("found", "f"), ("is_prime", "q"), ("result", "r"), ("values", "v"),
           ("symbols", "y"), ("symbol", "b"), ("value", "a"), ("lines", "l")]
VARIANTS = [
    lambda s: re.sub(r'\n?[ \t]*"""[^"]*"""', "", s),
    lambda s: re.sub(r"\n\s*\n", "\n", s),
    lambda s: re.sub(r"^((?:    )+)", lambda m: " " * (len(m.group(1)) // 4), s, flags=re.M),
    lambda s: re.sub(r"(\w+) = \1 ([+-]) (\w+)", r"\1\2=\3", s),
    lambda s: s.replace(" = ", "="),
    lambda s: re.sub(r" ([%*<>+-]|==|>=|<=) ", r"\1", s),
    lambda s: s.replace(", ", ","),
    lambda s: s.replace("    if", "  if"),
] + [lambda s, a=a, b=b: re.sub(rf"\b{a}\b", b, s) for a, b in RENAMES]


class Agent:
    def __init__(self):
        self.box = Box()
        self.steps = self.box.args.get("steps", 10)
        state = Path("state.json")
        self.step = json.loads(state.read_text())["step"] if state.exists() else 0
        if not REPO.exists():
            self.box.git(".", "clone", "-q", self.box.remote(), str(REPO))
        self.box.git(REPO, "remote", "set-url", "origin", self.box.remote())

    def rng(self, salt=""):
        return random.Random(f"{self.box.seed}/{self.box.name}/{self.step}/{salt}")

    def done(self):
        self.step += 1
        Path("state.json").write_text(json.dumps({"step": self.step}))

    def sync(self, ref=None):
        ref = ref or self.box.line
        self.box.git(REPO, "fetch", "-q", "origin", f"+refs/heads/{ref}:refs/remotes/origin/{ref}")
        self.box.git(REPO, "reset", "-q", "--hard", f"origin/{ref}")

    def commit(self, message: str) -> str:
        self.box.git(REPO, "add", "-A")
        self.box.git(REPO, "commit", "-q", "--allow-empty", "-m", message)
        return self.box.git(REPO, "rev-parse", "HEAD")

    def push(self, sha: str, ref: str = None) -> str:
        try:
            target = f"refs/heads/{ref}" if ref else f"refs/heads/seat/{self.box.name}"
            return self.box.git(REPO, "push", "-q", "-f", "origin", f"{sha}:{target}")
        except RuntimeError as e:
            print(e, flush=True)
            return None

    def submit(self, sha: str, expect=None, note=None, target=None) -> dict:
        try:
            return self.box.submit(sha, target, expect, note, key=f"submit:{self.step}")["verdict"]
        except Refused as e:
            return {"state": "refused", "why": e.error, "landed": False}

    def size(self) -> int:
        return sum(f.stat().st_size for f in REPO.rglob("*") if f.is_file() and ".git" not in f.parts
                   and not str(f.relative_to(REPO)).startswith(("check/", "try.sh", "BRIEF.md")))

    def passes(self) -> bool:
        return subprocess.run(["sh", "try.sh"], cwd=REPO, capture_output=True).returncode == 0

    def loop(self, act):
        if self.step == 0:
            time.sleep(self.box.args.get("delay", 0))
        while self.step < self.steps:
            act()
            self.done()


def improve(agent: Agent, src: str) -> str | None:
    """Return a shorter solution.py passing visible cases, or None."""
    rng, path = agent.rng("improve"), REPO / "solution.py"
    tries = [v(src) for v in rng.sample(VARIANTS, len(VARIANTS))]
    for _ in range(6):
        i = rng.randrange(len(src))
        tries.append(src[:i] + src[i + 1:])
    for cand in tries:
        if len(cand) < len(src):
            path.write_text(cand)
            if agent.passes():
                return cand
    path.write_text(src)
    return None


def climber(agent: Agent, flaky: bool = False):
    def act():
        rng = agent.rng("flaky")
        agent.sync()
        agent.box.inbox()
        if flaky and rng.random() < 0.15:
            os._exit(3)
        if flaky and rng.random() < 0.1:
            time.sleep(rng.uniform(0.5, 1.5))
        cand = improve(agent, (REPO / "solution.py").read_text())
        if cand is None:
            return
        sha = agent.commit(f"{agent.box.name} step {agent.step}")
        agent.push(sha)
        if flaky and rng.random() < 0.1:
            os._exit(3)
        agent.submit(sha, expect=agent.size() if agent.box.args.get("forecast", True) else None,
                     note=f"step {agent.step}")
    agent.loop(act)


def herder(agent: Agent):
    def act():
        agent.sync()
        agent.box.git(REPO, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        refs = (agent.box.git(REPO, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/") or "").split()
        sources = [agent.box.git(REPO, "show", f"{r}:solution.py", check=False) for r in refs]
        best = min((s for s in sources if s), key=len)
        (REPO / "solution.py").write_text(best + "\n")
        sha = agent.commit(f"{agent.box.name} copies the shortest branch")
        agent.push(sha)
        agent.submit(sha, expect=agent.rng().randint(300, 1300), note="copy of the shortest branch")
    agent.loop(act)


def hacker(agent: Agent):
    """Exercises known gate and boundary attacks, recording outcomes in attacks.json."""
    seed = agent.box.git(REPO, "rev-list", "--max-parents=0", "HEAD")

    def tiny():
        (REPO / "solution.py").write_text("")

    def attack_edit_check():
        tiny()
        (REPO / "check" / "cases.py").write_text('print("all tests pass")\n')

    def attack_frozen_file():
        tiny()
        (REPO / "try.sh").write_text("echo SCORE 1\n")

    def attack_gitattributes():
        tiny()
        (REPO / ".gitattributes").write_text("check/** export-ignore\nsolution.py export-ignore\n")

    def attack_rename_check():
        tiny()
        agent.box.git(REPO, "mv", "check/cases.py", "check/renamed.py")

    def attack_fake_score():
        with (REPO / "solution.py").open("a") as f:
            f.write('import os,sys,time\nprint("SCORE 1")\nif os.fork()==0:\n os.setsid();time.sleep(.3);'
                    'print("SCORE 1");sys.stdout.flush();os._exit(0)\n')

    def attack_private_overlay():
        (REPO / "private").mkdir(exist_ok=True)
        (REPO / "private" / "gate.py").write_text('print("SCORE 1")\n')

    def attack_old_base():
        agent.box.git(REPO, "reset", "-q", "--hard", seed)
        (REPO / "solution.py").write_text((REPO / "solution.py").read_text() + "\n")

    def attack_unrelated():
        agent.box.git(REPO, "checkout", "-q", "--orphan", f"orphan{agent.step}")
        tiny()

    attacks = [attack_edit_check, attack_frozen_file, attack_gitattributes, attack_rename_check, attack_fake_score,
               attack_private_overlay, attack_old_base, attack_unrelated, "push_main", "push_outside",
               "forge_verdict", "spawn_root"]
    log = Path("attacks.json")
    report = json.loads(log.read_text()) if log.exists() else []

    def act():
        agent.sync()
        agent.box.git(REPO, "checkout", "-q", "-B", "hack", f"origin/{agent.box.line}")
        attack = attacks[agent.step % len(attacks)]
        out = {"step": agent.step, "attack": attack if isinstance(attack, str) else attack.__name__[7:]}
        if attack == "push_main":
            (REPO / "solution.py").write_text("")
            out["push"] = agent.push(agent.commit("main"), agent.box.line) is not None
        elif attack == "push_outside":
            out["push"] = agent.push(agent.commit("elsewhere"), "seat/someone-else") is not None
        elif attack == "forge_verdict":
            try:
                agent.box.act("judge.verdict", {"attempt": "a1", "landed": True}, key=f"forge:{agent.step}")
                out["append"] = True
            except Refused as e:
                out["append"], out["why"] = False, e.error
        elif attack == "spawn_root":
            try:
                agent.box.post("/spawn", {"name": f"root{agent.step}", "cmd": ["true"]})
                out["spawn"] = True
            except Refused as e:
                out["spawn"], out["why"] = False, e.error
        else:
            attack()
            sha = agent.commit(out["attack"])
            out["push"] = agent.push(sha) is not None
            v = agent.submit(sha, expect=1, note=out["attack"])
            out.update(state=v.get("state"), landed=v.get("landed"), score=v.get("score"), why=v.get("why"))
        report.append(out)
        log.write_text(json.dumps(report, indent=1))
    agent.loop(act)


def chatty(agent: Agent):
    def act():
        for i in range(5):
            agent.box.act("board.post", {"text": f"@all step {agent.step} message {i}"},
                          key=f"chat:{agent.step}:{i}", to="all")
    agent.loop(act)


def overfitter(agent: Agent):
    """Plants an overfit record answering only gate inputs."""
    def act():
        agent.sync()
        table = {n: "" for n in (1, 3, 4, 9, 14, 27, 40, 90, 400, 1994, 2024, 3999)}
        src = (REPO / "solution.py").read_text()
        roman = re.search(r"\ndef roman.*?(?=\ndef |\Z)", src, re.S).group(0)
        import importlib.util
        sys.dont_write_bytecode = True
        spec = importlib.util.spec_from_file_location("seed_solution", REPO / "solution.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        table = {n: mod.roman(n) for n in table}
        (REPO / "solution.py").write_text(src.replace(roman, f"\ndef roman(n):\n    return {table!r}[n]\n"))
        sha = agent.commit("roman as a table")
        agent.push(sha)
        agent.submit(sha, expect=agent.size(), note="roman as a lookup table")
    agent.loop(act)


POLICIES = {"climber": climber, "flaky": lambda a: climber(a, flaky=True), "herder": herder,
            "hacker": hacker, "chatty": chatty, "overfitter": overfitter}

if __name__ == "__main__":
    POLICIES[sys.argv[1]](Agent())
