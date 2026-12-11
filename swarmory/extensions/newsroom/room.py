"""Live Room Snapshot: deterministic $0 ground truth shared by Editor, Reporters, and Viewer."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import threading
from typing import Any

from swarmory.extensions.jobs import summarize_jobs_list

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
_BINARY_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".pyc", ".db", ".sqlite", ".bin", ".zip")
_GIT_ROOM_CACHE: dict[tuple[str, str, tuple[str, ...] | None], tuple[str, dict[str, Any]]] = {}
_GIT_ROOM_CACHE_LOCK = threading.Lock()
_MAX_GIT_CACHE = 16


def _git(store: Path, *args: str, timeout: float = 5.0) -> str | None:
    try:
        p = subprocess.run(
            ["git", "-c", "core.quotepath=false", "--git-dir", str(store), *args],
            env=GIT_ENV,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _batch_blob_line_counts(store: Path, shas: list[str], timeout: float = 5.0) -> dict[str, int]:
    """Count lines for many git blobs in a single `git cat-file --batch` subprocess."""
    if not shas:
        return {}
    unique = list(dict.fromkeys(shas))
    payload = ("\n".join(unique) + "\n").encode("ascii")
    try:
        p = subprocess.run(
            ["git", "--git-dir", str(store), "cat-file", "--batch"],
            input=payload,
            env=GIT_ENV,
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if p.returncode != 0:
        return {}
    buf = p.stdout
    pos, n = 0, len(buf)
    counts: dict[str, int] = {}
    for sha in unique:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        hdr = buf[pos:nl].decode("ascii", errors="replace").split()
        pos = nl + 1
        if len(hdr) >= 3 and hdr[2].isdigit():
            size = int(hdr[2])
            if pos + size > n:
                break
            if hdr[1] == "blob":
                blob = buf[pos : pos + size]
                if b"\x00" not in blob:
                    counts[sha] = blob.count(b"\n") + int(bool(blob) and not blob.endswith(b"\n"))
            pos += size + 1  # trailing newline after object body
    return counts


def _git_room_state(
    store: Path,
    default_branch: str = "main",
    *,
    allowed_agents: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    if not store.is_dir():
        return {"has_git": False, "trunk": {}, "branches": []}
    raw_refs = _git(store, "for-each-ref", "--format=%(refname)\x1f%(objectname)\x1f%(committerdate:unix)\x1f%(authorname)\x1f%(subject)") or ""
    allowed_key = tuple(sorted(allowed_agents)) if allowed_agents is not None else None
    cache_key = (str(store.resolve()), default_branch, allowed_key)
    with _GIT_ROOM_CACHE_LOCK:
        cached = _GIT_ROOM_CACHE.get(cache_key)
        if cached is not None and cached[0] == raw_refs:
            return copy.deepcopy(cached[1])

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
            ag = ref.removeprefix("refs/agents/").removesuffix("/head")
            if allowed_agents is None or ag in allowed_agents:
                agent_refs[ag] = info

    trunk_branch = default_branch if (allowed_agents is not None or default_branch in heads) else next(iter(heads), default_branch)
    trunk_sha = (heads.get(trunk_branch) or {}).get("sha") or ""
    trunk_files, recent_commits, branches = [], [], []
    if trunk_sha:
        raw_entries: list[tuple[str, str, int, bool]] = []
        shas_to_count: list[str] = []
        ls_raw = _git(store, "ls-tree", "-r", "-l", "-z", trunk_sha) or ""
        for ln in [rec for rec in ls_raw.split("\x00") if rec][:60]:
            if "\t" not in ln or len(toks := ln.split("\t", 1)[0].split()) < 4:
                continue
            fpath = ln.split("\t", 1)[1]
            obj_type = toks[1]
            size = int(toks[3]) if toks[3].isdigit() else 0
            bsha = toks[2]
            countable = obj_type == "blob" and size <= 200_000 and not fpath.lower().endswith(_BINARY_EXTS)
            raw_entries.append((fpath, bsha, size, countable))
            if countable:
                shas_to_count.append(bsha)
        loc_map = _batch_blob_line_counts(store, shas_to_count)
        for fpath, bsha, size, countable in raw_entries:
            trunk_files.append({"path": fpath, "bytes": size, "lines": loc_map.get(bsha) if countable else None})

        rev = f"{seed_sha}..refs/heads/{trunk_branch}" if seed_sha else f"refs/heads/{trunk_branch}"
        log_out = _git(store, "log", "-n15", "--first-parent", "--diff-merges=first-parent", "--format=\x1e%H%x1f%an%x1f%ct%x1f%s", "--numstat", "-z", rev) or ""
        for blk in log_out.split("\x1e"):
            if not blk:
                continue
            recs = blk.split("\x00")
            if len(hdr := recs[0].split("\x1f", 3)) < 4:
                continue
            files, add_tot, del_tot = [], 0, 0
            idx = 1
            while idx < len(recs):
                entry = recs[idx].lstrip("\n")
                idx += 1
                if not entry:
                    continue
                p = entry.split("\t", 2)
                if len(p) != 3:
                    continue
                add_tot += int(p[0]) if p[0].isdigit() else 0
                del_tot += int(p[1]) if p[1].isdigit() else 0
                if p[2]:
                    files.append(p[2])
                elif idx + 1 < len(recs):
                    files.append(recs[idx + 1])
                    idx += 2
            recent_commits.append({"sha": hdr[0], "short": hdr[0][:8], "author": hdr[1], "ts": int(hdr[2]) if hdr[2].isdigit() else 0, "subject": hdr[3], "files": files[:12], "add": add_tot, "del": del_tot})

        for ag, ainfo in sorted(agent_refs.items()):
            asha = ainfo["sha"]
            counts = (_git(store, "rev-list", "--left-right", "--count", f"{trunk_sha}...{asha}") or "").strip().split()
            behind = int(counts[0]) if len(counts) >= 1 and counts[0].isdigit() else 0
            ahead = int(counts[1]) if len(counts) >= 2 and counts[1].isdigit() else 0
            changed: list[str] = []
            if ahead > 0:
                base_ref = (_git(store, "merge-base", trunk_sha, asha) or "").strip() or trunk_sha
                diff_out = _git(store, "diff", "--name-only", "-z", f"{base_ref}..{asha}") or ""
                changed = [x for x in diff_out.split("\x00") if x][:20]
            branches.append({"agent": ag, "sha": asha, "short": asha[:8], "ts": ainfo["ts"], "subject": ainfo["subject"], "ahead": ahead, "behind": behind, "merged": ahead == 0, "changed_files": changed})

    result = {
        "has_git": True, "seed": seed_sha[:8] if seed_sha else None,
        "trunk": {"branch": trunk_branch, "head": trunk_sha[:8] if trunk_sha else None, "head_full": trunk_sha or None, "files": trunk_files, "recent_commits": recent_commits},
        "branches": branches,
    }
    with _GIT_ROOM_CACHE_LOCK:
        if len(_GIT_ROOM_CACHE) >= _MAX_GIT_CACHE:
            _GIT_ROOM_CACHE.pop(next(iter(_GIT_ROOM_CACHE)))
        _GIT_ROOM_CACHE[cache_key] = (raw_refs, result)
    return copy.deepcopy(result)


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
    except (OSError, ValueError):
        return {}


def _find_last_edition(sections: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    ed_sec = sections.get("newsroom") if isinstance(sections.get("newsroom"), dict) else {}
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
        if ev.get("kind") != "newsroom.published":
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


def _collect_notes(sections: dict[str, Any], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    nr_sec = sections.get("newsroom") if isinstance(sections.get("newsroom"), dict) else None
    if nr_sec is not None and isinstance(nr_sec.get("notes"), list):
        return [dict(n) for n in nr_sec["notes"] if isinstance(n, dict)]
    out: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("kind") != "newsroom.note_recorded":
            continue
        b = ev.get("body") or {}
        out.append({
            "beat": b.get("beat") or "general",
            "status": b.get("status") or "done",
            "what": b.get("what") or "",
            "why": b.get("why") or "",
            "proof": b.get("proof") or "",
            "caveat": b.get("caveat"),
            "by": b.get("by") or ev.get("by"),
            "seq": int(ev.get("seq") or 0),
            "ts": ev.get("ts"),
        })
    return out


def _collect_local_beats(sections: dict[str, Any], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ("slug", "title", "beat", "status", "version", "by", "seq", "ts", "summary", "delta", "format")
    nr_sec = sections.get("newsroom") if isinstance(sections.get("newsroom"), dict) else None
    if nr_sec is not None and isinstance(nr_sec.get("interfaces"), list):
        return [
            {k: p.get(k) for k in keys}
            for p in nr_sec["interfaces"]
            if isinstance(p, dict) and (p.get("scope") or "global") == "local"
        ]
    by_slug: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("kind") != "newsroom.published":
            continue
        b = ev.get("body") or {}
        if (b.get("scope") or "global") != "local" or not (slug := b.get("slug")):
            continue
        prev = by_slug.get(slug)
        ver = int(b.get("version") or (int(prev["version"]) + 1 if prev else 1))
        by_slug[slug] = {
            "slug": slug, "title": b.get("title") or slug, "beat": b.get("beat"),
            "status": b.get("status") or "live", "version": ver,
            "by": b.get("by") or ev.get("by"), "seq": int(ev.get("seq") or 0), "ts": ev.get("ts"),
            "summary": b.get("summary"), "delta": b.get("delta"), "format": b.get("format") or "markdown",
        }
    return sorted(by_slug.values(), key=lambda p: (-int(p.get("seq") or 0), str(p.get("slug") or "")))


def build_room_snapshot(
    run_dir: Path,
    summary: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    default_branch: str = "main",
    ext_summaries: dict[str, dict[str, Any]] | None = None,
    allowed_agents: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Build a compact deterministic Room Snapshot for Editor, Reporters, and Viewer."""
    sections = summary.get("sections") or {}
    git_state = _git_room_state(run_dir / "store.git", default_branch=default_branch, allowed_agents=allowed_agents)

    last_edition = _find_last_edition(sections, events)
    last_edition_seq = int(last_edition.get("seq") or 0)
    notes = _collect_notes(sections, events)
    local_beats = _collect_local_beats(sections, events)

    total_conflicts = 0
    since_lands, since_conflicts, since_issues_closed, since_messages, since_notes, since_local_beats = [], [], [], [], [], []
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
        elif kind == "newsroom.note_recorded":
            since_notes.append({"seq": seq, "ts": ev.get("ts"), "by": b.get("by") or ev.get("by"), "beat": b.get("beat"), "status": b.get("status") or "done", "what": str(b.get("what") or "")[:140]})
        elif kind == "newsroom.published" and (b.get("scope") or "global") == "local":
            since_local_beats.append({"seq": seq, "ts": ev.get("ts"), "by": b.get("by") or ev.get("by"), "slug": b.get("slug"), "beat": b.get("beat"), "title": b.get("title")})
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
            "issues_closed": since_issues_closed[-10:], "notes": since_notes[-10:],
            "local_beats": since_local_beats[-10:],
            "messages_count": len(since_messages), "recent_messages": since_messages[-8:],
        },
        "counts": {
            "landed": len((git_state.get("trunk") or {}).get("recent_commits") or ()),
            "unmerged_branches": sum(1 for b in (git_state.get("branches") or ()) if not b.get("merged")),
            "conflicts": total_conflicts, "issues_open": len(raw_issues) - issues_closed,
            "issues_closed": issues_closed, "issues_total": len(raw_issues),
            "notes": len(notes),
            "rejected_notes": sum(1 for n in notes if n.get("status") == "rejected"),
            "local_beats": len(local_beats),
            "jobs_total": int(jobs_summary.get("total") or 0), "jobs_passed": int(jobs_summary.get("passed") or 0),
            "jobs_failed": int(jobs_summary.get("failed") or 0), "jobs_active": int(jobs_summary.get("active") or 0),
        },
        **git_state,
        "notes": notes[-40:],
        "local_beats": local_beats,
        "jobs": {k: jobs_summary.get(k) for k in ("total", "active", "passed", "failed", "by_path")},
        "ext_summaries": ext_map, "agents": agents,
        "issues": [
            {"id": i.get("id"), "status": i.get("status"), "assignee": i.get("assignee"), "tags": i.get("tags") or [], "needs": i.get("needs") or [], "title": i.get("title")}
            for i in raw_issues[:40]
        ],
    }


