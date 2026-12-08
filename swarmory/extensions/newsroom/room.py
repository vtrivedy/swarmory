"""Live Room Snapshot: deterministic $0 ground truth shared by the Editor and Viewer."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

from swarmory.extensions.jobs import summarize_jobs_list

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
_BINARY_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".pyc", ".db", ".sqlite", ".bin", ".zip")


def _git(store: Path, *args: str, timeout: float = 5.0) -> str | None:
    try:
        p = subprocess.run(["git", "--git-dir", str(store), *args], env=GIT_ENV, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    return p.stdout if p.returncode == 0 else None


def _count_blob_lines(store: Path, sha: str) -> int:
    out = _git(store, "cat-file", "-p", sha, timeout=2.0)
    return 0 if out is None else out.count("\n") + int(bool(out) and not out.endswith("\n"))


def _git_room_state(store: Path, default_branch: str = "main") -> dict[str, Any]:
    if not store.is_dir():
        return {"has_git": False, "trunk": {}, "branches": []}
    raw_refs = _git(store, "for-each-ref", "--format=%(refname)\x1f%(objectname)\x1f%(committerdate:unix)\x1f%(authorname)\x1f%(subject)") or ""
    heads, agent_refs, seed_sha = {}, {}, None
    for line in raw_refs.splitlines():
        if len(parts := line.split("\x1f", 4)) < 5:
            continue
        ref, sha, cts, author, subj = parts
        info = {"ref": ref, "sha": sha, "short": sha[:8], "ts": int(cts) if cts.isdigit() else 0, "author": author, "subject": subj}
        if ref in ("refs/seed", "refs/swarmory/seed"):
            seed_sha = sha
        elif ref.startswith("refs/heads/"):
            heads[ref.removeprefix("refs/heads/")] = info
        elif ref.startswith("refs/agents/") and ref.endswith("/head"):
            agent_refs[ref.removeprefix("refs/agents/").removesuffix("/head")] = info

    trunk_branch = default_branch if default_branch in heads else next(iter(heads), default_branch)
    trunk_sha = (heads.get(trunk_branch) or {}).get("sha") or ""
    trunk_files, recent_commits, branches = [], [], []
    if trunk_sha:
        for ln in (_git(store, "ls-tree", "-r", "-l", trunk_sha) or "").splitlines()[:60]:
            if "\t" not in ln or len(toks := ln.split("\t", 1)[0].split()) < 4:
                continue
            fpath = ln.split("\t", 1)[1]
            size = int(toks[3]) if toks[3].isdigit() else 0
            loc = _count_blob_lines(store, toks[2]) if (size <= 200_000 and not fpath.endswith(_BINARY_EXTS)) else None
            trunk_files.append({"path": fpath, "bytes": size, "lines": loc})

        rev = f"{seed_sha}..refs/heads/{trunk_branch}" if seed_sha else f"refs/heads/{trunk_branch}"
        log_out = _git(store, "log", "-n15", "--first-parent", "--diff-merges=first-parent", "--format=\x1e%H%x1f%an%x1f%ct%x1f%s", "--numstat", rev) or ""
        for blk in log_out.split("\x1e"):
            if not blk.strip() or len(hdr := (lines := blk.splitlines())[0].split("\x1f", 3)) < 4:
                continue
            files, add_tot, del_tot = [], 0, 0
            for fln in lines[1:]:
                if len(p := fln.split("\t")) == 3:
                    add_tot += int(p[0]) if p[0].isdigit() else 0
                    del_tot += int(p[1]) if p[1].isdigit() else 0
                    files.append(p[2])
            recent_commits.append({"sha": hdr[0], "short": hdr[0][:8], "author": hdr[1], "ts": int(hdr[2]) if hdr[2].isdigit() else 0, "subject": hdr[3], "files": files[:12], "add": add_tot, "del": del_tot})

        for ag, ainfo in sorted(agent_refs.items()):
            asha = ainfo["sha"]
            counts = (_git(store, "rev-list", "--left-right", "--count", f"{trunk_sha}...{asha}") or "").strip().split()
            behind = int(counts[0]) if len(counts) >= 1 and counts[0].isdigit() else 0
            ahead = int(counts[1]) if len(counts) >= 2 and counts[1].isdigit() else 0
            changed: list[str] = []
            if ahead > 0:
                base_ref = (_git(store, "merge-base", trunk_sha, asha) or "").strip() or trunk_sha
                changed = [x.strip() for x in (_git(store, "diff", "--name-only", f"{base_ref}..{asha}") or "").splitlines() if x.strip()][:20]
            branches.append({"agent": ag, "sha": asha, "short": asha[:8], "ts": ainfo["ts"], "subject": ainfo["subject"], "ahead": ahead, "behind": behind, "merged": ahead == 0, "changed_files": changed})

    return {
        "has_git": True, "seed": seed_sha[:8] if seed_sha else None,
        "trunk": {"branch": trunk_branch, "head": trunk_sha[:8] if trunk_sha else None, "head_full": trunk_sha or None, "files": trunk_files, "recent_commits": recent_commits},
        "branches": branches,
    }


def _collect_section_jobs(jobs_sec: Any) -> list[dict[str, Any]]:
    if not isinstance(jobs_sec, dict):
        return []
    out = [j for j in (jobs_sec.get("jobs") or ()) if isinstance(j, dict)]
    for tdata in (jobs_sec.get("teams") or {}).values():
        if isinstance(tdata, dict):
            out.extend(j for j in (tdata.get("jobs") or ()) if isinstance(j, dict))
    return out


def _roles_from_config(run_dir: Path) -> dict[str, str]:
    if not (cfg_file := run_dir / "config.json").is_file():
        return {}
    try:
        agents = json.loads(cfg_file.read_text(encoding="utf-8")).get("agents") or ()
        return {str(a["name"]): str(a["role"]) for a in agents if isinstance(a, dict) and a.get("name") and a.get("role")}
    except Exception:
        return {}


def _find_last_edition(sections: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    ed_sec = sections.get("newsroom") if isinstance(sections.get("newsroom"), dict) else None
    if ed_sec is None:
        ed_sec = sections.get("ui") if isinstance(sections.get("ui"), dict) else {}
    ifaces = [p for p in (ed_sec.get("_interfaces") or ed_sec.get("interfaces") or ()) if isinstance(p, dict)]
    primary = next((p for p in ifaces if (p.get("scope") or "global") == "global"), ifaces[0] if ifaces else None)
    if primary is not None:
        return {
            "seq": int(primary.get("seq") or 0),
            "version": int(primary.get("version") or 0),
            "ts": float(primary.get("ts") or 0.0),
            "slug": primary.get("slug"),
        }
    latest_global: dict[str, Any] | None = None
    latest_any: dict[str, Any] | None = None
    versions: dict[str, int] = {}
    for ev in events:
        if ev.get("kind") not in ("newsroom.published", "ui.published"):
            continue
        b = ev.get("body") or {}
        slug = b.get("slug")
        if not slug:
            continue
        ver = int(b.get("version") or (versions.get(slug, 0) + 1))
        versions[slug] = ver
        rec = {"seq": int(ev.get("seq") or 0), "version": ver, "ts": float(ev.get("ts") or 0.0), "slug": slug}
        latest_any = rec
        if (b.get("scope") or "global") == "global":
            latest_global = rec
    return latest_global or latest_any or {"seq": 0, "version": 0, "ts": 0.0, "slug": None}


def build_room_snapshot(
    run_dir: Path,
    summary: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    default_branch: str = "main",
    ext_summaries: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact deterministic Room Snapshot for both the Editor and Viewer."""
    sections = summary.get("sections") or {}
    git_state = _git_room_state(run_dir / "store.git", default_branch=default_branch)

    last_edition = _find_last_edition(sections, events)
    last_edition_seq = int(last_edition.get("seq") or 0)

    total_conflicts = 0
    since_lands, since_conflicts, since_issues_closed, since_messages = [], [], [], []
    for ev in events:
        kind, seq, b = ev.get("kind") or "", int(ev.get("seq") or 0), ev.get("body") or {}
        if kind == "git.conflict":
            total_conflicts += 1
        if last_edition_seq and seq <= last_edition_seq:
            continue
        if kind == "git.landed":
            since_lands.append({"seq": seq, "ts": ev.get("ts"), "by": b.get("by") or ev.get("by"), "sha": str(b.get("tip") or b.get("commit") or "")[:8], "branch": b.get("branch") or default_branch})
        elif kind == "git.conflict":
            since_conflicts.append({"seq": seq, "ts": ev.get("ts"), "by": b.get("by") or ev.get("by"), "files": list(b.get("conflicts") or ())[:5], "reason": b.get("reason") or "conflict"})
        elif kind == "a.issues.close":
            since_issues_closed.append({"seq": seq, "ts": ev.get("ts"), "by": ev.get("by"), "id": b.get("id"), "note": str(b.get("note") or "")[:100]})
        elif kind == "a.channels.send":
            to = ev.get("to")
            is_dm = bool(to and to not in ("all", ev.get("team")))
            since_messages.append({"seq": seq, "ts": ev.get("ts"), "by": ev.get("by"), "channel": None if is_dm else (b.get("channel") or "general"), "to": to if is_dm else None, "text": str(b.get("text") or "").replace("\n", " ")[:140]})

    roles = _roles_from_config(run_dir)
    agents = [
        {"name": str(a["name"]), "role": a.get("role") or roles.get(str(a["name"])) or "worker", "state": a.get("state") or "waiting", "turn": int(a.get("turn") or 0)}
        for a in (summary.get("agents") or ()) if isinstance(a, dict) and a.get("name")
    ]

    iss_sec = sections.get("issues") if isinstance(sections.get("issues"), dict) else {}
    raw_issues = [i for i in (iss_sec.get("issues") or ()) if isinstance(i, dict)]
    if not raw_issues and isinstance(iss_sec.get("teams"), dict):
        for tdata in iss_sec["teams"].values():
            if isinstance(tdata, dict):
                raw_issues.extend(i for i in (tdata.get("issues") or ()) if isinstance(i, dict))
    issues_closed = sum(1 for i in raw_issues if i.get("status") == "closed")

    ext_map = dict(ext_summaries or {})
    if isinstance(ext_map.get("jobs"), dict):
        jobs_summary = ext_map["jobs"]
    elif raw_jobs := _collect_section_jobs(sections.get("jobs")):
        jobs_summary = summarize_jobs_list(raw_jobs)
        ext_map["jobs"] = jobs_summary
    else:
        jobs_summary = {"total": 0, "active": 0, "passed": 0, "failed": 0, "by_path": []}

    return {
        "tick": int(summary.get("tick") or 0), "last_seq": int(summary.get("last_seq") or 0), "ended": bool(summary.get("ended")),
        "last_edition": last_edition,
        "changes_since_edition": {
            "landed": since_lands[-10:], "conflicts": since_conflicts[-10:],
            "issues_closed": since_issues_closed[-10:], "messages_count": len(since_messages), "recent_messages": since_messages[-8:],
        },
        "counts": {
            "landed": len((git_state.get("trunk") or {}).get("recent_commits") or ()),
            "unmerged_branches": sum(1 for b in (git_state.get("branches") or ()) if not b.get("merged")),
            "conflicts": total_conflicts, "issues_open": len(raw_issues) - issues_closed,
            "issues_closed": issues_closed, "issues_total": len(raw_issues),
            "jobs_total": int(jobs_summary.get("total") or 0), "jobs_passed": int(jobs_summary.get("passed") or 0),
            "jobs_failed": int(jobs_summary.get("failed") or 0), "jobs_active": int(jobs_summary.get("active") or 0),
        },
        **git_state,
        "jobs": {k: jobs_summary.get(k) for k in ("total", "active", "passed", "failed", "by_path")},
        "ext_summaries": ext_map, "agents": agents,
        "issues": [
            {"id": i.get("id"), "status": i.get("status"), "assignee": i.get("assignee"), "tags": i.get("tags") or [], "needs": i.get("needs") or [], "title": i.get("title")}
            for i in raw_issues[:40]
        ],
    }


