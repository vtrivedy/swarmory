"""Deterministic midpoint run forker (`swarmory fork`): truncates SQLite at `at_seq` and rewinds git refs."""
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
from typing import Any

from swarmory.reader import connect_sqlite_ro


def _rewind_bare_repo(repo_dir: Path, kept_events: list[dict[str, Any]], *, group_filter: str | None = None) -> None:
    if not repo_dir.is_dir():
        return
    seed_proc = subprocess.run(
        ["git", "--git-dir", str(repo_dir), "rev-parse", "--verify", "refs/seed"],
        capture_output=True, text=True, check=False,
    )
    seed_sha = seed_proc.stdout.strip() if seed_proc.returncode == 0 else None
    branch_tips: dict[str, str] = {}
    seat_heads: dict[str, str] = {}
    for ev in kept_events:
        if group_filter is not None and ev.get("group") != group_filter:
            continue
        kind, b = ev["kind"], ev["body"]
        if kind == "git.push":
            seat = b.get("seat") or ev["by"]
            if seat and b.get("sha"):
                seat_heads[seat] = b["sha"]
        elif kind == "git.landed" and b.get("tip"):
            branch_tips[b.get("branch", "main")] = b["tip"]
        elif kind in ("judge.score", "judge.verdict") and b.get("landed") and b.get("tip"):
            branch_tips[b.get("line") or b.get("branch") or "main"] = b["tip"]

    existing = subprocess.run(
        ["git", "--git-dir", str(repo_dir), "for-each-ref", "--format=%(refname)"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    cmds: list[str] = []
    for ref in existing:
        if ref.startswith("refs/heads/"):
            branch = ref[len("refs/heads/"):]
            if tip := branch_tips.get(branch, seed_sha):
                cmds.append(f"update {ref} {tip}")
            else:
                cmds.append(f"delete {ref}")
        elif ref.startswith("refs/seats/"):
            parts = ref.split("/")
            seat = parts[2] if len(parts) >= 3 else ""
            if len(parts) == 4 and parts[3] == "head" and seat in seat_heads:
                cmds.append(f"update {ref} {seat_heads[seat]}")
            else:
                cmds.append(f"delete {ref}")
    for seat, sha in seat_heads.items():
        ref = f"refs/seats/{seat}/head"
        if ref not in existing:
            cmds.append(f"update {ref} {sha}")
    if cmds:
        subprocess.run(
            ["git", "--git-dir", str(repo_dir), "update-ref", "--stdin"],
            input="\n".join(cmds) + "\n", text=True, check=True,
        )


def fork_run(src_folder: Path, at_seq: int, out_dir: Path, *, name: str | None = None) -> Path:
    """Create a forked run folder with `events.sqlite` truncated at `at_seq` and git refs rewound."""
    src = Path(src_folder).resolve()
    src_db = src / "events.sqlite"
    if not src_db.is_file():
        raise FileNotFoundError(f"missing {src_db}")
    rid = secrets.token_hex(6)
    dest = Path(out_dir).resolve() / (name or f"{src.name}-fork-{at_seq}-{rid}")
    dest.mkdir(parents=True, exist_ok=True)

    # Copy config/mission/seed assets (not traces/locks/wal)
    for sub in ("mission", "design"):
        if (src / sub).is_dir():
            shutil.copytree(src / sub, dest / sub, ignore=shutil.ignore_patterns("__pycache__"))
    for fname in ("config.json", "design.toml", "BRIEF.md", "seed.bundle"):
        if (src / fname).is_file():
            shutil.copy2(src / fname, dest / fname)

    # Snapshot SQLite cleanly into dest/events.sqlite and truncate > at_seq + drop sys.end
    src_conn = connect_sqlite_ro(src_db)
    dst_db = dest / "events.sqlite"
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
        with dst_conn:
            dst_conn.execute("DELETE FROM events WHERE seq > ? OR kind = 'sys.end'", (int(at_seq),))
            dst_conn.execute(
                "DELETE FROM event_topics WHERE event_seq > ? OR event_seq NOT IN (SELECT seq FROM events)",
                (int(at_seq),),
            )
        rows = dst_conn.execute(
            "SELECT seq, ts, tick, by, kind, key, on_seq, to_seat, group_name, body_json, meta_json "
            "FROM events ORDER BY seq ASC"
        ).fetchall()
        if not rows:
            raise ValueError(f"no events with seq <= {at_seq}")
        kept = [
            {
                "seq": r[0], "ts": r[1], "tick": r[2], "by": r[3], "kind": r[4], "key": r[5],
                "on": r[6], "to": r[7], "group": r[8], "body": json.loads(r[9]), "meta": json.loads(r[10]),
            }
            for r in rows
        ]
    finally:
        dst_conn.close()
        src_conn.close()

    # Copy and rewind bare store.git + per-group embargo views
    if (src / "store.git").is_dir():
        shutil.copytree(src / "store.git", dest / "store.git")
        _rewind_bare_repo(dest / "store.git", kept)
    if (src / "views").is_dir():
        shutil.copytree(src / "views", dest / "views")
        for gdir in (dest / "views").glob("*.git"):
            _rewind_bare_repo(gdir, kept, group_filter=gdir.stem)

    return dest
