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
    "Stack",
    "Headline",
    "MetricStrip",
    "KPIStrip",
    "BarChart",
    "Diagram",
    "Comparison",
    "Evidence",
    "FileCard",
    "WorkstreamList",
    "WorkstreamGrid",
    "DataTable",
    "Markdown",
    "Callout",
    "HtmlWidget",
})
_PROVENANCE = frozenset({"verified", "on_main", "branch_only", "claimed", "attention"})
_TONES = frozenset({"info", "ok", "warn", "bad"})
_DIAGRAM_TONES = frozenset({"info", "ok", "warn", "bad", "neutral", "accent"})
_SHA_RE = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")


def _is_num(v: Any) -> bool:
    return type(v) in (int, float)


def _check_bar_items(items: Any, max_len: int, pfx: str) -> str | None:
    if not isinstance(items, list) or not items or len(items) > max_len:
        return f"{pfx}: items must be a non-empty list of at most {max_len} bars"
    for i, it in enumerate(items):
        ipfx = f"{pfx}.items[{i}]"
        if not isinstance(it, dict) or not _is_str(it.get("label")) or not it["label"].strip():
            return f"{ipfx}: requires non-empty string label"
        if not _is_num(it.get("value")):
            return f"{ipfx}: requires numeric value"
        if err := _opt_strs(it, ("display", "note"), ipfx):
            return err
        if "highlight" in it and it["highlight"] is not None and type(it["highlight"]) is not bool:
            return f"{ipfx}: highlight must be a boolean"
        if (tone := it.get("tone")) is not None and tone not in _DIAGRAM_TONES:
            return f"{ipfx}: tone must be info|ok|warn|bad|neutral|accent"
    return None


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


