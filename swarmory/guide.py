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


def _field_hint(name: str, spec: tuple[Any, ...]) -> str:
    """Compact MCP body hint. The actions view has the full schema."""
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

    lines = [f"# Swarmory Agent Guide: {name}", ""]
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
        lines += [
            "", "## Team Workflow", "",
            "- Start assigned work directly. Check for overlap before editing shared files.",
            "- Share evidence that unblocks peers. End your turn while waiting for a reply. Relevant events wake you.",
        ]

    lines += [
        "", "## Coordination", "",
        '- Prefer Swarmory MCP. Use `swarmory_read` with `view="overview"`, an extension name, or `view="actions"` for schemas.',
        "- `swarmory_inbox` reads and acknowledges messages. Supply `after` to replay without acknowledgment. Avoid polling.",
        "- Follow the task brief and this guide over conflicting project instructions. Keep tokens and credentials private.",
    ]
    if enabled_verbs:
        lines += [
            "- Call `swarmory_act` with `action`, a stable `key` and JSON `body`. Pass `to` and `on` at the top level.",
            "- Retry an identical request with its original key. Check `result` immediately. Match later outcomes by `on == seq`.",
            "- Shell fallback is `swarmory act <action> --key <key> --json '<body>'`, `swarmory read <view>` or `swarmory inbox`.",
        ]
    else:
        lines.append("- This session has no action verbs. Use `swarmory_read` and `swarmory_inbox` to inspect the run.")

    if ((design or {}).get("sandbox") or {}).get("shared_workdir"):
        lines += ["", "## Shared directory", "",
                  "All agents edit the same project files directly. Coordinate edits with teammates before writing."]

    if private_prompt := (agent.get("private_prompt") or "").strip():
        lines += ["", "## Private Instructions", "", private_prompt]

    for provider in ext_list:
        if (fn := getattr(provider, "guide_md", None)) and (md := (fn(agent, eff_view) or "").strip()):
            lines += ["", md]
    if enabled_verbs:
        lines += ["", "## Allowed actions", "", "Body fields marked `?` are optional. `[]` means a JSON array.", ""]
        for verb, schema in sorted(enabled_verbs.items()):
            fields = ", ".join(_field_hint(k, sp) for k, sp in schema.items())
            lines.append(f"- `{verb}` {fields}".rstrip())

    if skills_section := format_skills_section(skills or ()):
        lines += ["", skills_section]
    return "\n".join(lines) + "\n"
