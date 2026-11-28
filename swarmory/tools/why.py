"""Counterfactual delivery inspector (`swarmory why`): explains why seat X saw or missed fact Y,
and what alternate plugins would deliver over the recorded log.jsonl (zero model calls)."""
import json
from pathlib import Path

from swarmory.kernel.sight import DELIVERABLE, WAIT, max_sees
from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
from swarmory.plugins.view import RunView


class _ReplaySight:
    def __init__(self, boot: dict, events: list[dict]):
        self.k = type("K", (), {"boot": boot, "tick": 0})()
        sys_boot = next((e["body"] for e in events if e.get("kind") == "sys.boot"), {})
        seats = [s for s in sys_boot.get("seats", ()) if s.get("name") != "judge"]
        self.seats = [s["name"] for s in seats]
        self.groups = {s.get("cell", "all") for s in seats}
        self.groups_by_seat = {s["name"]: s.get("cell", "all") for s in seats}
        self.line_by_group = {s.get("cell", "all"): s.get("line", "main") for s in seats}
        self.turns = {s: 0 for s in self.seats}
        self.last_turn = {}
        self.total_turns = 0


def _eval_sees(loaded: list, fact: dict, seat: str, rs: _ReplaySight, prefix: list[dict]) -> tuple[str, object, list]:
    kind, to, grp = fact["kind"], fact.get("to"), rs.groups_by_seat.get(seat, "all")
    if not kind.startswith(DELIVERABLE):
        return "not_deliverable", None, []
    if kind == "sys.refusal" and to != seat:
        return "peer_refusal", None, []
    if not (fact["by"] == seat or to in (None, "all", seat, grp)):
        return "envelope_mismatch", None, []
    view = RunView(rs, prefix, lambda node, axis=None: None, scoped_seat=None, tick=fact["tick"])
    res, reasons = fact["tick"], []
    for pname, decl in loaded:
        if fn := decl.get("sees"):
            r = fn(fact, seat, view)
            if r is None:
                reasons.append(f"{pname}:dropped")
            elif r is WAIT:
                reasons.append(f"{pname}:wait")
            elif r > fact["tick"]:
                reasons.append(f"{pname}:delay->{r}")
            res = max_sees(res, r)
            if res is None:
                return "dropped_by_plugin", None, reasons
    if res is WAIT:
        return "held_wait", "WAIT", reasons
    return ("delayed" if res > fact["tick"] else "delivered_immediate"), res, reasons


def why_fact(folder: Path, seat: str, seq: int = None) -> dict:
    """Explain why `seat` saw or missed fact `seq` (or all deliverable facts when `seq` is None)."""
    folder = Path(folder).resolve()
    boot = json.loads((folder / "boot.json").read_text())
    events = [json.loads(ln) for ln in (folder / "log.jsonl").read_text().splitlines() if ln.strip()]
    _, loaded = load_plugins(boot["design"], registry=REGISTRY, kits_dir=KITS_DIR)
    rs = _ReplaySight(boot, events)
    delivered_at = {}
    ord_n = 0
    for e in events:
        if e["kind"] == "sys.deliver" and e["body"].get("seat") == seat:
            for s in e["body"].get("seqs", ()):
                if s not in delivered_at:
                    ord_n += 1
                    delivered_at[s] = {"ordinal": ord_n, "tick": e["tick"], "turn": e["body"].get("turn")}
    out, prefix = [], []
    for e in events:
        prefix.append(e)
        if seq is not None and e["seq"] != seq:
            continue
        if seq is None and not e["kind"].startswith(DELIVERABLE):
            continue
        verdict, when, reasons = _eval_sees(loaded, e, seat, rs, prefix)
        out.append({
            "seq": e["seq"], "tick": e["tick"], "by": e["by"], "kind": e["kind"], "to": e.get("to"),
            "delivered": delivered_at.get(e["seq"]), "sees_verdict": verdict, "visible_at": when, "plugin_notes": reasons,
        })
    return {"run": folder.name, "seat": seat, "facts": out}


def counterfactual(folder: Path, seat: str, alt_plugins: list[dict]) -> dict:
    """Re-evaluate visibility for `seat` over `log.jsonl` using `alt_plugins` and report differences."""
    folder = Path(folder).resolve()
    boot = json.loads((folder / "boot.json").read_text())
    events = [json.loads(ln) for ln in (folder / "log.jsonl").read_text().splitlines() if ln.strip()]
    _, orig_loaded = load_plugins(boot["design"], registry=REGISTRY, kits_dir=KITS_DIR)
    alt_design = {**boot["design"], "plugin": alt_plugins}
    alt_design.pop("kit", None)
    alt_design.pop("kits", None)
    _, alt_loaded = load_plugins(alt_design, registry=REGISTRY, kits_dir=KITS_DIR)
    rs = _ReplaySight(boot, events)
    diffs, prefix = [], []
    for e in events:
        prefix.append(e)
        if not e["kind"].startswith(DELIVERABLE):
            continue
        ov, ow, _ = _eval_sees(orig_loaded, e, seat, rs, prefix)
        av, aw, an = _eval_sees(alt_loaded, e, seat, rs, prefix)
        if (ov, ow) != (av, aw):
            diffs.append({
                "seq": e["seq"], "tick": e["tick"], "by": e["by"], "kind": e["kind"],
                "was": {"verdict": ov, "at": ow}, "with_alt": {"verdict": av, "at": aw, "notes": an},
            })
    return {"run": folder.name, "seat": seat, "alt_plugins": [p["use"] for p in alt_plugins], "diffs": diffs}
