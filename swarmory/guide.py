"""Extension-driven per-agent command guide renderer and mission skill discovery."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

_YAML_BLOCK_MARKERS = ("|", ">", "|-", ">-", "|+", ">+")
SKILL_SEARCH_ROOTS = ("skills", ".agents/skills")


def parse_frontmatter(text: str) -> dict[str, str]:
    """Parse top-level YAML frontmatter keys from a SKILL.md file (stdlib only)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, list[str]] = {}
    key: str | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if key and line[:1] in (" ", "\t"):
            meta[key].append(line.strip())
        elif ":" in line:
            k, _, val = line.partition(":")
            key, val = k.strip(), val.strip()
            meta[key] = [] if val in _YAML_BLOCK_MARKERS else [val]
    return {
        k: (v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"" else v)
        for k, parts in meta.items()
        for v in (" ".join(p for p in parts if p),)
    }


def discover_skills(work: Path | str) -> list[tuple[str, str, str]]:
    """Discover mission skills in `work/skills/*/SKILL.md` and `work/.agents/skills/*/SKILL.md`."""
    root = Path(work)
    found: dict[str, tuple[str, str, str]] = {}
    for rel_dir in SKILL_SEARCH_ROOTS:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for skill_md in sorted(base.glob("*/SKILL.md")):
            if not skill_md.is_file():
                continue
            folder = skill_md.parent.name
            meta = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
            found[folder] = (f"{rel_dir}/{folder}/SKILL.md", meta.get("name") or folder, meta.get("description") or "")
    return [found[k] for k in sorted(found)]


def format_skills_section(skills: Iterable[tuple[str, str, str]]) -> str:
    """Format discovered mission skills as a concise Markdown section."""
    items = list(skills)
    if not items:
        return ""
    lines = [
        "## Mission Skills", "",
        "These mission skills are installed in your workspace. Before designing, building, or reviewing, **read every relevant `SKILL.md` and any linked `references/*.md` files** and follow them:", "",
    ]
    for rel_path, name, desc in items:
        lines.append(f"- **`{name}`** (`{rel_path}`){f': {desc}' if desc else ''}")
    return "\n".join(lines)


def _field_hint(name: str, spec: Any) -> str:
    """Compact MCP body hint. The actions view has the full schema."""
    if isinstance(spec, dict):
        t = spec.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), "any")
        if "enum" in spec:
            return f"{name}={'|'.join(map(str, spec['enum']))}"
        if t == "array":
            return f"{name}[]"
        if t in ("integer", "number"):
            lo, hi = spec.get("minimum"), spec.get("maximum")
            rng = f"({'' if lo is None else lo}..{'' if hi is None else hi})" if (lo is not None or hi is not None) else ""
            return f"{name} {t}{rng}"
        return name if t in (None, "string") else f"{name} {t}"
    if spec[0] == "opt":
        return _field_hint(name + "?", spec[1])
    if spec[0] == "list":
        return f"{name}[]"
    if spec[0] == "enum":
        return f"{name}={'|'.join(map(str, spec[1]))}"
    if spec[0] in ("int", "float"):
        return f"{name} {spec[0]}({spec[1]}..{spec[2]})"
    return name if spec[0] == "str" else f"{name} {spec[0]}"


class _MinimalGuideView:
    """Fallback RunView when `generate_guide` is called without a live Runtime."""

    def __init__(self, agent: dict[str, Any], ext_list: list[Any], raw_agents: list[Any], verbs: dict[str, Any]) -> None:
        self.viewer_agent = str(agent["name"])
        self._verbs = verbs
        self.viewer_team = str(agent.get("team", "default"))
        self._exts = {getattr(e, "name", ""): e for e in ext_list}
        self.agents = tuple(sorted({
            a if isinstance(a, str) else str(a.get("name") or "")
            for a in raw_agents if (isinstance(a, str) and a) or (isinstance(a, dict) and a.get("name"))
        } | {self.viewer_agent}))
        self.teams = (self.viewer_team,)

    def can_act(self, agent: str, action: str) -> bool:
        return agent == self.viewer_agent and action in self._verbs

    def has_ext(self, name: str) -> bool:
        return name in self._exts

    def ext(self, name: str) -> Any:
        return self._exts.get(name)


