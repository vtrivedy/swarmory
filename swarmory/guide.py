"""Extension-driven per-seat command guide renderer (with optional private_prompt)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable


def _fmt_spec(spec: tuple[Any, ...]) -> str:
    tag = spec[0]
    if tag == "opt":
        return f"optional {_fmt_spec(spec[1])}"
    if tag == "list":
        return f"comma-list[{_fmt_spec(spec[1])}, max {spec[2]}]"
    if tag == "enum":
        return "|".join(str(x) for x in spec[1])
    if tag in ("int", "float"):
        return f"{tag}({spec[1]}..{spec[2]})"
    return f"str(<={spec[1]}B)" if tag == "str" else str(tag)


def _collect_verbs(extensions: Iterable[Any], verbs: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if verbs is not None:
        return dict(verbs)
    out: dict[str, dict[str, Any]] = {}
    for ext in extensions:
        ename = getattr(ext, "name", "")
        for vname, schema in (getattr(ext, "verbs", None) or {}).items():
            out[vname if "." in vname else f"{ename}.{vname}"] = dict(schema)
    return out


def generate_guide(
    seat: dict[str, Any],
    *,
    extensions: Iterable[Any] = (),
    verbs: dict[str, dict[str, Any]] | None = None,
    mission: dict[str, Any] | None = None,
    design: dict[str, Any] | None = None,
    seats: Iterable[dict[str, Any] | str] | None = None,
) -> str:
    """Render a seat's Markdown guide driven purely by active extensions, group teammates, and optional private_prompt."""
    ext_list = list(extensions)
    ext_names = {getattr(e, "name", str(e)) for e in ext_list}
    if design and not ext_names:
        ext_names = {str(e["use"]) for e in (design.get("extension") or ()) if isinstance(e, dict) and e.get("use")}

    all_verbs = _collect_verbs(ext_list, verbs)
    allowed, name, group = seat.get("verbs"), str(seat["name"]), str(seat.get("group", "all"))
    lines = [f"# Swarmory Seat Guide: {name}", "", f"- Group: `{group}`"]
    if seat.get("model"):
        lines.append(f"- Model: `{seat['model']}`")
    if seat.get("role"):
        lines.append(f"- Role: {seat['role']}")

    # List teammates in the same group (preserves SUTVA under embargo)
    raw_seats = list(seats) if seats is not None else list((design or {}).get("seat") or (design or {}).get("seats") or ())
    teammates: list[str] = []
    for s in raw_seats:
        if isinstance(s, str):
            if s != name:
                teammates.append(f"`{s}`")
        elif isinstance(s, dict):
            sname = str(s.get("name") or "")
            sgrp = str(s.get("group") or "all")
            if sname and sname != name and sgrp == group:
                meta = [x for x in (s.get("model"), s.get("role")) if x]
                teammates.append(f"`{sname}` ({', '.join(str(x) for x in meta)})" if meta else f"`{sname}`")
    if teammates:
        lines.append(f"- Teammates in `{group}` ({len(teammates)}): {', '.join(teammates)}")

    lines += [
        "",
        "## Your Sandbox & Coordination",
        "",
        "- Coordinate with your teammates in `#general` (or DMs via `--to <teammate>`) and claim work before editing so you don't duplicate effort.",
        "- Your sandbox holds **no** external API keys, GitHub credentials, Docker daemon, or Modal tokens. Do not run `docker`, `modal`, `harbor`, or `gh` directly, and do not inspect/print git remote URLs.",
    ]
    if "git_repo" in ext_names:
        lines.append("- The only git remote is `origin` (managed by Swarmory's credential helper).")
    if "jobs" in ext_names:
        lines.append("- Queue Harbor or containerized verification jobs through `swarmory act jobs.run` instead of running containers locally.")

    if private_prompt := (seat.get("private_prompt") or "").strip():
        lines += ["", "## Private Instructions", "", private_prompt]

    if targets := (mission or {}).get("target") or ():
        lines += ["", "## Targets", ""]
        for t in targets:
            paths = ", ".join(t.get("paths") or ["*"])
            needs = f" needs={','.join(t['needs'])}" if t.get("needs") else ""
            lines.append(
                f"- `{t['id']}`: metric={t.get('metric', 'pass')} better={t.get('better', 'higher')} "
                f"landing={t.get('landing', 'replace')} paths=[{paths}]{needs}"
            )

    if "git_repo" in ext_names:
        lines += ["", "## Git Workspace", "", f"- Push commits to your seat ref: `git push origin HEAD:refs/seats/{name}/head`"]
        if "git.land" in all_verbs and (allowed is None or "git.land" in allowed):
            lines.append("- Land a commit onto `main`: `swarmory act git.land --commit <commit> [--branch main]`")

    if enabled := [(v, sc) for v, sc in sorted(all_verbs.items()) if allowed is None or v in allowed]:
        lines += ["", "## Coordination Verbs", ""]
        for verb, schema in enabled:
            flags = " ".join(f"[--{k} <{_fmt_spec(sp)}>]" if sp[0] == "opt" else f"--{k} <{_fmt_spec(sp)}>" for k, sp in schema.items())
            lines.append(f"- `swarmory act {verb}{' ' + flags if flags else ''} [--to AUDIENCE] [--on SEQ]`")

    rules = [
        f"- **{getattr(ext, 'name', type(ext).__name__)}**: {doc.splitlines()[0].strip()}"
        for ext in ext_list
        if (doc := (getattr(ext, "__doc__", None) or type(ext).__doc__ or "").strip())
    ]
    if rules:
        lines += ["", "## Active Extensions", "", *rules]
    return "\n".join(lines) + "\n"


def write_guides(
    folder: Path | str,
    seats: Iterable[dict[str, Any]],
    *,
    extensions: Iterable[Any] = (),
    verbs: dict[str, dict[str, Any]] | None = None,
    mission: dict[str, Any] | None = None,
    design: dict[str, Any] | None = None,
) -> dict[str, str]:
    ext_list = list(extensions)
    gdir = Path(folder) / "guides"
    gdir.mkdir(parents=True, exist_ok=True)
    seat_list = list(seats)
    hashes: dict[str, str] = {}
    for seat in seat_list:
        text = generate_guide(seat, extensions=ext_list, verbs=verbs, mission=mission, design=design, seats=seat_list)
        (gdir / f"{seat['name']}.md").write_text(text, encoding="utf-8")
        hashes[str(seat["name"])] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return hashes
