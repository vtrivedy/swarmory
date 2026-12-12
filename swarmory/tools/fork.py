"""Deterministic midpoint run forker (`swarmory fork`): truncates SQLite at `at_seq` and rewinds git refs."""
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
from typing import Any

from swarmory.core.event_log import payload_hash
from swarmory.gitutil import run_git
from swarmory.reader import connect_sqlite_ro


def _rewind_bare_repo(repo_dir: Path, kept_events: list[dict[str, Any]]) -> None:
    if not repo_dir.is_dir():
        return
    seed_sha = run_git(repo_dir, "rev-parse", "--verify", "refs/seed", check=False)
    branch_tips: dict[str, str] = {}
    agent_heads: dict[str, str] = {}
    for ev in kept_events:
        kind, b = ev["kind"], ev["body"]
        if kind == "git.push":
            agent = b.get("agent") or ev["by"]
            if agent and b.get("sha"):
                agent_heads[agent] = b["sha"]
        elif kind in ("git.landed", "git.reset") and b.get("tip"):
            branch_tips[b.get("branch", "main")] = b["tip"]
            agent_heads.update({agent: b["tip"] for agent in b.get("reset_agents", ())})

    existing = (run_git(repo_dir, "for-each-ref", "--format=%(refname)") or "").splitlines()
    cmds: list[str] = []
    for ref in existing:
        if ref.startswith("refs/heads/"):
            branch = ref[len("refs/heads/"):]
            if tip := branch_tips.get(branch, seed_sha):
                cmds.append(f"update {ref} {tip}")
            else:
                cmds.append(f"delete {ref}")
        elif ref.startswith("refs/agents/"):
            parts = ref.split("/")
            agent = parts[2] if len(parts) >= 3 else ""
            if len(parts) == 4 and parts[3] == "head" and agent in agent_heads:
                cmds.append(f"update {ref} {agent_heads[agent]}")
            else:
                cmds.append(f"delete {ref}")
    for agent, sha in agent_heads.items():
        ref = f"refs/agents/{agent}/head"
        if ref not in existing:
            cmds.append(f"update {ref} {sha}")
    if cmds:
        run_git(repo_dir, "update-ref", "--stdin", input="\n".join(cmds) + "\n")


def fork_run(src_folder: Path, at_seq: int, out_dir: Path, *, name: str | None = None) -> Path:
    """Snapshot through the complete batch containing at_seq and rewind Git refs."""
    src = Path(src_folder).resolve()
    src_db = src / "events.sqlite"
    if not src_db.is_file():
        raise FileNotFoundError(f"missing {src_db}")
    rid = secrets.token_hex(6)
    dest = Path(out_dir).resolve() / (name or f"{src.name}-fork-{at_seq}-{rid}")
    if dest.parent != Path(out_dir).resolve() or at_seq < 1:
        raise ValueError("expected a folder name and a positive event sequence")
    dest.mkdir(parents=True, exist_ok=False)

    for sub in ("task", "ext"):
        if (src / sub).is_dir():
            shutil.copytree(src / sub, dest / sub, ignore=shutil.ignore_patterns("__pycache__"))
    for fname in ("config.json", "swarmory.toml", "instruction.md", "seed.bundle"):
        if (src / fname).is_file():
            shutil.copy2(src / fname, dest / fname)

    src_conn = connect_sqlite_ro(src_db)
    dst_db = dest / "events.sqlite"
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
        with dst_conn:
            requested = int(at_seq)
            has_routes = dst_conn.execute("SELECT 1 FROM sqlite_master WHERE name='event_routes'").fetchone()
            if has_routes:
                last = dst_conn.execute("SELECT MAX(seq) FROM event_routes WHERE root <= ?", (requested,)).fetchone()[0]
                at_seq = max(requested, last or 0)
            dst_conn.execute("DELETE FROM events WHERE seq > ? OR kind IN ('sys.end','sys.stopping','op.stop')", (int(at_seq),))
            if has_routes:
                dst_conn.execute("DELETE FROM event_routes WHERE seq NOT IN (SELECT seq FROM events)")
            dst_conn.execute(
                "DELETE FROM event_topics WHERE event_seq > ? OR event_seq NOT IN (SELECT seq FROM events)",
                (int(at_seq),),
            )
            boot = dst_conn.execute("SELECT body_json FROM events WHERE kind = 'sys.boot'").fetchone()
            if boot:
                body = json.loads(boot[0])
                cutoff = dst_conn.execute("SELECT MAX(seq) FROM events").fetchone()[0]
                source = {"run_id": body.get("run_id"), "requested_seq": requested, "at_seq": cutoff}
                body.update(run_id=dest.name, fork=source)
                dst_conn.execute("UPDATE events SET body_json=?, payload_hash=? WHERE kind='sys.boot'",
                                 (json.dumps(body), payload_hash(None, None, body)))
                cfg = dest / "config.json"
                config = json.loads(cfg.read_text()) if cfg.exists() else {}
                config.update(run_id=dest.name, fork=source)
                cfg.write_text(json.dumps(config, indent=2) + "\n")
        rows = dst_conn.execute(
            "SELECT seq, ts, tick, by, kind, key, on_seq, to_agent, team, body_json, meta_json "
            "FROM events ORDER BY seq ASC"
        ).fetchall()
        if not rows:
            raise ValueError(f"no events with seq <= {at_seq}")
        kept = [
            {
                "seq": r[0], "ts": r[1], "tick": r[2], "by": r[3], "kind": r[4], "key": r[5],
                "on": r[6], "to": r[7], "team": r[8], "body": json.loads(r[9]), "meta": json.loads(r[10]),
            }
            for r in rows
        ]
    finally:
        dst_conn.close()
        src_conn.close()

    if (src / "store.git").is_dir():
        shutil.copytree(src / "store.git", dest / "store.git")
        _rewind_bare_repo(dest / "store.git", kept)

    return dest
