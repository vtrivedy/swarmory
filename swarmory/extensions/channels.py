"""Channels extension: O(1)-folded channels, thread_id, @mentions, non-waking #general, bounded late-join history."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import re
from typing import Any

from swarmory.core.auth import Refusal
from swarmory.core.extensions import Act, BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.view import group_seats, scope_group

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_.-]{0,63})")
BROADCAST_MENTIONS = frozenset({"all", "channel", "here"})
OPERATOR_SENDERS = frozenset({"operator", "sys"})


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


class _GroupChannels:
    def __init__(self, history_limit: int) -> None:
        self.history_limit = history_limit
        self.channels: dict[str, _ChannelRecord] = {
            "general": _ChannelRecord("general", "Team general channel (non-waking unless @mentioned or operator).", messages=deque(maxlen=history_limit))
        }
        self.threads: dict[str, _ThreadRecord] = {}
        self.dms: deque[dict[str, Any]] = deque(maxlen=history_limit)
        self.woke_by_seq: dict[int, int] = {}
        self._woke_order: deque[int] = deque()

    def record_woke(self, seq: int, count: int) -> None:
        self.woke_by_seq[seq] = count
        self._woke_order.append(seq)
        while len(self._woke_order) > max(256, self.history_limit * 4):
            self.woke_by_seq.pop(self._woke_order.popleft(), None)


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


class ChannelsExtension(BaseExtension):
    """Slack-style channels with thread_id, @mentions, non-waking #general, woke_count, and bounded late-join history."""

    name = "channels"
    needs: tuple[str, ...] = ()
    group_scoped = True
    seat_routing = True

    def __init__(self, max_bytes: int = 4096, history_limit: int = 50, general_wakes_all: bool = False) -> None:
        self.max_bytes = int(max_bytes)
        self.history_limit = max(1, int(history_limit))
        self.general_wakes_all = bool(general_wakes_all)
        self._groups: dict[str, _GroupChannels] = {}
        self.actions = {
            "channels.create": {"name": ("str", 40), "about": ("opt", ("str", 200))},
            "channels.join": {"channel": ("str", 40)},
            "channels.leave": {"channel": ("str", 40)},
            "channels.send": {"channel": ("opt", ("str", 40)), "text": ("str", self.max_bytes), "thread_id": ("opt", ("str", 64))},
        }

    def _grp(self, group: str | None) -> _GroupChannels:
        key = group or "_global"
        if key not in self._groups:
            self._groups[key] = _GroupChannels(self.history_limit)
        return self._groups[key]

    def state_for(self, group: str | None) -> _GroupChannels:
        return self._grp(group)

    def woke_count_for(self, seq: int, group: str | None = None) -> int:
        states = [self._grp(group)] if group is not None else list(self._groups.values())
        for st in states:
            if seq in st.woke_by_seq:
                return st.woke_by_seq[seq]
        return 0

    def _members_of(self, st: _GroupChannels, channel: str, seats_in_grp: tuple[str, ...]) -> set[str]:
        rec = st.channels.get(channel)
        if rec is None:
            return set()
        return {s for s in seats_in_grp if s not in rec.left} if channel == "general" else {s for s in rec.members if s in seats_in_grp}

    def _is_member(self, st: _GroupChannels, channel: str, seat: str) -> bool:
        rec = st.channels.get(channel)
        if rec is None:
            return False
        return True if seat in OPERATOR_SENDERS else (seat not in rec.left if channel == "general" else seat in rec.members)

    def on_event(self, ev: Event) -> None:
        if not ev.kind.startswith("a.channels."):
            return
        st, body, by = self._grp(ev.group), ev.body, ev.by
        if ev.kind == "a.channels.create":
            cname = body["name"]
            if cname not in st.channels:
                st.channels[cname] = _ChannelRecord(cname, body.get("about") or "", {by} if by not in OPERATOR_SENDERS else set(), messages=deque(maxlen=self.history_limit))
            elif by not in OPERATOR_SENDERS:
                st.channels[cname].members.add(by)
                st.channels[cname].left.discard(by)
        elif ev.kind == "a.channels.join" and (rec := st.channels.get(body["channel"])) and by not in OPERATOR_SENDERS:
            rec.members.add(by)
            rec.left.discard(by)
        elif ev.kind == "a.channels.leave" and (rec := st.channels.get(body["channel"])):
            rec.members.discard(by)
            rec.left.add(by)
        elif ev.kind == "a.channels.send":
            cname, text, tid = body.get("channel") or "general", body.get("text", ""), body.get("thread_id")
            broadcast, mentions = parse_mentions(text)
            msg = {"seq": ev.seq, "ts": ev.ts, "tick": ev.tick, "by": by, "to": ev.to, "channel": cname, "text": text, "thread_id": tid, "mentions": list(mentions), "broadcast": broadcast, "woke_count": 0}
            if ev.to and ev.to not in ("all", ev.group):
                st.dms.append(msg)
            elif rec := st.channels.get(cname):
                rec.messages.append(msg)
                rec.total_messages += 1
                if tid:
                    tr = st.threads.setdefault(tid, _ThreadRecord(tid, cname, ev.seq, messages=deque(maxlen=self.history_limit)))
                    tr.participants.add(by)
                    tr.messages.append(msg)
                    tr.count += 1

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        if not act.kind.startswith("a.channels."):
            return None
        st, body = self._grp(act.group), act.body
        if act.kind == "a.channels.create":
            cname = body["name"]
            if not CHANNEL_RE.match(cname):
                return Refusal("bad_schema", f"invalid channel name {cname!r}")
            return Refusal("already_exists", f"channel #{cname} already exists", 409) if cname in st.channels else None
        if act.kind == "a.channels.send":
            cname = body.get("channel") or "general"
            if act.to is not None and act.to not in ("all", act.group):
                if act.to not in set(group_seats(view, act.group)):
                    return Refusal("not_found", f"unknown recipient {act.to!r} in group", 404)
                return None
            if cname not in st.channels:
                return Refusal("not_found", f"unknown channel #{cname}", 404)
            if not self._is_member(st, cname, act.by):
                return Refusal("not_member", f"join #{cname} before sending", 403)
            tid = body.get("thread_id")
            if tid and tid in st.threads and st.threads[tid].channel != cname:
                return Refusal("bad_schema", f"thread {tid!r} belongs to #{st.threads[tid].channel}, not #{cname}")
            return None
        cname = body["channel"]
        if cname not in st.channels:
            return Refusal("not_found", f"unknown channel #{cname}", 404)
        return None

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind != "a.channels.send":
            return None
        st = self._grp(ev.group)
        seats_in_grp = group_seats(view, ev.group)
        seats_set = set(seats_in_grp)
        cname, tid = ev.body.get("channel") or "general", ev.body.get("thread_id")
        broadcast, raw_mentions = parse_mentions(ev.body.get("text", ""))
        mentioned = [m for m in raw_mentions if m in seats_set and m != ev.by]

        if ev.to is not None and ev.to in seats_set:
            wake_seats = (ev.to,) if ev.to != ev.by else ()
            self._attach_woke(st, ev.seq, cname, tid, len(wake_seats), is_dm=True)
            return RouteDirective(topics=tuple(dict.fromkeys((f"seat:{ev.by}", f"seat:{ev.to}"))), wake_topics=(), wake_seats=wake_seats, suppress_wake=(not wake_seats))

        members = self._members_of(st, cname, seats_in_grp)
        recipients = set(members) | set(mentioned) | ({ev.by} if ev.by in seats_set else set())
        topics = ((f"group:{ev.group}",) if ev.group else ("all",)) if (cname == "general" and not st.channels["general"].left) else tuple(f"seat:{s}" for s in sorted(recipients))

        wake_set = set(mentioned)
        if tid and tid in st.threads:
            wake_set.update(p for p in st.threads[tid].participants if p in seats_set and p != ev.by)
        if cname != "general" or self.general_wakes_all or ev.by in OPERATOR_SENDERS or broadcast:
            wake_set.update(s for s in members if s != ev.by)
        wake_seats = tuple(sorted(wake_set))
        self._attach_woke(st, ev.seq, cname, tid, len(wake_seats), is_dm=False)
        return RouteDirective(topics=topics, wake_topics=(), wake_seats=wake_seats, suppress_wake=(not wake_seats))

    def _attach_woke(self, st: _GroupChannels, seq: int, cname: str, tid: str | None, count: int, *, is_dm: bool) -> None:
        st.record_woke(seq, count)
        msgs = st.dms if is_dm else (st.channels[cname].messages if cname in st.channels else None)
        if msgs and msgs[-1]["seq"] == seq:
            msgs[-1]["woke_count"] = count
        if not is_dm and tid and tid in st.threads and st.threads[tid].messages and st.threads[tid].messages[-1]["seq"] == seq:
            st.threads[tid].messages[-1]["woke_count"] = count

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group, compact = scope_group(view, params.get("group")), bool(params.get("compact"))
        limit = min(self.history_limit, max(1, int(params.get("limit") or (10 if compact else self.history_limit))))
        if target_group is None:
            groups = sorted(g for g in (set(self._groups) | set(view.groups)) if g != "_global")
            if len(groups) == 1:
                target_group = groups[0]
        if target_group is not None:
            return self._snapshot_group(target_group, view, compact, params.get("channel"), params.get("thread_id"), limit)
        return {"groups": {g: self._snapshot_group(g, view, compact, params.get("channel"), params.get("thread_id"), limit) for g in sorted(set(self._groups) | set(view.groups)) if g != "_global"}}

    def _snapshot_group(self, grp: str, view: RunView, compact: bool, ch_flt: str | None, th_flt: str | None, limit: int) -> dict[str, Any]:
        st, seats_in_grp = self._grp(grp), group_seats(view, grp)
        if th_flt:
            tr = st.threads.get(th_flt)
            if tr is None:
                return {"group": grp, "thread_id": th_flt, "found": False, "messages": []}
            return {"group": grp, "thread_id": tr.thread_id, "channel": tr.channel, "found": True, "participants": sorted(tr.participants), "count": tr.count, "messages": list(tr.messages)[-limit:]}
        if ch_flt:
            rec = st.channels.get(ch_flt)
            if rec is None:
                return {"group": grp, "channel": ch_flt, "found": False, "messages": []}
            return {"group": grp, "channel": rec.name, "about": rec.about, "found": True, "members": sorted(self._members_of(st, rec.name, seats_in_grp)), "total_messages": rec.total_messages, "messages": list(rec.messages)[-limit:]}

        summary: dict[str, Any] = {}
        for cname, rec in sorted(st.channels.items()):
            members = sorted(self._members_of(st, cname, seats_in_grp))
            entry: dict[str, Any] = {"name": rec.name, "about": rec.about, "member_count": len(members), "total_messages": rec.total_messages}
            if compact:
                entry["recent"] = [{"seq": m["seq"], "by": m["by"], "text": m["text"][:160], "thread_id": m["thread_id"]} for m in list(rec.messages)[-min(limit, 5):]]
            else:
                entry["members"], entry["recent"] = members, list(rec.messages)[-limit:]
            summary[cname] = entry
        out: dict[str, Any] = {"group": grp, "channels": summary, "thread_count": len(st.threads)}
        if not compact:
            out["threads"] = {tid: {"channel": tr.channel, "root_seq": tr.root_seq, "participants": sorted(tr.participants), "count": tr.count} for tid, tr in sorted(st.threads.items())}
        return out
