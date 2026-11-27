"""Trusted plugin registry: loads plugins strictly by closed name, validates needs and line separation."""
from pathlib import Path

from swarmory.spec import SpecError, load_design

from .board import board
from .comms import comms
from .embargo import embargo
from .lease import lease
from .quota import quota
from .stagger import stagger
from .stall import stall
from .wake import wake
from .winddown import winddown

REGISTRY = {
    "board": board,
    "comms": comms,
    "embargo": embargo,
    "lease": lease,
    "quota": quota,
    "stagger": stagger,
    "stall": stall,
    "wake": wake,
    "winddown": winddown,
}

KITS_DIR = Path(__file__).resolve().parents[2] / "kits"


def load_plugins(design: dict, registry: dict = None, kits_dir: Path = None) -> tuple[dict, list[tuple[str, dict]]]:
    reg = REGISTRY if registry is None else registry
    kdir = KITS_DIR if kits_dir is None else kits_dir
    resolved = load_design(design, kits_dir=kdir, registry=reg)
    loaded = []
    for pl in resolved["plugin"]:
        name = pl["use"]
        if name not in reg:
            raise SpecError(f"plugin.{name}: not in trusted registry")
        params = {k: v for k, v in pl.items() if k != "use"}
        loaded.append((name, reg[name](**params)))
    has_sees = any("sees" in decl for _, decl in loaded)
    if has_sees and not resolved.get("allow_shared_line", False):
        groups = resolved.get("group") or resolved.get("cell") or []
        lines = {}
        for g in groups:
            gname = g["name"]
            line = g.get("line", gname)
            if line in lines and lines[line] != gname:
                raise SpecError(f"groups {lines[line]!r} and {gname!r} share line {line!r} under active sees hook")
            lines[line] = gname
    return resolved, loaded
