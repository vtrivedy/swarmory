"""Schema-driven per-seat command guide generator (hashed into cid)."""
import hashlib
from pathlib import Path


def _fmt_spec(spec: tuple) -> str:
    tag = spec[0]
    if tag == "opt":
        return f"optional {_fmt_spec(spec[1])}"
    if tag == "list":
        return f"comma-list[{_fmt_spec(spec[1])}, max {spec[2]}]"
    if tag == "enum":
        return "|".join(spec[1])
    if tag == "int":
        return f"int({spec[1]}..{spec[2]})"
    if tag == "str":
        return f"str(<={spec[1]}B)"
    return tag


def generate_guide(seat: dict, mission: dict, acts: dict, plugins: list[dict], registry: dict = None) -> str:
    allowed = seat.get("verbs")
    lines = [
        f"# Swarmory Seat Guide: {seat['name']}",
        "",
        f"- Group: `{seat['cell']}`",
        f"- Line: `{seat['line']}`",
    ]
    if seat.get("role"):
        lines.append(f"- Role: {seat['role']}")
    lines += ["", "## Targets", ""]
    for t in mission.get("target", ()):
        paths = ", ".join(t.get("paths") or ["*"])
        needs = f" needs={','.join(t['needs'])}" if t.get("needs") else ""
        lines.append(f"- `{t['id']}`: metric={t.get('metric', 'pass')} better={t.get('better', 'higher')} "
                     f"landing={t.get('landing', 'replace')} paths=[{paths}]{needs}")
    lines += [
        "", "## Core Commands", "",
        f"- Push your commit: `git push origin HEAD:refs/heads/seat/{seat['name']}`",
        "- Submit for grading: `swarmory submit <target> [--note TEXT]`",
    ]
    enabled = [(v, sc) for v, sc in sorted(acts.items()) if allowed is None or v in allowed]
    if enabled:
        lines += ["", "## Coordination Verbs", ""]
        for verb, schema in enabled:
            p, v = verb.split(".", 1)
            flags = " ".join(
                f"[--{k} <{_fmt_spec(sp)}>]" if sp[0] == "opt" else f"--{k} <{_fmt_spec(sp)}>"
                for k, sp in schema.items()
            )
            lines.append(f"- `swarmory {p} {v} {flags} [--to AUDIENCE] [--on ORDINAL]`")
    rules = []
    if registry is not None:
        for pl in plugins:
            fn = registry.get(pl.get("use", ""))
            doc = (fn.__doc__ or "").strip() if fn else ""
            if doc:
                params = {k: v for k, v in pl.items() if k != "use"}
                try:
                    rules.append(f"- **{pl['use']}**: {doc.format(**params)}")
                except (KeyError, ValueError):
                    rules.append(f"- **{pl['use']}**: {doc}")
    if rules:
        lines += ["", "## Active Rules", "", *rules]
    return "\n".join(lines) + "\n"


def write_guides(folder: Path, mission: dict, design: dict, acts: dict, seats: list[dict], registry: dict = None) -> dict[str, str]:
    gdir = folder / "guides"
    gdir.mkdir(parents=True, exist_ok=True)
    plugins = design.get("plugin") or []
    hashes = {}
    for s in seats:
        if s["name"] == "judge":
            continue
        text = generate_guide(s, mission, acts, plugins, registry)
        (gdir / f"{s['name']}.md").write_text(text)
        hashes[s["name"]] = hashlib.sha256(text.encode()).hexdigest()
    return hashes
