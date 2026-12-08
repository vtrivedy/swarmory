"""Declarative Gen UI (`spec`) validator for the Swarmory `newsroom` extension."""
from __future__ import annotations

import json
import re
from typing import Any

ELEMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
SPEC_MAX_ELEMENTS = 128
SPEC_MAX_DEPTH = 12
SPEC_MAX_BYTES = 65_536

SPEC_CATALOG = frozenset({
    "Stack", "Headline", "KPIStrip", "HtmlWidget", "Comparison",
    "WorkstreamGrid", "DataTable", "FileCard", "Markdown", "Callout",
})
_PROVENANCE = frozenset({"verified", "on_main", "branch_only", "claimed", "attention"})
_TONES = frozenset({"info", "ok", "warn", "bad"})


def _is_str(v: Any) -> bool:
    return type(v) is str and "\x00" not in v


def _opt_strs(props: dict[str, Any], keys: tuple[str, ...], pfx: str) -> str | None:
    for k in keys:
        if k in props and props[k] is not None and not _is_str(props[k]):
            return f"{pfx}: {k} must be a string"
    return None


def _opt_int(props: dict[str, Any], key: str, lo: int, hi: int, pfx: str) -> str | None:
    if key in props and props[key] is not None and (type(props[key]) is not int or not (lo <= props[key] <= hi)):
        return f"{pfx}: {key} must be int {lo}..{hi}"
    return None


def _check_element_props(el_id: str, el_type: str, props: dict[str, Any]) -> str | None:
    pfx = f"element {el_id!r} ({el_type})"
    if err := _opt_strs(props, ("title", "takeaway"), pfx):
        return err
    if el_type == "Stack":
        if props.get("direction", "column") not in ("column", "row"):
            return f"{pfx}: direction must be 'column' or 'row'"
        if "gap" in props and (type(props["gap"]) not in (int, float) or not (0 <= float(props["gap"]) <= 64)):
            return f"{pfx}: gap must be 0..64"
    elif el_type == "Headline":
        if not _is_str(props.get("title")) and not _is_str(props.get("thesis")):
            return f"{pfx}: requires string title or thesis"
        if err := _opt_strs(props, ("problem", "status"), pfx):
            return err
        wtl = props.get("where_to_look")
        if wtl is not None:
            if not isinstance(wtl, list) or len(wtl) > 6:
                return f"{pfx}: where_to_look must be a list of at most 6 items"
            for i, it in enumerate(wtl):
                if not isinstance(it, dict) or not _is_str(it.get("label")):
                    return f"{pfx}: where_to_look[{i}] requires string label"
    elif el_type == "KPIStrip":
        items = props.get("items")
        if items is not None:
            if not isinstance(items, list) or len(items) > 8:
                return f"{pfx}: items must be a list of at most 8 KPIs"
            for i, it in enumerate(items):
                if not isinstance(it, dict) or not _is_str(it.get("label")) or "value" not in it:
                    return f"{pfx}: items[{i}] requires label and value"
                if (prov := it.get("provenance")) is not None and prov not in _PROVENANCE:
                    return f"{pfx}: items[{i}].provenance must be verified|on_main|branch_only|claimed|attention"
        elif not props.get("from_facts"):
            return f"{pfx}: set from_facts: true or provide items"
        if (fk := props.get("fact_kinds")) is not None and (not isinstance(fk, list) or not all(_is_str(x) for x in fk)):
            return f"{pfx}: fact_kinds must be a list of strings"
    elif el_type == "HtmlWidget":
        if not (_is_str(props.get("html")) and props["html"].strip()) and not (_is_str(props.get("path")) and props["path"].strip()):
            return f"{pfx}: requires inline html or git path"
        if err := _opt_strs(props, ("commit",), pfx) or _opt_int(props, "height", 100, 1400, pfx):
            return err
    elif el_type == "Comparison":
        cols, rows = props.get("columns"), props.get("rows")
        if not isinstance(cols, list) or not cols or not all(_is_str(c) for c in cols):
            return f"{pfx}: requires non-empty string list columns"
        if not isinstance(rows, list) or len(rows) > 200 or not all(isinstance(r, dict) and _is_str(r.get("label")) and isinstance(r.get("values"), list) for r in rows):
            return f"{pfx}: rows must be objects with label and values list (max 200)"
    elif el_type == "WorkstreamGrid":
        items = props.get("items")
        if not isinstance(items, list) or len(items) > 24 or not all(isinstance(it, dict) and _is_str(it.get("title")) for it in items):
            return f"{pfx}: requires items list (max 24) with string title"
    elif el_type == "DataTable":
        if props.get("schema") is not None or props.get("beat") is not None:
            return f"{pfx}: schema/beat binding is not supported; pass inline rows"
        rows, cols = props.get("rows"), props.get("columns")
        if not isinstance(rows, list) or len(rows) > 200 or not all(isinstance(r, dict) for r in rows):
            return f"{pfx}: requires inline rows list of objects (max 200)"
        if cols is not None and (not isinstance(cols, list) or not all(_is_str(c) or (isinstance(c, dict) and _is_str(c.get("key"))) for c in cols)):
            return f"{pfx}: columns must be a list of strings or {{key, label?}} objects"
        if err := _opt_strs(props, ("sort_by",), pfx) or _opt_int(props, "max_rows", 1, 200, pfx):
            return err
        if props.get("sort_dir") is not None and props["sort_dir"] not in ("asc", "desc"):
            return f"{pfx}: sort_dir must be 'asc' or 'desc'"
    elif el_type == "FileCard":
        if not _is_str(props.get("path")) or not props["path"].strip():
            return f"{pfx}: requires non-empty string path"
        if err := _opt_strs(props, ("commit", "note"), pfx) or _opt_int(props, "max_lines", 1, 500, pfx):
            return err
    elif el_type == "Markdown":
        if "content" in props and "text" not in props:
            return f"{pfx}: use 'text', not 'content'"
        if not _is_str(props.get("text")):
            return f"{pfx}: requires string text"
    elif el_type == "Callout":
        if "kind" in props and "tone" not in props:
            return f"{pfx}: use 'tone' (info|ok|warn|bad), not 'kind'"
        if not _is_str(props.get("text")):
            return f"{pfx}: requires string text"
        if "tone" in props and props["tone"] not in _TONES:
            return f"{pfx}: tone must be info|ok|warn|bad"
    return None


