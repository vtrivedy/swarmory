"""Message Board: O(1)-folded channels, thread_id, @mentions, quiet create/invite, optional DMs, and scrollable history."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from swarmory.core import Act, Event, Refusal, RouteDirective, RunView, TeamScopedExtension, agents_in_team, flag

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_.-]{0,63})")
BROADCAST_MENTIONS = frozenset({"all", "channel", "here"})
MAX_READ_LIMIT = 200


@dataclass
class _ChannelRecord:
    name: str
    about: str
    members: set[str] = field(default_factory=set)
    left: set[str] = field(default_factory=set)
    messages: list[dict[str, Any]] = field(default_factory=list)
    total_messages: int = 0


@dataclass
class _ThreadRecord:
    thread_id: str
    channel: str
    root_seq: int
    participants: set[str] = field(default_factory=set)
    messages: list[dict[str, Any]] = field(default_factory=list)
    count: int = 0


class _TeamChannels:
    def __init__(self) -> None:
        self.channels: dict[str, _ChannelRecord] = {
            "general": _ChannelRecord("general", "Team general channel (non-waking unless @mentioned or operator).")
        }
        self.threads: dict[str, _ThreadRecord] = {}
        self.dms: list[dict[str, Any]] = []
        self.speakers: set[str] = set()
        self.broadcasts = 0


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


def _paginate_messages(
    messages: list[dict[str, Any]],
    before: int | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool, int | None]:
    pool = [m for m in messages if int(m["seq"]) < before] if before is not None else messages
    page = pool[-limit:] if limit > 0 else []
    has_more = len(pool) > len(page)
    next_before = int(page[0]["seq"]) if (has_more and page) else None
    return page, has_more, next_before


class MessageBoard(TeamScopedExtension[_TeamChannels]):
    """Slack-style channels with thread_id, @mentions, quiet create/invite, optional DMs, and scrollable history."""

    name = "message-board"
    replay_fields = ("history_limit", "allow_dms", "general_wakes_all", "channels", "topology", "hub", "wake_on_message")
    needs: tuple[str, ...] = ()
    read_tool = False

    @classmethod
    def validate_options(cls, opts: dict[str, Any]) -> dict[str, Any]:
        out = dict(opts)
        topo = str(out.get("topology") or "mesh").strip().lower()
        if topo not in ("mesh", "star", "none"):
            raise ValueError(f"topology: expected 'mesh', 'star', or 'none', got {topo!r}")
        if topo == "star" and not (isinstance(out.get("hub"), str) and out["hub"].strip()):
            raise ValueError("hub: required non-empty agent name when topology='star'")
        return out

    def __init__(
        self,
        max_bytes: int = 4096,
        history_limit: int = 50,
        general_wakes_all: bool = False,
        allow_dms: bool = False,
        channels: bool = True,
        topology: str = "mesh",
        hub: str | None = None,
        wake_on_message: bool = True,
    ) -> None:
        topo = str(topology or "mesh").strip().lower()
        if topo not in ("mesh", "star", "none"):
            raise ValueError(f"invalid topology {topology!r}")
        if topo == "star" and not (hub and str(hub).strip()):
            raise ValueError("hub is required when topology='star'")
        self.max_bytes = int(max_bytes)
        self.history_limit = max(1, int(history_limit))
        self.general_wakes_all = bool(general_wakes_all)
        self.allow_dms = bool(allow_dms)
        self.channels = bool(channels)
        self.topology = topo
        self.hub = str(hub).strip() if hub else None
        self.wake_on_message = bool(wake_on_message)
        super().__init__(_TeamChannels)
        send_schema: dict[str, Any] = {
            "channel": ("opt", ("str", 40)),
            "text": ("str", self.max_bytes),
            "thread_id": ("opt", ("str", 64)),
        }
        if self.topology == "none":
            self.actions = {}
        elif self.channels:
            self.actions = {
                "message-board.create": {
                    "name": ("str", 40),
                    "about": ("opt", ("str", 200)),
                    "members": ("opt", ("list", ("str", 64), 32)),
                },
                "message-board.invite": {
                    "channel": ("str", 40),
                    "members": ("list", ("str", 64), 32),
                },
                "message-board.join": {"channel": ("str", 40)},
                "message-board.leave": {"channel": ("str", 40)},
                "message-board.send": send_schema,
            }
        else:
            self.actions = {"message-board.send": send_schema}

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
        if not ev.kind.startswith("a.message-board."):
            return
        team = ev.team or "default"
        st, body, by = self._team(team), ev.body, ev.by
        if ev.kind == "a.message-board.create":
            cname = body["name"]
            initial = {by, *(str(m) for m in (body.get("members") or ()) if str(m))}
            if cname not in st.channels:
                st.channels[cname] = _ChannelRecord(cname, body.get("about") or "", initial)
            else:
                st.channels[cname].members.update(initial)
                st.channels[cname].left.difference_update(initial)
        elif ev.kind == "a.message-board.invite" and (rec := st.channels.get(body["channel"])):
            added = {str(m) for m in (body.get("members") or ()) if str(m)}
            rec.members.update(added)
            rec.left.difference_update(added)
        elif ev.kind == "a.message-board.join" and (rec := st.channels.get(body["channel"])):
            rec.members.add(by)
            rec.left.discard(by)
        elif ev.kind == "a.message-board.leave" and (rec := st.channels.get(body["channel"])):
            rec.members.discard(by)
            rec.left.add(by)
        elif ev.kind == "a.message-board.send":
            cname, text, tid = body.get("channel") or "general", body.get("text", ""), body.get("thread_id")
            st.speakers.add(by)
            if cname == "general" and ev.to in (None, "all"):
                st.broadcasts += 1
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
                    tr = st.threads.setdefault(tid, _ThreadRecord(tid, cname, ev.seq))
                    tr.participants.add(by)
                    tr.messages.append(msg)
                    tr.count += 1

    def check_action(self, act: Act, view: RunView) -> Refusal | None:
        if not act.kind.startswith("a.message-board."):
            return None
        if self.topology == "none":
            return Refusal("messaging_disabled", "messaging is disabled (topology=none)", 403)
        team = act.team or "default"
        st, body = self._team(team), act.body
        team_set = set(agents_in_team(view, team))
        if act.kind == "a.message-board.create":
            cname = body["name"]
            if not CHANNEL_RE.match(cname):
                return Refusal("bad_schema", f"invalid channel name {cname!r}")
            if cname in st.channels:
                return Refusal("already_exists", f"channel #{cname} already exists", 409)
            for member in body.get("members") or ():
                if member not in team_set:
                    return Refusal("not_found", f"unknown member {member!r} in team", 404)
            return None
        if act.kind == "a.message-board.invite":
            cname = body["channel"]
            if cname not in st.channels:
                return Refusal("not_found", f"unknown channel #{cname}", 404)
            if not self._is_member(st, cname, act.by):
                return Refusal("not_member", f"join #{cname} before inviting teammates", 403)
            members = body.get("members") or []
            if not members:
                return Refusal("bad_schema", "provide at least one teammate in members")
            for member in members:
                if member not in team_set:
                    return Refusal("not_found", f"unknown member {member!r} in team", 404)
            return None
        if act.kind == "a.message-board.send":
            cname = body.get("channel") or "general"
            if self.topology == "star" and act.by != self.hub:
                if self.hub not in team_set:
                    return Refusal("topology_restricted", f"star topology: hub {self.hub!r} is not in team {team!r}", 403)
                if act.to is not None and act.to not in ("all", team, self.hub):
                    return Refusal("topology_restricted", f"star topology: direct messages from workers must target @{self.hub}", 403)
                if act.to is None and cname != "general":
                    return Refusal("topology_restricted", f"star topology: workers may only message @{self.hub}", 403)
            if act.to is not None and act.to not in ("all", team):
                star_to_hub = (self.topology == "star" and act.to == self.hub)
                if not self.allow_dms and not star_to_hub:
                    return Refusal("dms_disabled", "private DMs are disabled; post in a channel with @<teammate> instead", 403)
                if act.to not in team_set:
                    return Refusal("not_found", f"unknown recipient {act.to!r} in team", 404)
                return None
            if not self.channels and cname != "general":
                return Refusal("channels_disabled", "custom channels are disabled; send to #general or DM via `to`", 403)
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
        if not ev.kind.startswith("a.message-board."):
            return None
        team = ev.team or "default"
        team_agents = agents_in_team(view, ev.team)
        agents_set = set(team_agents)

        if ev.kind == "a.message-board.create":
            topics = (f"team:{ev.team}",) if ev.team else ("all",)
            return RouteDirective(topics=topics, wake_topics=(), wake_agents=(), suppress_wake=True)
        if ev.kind == "a.message-board.invite":
            targets = {a for a in (ev.body.get("members") or ()) if a in agents_set}
            if ev.by in agents_set:
                targets.add(ev.by)
            topics = tuple(f"agent:{a}" for a in sorted(targets))
            return RouteDirective(topics=topics, wake_topics=(), wake_agents=(), suppress_wake=True)
        if ev.kind in ("a.message-board.join", "a.message-board.leave"):
            return RouteDirective(wake_topics=(), wake_agents=(), suppress_wake=True)
        if ev.kind != "a.message-board.send":
            return None

        st = self._team(team)
        cname, tid = ev.body.get("channel") or "general", ev.body.get("thread_id")
        broadcast, raw_mentions = parse_mentions(ev.body.get("text", ""))
        mentioned = [m for m in raw_mentions if m in agents_set and m != ev.by]

        if self.topology == "star" and ev.by != self.hub:
            if self.hub not in agents_set:
                return RouteDirective(topics=(), wake_topics=(), wake_agents=(), suppress_wake=True)
            wake_agents = (self.hub,) if (self.wake_on_message and self.hub != ev.by) else ()
            return RouteDirective(
                topics=tuple(dict.fromkeys((f"agent:{ev.by}", f"agent:{self.hub}"))),
                wake_topics=(),
                wake_agents=wake_agents,
                suppress_wake=(not wake_agents),
            )

        if ev.to is not None and ev.to in agents_set:
            wake_agents = (ev.to,) if (self.wake_on_message and ev.to != ev.by) else ()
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
        wake_agents = tuple(sorted(wake_set)) if self.wake_on_message else ()
        return RouteDirective(topics=topics, wake_topics=(), wake_agents=wake_agents, suppress_wake=(not wake_agents))

    def guide_md(self, agent: dict[str, Any], view: RunView) -> str:
        if not view.can_act(agent["name"], "message-board.send") or self.topology == "none":
            return ""
        lines = [
            "## Messaging", "",
            "- Teammates cannot see your assistant replies; use `send_message` and `read_messages`.",
        ]
        if self.topology == "star" and agent["name"] != self.hub:
            lines.append(f"- Star topology: send messages to `@{self.hub}` (or `to=\"{self.hub}\"`).")
        elif not self.wake_on_message:
            lines.append("- Pull delivery: messages do not auto-wake peers; call `read_messages()` to check updates.")
        else:
            lines.append("- Mention `@name` to wake a peer. End your turn when waiting for a reply; incoming messages wake you.")
            lines.append('- DM a peer with `send_message(text=..., to="<name>")` (or top-level `to`).' if self.allow_dms else "- DMs are disabled.")
        return "\n".join(lines)

    def format_overview(self, state: dict[str, Any], view: RunView) -> str | None:
        channels = state.get("channels") or {}
        if not channels:
            return None
        parts = [f"#{k}({v.get('total_messages', 0)})" for k, v in sorted(channels.items())]
        return f"message-board: {', '.join(parts)}"

    def activity(self) -> dict[str, Any]:
        states = self._teams.values()
        return {
            "messages": sum(len(st.dms) + sum(c.total_messages for c in st.channels.values()) for st in states),
            "broadcasts": sum(st.broadcasts for st in states),
            "active_speakers": {agent for st in states for agent in st.speakers},
        }

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_team, teams = self._snapshot_teams(params, view)
        compact = flag(params, "compact")
        max_lim = max(self.history_limit, MAX_READ_LIMIT)
        raw_lim = params.get("limit")
        limit = min(max_lim, max(1, int(raw_lim) if raw_lim is not None and str(raw_lim).strip() else (10 if compact else self.history_limit)))
        raw_before = params.get("before")
        before = int(s_before) if raw_before is not None and (s_before := str(raw_before).strip()) else None
        if target_team is not None:
            return self._snapshot_team(target_team, view, compact, params.get("channel"), params.get("thread_id"), limit, before)
        return {"teams": {t: self._snapshot_team(t, view, compact, params.get("channel"), params.get("thread_id"), limit, before) for t in teams}}

    def _snapshot_team(
        self,
        team: str,
        view: RunView,
        compact: bool,
        ch_flt: str | None,
        th_flt: str | None,
        limit: int,
        before: int | None,
    ) -> dict[str, Any]:
        st, team_agents = self._team(team), agents_in_team(view, team)
        viewer = view.viewer_agent
        star_filter = self.topology == "star" and viewer is not None and viewer != self.hub

        def _visible(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
            if not star_filter:
                return msgs
            return [m for m in msgs if m.get("by") in (viewer, self.hub)]

        if th_flt:
            tr = st.threads.get(th_flt)
            if tr is None:
                return {"team": team, "thread_id": th_flt, "found": False, "messages": [], "has_more": False, "next_before": None}
            vis_th = _visible(tr.messages)
            if star_filter and not vis_th:
                return {"team": team, "thread_id": th_flt, "found": False, "messages": [], "has_more": False, "next_before": None}
            page, has_more, next_before = _paginate_messages(vis_th, before, limit)
            parts = sorted({m["by"] for m in vis_th}) if star_filter else sorted(tr.participants)
            return {
                "team": team, "thread_id": tr.thread_id, "channel": tr.channel, "found": True,
                "participants": parts, "count": len(vis_th) if star_filter else tr.count,
                "messages": page, "has_more": has_more, "next_before": next_before,
            }
        if ch_flt:
            rec = st.channels.get(ch_flt)
            if rec is None:
                return {"team": team, "channel": ch_flt, "found": False, "messages": [], "has_more": False, "next_before": None}
            vis_ch = _visible(rec.messages)
            page, has_more, next_before = _paginate_messages(vis_ch, before, limit)
            return {
                "team": team, "channel": rec.name, "about": rec.about, "found": True,
                "members": sorted(self._members_of(st, rec.name, team_agents)),
                "total_messages": len(vis_ch) if star_filter else rec.total_messages,
                "messages": page, "has_more": has_more, "next_before": next_before,
            }

        summary: dict[str, Any] = {}
        for cname, rec in sorted(st.channels.items()):
            members = sorted(self._members_of(st, cname, team_agents))
            vis = _visible(rec.messages)
            entry: dict[str, Any] = {
                "name": rec.name, "about": rec.about, "member_count": len(members),
                "total_messages": len(vis) if star_filter else rec.total_messages,
            }
            if compact:
                entry["recent"] = [{"seq": m["seq"], "by": m["by"], "text": m["text"][:160], "thread_id": m["thread_id"]} for m in vis[-min(limit, 5):]]
            else:
                entry["members"], entry["recent"] = members, vis[-limit:]
            summary[cname] = entry
        vis_threads: dict[str, dict[str, Any]] = {}
        for tid, tr in sorted(st.threads.items()):
            vis_th = _visible(tr.messages)
            if star_filter and not vis_th:
                continue
            vis_threads[tid] = {
                "channel": tr.channel, "root_seq": tr.root_seq,
                "participants": sorted({m["by"] for m in vis_th}) if star_filter else sorted(tr.participants),
                "count": len(vis_th) if star_filter else tr.count,
            }
        out: dict[str, Any] = {"team": team, "channels": summary, "thread_count": len(vis_threads), "allow_dms": self.allow_dms, "topology": self.topology}
        if not compact:
            out["threads"] = vis_threads
        return out
