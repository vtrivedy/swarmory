"""Packaged ways for agents to work together.

A kit is a function from your agents to the tables you would write in swarmory.toml. It runs once, on the launching
machine, before the run exists. The run, its log, replay and fork only see the tables.

Topology is which teams an agent belongs to. The server keeps agents that share no team from reading, messaging,
waking or fetching from each other.
"""
from __future__ import annotations

from typing import Any, Callable

from swarmory.config import ConfigError

ANY = None
Agents = list[dict[str, Any]]
Design = dict[str, Any]


def cast(agents: Agents, /, **roles: int | None) -> Agents:
    """Give each agent a role and a name. `lead=1` seats one agent, `worker=ANY` seats the rest, at least one.

    An agent that sets `role` gets that seat. The others fill the open seats in the order listed.
    """
    if odd := next((a["role"] for a in agents if a.get("role") and a["role"] not in roles), None):
        raise ConfigError(f"no role {odd!r}, expected {', '.join(roles)}. Put instructions in private_prompt")
    seats = {role: [a for a in agents if a.get("role") == role] for role in roles}
    free = [a for a in agents if not a.get("role")]
    spare = len(free) - sum(max(0, n - len(seats[role])) for role, n in roles.items() if n)
    for role, n in roles.items():
        take = max(0, n - len(seats[role]) if n else spare)
        seats[role] += free[:take]
        del free[:take]
    if free or any(len(seats[role]) != n if n else not seats[role] for role, n in roles.items()):
        want = " and ".join(f"{n} {role}" if n else f"at least 1 {role}" for role, n in roles.items())
        raise ConfigError(f"needs {want}, got {len(agents)} agent(s)")
    return [{**a, "role": role, "name": a.get("name") or (role if roles[role] == 1 else f"{role}-{i}")}
            for role, seated in seats.items() for i, a in enumerate(seated, 1)]


def brief(agent: Design, text: str) -> Design:
    """Tell an agent its part in the structure, ahead of any private_prompt you wrote."""
    return {**agent, "private_prompt": "\n\n".join(filter(None, (text, agent.get("private_prompt"))))}


def nest(parts: dict[str, Design]) -> Design:
    """Run several designs as one swarm on one trunk. Names take their part's prefix.

    The first agent of each part also joins team `top` and speaks for its part. The others sleep until it wakes them.
    """
    presets: list[str] = []
    extensions: dict[str, Design] = {}
    agents: Agents = []
    teams: list[Design] = [{"name": "top", "branch": "main"}]
    for part, design in parts.items():
        def named(team: str) -> str:
            return part if team == "default" else f"{part}-{team}"

        own = design.get("team") or [{"name": "default"}]
        if any(t["name"] == "top" for t in own):
            raise ConfigError("a nested design cannot be nested again")
        teams += [{"branch": "main", **t, "name": named(t["name"])} for t in own]
        speaker = f"{part}-{design['agent'][0]['name']}"
        for i, agent in enumerate(design["agent"]):
            agent = {**agent, "name": f"{part}-{agent['name']}", "team": named(agent.get("team", "default")),
                     "teams": [*map(named, agent.get("teams", ())), *(["top"] if i == 0 else [])]}
            agents.append(brief(agent, SPEAKER.format(part=part, first=f"`{agents[0]['name']}` proposes" if agents else "You propose")) if i == 0 else
                          brief({**agent, "idle_start": True}, MATE.format(part=part, speaker=speaker)))
        kits = design.get("kit") or []
        presets += [kit for kit in ([kits] if isinstance(kits, str) else kits) if kit not in presets]
        for entry in design.get("extension", ()):
            if extensions.setdefault(entry["use"], entry) != entry:
                raise ConfigError(f"parts configure {entry['use']!r} differently, and a run has one of each extension")
    return {"kit": presets, "team": teams, "agent": agents, "extension": list(extensions.values())}


