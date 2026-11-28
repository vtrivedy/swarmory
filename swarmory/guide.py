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
    if tag == "str":
        return f"str(<={spec[1]}B)"
    return str(tag)


def _collect_verbs(extensions: Iterable[Any], verbs: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if verbs is not None:
        return dict(verbs)
    out: dict[str, dict[str, Any]] = {}
    for ext in extensions:
        ename = getattr(ext, "name", "")
        for vname, schema in (getattr(ext, "verbs", None) or {}).items():
            full = vname if "." in vname else f"{ename}.{vname}"
            out[full] = dict(schema)
    return out


def generate_guide(
    seat: dict[str, Any],
    *,
    extensions: Iterable[Any] = (),
    verbs: dict[str, dict[str, Any]] | None = None,
    mission: dict[str, Any] | None = None,
    design: dict[str, Any] | None = None,
) -> str:
    """Render a seat's Markdown guide driven purely by active extensions and optional private_prompt."""
    ext_list = list(extensions)
    ext_names = {getattr(e, "name", str(e)) for e in ext_list}
    if design and not ext_names:
        for entry in design.get("extension") or ():
            if isinstance(entry, dict) and entry.get("use"):
                ext_names.add(str(entry["use"]))

    all_verbs = _collect_verbs(ext_list, verbs)
    allowed = seat.get("verbs")
    name = str(seat["name"])
    group = str(seat.get("group", "all"))

    lines = [
        f"# Swarmory Seat Guide: {name}",
        "",
        f"- Group: `{group}`",
    ]
    if seat.get("model"):
        lines.append(f"- Model: `{seat['model']}`")
    if seat.get("role"):
        lines.append(f"- Role: {seat['role']}")

    if private_prompt := (seat.get("private_prompt") or "").strip():
        lines += ["", "## Private Instructions", "", private_prompt]

    targets = (mission or {}).get("target") or ()
    if targets:
        lines += ["", "## Targets", ""]
        for t in targets:
            paths = ", ".join(t.get("paths") or ["*"])
            needs = f" needs={','.join(t['needs'])}" if t.get("needs") else ""
            lines.append(
                f"- `{t['id']}`: metric={t.get('metric', 'pass')} better={t.get('better', 'higher')} "
                f"landing={t.get('landing', 'replace')} paths=[{paths}]{needs}"
            )

    if "git_repo" in ext_names:
        lines += [
            "",
            "## Git Workspace",
            "",
            f"- Push commits to your seat ref: `git push origin HEAD:refs/seats/{name}/head`",
        ]
        if "git.land" in all_verbs and (allowed is None or "git.land" in allowed):
            lines.append("- Land a commit onto `main`: `swarmory act git.land --commit <commit> [--branch main]`")

    enabled = [(v, sc) for v, sc in sorted(all_verbs.items()) if allowed is None or v in allowed]
    if enabled:
        lines += ["", "## Coordination Verbs", ""]
        for verb, schema in enabled:
            flags = " ".join(
                f"[--{k} <{_fmt_spec(sp)}>]" if sp[0] == "opt" else f"--{k} <{_fmt_spec(sp)}>"
                for k, sp in schema.items()
            )
            flag_part = f" {flags}" if flags else ""
            lines.append(f"- `swarmory act {verb}{flag_part} [--to AUDIENCE] [--on SEQ]`")

    rules: list[str] = []
    for ext in ext_list:
        doc = (getattr(ext, "__doc__", None) or type(ext).__doc__ or "").strip()
        if doc:
            first_line = doc.splitlines()[0].strip()
            rules.append(f"- **{getattr(ext, 'name', type(ext).__name__)}**: {first_line}")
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
    """Write per-seat guides to `<folder>/guides/<seat>.md` and return `{seat: sha256}`."""
    ext_list = list(extensions)
    gdir = Path(folder) / "guides"
    gdir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for seat in seats:
        text = generate_guide(seat, extensions=ext_list, verbs=verbs, mission=mission, design=design)
        dest = gdir / f"{seat['name']}.md"
        dest.write_text(text, encoding="utf-8")
        hashes[str(seat["name"])] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return hashes
