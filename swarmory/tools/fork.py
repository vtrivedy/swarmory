"""Deterministic midpoint run forker (`swarmory fork`): truncates SQLite at `at_seq` and rewinds git refs."""
import json
from pathlib import Path
import secrets
import shutil
import sqlite3

from swarmory.core.event_log import payload_hash
from swarmory.reader import connect_sqlite_ro, ref_events
from swarmory.extensions.git import Git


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
        if not dst_conn.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            raise ValueError(f"no events with seq <= {at_seq}")
    finally:
        dst_conn.close()
        src_conn.close()

    if (src / "store.git").is_dir():
        shutil.copytree(src / "store.git", dest / "store.git")
        git_ext = Git()
        for ev in ref_events(dest, include_pushes=True):
            git_ext.apply_event(ev)
        git_ext.restore_refs(dest / "store.git")

    return dest