def generate_guide(
    agent: dict[str, Any],
    *,
    extensions: Iterable[Any] = (),
    design: dict[str, Any] | None = None,
    agents: Iterable[dict[str, Any] | str] | None = None,
    skills: Iterable[tuple[str, str, str]] | None = None,
    view: Any = None,
) -> str:
    """Render a concise Markdown agent guide by delegating to each extension's `guide_md(agent, view)`."""
    from swarmory.core.extensions import ActionCatalog

    ext_list = list(extensions)
    enabled_verbs = view.action_schemas(agent["name"]) if view is not None else ActionCatalog(ext_list).for_agent(agent)

    name, team = str(agent["name"]), str(agent.get("team", "default"))
    raw_agents = list(agents) if agents is not None else list((design or {}).get("agents") or (design or {}).get("agent") or ())
    teams = {team} | {str(t["name"]) if isinstance(t, dict) else str(t) for t in ((design or {}).get("teams") or (design or {}).get("team") or ()) if t}
    teams |= {str(a["team"]) for a in raw_agents if isinstance(a, dict) and a.get("team")}
    multi_team = len(teams) > 1
    eff_view = view if view is not None else _MinimalGuideView(agent, ext_list, raw_agents, enabled_verbs)

    lines = [f"# Agent: {name}", ""]
    if multi_team:
        lines.append(f"- Team: `{team}`")
    if agent.get("model"):
        lines.append(f"- Model: `{agent['model']}`")
    if agent.get("role"):
        lines.append(f"- Role: {agent['role']}")
    teammates = [
        f"`{a}`" if isinstance(a, str) else (
            f"`{a['name']}` ({', '.join(str(x) for x in (a.get('model'), a.get('role')) if x)})"
            if (a.get("model") or a.get("role")) else f"`{a['name']}`"
        )
        for a in raw_agents
        if (isinstance(a, str) and a != name)
        or (isinstance(a, dict) and a.get("name") and a["name"] != name and str(a.get("team") or "default") == team)
    ]
    if teammates:
        lines.append(f"- {'Teammates in `' + team + '`' if multi_team else 'Teammates'}: {', '.join(teammates)}")

    only_simple_msg = set(enabled_verbs) == {"message-board.send"}
    mb_ext = next((e for e in ext_list if getattr(e, "name", "") == "message-board"), None)
    pull_mode = (design or {}).get("delivery") == "pull" or (mb_ext is not None and not getattr(mb_ext, "wake_on_message", True))
    if enabled_verbs and not only_simple_msg:
        lines += [
            "", "## Swarmory Tools", "",
            "- Use Swarmory MCP: `swarmory_act(action, body, to?)`, `swarmory_read(view?)`, `swarmory_inbox()`.",
            ("- Pull delivery: messages do not auto-wake you; check `read_messages()` or `swarmory_read()` for updates." if pull_mode else "- End your turn when waiting for a peer reply; incoming messages and events wake you."),
        ]
    elif not enabled_verbs and teammates:
        lines += [
            "", "## Swarmory Tools", "",
            "- Read-only session: use `swarmory_read(view?)` and `swarmory_inbox()`.",
        ]

    if ((design or {}).get("sandbox") or {}).get("shared_workdir"):
        lines += ["", "## Shared directory", "",
                  "All agents edit the same project directory directly."]

    if private_prompt := (agent.get("private_prompt") or "").strip():
        lines += ["", "## Instructions", "", private_prompt]

    for provider in ext_list:
        if (fn := getattr(provider, "guide_md", None)) and (md := (fn(agent, eff_view) or "").strip()):
            lines += ["", md]
    if enabled_verbs and not only_simple_msg:
        lines += ["", "## Actions", ""]
        for verb, schema in sorted(enabled_verbs.items()):
            if isinstance(schema, dict) and schema.get("type") == "object" and isinstance(schema.get("properties"), dict):
                req = set(schema.get("required") or ())
                fields = ", ".join(
                    _field_hint(k if k in req else f"{k}?", sp)
                    for k, sp in schema["properties"].items()
                )
            else:
                fields = ", ".join(_field_hint(k, sp) for k, sp in schema.items())
            lines.append(f"- `{verb}` {fields}".rstrip())

    if skills_section := format_skills_section(skills or ()):
        lines += ["", skills_section]
    return "\n".join(lines) + "\n"