def format_room_markdown(snap: dict[str, Any]) -> str:
    """Render a concise, scannable Room Snapshot for the Editor's wake prompt."""
    c, trunk, ed = snap.get("counts") or {}, snap.get("trunk") or {}, snap.get("last_edition") or {}
    branch = trunk.get("branch", "main")
    lines = [
        "## Live Room Snapshot (Ground Truth — Already Fetched)",
        f"- **Tick:** {snap.get('tick', 0)} | **Ended:** {snap.get('ended', False)} | "
        f"**Trunk (`{branch}`):** `{trunk.get('head') or 'seed'}` | "
        f"**Issues:** {c.get('issues_closed', 0)}/{c.get('issues_total', 0)} closed | "
        f"**Unmerged branches:** {c.get('unmerged_branches', 0)} | **Conflicts:** {c.get('conflicts', 0)}",
    ]

    if ed.get("version"):
        ch = snap.get("changes_since_edition") or {}
        lines.append(
            f"- **Since your last edition (v{ed['version']} at seq #{ed['seq']}):** "
            f"+{len(ch.get('landed') or ())} landed, +{len(ch.get('conflicts') or ())} conflicts, "
            f"+{len(ch.get('issues_closed') or ())} issues closed, +{ch.get('messages_count', 0)} messages"
        )
        lines.extend(f"  - Landed `{ld['sha']}` by `{ld['by']}` on `{ld['branch']}`" for ld in (ch.get("landed") or ())[-5:])

    if files := (trunk.get("files") or ()):
        lines.append(f"\n### Files Actually on `{branch}` (Exact Line Counts)")
        lines.extend(f"- `{f['path']}` ({f['lines']} LOC)" if f.get("lines") is not None else f"- `{f['path']}` ({f['bytes']} B)" for f in files[:35])

    if commits := (trunk.get("recent_commits") or ()):
        lines.append(f"\n### Recent Landed Commits on `{branch}`")
        for cm in commits[:10]:
            fstr = f" [{', '.join(cm['files'][:4])}]" if cm.get("files") else ""
            lines.append(f"- `{cm['short']}` by `{cm['author']}` (+{cm['add']}/-{cm['del']}){fstr}: {cm['subject']}")

    if unmerged := [b for b in (snap.get("branches") or ()) if not b.get("merged")]:
        lines.append("\n### Unmerged Worker Branches (Not on Main Yet)")
        for b in unmerged:
            fstr = ", ".join(b["changed_files"][:6]) or "(no diff)"
            lines.append(f"- `{b['agent']}` (`{b['short']}`, +{b['ahead']} ahead / -{b['behind']} behind): {b['subject']} — files: {fstr}")

    for ename, edata in sorted((snap.get("ext_summaries") or {}).items()):
        if not isinstance(edata, dict) or not edata:
            continue
        title = str(edata.get("title") or ename)
        lines.append(f"\n### {title}")
        if edata.get("summary") and str(edata["summary"]) not in title:
            lines.append(str(edata["summary"]))
        lines.extend(f"- {item}" for item in list(edata.get("lines") or edata.get("items") or ())[:12])

    if workers := [a for a in (snap.get("agents") or ()) if a.get("role") != "editor"]:
        lines.append("\n### Workers")
        lines.extend(f"- `{w['name']}` ({w['state']}, turn {w['turn']})" for w in workers)

    if issues := (snap.get("issues") or ()):
        lines.append("\n### Issues")
        for iss in issues[:20]:
            tags = f" [{','.join(iss['tags'])}]" if iss.get("tags") else ""
            who = f" @{iss['assignee']}" if iss.get("assignee") else ""
            lines.append(f"- `{iss['id']}` ({iss['status']}{who}){tags}: {iss['title']}")

    return "\n".join(lines)
