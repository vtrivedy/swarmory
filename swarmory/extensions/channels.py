"""Channels extension: O(1)-folded channels, thread_id, @mentions, non-waking #general, bounded late-join history."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, Event, RouteDirective, RunView
from swarmory.extensions.view import TeamScopedExtension, agents_in_team

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_.-]{0,63})")
BROADCAST_MENTIONS = frozenset({"all", "channel", "here"})


@dataclass
class _ChannelRecord:
    name: str
    about: str
    members: set[str] = field(default_factory=set)
    left: set[str] = field(default_factory=set)
    messages: deque[dict[str, Any]] = field(default_factory=deque)
    total_messages: int = 0


@dataclass
class _ThreadRecord:
    thread_id: str
    channel: str
    root_seq: int
    participants: set[str] = field(default_factory=set)
    messages: deque[dict[str, Any]] = field(default_factory=deque)
    count: int = 0


class _TeamChannels:
    def __init__(self, history_limit: int) -> None:
        self.history_limit = history_limit
        self.channels: dict[str, _ChannelRecord] = {
            "general": _ChannelRecord(
                "general",
                "Team general channel (non-waking unless @mentioned or operator).",
                messages=deque(maxlen=history_limit),
            )
        }
        self.threads: dict[str, _ThreadRecord] = {}
        self.dms: deque[dict[str, Any]] = deque(maxlen=history_limit)


def parse_mentions(text: str) -> tuple[bool, tuple[str, ...]]:
    broadcast, targets, seen = False, [], set()
    for match in MENTION_RE.finditer(text or ""):
        token = match.group(1)
        if token.lower() in BROADCAST_MENTIONS:
            broadcast = True
        elif token not in seen:
            seen.add(token)
            targets.append(token)
    return broadcast, tuple(targets)


class ChannelsExtension(TeamScopedExtension[_TeamChannels]):
    """Slack-style channels with thread_id, @mentions, non-waking #general, and bounded late-join history."""

    name = "channels"
    needs: tuple[str, ...] = ()

    def __init__(self, max_bytes: int = 4096, history_limit: int = 50, general_wakes_all: bool = False) -> None:
        self.max_bytes = int(max_bytes)
        self.history_limit = max(1, int(history_limit))
        self.general_wakes_all = bool(general_wakes_all)
        super().__init__(lambda: _TeamChannels(self.history_limit))
        self.actions = {
            "channels.create": {"name": ("str", 40), "about": ("opt", ("str", 200))},
            "channels.join": {"channel": ("str", 40)},
            "channels.leave": {"channel": ("str", 40)},
            "channels.send": {"channel": ("opt", ("str", 40)), "text": ("str", self.max_bytes), "thread_id": ("opt", ("str", 64))},
        }

    def _members_of(self, st: _TeamChannels, channel: str, team_agents: tuple[str, ...]) -> set[str]:
        rec = st.channels.get(channel)
        if rec is None:
            return set()
        return {a for a in team_agents if a not in rec.left} if channel == "general" else {a for a in rec.members if a in team_agents}

    def _is_member(self, st: _TeamChannels, channel: str, agent: str) -> bool:
        rec = st.channels.get(channel)
        if rec is None:
            return False
        return agent not in rec.left if channel == "general" else agent in rec.members

    def apply_event(self, ev: Event) -> None:
        if not ev.kind.startswith("a.channels."):
            return
        team = ev.team or "default"
        st, body, by = self._team(team), ev.body, ev.by
        if ev.kind == "a.channels.create":
            cname = body["name"]
            if cname not in st.channels:
                st.channels[cname] = _ChannelRecord(cname, body.get("about") or "", {by}, messages=deque(maxlen=self.history_limit))
            else:
                st.channels[cname].members.add(by)
                st.channels[cname].left.discard(by)
        elif ev.kind == "a.channels.join" and (rec := st.channels.get(body["channel"])):
            rec.members.add(by)
            rec.left.discard(by)
        elif ev.kind == "a.channels.leave" and (rec := st.channels.get(body["channel"])):
            rec.members.discard(by)
            rec.left.add(by)
        elif ev.kind == "a.channels.send":
            cname, text, tid = body.get("channel") or "general", body.get("text", ""), body.get("thread_id")
            broadcast, mentions = parse_mentions(text)
            msg = {
                "seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "to": ev.to,
                "channel": cname, "text": text, "thread_id": tid,
                "mentions": list(mentions), "broadcast": broadcast,
            }
            if ev.to and ev.to not in ("all", team):
                st.dms.append(msg)
            elif rec := st.channels.get(cname):
                rec.messages.append(msg)
                rec.total_messages += 1
                if tid:
                    tr = st.threads.setdefault(tid, _ThreadRecord(tid, cname, ev.seq, messages=deque(maxlen=self.history_limit)))
                    tr.participants.add(by)
                    tr.messages.append(msg)
                    tr.count += 1

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if not act.kind.startswith("a.channels."):
            return None
        team = act.team or "default"
        st, body = self._team(team), act.body
        if act.kind == "a.channels.create":
            cname = body["name"]
            if not CHANNEL_RE.match(cname):
                return Refusal("bad_schema", f"invalid channel name {cname!r}")
            return Refusal("already_exists", f"channel #{cname} already exists", 409) if cname in st.channels else None
        if act.kind == "a.channels.send":
            cname = body.get("channel") or "general"
            if act.to is not None and act.to not in ("all", team):
                if act.to not in set(agents_in_team(view, team)):
                    return Refusal("not_found", f"unknown recipient {act.to!r} in team", 404)
                return None
            if cname not in st.channels:
                return Refusal("not_found", f"unknown channel #{cname}", 404)
            if not self._is_member(st, cname, act.by):
                return Refusal("not_member", f"join #{cname} before sending", 403)
            tid = body.get("thread_id")
            if tid and tid in st.threads and st.threads[tid].channel != cname:
                return Refusal("bad_schema", f"thread {tid!r} belongs to #{st.threads[tid].channel}, not #{cname}")
            return None
        if body["channel"] not in st.channels:
            return Refusal("not_found", f"unknown channel #{body['channel']}", 404)
        return None

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in ("a.channels.create", "a.channels.join", "a.channels.leave"):
            return RouteDirective(wake_topics=(), suppress_wake=True)
        if ev.kind != "a.channels.send":
            return None
        team = ev.team or "default"
        st = self._team(team)
        team_agents = agents_in_team(view, ev.team)
        agents_set = set(team_agents)
        cname, tid = ev.body.get("channel") or "general", ev.body.get("thread_id")
        broadcast, raw_mentions = parse_mentions(ev.body.get("text", ""))
        mentioned = [m for m in raw_mentions if m in agents_set and m != ev.by]

        if ev.to is not None and ev.to in agents_set:
            wake_agents = (ev.to,) if ev.to != ev.by else ()
            return RouteDirective(
                topics=tuple(dict.fromkeys((f"agent:{ev.by}", f"agent:{ev.to}"))),
                wake_topics=(),
                wake_agents=wake_agents,
                suppress_wake=(not wake_agents),
            )

        members = self._members_of(st, cname, team_agents)
        recipients = set(members) | set(mentioned) | ({ev.by} if ev.by in agents_set else set())
        topics = ((f"team:{ev.team}",) if ev.team else ("all",)) if (cname == "general" and not st.channels["general"].left) else tuple(f"agent:{a}" for a in sorted(recipients))

        wake_set = set(mentioned)
        if tid and tid in st.threads:
            wake_set.update(p for p in st.threads[tid].participants if p in agents_set and p != ev.by)
        if cname != "general" or self.general_wakes_all or broadcast:
            wake_set.update(a for a in members if a != ev.by)
        wake_agents = tuple(sorted(wake_set))
        return RouteDirective(topics=topics, wake_topics=(), wake_agents=wake_agents, suppress_wake=(not wake_agents))

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        allowed = set(agent["actions"]) if agent.get("actions") is not None else None
        has = lambda v: allowed is None or v in allowed
        lines = ["## Communication", "", "- Inspect channels and recent messages: `swarmory read channels`."]
        if has("channels.send"):
            lines += [
                "- **`#general` is quiet.** Posting in `#general` does not wake sleeping teammates unless you include `@<teammate>` or `@all`.",
                '  - Post an update: `swarmory act channels.send --channel general --text "Parser tests pass."`',
                '  - Wake a teammate: `swarmory act channels.send --channel general --text "@ada ready for review?"`',
                '- **Private 1-to-1 DMs** (wakes recipient): `swarmory act channels.send --to <teammate> --text "Can you take the CLI tests?"`',
                "- **Focused threads.** Add `--thread-id <id>` to group replies and wake thread participants.",
            ]
        topic_lines = [
            ln for v, ln in (
                ("channels.create", '  - Create: `swarmory act channels.create --name backend --about "API and storage work"`'),
                ("channels.join", "  - Join: `swarmory act channels.join --channel backend`"),
                ("channels.leave", "  - Leave: `swarmory act channels.leave --channel backend`"),
            ) if has(v)
        ]
        if topic_lines:
            lines += ["- **Topic channels** (create one for each focused workstream; posting to a topic channel wakes its members without pinging `#general`):", *topic_lines]
        return "\n".join(lines)

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        channels = state.get("channels") or {}
        if not channels:
            return None
        parts = [f"#{k}({v.get('total_messages', 0)})" for k, v in sorted(channels.items())]
        return f"channels: {', '.join(parts)}"

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = bool(params.get("compact"))
        limit = min(self.history_limit, max(1, int(params.get("limit") or (10 if compact else self.history_limit))))
        if target_team is not None:
            return self._snapshot_team(target_team, view, compact, params.get("channel"), params.get("thread_id"), limit)
        return {"teams": {t: self._snapshot_team(t, view, compact, params.get("channel"), params.get("thread_id"), limit) for t in teams}}

    def _snapshot_team(self, team: str, view: RunView, compact: bool, ch_flt: str | None, th_flt: str | None, limit: int) -> dict[str, Any]:
        st, team_agents = self._team(team), agents_in_team(view, team)
        if th_flt:
            tr = st.threads.get(th_flt)
            if tr is None:
                return {"team": team, "thread_id": th_flt, "found": False, "messages": []}
            return {"team": team, "thread_id": tr.thread_id, "channel": tr.channel, "found": True, "participants": sorted(tr.participants), "count": tr.count, "messages": list(tr.messages)[-limit:]}
        if ch_flt:
            rec = st.channels.get(ch_flt)
            if rec is None:
                return {"team": team, "channel": ch_flt, "found": False, "messages": []}
            return {"team": team, "channel": rec.name, "about": rec.about, "found": True, "members": sorted(self._members_of(st, rec.name, team_agents)), "total_messages": rec.total_messages, "messages": list(rec.messages)[-limit:]}

        summary: dict[str, Any] = {}
        for cname, rec in sorted(st.channels.items()):
            members = sorted(self._members_of(st, cname, team_agents))
            entry: dict[str, Any] = {"name": rec.name, "about": rec.about, "member_count": len(members), "total_messages": rec.total_messages}
            if compact:
                entry["recent"] = [{"seq": m["seq"], "by": m["by"], "text": m["text"][:160], "thread_id": m["thread_id"]} for m in list(rec.messages)[-min(limit, 5):]]
            else:
                entry["members"], entry["recent"] = members, list(rec.messages)[-limit:]
            summary[cname] = entry
        out: dict[str, Any] = {"team": team, "channels": summary, "thread_count": len(st.threads)}
        if not compact:
            out["threads"] = {tid: {"channel": tr.channel, "root_seq": tr.root_seq, "participants": sorted(tr.participants), "count": tr.count} for tid, tr in sorted(st.threads.items())}
        return out
