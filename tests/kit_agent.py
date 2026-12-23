"""Scripted swarm member for the kit tests. It uses only what a real agent has: its token, the API and Git."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from swarmory.client import AgentClient, Refused
from swarmory.git_client import setup_git_checkout

me = os.environ["SWARMORY_AGENT"]
os.environ["PATH"] = f"{Path(sys.executable).parent}:{os.environ['PATH']}"  # Git's credential helper is the CLI.


def git(*args: str) -> None:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"{me}: git {args}: {done.stderr}")


def worker() -> None:
    """The real worker loop and the mock harness: claim, push, report."""
    os.environ["SWARMORY_MOCK_SCRIPT"] = json.dumps({
        "write_file": {"path": f"{me}.txt", "content": me}, "git_commit_push": {"message": me},
        "acts": [{"action": "task-board.claim_next", "key": "claim"},
                 {"action": "message-board.send", "key": "report", "body": {"text": f"@{sys.argv[2]}. {me} pushed"}}],
    })
    from swarmory.worker import main
    main()


def lead(crew: list[str]) -> None:
    client, home = AgentClient.from_env(), Path(os.environ["SWARMORY_DIR"])
    setup_git_checkout(home / "wt", home, client, env=dict(os.environ), clean_env=dict(os.environ), branch="main")
    os.chdir(home / "wt")
    inbox: list[dict] = []

    def until(want) -> dict:
        end = time.time() + 45
        while time.time() < end:
            for i, ev in enumerate(inbox):
                if want(ev):
                    return inbox.pop(i)
            inbox.extend(client.deliver(wait=2)["events"])
        raise SystemExit(f"{me}: timed out")

    try:
        client.act("task-board.open", {"title": "which worker?"}, key="ambiguous")
        raise SystemExit("an act in several teams must name one")
    except Refused as exc:
        assert exc.error == "which_team", exc
    time.sleep(1.5)  # An idle worker has had time to misbehave.
    for name in crew:
        client.act("task-board.open", {"title": f"write {name}.txt"}, key=f"open-{name}", to=f"with-{name}")
    for _ in crew:
        report = until(lambda e: e["kind"] == "a.message-board.send")
        git("fetch", "origin", f"refs/agents/{report['by']}/head")
        git("merge", "--no-edit", "FETCH_HEAD")
    git("push", "origin", f"HEAD:refs/agents/{me}/head")
    asked = client.act("git.merge", {}, key="land", to=f"with-{crew[0]}")
    until(lambda e: e["kind"] == "git.merged" and e["on"] == asked["seq"])
    client.act("message-board.send", {"text": "landed"}, key="landed", to=f"with-{crew[0]}")


if __name__ == "__main__":
    lead(sys.argv[2:]) if sys.argv[1] == "lead" else worker()
