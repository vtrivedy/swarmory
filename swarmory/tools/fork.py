"""Midpoint run forker (`swarmory fork`): creates a clean new run folder at `at_seq` with exact log prefix
and store.git line/seat refs rewound to `at_seq` (zero core edits)."""
import json
import secrets
import shutil
import subprocess
from pathlib import Path

from swarmory import lab
from swarmory.guide import write_guides
from swarmory.plugins import KITS_DIR, REGISTRY, load_plugins
from swarmory.spec import expand_seats, load_mission, norm_acts


def fork_run(src_folder: Path, at_seq: int, out_dir: Path, kit: str = None,
             extra_plugins: list[dict] = None, state_dir: Path = None) -> Path:
    src = Path(src_folder).resolve()
    boot = json.loads((src / "boot.json").read_text())
    events = [json.loads(ln) for ln in (src / "log.jsonl").read_text().splitlines() if ln.strip()]
    kept = [e for e in events if e["seq"] <= at_seq and e["kind"] != "sys.end"]
    if not kept:
        raise ValueError(f"no events with seq <= {at_seq}")

    rid = secrets.token_hex(8)
    dest = Path(out_dir).resolve() / f"{src.name}-fork-{at_seq}-{rid[:6]}"
    dest.mkdir(parents=True, exist_ok=True)
    for sub in ("mission", "design"):
        if (src / sub).is_dir():
            shutil.copytree(src / sub, dest / sub, ignore=shutil.ignore_patterns("__pycache__"))

    new_design = dict(boot["design"])
    if kit:
        new_design["kit"] = kit
        new_design.pop("kits", None)
    if extra_plugins:
        new_design["plugin"] = [*(new_design.get("plugin") or ()), *extra_plugins]

    resolved_d, _ = load_plugins(new_design, registry=REGISTRY, kits_dir=KITS_DIR)
    acts = norm_acts(resolved_d.get("acts") or {})
    new_boot = {**boot, "run_id": rid, "design": new_design, "acts": acts,
                "forked_from": {"run": src.name, "at_seq": at_seq}}
    if state_dir is not None:
        new_boot["state_dir"] = str(state_dir)
    new_boot["cid"] = lab.condition(
        dest / "mission", dest / "design", new_design, new_boot.get("budget") or {},
        new_boot.get("seconds", 120), box_kind=new_boot.get("box_kind", "process"),
        limits=new_boot.get("limits"), prices=new_boot.get("prices"),
    )
    (dest / "boot.json").write_text(json.dumps(new_boot, indent=1))

    mission_d = load_mission(dest / "mission") if (dest / "mission" / "mission.toml").is_file() else {"target": []}
    write_guides(dest, mission_d, resolved_d, acts, expand_seats(resolved_d), REGISTRY)

    if kept and kept[0].get("kind") == "sys.boot":
        boot_ev = dict(kept[0])
        boot_ev["body"] = {**boot_ev["body"], "design": new_design, "cid": new_boot["cid"], "acts": acts}
        kept = [boot_ev, *kept[1:]]

    with (dest / "log.jsonl").open("w") as f:
        for e in kept:
            f.write(json.dumps(e, separators=(",", ":")) + "\n")

    # Copy bare store.git (preserving refs/seed and refs/seats/*) and rewind strictly to kept events <= at_seq
    src_store = src / "store.git"
    dst_store = dest / "store.git"
    if src_store.is_dir():
        shutil.copytree(src_store, dst_store)
        seed_sha = subprocess.run(["git", "--git-dir", str(dst_store), "rev-parse", "refs/seed"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        line_tips = {}
        seat_pushes = set()
        for e in kept:
            if e["kind"] == "judge.verdict" and e["body"].get("landed") and e["body"].get("tip"):
                line_tips[e["body"]["line"]] = e["body"]["tip"]
            elif e["kind"] == "a.push":
                seat_pushes.add(f"refs/seats/{e['by']}/{e['body']['sha']}")
        existing = subprocess.run(["git", "--git-dir", str(dst_store), "for-each-ref", "--format=%(refname)"],
                                  capture_output=True, text=True, check=True).stdout.splitlines()
        cmds = []
        for r in existing:
            if r.startswith("refs/heads/"):
                line = r[len("refs/heads/"):]
                cmds.append(f"update {r} {line_tips.get(line, seed_sha)}")
            elif r.startswith("refs/seats/") and r not in seat_pushes:
                cmds.append(f"delete {r}")
        if cmds:
            subprocess.run(["git", "--git-dir", str(dst_store), "update-ref", "--stdin"],
                           input="\n".join(cmds) + "\n", text=True, check=True)
    return dest