def _opt_str_list(val: Any, name: str, max_len: int, pfx: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, list) or len(val) > max_len or not all(_is_str(x) for x in val):
        return f"{pfx}: {name} must be a list of at most {max_len} strings"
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
        exc = props.get("exceptions")
        if exc is not None and not _is_str(exc):
            if not isinstance(exc, list) or len(exc) > 10 or not all(_is_str(x) for x in exc):
                return f"{pfx}: exceptions must be a string or list of at most 10 strings"
        wtl = props.get("where_to_look")
        if wtl is not None:
            if not isinstance(wtl, list) or len(wtl) > 6:
                return f"{pfx}: where_to_look must be a list of at most 6 items"
            for i, it in enumerate(wtl):
                if not isinstance(it, dict) or not _is_str(it.get("label")):
                    return f"{pfx}: where_to_look[{i}] requires string label"

    elif el_type in ("MetricStrip", "KPIStrip"):
        items = props.get("items")
        if items is not None:
            if not isinstance(items, list) or len(items) > 8:
                return f"{pfx}: items must be a list of at most 8 metrics"
            for i, it in enumerate(items):
                if not isinstance(it, dict) or not _is_str(it.get("label")) or "value" not in it:
                    return f"{pfx}: items[{i}] requires label and value"
                if err := _opt_strs(it, ("detail", "delta", "flag", "status"), f"{pfx}.items[{i}]"):
                    return err
                if (prov := it.get("provenance")) is not None and prov not in _PROVENANCE:
                    return f"{pfx}: items[{i}].provenance must be verified|on_main|branch_only|claimed|attention"
        elif not props.get("from_facts"):
            return f"{pfx}: set from_facts: true or provide items"
        if err := _opt_str_list(props.get("fact_kinds"), "fact_kinds", 16, pfx):
            return err

    elif el_type == "BarChart":
        if err := _opt_strs(props, ("unit",), pfx):
            return err
        if "lower_is_better" in props and props["lower_is_better"] is not None and type(props["lower_is_better"]) is not bool:
            return f"{pfx}: lower_is_better must be a boolean"
        has_items = props.get("items") is not None
        has_panels = props.get("panels") is not None
        if not has_items and not has_panels:
            return f"{pfx}: requires non-empty items or panels"
        if has_items:
            if err := _check_bar_items(props["items"], 12, pfx):
                return err
        if has_panels:
            panels = props["panels"]
            if not isinstance(panels, list) or not panels or len(panels) > 4:
                return f"{pfx}: panels must be a non-empty list of at most 4 panels"
            for i, p in enumerate(panels):
                ppfx = f"{pfx}.panels[{i}]"
                if not isinstance(p, dict) or not _is_str(p.get("title")):
                    return f"{ppfx}: requires string title"
                if err := _opt_strs(p, ("unit",), ppfx):
                    return err
                if "lower_is_better" in p and p["lower_is_better"] is not None and type(p["lower_is_better"]) is not bool:
                    return f"{ppfx}: lower_is_better must be a boolean"
                if err := _check_bar_items(p.get("items"), 10, ppfx):
                    return err

    elif el_type == "Diagram":
        direction = props.get("direction", "LR")
        if direction not in ("LR", "TD"):
            return f"{pfx}: direction must be 'LR' or 'TD'"
        nodes = props.get("nodes")
        if not isinstance(nodes, list) or not nodes or len(nodes) > 10:
            return f"{pfx}: nodes must be a non-empty list of at most 10 items"
        node_ids: set[str] = set()
        for i, nd in enumerate(nodes):
            if not isinstance(nd, dict) or not _is_str(nd.get("id")) or not nd["id"].strip():
                return f"{pfx}: nodes[{i}] requires non-empty string id"
            if not _is_str(nd.get("label")) or not nd["label"].strip():
                return f"{pfx}: nodes[{i}] requires non-empty string label"
            if nd["id"] in node_ids:
                return f"{pfx}: duplicate node id {nd['id']!r}"
            node_ids.add(nd["id"])
            if err := _opt_strs(nd, ("sublabel",), f"{pfx}.nodes[{i}]"):
                return err
            if (tone := nd.get("tone")) is not None and tone not in _DIAGRAM_TONES:
                return f"{pfx}: nodes[{i}].tone must be info|ok|warn|bad|neutral"
        edges = props.get("edges")
        if edges is not None:
            if not isinstance(edges, list) or len(edges) > 20:
                return f"{pfx}: edges must be a list of at most 20 items"
            for i, ed in enumerate(edges):
                if not isinstance(ed, dict) or not _is_str(ed.get("from")) or not _is_str(ed.get("to")):
                    return f"{pfx}: edges[{i}] requires string 'from' and 'to'"
                if ed["from"] not in node_ids:
                    return f"{pfx}: edges[{i}].from {ed['from']!r} is not a declared node id"
                if ed["to"] not in node_ids:
                    return f"{pfx}: edges[{i}].to {ed['to']!r} is not a declared node id"
                if err := _opt_strs(ed, ("label",), f"{pfx}.edges[{i}]"):
                    return err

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
        for i, r in enumerate(rows):
            hi = r.get("highlight")
            if hi is not None:
                if type(hi) is int:
                    if not (0 <= hi < len(cols)):
                        return f"{pfx}: rows[{i}].highlight must be 0..{len(cols) - 1}"
                elif isinstance(hi, list) and all(type(x) is int and 0 <= x < len(cols) for x in hi):
                    pass
                else:
                    return f"{pfx}: rows[{i}].highlight must be column index int or list of ints"

    elif el_type in ("WorkstreamList", "WorkstreamGrid"):
        items = props.get("items")
        if not isinstance(items, list) or len(items) > 24:
            return f"{pfx}: requires items list (max 24)"
        for i, it in enumerate(items):
            if not isinstance(it, dict) or not _is_str(it.get("title")):
                return f"{pfx}: items[{i}] requires string title"
            ipfx = f"{pfx}.items[{i}]"
            if err := _opt_strs(it, ("slug", "status", "summary", "metric", "channel"), ipfx):
                return err
            if err := _opt_str_list(it.get("tags"), "tags", 16, ipfx):
                return err
            if err := _opt_str_list(it.get("paths"), "paths", 32, ipfx):
                return err
            rej = it.get("rejected")
            if rej is not None and not _is_str(rej):
                if not isinstance(rej, list) or len(rej) > 16 or not all(_is_str(x) for x in rej):
                    return f"{ipfx}: rejected must be a string or list of at most 16 strings"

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

    elif el_type in ("Evidence", "FileCard"):
        has_path = _is_str(props.get("path")) and bool(props["path"].strip())
        has_content = _is_str(props.get("content")) and bool(props["content"].strip())
        if not has_path and not has_content:
            return f"{pfx}: requires non-empty string path or content"
        if err := _opt_strs(props, ("path", "commit", "note", "content", "language"), pfx) or _opt_int(props, "max_lines", 1, 500, pfx):
            return err

    elif el_type == "Markdown":
        if "content" in props and "text" not in props:
            return f"{pfx}: use 'text', not 'content'"
        if not _is_str(props.get("text")):
            return f"{pfx}: requires string text"

    elif el_type == "Callout":
        if "kind" in props and "tone" not in props:
            return f"{pfx}: use 'tone' (info|ok|warn|bad), not 'kind'"
        has_text = _is_str(props.get("text")) and bool(props["text"].strip())
        items = props.get("items")
        if items is not None:
            if err := _opt_str_list(items, "items", 8, pfx):
                return err
        has_items = isinstance(items, list) and len(items) > 0
        if not has_text and not has_items:
            return f"{pfx}: requires string text or non-empty items list"
        if "text" in props and props["text"] is not None and not _is_str(props["text"]):
            return f"{pfx}: text must be a string"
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


