"""Generic command harness: runs any headless CLI from `run`, optional `resume`, and optional `setup`."""
import os
import re
import shlex
import subprocess

from .base import Endpoint, Login, cut, gateway_env

PLACEHOLDER = re.compile(r"\{(?:prompt|model|provider|model_id)\}")


class Command:
    name = "command"
    cli = ""
    install = ()
    providers = ()
    login = None
    login_from = ""
    home = ".swarmory"
    conversations = None
    can_resume = False
    hooks = False
    takes_args = True
    sandboxed = {}

    def __init__(self, name: str = "command", run: str = "", resume: str = "", setup: str = ""):
        self.name, self.run, self.resume, self.setup = name, run, resume, setup
        self.cli = (shlex.split(run) or [""])[0] if run else ""
        self.can_resume = bool(resume)

    def env(self, llm: Endpoint) -> dict[str, str]:
        return gateway_env(llm)

    def prepare(self, work: str, llm: Endpoint, model: str | None = None,
                meta: dict | None = None, hooks_midturn: bool = False) -> None:
        if self.setup:
            base = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SWARMORY_TOKEN", "SWARMORY_GW_TOKEN")}
            r = subprocess.run(["sh", "-c", self.setup], cwd=work, env={**base, **self.env(llm)},
                               capture_output=True, text=True)
            if r.returncode:
                detail = (r.stderr or r.stdout).strip()
                raise RuntimeError(f"setup failed (exit {r.returncode})" + (f": {detail}" if detail else ""))

    def inbox(self, text: str) -> dict:
        return {"text": text}

    def command(self, prompt: str, resume: bool, model: str | None, args: list[str]) -> list[str]:
        tmpl = self.resume if (resume and self.resume) else self.run
        words = shlex.split(tmpl)
        raw = model or ""
        provider, slash, rest = raw.partition("/")
        subs = {"{prompt}": prompt, "{model}": raw, "{provider}": provider if slash else "",
                "{model_id}": rest if slash else raw}
        return [PLACEHOLDER.sub(lambda m: subs[m[0]], w) for w in words] + args

    def signin(self, login: str) -> Login | None:
        return None

    @staticmethod
    def parse(lines):
        for line in lines:
            if line.strip():
                yield {"kind": "say", "text": cut(line.rstrip("\n"))}
