"""Stages in a line. Each stage shares a team with the next one only, and the last one merges.

    swarmory run ./project --agents codex:gpt-6.3-astra=3 --kit ./examples/kits/pipeline.py:pipeline --goal "..."
    ... --set 'stages=["research", "build", "test", "ship"]'
"""
from swarmory.config import ConfigError
from swarmory.kits import brief, cast


def pipeline(agents, stages=("plan", "build", "check")):
    """Stages in a line, one agent each. The last stage merges."""
    if len(stages) < 2:
        raise ConfigError("needs at least two stages")
    line = cast(agents, **{stage: 1 for stage in stages})
    links = [f"{a}-{b}" for a, b in zip(stages, stages[1:])]
    seated = []
    for i, agent in enumerate(line):
        near = links[max(0, i - 1):i + 1]
        first, last = i == 0, i == len(line) - 1
        text = f"You are the {stages[i]} stage of {' > '.join(stages)}. "
        text += "You go first. " if first else "You sleep until the stage before you opens a task. Fetch the commit it names. "
        text += ("Check the work, push it as your own and merge it." if last else
                 f"Push your part, then open a task in team `{near[-1]}` that names your commit and what to check.")
        seated.append({**brief(agent, text), "team": near[0], "teams": near[1:],
                       "idle_start": not first, **({} if last else {"actions": ["!git.merge", "!verify.submit"]})})
    return {"kit": "team", "agent": seated, "team": [{"name": link, "branch": "main"} for link in links]}