def validate_ui_spec(
    spec: Any,
    *,
    max_elements: int = SPEC_MAX_ELEMENTS,
    max_depth: int = SPEC_MAX_DEPTH,
    max_bytes: int = SPEC_MAX_BYTES,
) -> str | None:
    """Validate a declarative Gen UI spec (`{root, elements, version?}`) against `SPEC_CATALOG`."""
    if not isinstance(spec, dict):
        return "spec must be a JSON object with 'root' and 'elements'"
    try:
        if len(json.dumps(spec, ensure_ascii=False).encode("utf-8")) > max_bytes:
            return f"spec exceeds max {max_bytes} bytes"
    except (TypeError, ValueError) as exc:
        return f"spec is not JSON-serializable: {exc}"
    root, elements = spec.get("root"), spec.get("elements")
    if not _is_str(root) or not root:
        return "spec.root must be a non-empty element ID string"
    if not isinstance(elements, dict) or not elements:
        return "spec.elements must be a non-empty object mapping element IDs to definitions"
    if len(elements) > max_elements:
        return f"spec.elements exceeds max {max_elements} elements"
    if root not in elements:
        return f"spec.root {root!r} not found in spec.elements"

    for el_id, el in elements.items():
        if not _is_str(el_id) or not ELEMENT_ID_RE.match(el_id):
            return f"invalid element id {el_id!r}"
        if not isinstance(el, dict):
            return f"element {el_id!r} must be an object"
        el_type = el.get("type")
        if not isinstance(el_type, str) or el_type not in SPEC_CATALOG:
            return f"element {el_id!r}: unknown type {el_type!r}; allowed: {', '.join(sorted(SPEC_CATALOG))}"
        props = el.get("props")
        if props is not None and not isinstance(props, dict):
            return f"element {el_id!r}: props must be an object"
        children = el.get("children")
        if children is not None:
            if not isinstance(children, list) or not all(_is_str(c) for c in children):
                return f"element {el_id!r}: children must be a list of element ID strings"
            for cid in children:
                if cid not in elements:
                    return f"element {el_id!r}: child {cid!r} not found in spec.elements"
        if err := _check_element_props(el_id, el_type, props or {}):
            return err

    visiting: set[str] = set()

    def walk(el_id: str, depth: int) -> str | None:
        if depth > max_depth:
            return f"spec tree exceeds max depth {max_depth} at {el_id!r}"
        if el_id in visiting:
            return f"cycle detected in spec.elements at {el_id!r}"
        visiting.add(el_id)
        for cid in elements[el_id].get("children") or ():
            if err := walk(cid, depth + 1):
                return err
        visiting.remove(el_id)
        return None

    return walk(root, 0)
