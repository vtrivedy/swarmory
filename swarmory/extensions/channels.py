"""Channels extension: O(1)-folded channels, first-class thread_id, @mentions, non-waking #general, bounded late-join history."""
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
            "general": _ChannelRecord(
                name="general",
                about="Team general channel (non-waking unless @mentioned or operator).",
                messages=deque(maxlen=history_limit),
            )
        }
        self.threads: dict[str, _ThreadRecord] = {}
        self.dms: deque[dict[str, Any]] = deque(maxlen=history_limit)
        self.woke_by_seq: dict[int, int] = {}
        self._woke_order: deque[int] = deque()

    def record_woke(self, seq: int, count: int) -> None:
        self.woke_by_seq[seq] = count
        self._woke_order.append(seq)
        while len(self._woke_order) > max(256, self.history_limit * 4):
            old = self._woke_order.popleft()
            self.woke_by_seq.pop(old, None)


def parse_mentions(text: str) -> tuple[bool, tuple[str, ...]]:
    """Extract broadcast flag (@all/@channel/@here) and unique mentioned tokens."""
    broadcast = False
    targets: list[str] = []
    seen: set[str] = set()
    for match in MENTION_RE.finditer(text or ""):
        token = match.group(1)
        low = token.lower()
        if low in BROADCAST_MENTIONS:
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

    def __init__(
        self,
        max_bytes: int = 4096,
        history_limit: int = 50,
        general_wakes_all: bool = False,
    ) -> None:
        self.max_bytes = int(max_bytes)
        self.history_limit = max(1, int(history_limit))
        self.general_wakes_all = bool(general_wakes_all)
        self._groups: dict[str, _GroupChannels] = {}
        self.verbs = {
            "channels.create": {
                "name": ("str", 40),
                "about": ("opt", ("str", 200)),
            },
            "channels.join": {
                "channel": ("str", 40),
            },
            "channels.leave": {
                "channel": ("str", 40),
            },
            "channels.send": {
                "channel": ("str", 40),
                "text": ("str", self.max_bytes),
                "thread_id": ("opt", ("str", 64)),
            },
        }

    def _grp(self, group: str | None) -> _GroupChannels:
        key = group or "_global"
        st = self._groups.get(key)
        if st is None:
            st = _GroupChannels(self.history_limit)
            self._groups[key] = st
        return st

    def state_for(self, group: str | None) -> _GroupChannels:
        return self._grp(group)

    def woke_count_for(self, seq: int, group: str | None = None) -> int:
        if group is not None:
            return self._grp(group).woke_by_seq.get(seq, 0)
        for st in self._groups.values():
            if seq in st.woke_by_seq:
                return st.woke_by_seq[seq]
        return 0

    def _members_of(self, st: _GroupChannels, channel: str, seats_in_grp: tuple[str, ...]) -> set[str]:
        rec = st.channels.get(channel)
        if rec is None:
            return set()
        if channel == "general":
            return {s for s in seats_in_grp if s not in rec.left}
        return {s for s in rec.members if s in seats_in_grp}

    def _is_member(self, st: _GroupChannels, channel: str, seat: str) -> bool:
        rec = st.channels.get(channel)
        if rec is None:
            return False
        if seat in OPERATOR_SENDERS:
            return True
        if channel == "general":
            return seat not in rec.left
        return seat in rec.members

    def on_event(self, ev: Event) -> None:
        kind = ev.kind
        if not kind.startswith("a.channels."):
            return
        st = self._grp(ev.group)
        body = ev.body
        by = ev.by

        if kind == "a.channels.create":
            cname = body["name"]
            if cname not in st.channels:
                st.channels[cname] = _ChannelRecord(
                    name=cname,
                    about=body.get("about") or "",
                    members={by} if by not in OPERATOR_SENDERS else set(),
                    messages=deque(maxlen=self.history_limit),
                )
            elif by not in OPERATOR_SENDERS:
                st.channels[cname].members.add(by)
                st.channels[cname].left.discard(by)

        elif kind == "a.channels.join":
            rec = st.channels.get(body["channel"])
            if rec is not None and by not in OPERATOR_SENDERS:
                rec.members.add(by)
                rec.left.discard(by)

        elif kind == "a.channels.leave":
            rec = st.channels.get(body["channel"])
            if rec is not None:
                rec.members.discard(by)
                rec.left.add(by)

        elif kind == "a.channels.send":
            cname = body["channel"]
            text = body.get("text", "")
            thread_id = body.get("thread_id")
            broadcast, mentions = parse_mentions(text)
            msg = {
                "seq": ev.seq,
                "ts": ev.ts,
                "tick": ev.tick,
                "by": by,
                "to": ev.to,
                "channel": cname,
                "text": text,
                "thread_id": thread_id,
                "mentions": list(mentions),
                "broadcast": broadcast,
                "woke_count": 0,
            }
            if ev.to and ev.to not in ("all", ev.group):
                st.dms.append(msg)
            else:
                rec = st.channels.get(cname)
                if rec is not None:
                    rec.messages.append(msg)
                    rec.total_messages += 1
            if thread_id:
                tr = st.threads.get(thread_id)
                if tr is None:
                    tr = _ThreadRecord(
                        thread_id=thread_id,
                        channel=cname,
                        root_seq=ev.seq,
                        messages=deque(maxlen=self.history_limit),
                    )
                    st.threads[thread_id] = tr
                tr.participants.add(by)
                tr.messages.append(msg)
                tr.count += 1

    def validate(self, act: Act, view: RunView) -> Refusal | None:
        kind = act.kind
        if not kind.startswith("a.channels."):
            return None
        st = self._grp(act.group)
        body = act.body

        if kind == "a.channels.create":
            cname = body["name"]
            if not CHANNEL_RE.match(cname):
                return Refusal("bad_schema", f"invalid channel name {cname!r}")
            if cname in st.channels:
                return Refusal("already_exists", f"channel #{cname} already exists", 409)
            return None

        cname = body["channel"]
        if cname not in st.channels:
            return Refusal("not_found", f"unknown channel #{cname}", 404)

        if kind == "a.channels.send":
            seats_in_grp = set(group_seats(view, act.group))
            if act.to is not None and act.to not in ("all", act.group):
                if act.to not in seats_in_grp:
                    return Refusal("not_found", f"unknown recipient {act.to!r} in group", 404)
            elif not self._is_member(st, cname, act.by):
                return Refusal("not_member", f"join #{cname} before sending", 403)
            thread_id = body.get("thread_id")
            if thread_id and thread_id in st.threads and st.threads[thread_id].channel != cname:
                return Refusal(
                    "bad_schema",
                    f"thread {thread_id!r} belongs to #{st.threads[thread_id].channel}, not #{cname}",
                )
        return None

    def route(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind != "a.channels.send":
            return None
        st = self._grp(ev.group)
        seats_in_grp = group_seats(view, ev.group)
        seats_set = set(seats_in_grp)
        cname = ev.body["channel"]
        text = ev.body.get("text", "")
        thread_id = ev.body.get("thread_id")
        broadcast, raw_mentions = parse_mentions(text)
        mentioned = [m for m in raw_mentions if m in seats_set and m != ev.by]

        # Direct message to a specific seat
        if ev.to is not None and ev.to in seats_set:
            topics = tuple(dict.fromkeys((f"seat:{ev.by}", f"seat:{ev.to}")))
            wake_seats = (ev.to,) if ev.to != ev.by else ()
            woke_count = len(wake_seats)
            self._attach_woke_count(st, ev.seq, cname, thread_id, woke_count, is_dm=True)
            return RouteDirective(
                topics=topics,
                wake_topics=(),
                wake_seats=wake_seats,
                suppress_wake=(woke_count == 0),
            )

        members = self._members_of(st, cname, seats_in_grp)
        recipients = set(members) | set(mentioned)
        if ev.by in seats_set:
            recipients.add(ev.by)

        if cname == "general" and not st.channels["general"].left:
            topics = (f"group:{ev.group}",) if ev.group else ("all",)
        else:
            topics = tuple(f"seat:{s}" for s in sorted(recipients))

        # Determine wake targets
        wake_set: set[str] = set()
        if thread_id and thread_id in st.threads:
            wake_set.update(p for p in st.threads[thread_id].participants if p in seats_set and p != ev.by)
        wake_set.update(mentioned)

        is_operator = ev.by in OPERATOR_SENDERS
        if cname == "general" and not self.general_wakes_all:
            if is_operator or broadcast:
                wake_set.update(s for s in members if s != ev.by)
        else:
            wake_set.update(s for s in members if s != ev.by)

        wake_seats = tuple(sorted(wake_set))
        woke_count = len(wake_seats)
        self._attach_woke_count(st, ev.seq, cname, thread_id, woke_count, is_dm=False)
        return RouteDirective(
            topics=topics,
            wake_topics=(),
            wake_seats=wake_seats,
            suppress_wake=(woke_count == 0),
        )

    def _attach_woke_count(
        self,
        st: _GroupChannels,
        seq: int,
        cname: str,
        thread_id: str | None,
        woke_count: int,
        *,
        is_dm: bool,
    ) -> None:
        st.record_woke(seq, woke_count)
        if is_dm:
            if st.dms and st.dms[-1]["seq"] == seq:
                st.dms[-1]["woke_count"] = woke_count
        else:
            rec = st.channels.get(cname)
            if rec is not None and rec.messages and rec.messages[-1]["seq"] == seq:
                rec.messages[-1]["woke_count"] = woke_count
        if thread_id and thread_id in st.threads:
            tr = st.threads[thread_id]
            if tr.messages and tr.messages[-1]["seq"] == seq:
                tr.messages[-1]["woke_count"] = woke_count

    def snapshot(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        target_group = scope_group(view, params.get("group"))
        compact = bool(params.get("compact"))
        channel_filter = params.get("channel")
        thread_filter = params.get("thread_id")
        limit = min(self.history_limit, max(1, int(params.get("limit") or (10 if compact else self.history_limit))))

        if target_group is None:
            groups_to_read = sorted(set(self._groups) | set(view.groups))
            if len(groups_to_read) == 1:
                target_group = groups_to_read[0]

        if target_group is not None:
            return self._snapshot_group(target_group, view, compact, channel_filter, thread_filter, limit)

        return {
            "groups": {
                grp: self._snapshot_group(grp, view, compact, channel_filter, thread_filter, limit)
                for grp in sorted(set(self._groups) | set(view.groups))
            }
        }

    def _snapshot_group(
        self,
        grp: str,
        view: RunView,
        compact: bool,
        channel_filter: str | None,
        thread_filter: str | None,
        limit: int,
    ) -> dict[str, Any]:
        st = self._grp(grp)
        seats_in_grp = group_seats(view, grp)

        if thread_filter:
            tr = st.threads.get(thread_filter)
            if tr is None:
                return {"group": grp, "thread_id": thread_filter, "found": False, "messages": []}
            return {
                "group": grp,
                "thread_id": tr.thread_id,
                "channel": tr.channel,
                "found": True,
                "participants": sorted(tr.participants),
                "count": tr.count,
                "messages": list(tr.messages)[-limit:],
            }

        if channel_filter:
            rec = st.channels.get(channel_filter)
            if rec is None:
                return {"group": grp, "channel": channel_filter, "found": False, "messages": []}
            return {
                "group": grp,
                "channel": rec.name,
                "about": rec.about,
                "found": True,
                "members": sorted(self._members_of(st, rec.name, seats_in_grp)),
                "total_messages": rec.total_messages,
                "messages": list(rec.messages)[-limit:],
            }

        channels_summary: dict[str, Any] = {}
        for cname, rec in sorted(st.channels.items()):
            members = sorted(self._members_of(st, cname, seats_in_grp))
            entry: dict[str, Any] = {
                "name": rec.name,
                "about": rec.about,
                "member_count": len(members),
                "total_messages": rec.total_messages,
            }
            if not compact:
                entry["members"] = members
                entry["recent"] = list(rec.messages)[-limit:]
            else:
                entry["recent"] = [
                    {"seq": m["seq"], "by": m["by"], "text": m["text"][:160], "thread_id": m["thread_id"]}
                    for m in list(rec.messages)[-min(limit, 5):]
                ]
            channels_summary[cname] = entry

        out: dict[str, Any] = {
            "group": grp,
            "channels": channels_summary,
            "thread_count": len(st.threads),
        }
        if not compact:
            out["threads"] = {
                tid: {
                    "channel": tr.channel,
                    "root_seq": tr.root_seq,
                    "participants": sorted(tr.participants),
                    "count": tr.count,
                }
                for tid, tr in sorted(st.threads.items())
            }
        return out
