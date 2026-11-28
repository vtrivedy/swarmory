"""Channels plugin: Slack-style channels (`#general` open by default) + DM privacy via envelope `to` and `Fact.on`."""
import re

from swarmory.kernel.door import Refusal

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")


def fold_channels(facts: list, seats: tuple = (), upto_seq: int = None) -> dict:
    """Pure fold of a.channels.* facts into {name: {about, members: set}}."""
    chans = {"general": {"about": "The whole team.", "members": set(seats)}}
    for f in facts:
        if upto_seq is not None and f["seq"] > upto_seq:
            continue
        k, b, by = f["kind"], f["body"], f["by"]
        if k == "a.channels.create":
            name = b["name"]
            if name not in chans:
                chans[name] = {"about": b.get("about") or "", "members": {by}}
            else:
                chans[name]["members"].add(by)
        elif k == "a.channels.join" and b["channel"] in chans:
            chans[b["channel"]]["members"].add(by)
        elif k == "a.channels.leave" and b["channel"] in chans:
            chans[b["channel"]]["members"].discard(by)
    return chans


def channels(max_bytes: int = 4096):
    """Create, join, leave, and send messages in channels (`#general` is open to all; use `--to <seat>` for DMs)."""
    def refuse(act, run):
        k = act["kind"]
        if not k.startswith("a.channels."):
            return None
        chans = fold_channels(run.facts("a.channels."), run.seats)
        b, by = act["body"], act["by"]
        if k == "a.channels.create":
            name = b["name"]
            if not CHANNEL_RE.match(name):
                return Refusal("bad_schema", f"invalid channel name {name!r}")
            if name in chans:
                return Refusal("bad_schema", f"channel #{name} already exists")
            return None
        ch = b["channel"]
        if ch not in chans:
            return Refusal("not_found", f"unknown channel #{ch}", 404)
        if k == "a.channels.send" and act.get("to") not in run.seats and by not in chans[ch]["members"]:
            return Refusal("not_held", f"join #{ch} before sending")
        return None

    def sees(fact, seat, run):
        if fact["kind"] != "a.channels.send":
            return fact["tick"]
        if fact["by"] == seat or fact.get("to") == seat:
            return fact["tick"]
        chans = fold_channels(run.facts("a.channels."), run.seats, upto_seq=fact["seq"])
        ch = fact["body"].get("channel", "")
        return fact["tick"] if seat in chans.get(ch, {}).get("members", ()) else None

    return {
        "acts": {
            "create": {"name": ("str", 40), "about": ("opt", ("str", 200))},
            "join": {"channel": ("str", 40)},
            "leave": {"channel": ("str", 40)},
            "send": {"channel": ("str", 40), "text": ("str", max_bytes)},
        },
        "refuse": refuse,
        "sees": sees,
    }