def audit_front_page_spec(spec: dict[str, Any]) -> list[str]:
    """Return short editorial warnings for common front-page clutter (non-blocking)."""
    if not isinstance(spec, dict) or not isinstance(spec.get("elements"), dict):
        return []
    elements = spec["elements"]
    warnings: list[str] = []
    has_visual = False
    has_evidence = False

    for el in elements.values():
        if not isinstance(el, dict):
            continue
        etype = el.get("type")
        props = el.get("props") if isinstance(el.get("props"), dict) else {}

        if etype in ("BarChart", "Diagram", "HtmlWidget"):
            has_visual = True
        elif etype in ("Evidence", "FileCard"):
            has_evidence = True
        elif etype == "Headline":
            title = str(props.get("title") or "").strip()
            thesis = str(props.get("thesis") or "").strip()
            if len(title.split()) > 16:
                warnings.append(f"Headline title is {len(title.split())} words; tighten to <= 12 words.")
            if len(thesis.split()) > 55:
                warnings.append(f"Headline thesis is {len(thesis.split())} words; tighten to 1-2 short sentences (<= 45 words).")
            if _SHA_RE.search(thesis):
                warnings.append("Remove commit hashes from Headline thesis; keep them in local beats.")
        elif etype in ("MetricStrip", "KPIStrip"):
            items = props.get("items")
            if isinstance(items, list):
                if len(items) > 4:
                    warnings.append(f"MetricStrip has {len(items)} cards; trim to 3-4 key numbers.")
                long_vals = [str(it.get("value") or "") for it in items if isinstance(it, dict) and len(str(it.get("value") or "")) > 20]
                if long_vals:
                    warnings.append("Shorten long MetricStrip values to <= 16 chars (e.g. '0.4 ms', not multi-range text).")
        elif etype == "Comparison":
            cols = props.get("columns") or []
            rows = props.get("rows") or []
            if len(cols) >= 2 and len(rows) >= 2:
                if not any(isinstance(r, dict) and r.get("highlight") is not None for r in rows):
                    warnings.append("Set row `highlight` (0-based column index or list for ties) on Comparison winners.")
        elif etype == "Callout":
            txt = str(props.get("text") or "").strip()
            items = props.get("items")
            if not items and len(txt.split()) > 60 and "\n-" not in txt and not txt.startswith("-"):
                warnings.append("Split long Callout paragraph into 2-4 short bullets using `items: [...]`.")

    if not has_visual:
        warnings.append("Add a visual (`BarChart` for numbers or `Diagram` for flow) right below MetricStrip.")
    if has_evidence:
        warnings.append("Move raw code/file `Evidence` blocks off Page 1 into `--scope local` beats.")
    return warnings