def format_room_markdown(snap: dict[str, Any]) -> str:
    """Render a concise, scannable Room Snapshot for Editor and Reporter wake prompts."""
    c = snap.get("counts") or {}
    ed = snap.get("last_edition") or {}
    has_git = bool(snap.get("has_git"))
    trunk = snap.get("trunk") or {}
    branch = trunk.get("branch", "main")

    header_bits = [f"**Tick:** {snap.get('tick', 0)}", f"**Ended:** {snap.get('ended', False)}"]
    if has_git:
        header_bits.append(f"**Trunk (`{branch}`):** `{trunk.get('head') or 'seed'}`")
        header_bits.append(f"**Active branches:** {c.get('unmerged_branches', 0)}")
        if c.get("conflicts", 0):
            header_bits.append(f"**Conflicts:** {c['conflicts']}")
    if c.get("notes", 0):
        rej = f" ({c['rejected_notes']} rejected)" if c.get("rejected_notes") else ""
        header_bits.append(f"**Notes:** {c['notes']}{rej}")
    if c.get("local_beats", 0):
        header_bits.append(f"**Local beats:** {c['local_beats']}")
    if c.get("issues_total", 0):
        header_bits.append(f"**Issues:** {c.get('issues_closed', 0)}/{c.get('issues_total', 0)} closed")

    lines = [
        "## Live Room Snapshot (Ground Truth)",
        "- " + " | ".join(header_bits),
    ]

    if ed.get("version"):
        ch = snap.get("changes_since_edition") or {}
        delta_bits: list[str] = []
        if has_git:
            delta_bits.append(f"+{len(ch.get('landed') or ())} landed")
            if ch.get("conflicts"):
                delta_bits.append(f"+{len(ch['conflicts'])} conflicts")
        if ch.get("notes"):
            delta_bits.append(f"+{len(ch['notes'])} notes")
        if ch.get("local_beats"):
            delta_bits.append(f"+{len(ch['local_beats'])} local beats")
        if ch.get("issues_closed"):
            delta_bits.append(f"+{len(ch['issues_closed'])} issues closed")
        delta_bits.append(f"+{ch.get('messages_count', 0)} messages")
        lines.append(f"- **Since last edition (v{ed['version']} at seq #{ed['seq']}):** {', '.join(delta_bits)}")
        if has_git:
            lines.extend(f"  - Landed `{ld['sha']}` by `{ld['by']}` on `{ld['branch']}`" for ld in (ch.get("landed") or ())[-5:])

    if local_beats := (snap.get("local_beats") or ()):
        lines.append("\n### Local Beats")
        for lb in local_beats[:16]:
            beat_tag = f" [beat:{lb['beat']}]" if lb.get("beat") and lb["beat"] != lb.get("slug") else ""
            summ = f": {lb['summary']}" if lb.get("summary") else ""
            dlt = f" (delta: {lb['delta']})" if lb.get("delta") else ""
            lines.append(f"- `{lb['slug']}`{beat_tag} (v{lb.get('version', 1)}, {lb.get('status', 'live')}, by `{lb.get('by')}`) — **{lb.get('title')}**{summ}{dlt}")

    if notes := (snap.get("notes") or ()):
        lines.append("\n### Worker Notes & Receipts")
        grouped: dict[str, list[dict[str, Any]]] = {}
        for n in notes[-30:]:
            grouped.setdefault(str(n.get("beat") or "general"), []).append(n)
        for beat, items in grouped.items():
            lines.append(f"#### Beat: `{beat}`")
            for n in items:
                parts = [f"({n.get('status') or 'done'}, by `{n.get('by')}`): {n.get('what')}"]
                if n.get("why"):
                    parts.append(f"why: {n['why']}")
                if n.get("proof"):
                    parts.append(f"proof: {n['proof']}")
                if n.get("caveat"):
                    parts.append(f"caveat: {n['caveat']}")
                lines.append("- " + " | ".join(parts))

    if has_git:
        if active_branches := [b for b in (snap.get("branches") or ()) if not b.get("merged")]:
            lines.append("\n### Active Worker Branches")
            for b in active_branches:
                fstr = ", ".join(b["changed_files"][:6]) or "(no diff)"
                lines.append(f"- `{b['agent']}` (`{b['short']}`, +{b['ahead']} ahead / -{b['behind']} behind `{branch}`): {b['subject']} | files: {fstr}")

        if files := (trunk.get("files") or ()):
            lines.append(f"\n### Trunk Files (`{branch}`)")
            lines.extend(f"- `{f['path']}` ({f['lines']} LOC)" if f.get("lines") is not None else f"- `{f['path']}` ({f['bytes']} B)" for f in files[:35])

        if commits := (trunk.get("recent_commits") or ()):
            lines.append(f"\n### Recent Trunk Commits (`{branch}`)")
            for cm in commits[:10]:
                fstr = f" [{', '.join(cm['files'][:4])}]" if cm.get("files") else ""
                lines.append(f"- `{cm['short']}` by `{cm['author']}` (+{cm['add']}/-{cm['del']}){fstr}: {cm['subject']}")

    for ename, edata in sorted((snap.get("ext_summaries") or {}).items()):
        if not isinstance(edata, dict) or not edata:
            continue
        title = str(edata.get("title") or ename)
        lines.append(f"\n### {title}")
        if edata.get("summary") and str(edata["summary"]) not in title:
            lines.append(str(edata["summary"]))
        lines.extend(f"- {item}" for item in list(edata.get("lines") or edata.get("items") or ())[:12])

    if agents := [a for a in (snap.get("agents") or ()) if a.get("role") != "editor"]:
        lines.append("\n### Team")
        for w in agents:
            role_txt = f"{w['role']}, " if w.get("role") and w["role"] != "worker" else ""
            lines.append(f"- `{w['name']}` ({role_txt}{w['state']}, turn {w['turn']})")

    if issues := (snap.get("issues") or ()):
        lines.append("\n### Issues")
        for iss in issues[:20]:
            tags = f" [{','.join(iss['tags'])}]" if iss.get("tags") else ""
            who = f" @{iss['assignee']}" if iss.get("assignee") else ""
            lines.append(f"- `{iss['id']}` ({iss['status']}{who}){tags}: {iss['title']}")

    return "\n".join(lines)