SPEAKER = (
    "You speak for squad `{part}` in team `top`. The Task Brief is the whole swarm's goal and your squad does one share of it. "
    "First agree on the split in `top`. {first} it, and the other speakers accept it or correct it once. "
    "Then open your share as tasks in your squad's team. Your squadmates sleep until you do, and mention you when they finish. "
    "When your share is merged into `main`, say so in `top` with the commit. The last squad to land checks the whole goal on `main`."
)
MATE = (
    "You are in squad `{part}`. The Task Brief is the whole swarm's goal and your squad does one share of it, so work only on tasks in your team. "
    "When one is done, mention `{speaker}` with the task ID and the commit. If nothing is ready to claim, end your turn."
)
PEER = (
    "You are one of several equal peers. Check the task board before you start a piece. Claim its task, or open one and claim it. "
    "Check and merge your own work, then close the task."
)
LEAD = (
    "You lead. Split the work into independent pieces and open each one as a task{where}. "
    "Workers sleep until then. They see the goal but not your plan, so say what to do, when it is done and how to check it. "
    "Then end your turn. A worker's mention wakes you. To accept its commit, run `git fetch origin refs/agents/<worker>/head`, check it, "
    "run `git merge FETCH_HEAD`, push to your own ref and call `git.merge`{to}. To send work back, call `task-board.reopen` with a note. "
    "Your workers cannot open tasks or merge. When every task is merged and checked on `main`, end your turn."
)
WORKER = (
    "You are a worker. The Task Brief is the whole team's goal. Do only the task you claim, and end your turn if none is ready. "
    "When it is done, push your commit, close the task, then mention the lead with the task ID, the commit and how you checked it. "
    "End your turn. If the lead reopens the task, claim it again. You cannot open tasks or merge."
)
LEAD_ONLY = ["!task-board.open", "!task-board.reopen", "!git.merge", "!verify.submit"]


def independent(agents: Agents) -> Design:
    """Agents that never meet, each on its own branch. One agent is the solo baseline."""
    solo = cast(agents, solo=ANY)
    if len(solo) == 1:
        return {"agent": solo, "extension": [{"use": "git"}]}
    return {"team": [{"name": f"try-{i}"} for i, _ in enumerate(solo, 1)],
            "agent": [{**a, "team": f"try-{i}"} for i, a in enumerate(solo, 1)], "extension": [{"use": "git"}]}


def p2p(agents: Agents) -> Design:
    """Equal peers in one team. Anyone can open or claim a task, message anyone and merge."""
    return {"kit": "team", "agent": [brief(a, PEER) for a in cast(agents, peer=ANY)]}


def orchestrator(agents: Agents, peers: bool = False) -> Design:
    """One lead assigns and merges. Each worker shares a team with the lead only. `peers` puts everyone in one team."""
    if type(peers) is not bool:
        raise ConfigError(f"peers must be true or false, got {peers!r}")
    lead, *workers = cast(agents, lead=1, worker=ANY)
    workers = [brief({**w, "actions": LEAD_ONLY, "idle_start": True}, WORKER) for w in workers]
    if peers:
        return {"kit": "team", "agent": [brief(lead, LEAD.format(where="", to="")), *workers]}
    pairs = [f"with-{w['name']}" for w in workers]
    lead = {**lead, "team": pairs[0], "teams": pairs[1:]}
    return {"kit": "team", "team": [{"name": pair, "branch": "main"} for pair in pairs],
            "agent": [brief(lead, LEAD.format(where=" in the team you share with the worker you pick", to=" with `to` set to any of your teams")),
                      *({**w, "team": pair} for w, pair in zip(workers, pairs))]}


def swarm_of_swarms(agents: Agents, squads: int = 2, inner: Any = "p2p") -> Design:
    """Squads that each run the `inner` kit. The first agent of each squad also shares a team with the other squads' first."""
    if type(squads) is not int or not 2 <= squads <= len(agents):
        raise ConfigError(f"squads must be a number from 2 to your {len(agents)} agent(s), got {squads!r}")
    options = dict(inner) if isinstance(inner, dict) else {"use": inner}
    kit = options.pop("use", None)
    if kit not in ("p2p", "orchestrator"):
        raise ConfigError(f"unknown inner kit {kit!r}, expected p2p or orchestrator. To join other designs, call nest() in your own kit")
    dealt = sorted(agents, key=lambda a: a.get("role") or "")  # Every squad gets its share of each role you set.
    return nest({f"s{i + 1}": KITS[kit](dealt[i::squads], **options) for i in range(squads)})


KITS: dict[str, Callable[..., Design]] = {
    "independent": independent, "p2p": p2p, "orchestrator": orchestrator, "swarm-of-swarms": swarm_of_swarms,
}
