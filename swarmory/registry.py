"""Central registry (EXTENSIONS, HARNESSES, SANDBOXES) and external path.py:Obj / entry-point loader."""
import ast
import hashlib
import importlib
import importlib.metadata
import importlib.util
import inspect
import json
from pathlib import Path
from typing import Any

EXTENSIONS: dict[str, Any] = {}
HARNESSES: dict[str, Any] = {}
SANDBOXES: dict[str, Any] = {}


def _populate_builtins() -> None:
    if not EXTENSIONS:
        try:
            from swarmory.extensions import EXTENSIONS as BUILTIN_EXTS
            EXTENSIONS.update(BUILTIN_EXTS)
        except ImportError:
            pass
    if not HARNESSES:
        try:
            from swarmory.harnesses import BUILTIN_HARNESSES
            HARNESSES.update(BUILTIN_HARNESSES)
        except ImportError:
            pass
    if not SANDBOXES:
        try:
            from swarmory.sandboxes import SANDBOXES as BUILTIN_SANDBOXES
            SANDBOXES.update(BUILTIN_SANDBOXES)
        except ImportError:
            pass


def get_extensions_registry() -> dict[str, Any]:
    _populate_builtins()
    reg = dict(EXTENSIONS)
    for ep in importlib.metadata.entry_points(group="swarmory.extensions"):
        reg.setdefault(ep.name, ep)
    return reg


def get_harnesses_registry() -> dict[str, Any]:
    _populate_builtins()
    reg = dict(HARNESSES)
    for ep in importlib.metadata.entry_points(group="swarmory.harnesses"):
        reg.setdefault(ep.name, ep)
    return reg


def get_sandboxes_registry() -> dict[str, Any]:
    _populate_builtins()
    reg = dict(SANDBOXES)
    for ep in importlib.metadata.entry_points(group="swarmory.sandboxes"):
        reg.setdefault(ep.name, ep)
    return reg


def _ast_hash_source(src: str) -> str:
    return hashlib.sha256(ast.dump(ast.parse(src), include_attributes=False).encode()).hexdigest()[:16]


def _ast_hash_obj(obj: Any) -> str:
    try:
        src = inspect.getsource(obj)
        return _ast_hash_source(src)
    except (OSError, TypeError):
        return hashlib.sha256(repr(obj).encode()).hexdigest()[:16]


def load_object(spec: str, base_dir: Path | None = None) -> tuple[Any, str]:
    """Load `path/to/file.py:Obj` or `pkg.mod:Obj` and return (object, ast_hash)."""
    if ":" not in spec:
        raise ValueError(f"external spec must be 'path.py:Obj' or 'pkg.mod:Obj', got {spec!r}")
    mod_part, attr = spec.rsplit(":", 1)
    if mod_part.endswith(".py") or "/" in mod_part or mod_part.startswith("."):
        path = Path(mod_part)
        if not path.is_absolute() and base_dir is not None:
            path = Path(base_dir) / path
        path = path.resolve()
        if not path.is_file():
            raise FileNotFoundError(f"external module not found: {path}")
        src = path.read_text(encoding="utf-8")
        mod_name = f"swarmory_ext_{hashlib.sha256(str(path).encode()).hexdigest()[:12]}"
        mod_spec = importlib.util.spec_from_file_location(mod_name, path)
        if mod_spec is None or mod_spec.loader is None:
            raise ImportError(f"cannot load module from {path}")
        mod = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(mod)
        return getattr(mod, attr), _ast_hash_source(src)
    mod = importlib.import_module(mod_part)
    obj = getattr(mod, attr)
    return obj, _ast_hash_obj(obj)


def load_extension(entry: dict[str, Any], base_dir: Path | None = None,
                   registry: dict[str, Any] | None = None) -> tuple[Any, str]:
    use = entry["use"]
    params = {k: v for k, v in entry.items() if k != "use"}
    reg = get_extensions_registry() if registry is None else registry
    if use in reg:
        target = reg[use]
        if isinstance(target, importlib.metadata.EntryPoint):
            target = target.load()
        ast_hash = _ast_hash_obj(target)
    elif ":" in use:
        target, ast_hash = load_object(use, base_dir=base_dir)
    else:
        raise KeyError(f"unknown extension {use!r}")
    inst = target(**params) if callable(target) else target
    return inst, ast_hash


def load_extensions(entries: list[dict[str, Any]], base_dir: Path | None = None,
                    registry: dict[str, Any] | None = None) -> tuple[list[Any], dict[str, str]]:
    loaded, hashes = [], {}
    for entry in entries:
        inst, h = load_extension(entry, base_dir=base_dir, registry=registry)
        loaded.append(inst)
        hashes[getattr(inst, "name", entry["use"])] = h
    return loaded, hashes


def compute_cid(design: dict[str, Any], ext_hashes: dict[str, str]) -> str:
    payload = json.dumps({"design": design, "ext_hashes": ext_hashes}, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()[:16]
