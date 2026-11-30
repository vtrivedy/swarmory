"""Deterministic scripted mock harness for E2E and 250-seat scale load tests."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

if __name__ == "__main__":
    _pkg_root = str(Path(__file__).resolve().parents[2])
    if _pkg_root not in sys.path:
        sys.path.insert(0, _pkg_root)

from swarmory.harnesses.base import (
    Endpoint,
    cut,
    decode_json_line,
    first_terminal_error,
    sum_usage_tokens,
)


class MockHarness:
    name = "mock"
    cli = sys.executable
    install: tuple[str, ...] = ()
    providers = ("mock", "anthropic", "openai", "google", "deepseek", "vllm")
    home = ".mock"
    conversations: str | None = None
    can_resume = True
    hooks = False
    sandboxed: dict[str, str] = {}

    def env(self, llm: Endpoint) -> dict[str, str]:
        return {
            "SWARMORY_PROXY_URL": llm.url.rstrip("/"),
            "SWARMORY_PROXY_TOKEN": llm.token,
        }

    def setup(
        self,
        work: Path | str,
        llm: Endpoint,
        *,
        model: str | None = None,
        hooks_midturn: bool = False,
    ) -> None:
        return None

    def cmd(
        self,
        prompt: str,
        *,
        resume: bool = False,
        model: str | None = None,
        args: list[str] | None = None,
    ) -> list[str]:
        return [
            sys.executable,
            str(Path(__file__).resolve()),
            *(["--resume"] if resume else []),
            *(["--model", model] if model else []),
            *(args or ()),
            "--prompt",
            prompt,
        ]

    def inbox(self, text: str) -> dict[str, Any]:
        return {"text": text}

    def make_parser(self) -> Callable[[str], list[dict[str, Any]]]:
        def parse_line(line: str) -> list[dict[str, Any]]:
            raw = decode_json_line(line)
            if raw is None or "kind" not in raw:
                return []
            return [raw]

        return parse_line

    def parse(self, lines: Iterable[str]) -> list[dict[str, Any]]:
        parser = self.make_parser()
        out: list[dict[str, Any]] = []
        for line in lines:
            out.extend(parser(line))
        return out

    def terminal_error(self, events: Sequence[dict[str, Any]]) -> str | None:
        return first_terminal_error(events)

    def used_tokens(self, events: Sequence[dict[str, Any]]) -> int:
        return sum_usage_tokens(events)


def _emit(ev: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _load_step_for_turn(turn: int, resume: bool) -> dict[str, Any]:
    raw_script = os.environ.get("SWARMORY_MOCK_SCRIPT", "").strip()
    if not raw_script:
        return {"say": f"mock turn {turn} (resume={resume})", "tokens": {"input": 100, "output": 25}}
    data = json.loads(raw_script)
    if isinstance(data, list):
        idx = min(max(0, turn - 1), len(data) - 1) if data else 0
        return dict(data[idx]) if data else {}
    if isinstance(data, dict):
        if str(turn) in data and isinstance(data[str(turn)], dict):
            return dict(data[str(turn)])
        return dict(data)
    return {}


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    resume = "--resume" in args
    model = ""
    if "--model" in args:
        i = args.index("--model")
        if i + 1 < len(args):
            model = args[i + 1]
    turn = int(os.environ.get("SWARMORY_TURN", "1") or "1")
    step = _load_step_for_turn(turn, resume)

    _emit({"kind": "init", "model": model or "mock/default", "resume": resume, "turn": turn})

    if step.get("sleep"):
        time.sleep(float(step["sleep"]))

    if step.get("stderr"):
        sys.stderr.write(str(step["stderr"]) + "\n")
        sys.stderr.flush()

    if step.get("say"):
        _emit({"kind": "say", "text": cut(str(step["say"]))})

    if step.get("proxy_call"):
        pc = step["proxy_call"]
        purl = os.environ.get("SWARMORY_PROXY_URL", "").rstrip("/")
        ptok = os.environ.get("SWARMORY_PROXY_TOKEN", "")
        if purl and ptok:
            path = str(pc.get("path") or "/anthropic/v1/messages")
            body = json.dumps({
                "model": pc.get("model") or model or "claude-sonnet-4-6",
                "messages": [{"role": "user", "content": pc.get("content") or f"turn {turn}"}],
                "stream": bool(pc.get("stream", False)),
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{purl}{path}",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json", "x-api-key": ptok, "Authorization": f"Bearer {ptok}"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()

    if step.get("write_file"):
        wf = step["write_file"]
        p = Path(wf["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(wf.get("content", "")), encoding="utf-8")

    if step.get("git_commit_push"):
        gp = step["git_commit_push"]
        seat = os.environ.get("SWARMORY_SEAT", "seat")
        subprocess.run(["git", "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", str(gp.get("message") or f"turn {turn}")], check=True, capture_output=True)
        subprocess.run(["git", "push", "origin", f"HEAD:refs/seats/{seat}/head"], check=True, capture_output=True)

    acts = step.get("acts") or ([step["act"]] if step.get("act") else [])
    if acts:
        from swarmory.client import SeatClient

        client = SeatClient.from_env()
        for idx, act in enumerate(acts):
            key = act.get("key") or f"mock-t{turn}-{idx}"
            client.act(
                act["action"],
                act.get("body") or {},
                key=key,
                to=act.get("to"),
                on=act.get("on"),
                turn=turn,
            )

    if step.get("kill"):
        os.kill(os.getpid(), signal.SIGTERM)
        return

    toks = step.get("tokens")
    if toks is None and not step.get("error") and int(step.get("exit", 0)) == 0:
        toks = {"input": 100, "output": 25}
    if isinstance(toks, dict) and sum(int(v or 0) for v in toks.values()) > 0:
        _emit({
            "kind": "usage",
            "input": int(toks.get("input", 0)),
            "cached": int(toks.get("cached", 0)),
            "written": int(toks.get("written", 0)),
            "output": int(toks.get("output", 0)),
            "error": bool(step.get("error")),
        })

    if step.get("error"):
        _emit({"kind": "error", "text": cut(str(step["error"]))})

    code = int(step.get("exit", 0))
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
