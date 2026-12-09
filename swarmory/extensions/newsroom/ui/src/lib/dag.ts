export interface DagNodeInput {
  id: string;
  label: string;
  sublabel?: string;
  tone?: string;
}

export interface DagEdgeInput {
  from: string;
  to: string;
  label?: string;
}

export interface PositionedNode extends DagNodeInput {
  x: number;
  y: number;
  w: number;
  h: number;
  layer: number;
  labelLines: string[];
  sublabelLines: string[];
}

export interface PositionedEdge extends DagEdgeInput {
  path: string;
  labelX: number;
  labelY: number;
  isBackEdge: boolean;
}

export interface DagLayoutResult {
  width: number;
  height: number;
  nodes: PositionedNode[];
  edges: PositionedEdge[];
}

function wrapText(text: string, maxChars: number, maxLines: number): string[] {
  const clean = String(text || "").trim();
  if (!clean) return [];
  const words = clean.split(/\s+/);
  const lines: string[] = [];
  let cur = "";

  for (const word of words) {
    if (!cur) {
      cur = word.length > maxChars ? word.slice(0, maxChars - 1) + "…" : word;
    } else if (cur.length + 1 + word.length <= maxChars) {
      cur = `${cur} ${word}`;
    } else {
      lines.push(cur);
      if (lines.length >= maxLines) {
        lines[maxLines - 1] =
          lines[maxLines - 1].slice(0, Math.max(4, maxChars - 1)) + "…";
        return lines;
      }
      cur = word.length > maxChars ? word.slice(0, maxChars - 1) + "…" : word;
    }
  }
  if (cur && lines.length < maxLines) lines.push(cur);
  return lines;
}

export function computeDagLayout(
  rawNodes: DagNodeInput[],
  rawEdges: DagEdgeInput[],
  direction: "LR" | "TD" = "LR"
): DagLayoutResult {
  const nodeMap = new Map<string, DagNodeInput>();
  for (const n of rawNodes) {
    if (n?.id && !nodeMap.has(n.id)) {
      nodeMap.set(n.id, n);
    }
  }
  // Ensure any edge-referenced nodes also exist gracefully
  for (const e of rawEdges) {
    if (e?.from && !nodeMap.has(e.from)) {
      nodeMap.set(e.from, { id: e.from, label: e.from });
    }
    if (e?.to && !nodeMap.has(e.to)) {
      nodeMap.set(e.to, { id: e.to, label: e.to });
    }
  }

  const nodes = [...nodeMap.values()];
  if (nodes.length === 0) {
    return { width: 400, height: 120, nodes: [], edges: [] };
  }

  const edges = rawEdges.filter(
    (e) => e && e.from && e.to && nodeMap.has(e.from) && nodeMap.has(e.to)
  );

  const adj = new Map<string, string[]>();
  const revAdj = new Map<string, string[]>();
  const inDeg = new Map<string, number>();

  for (const n of nodes) {
    adj.set(n.id, []);
    revAdj.set(n.id, []);
    inDeg.set(n.id, 0);
  }
  for (const e of edges) {
    if (e.from === e.to) continue;
    adj.get(e.from)!.push(e.to);
    revAdj.get(e.to)!.push(e.from);
    inDeg.set(e.to, (inDeg.get(e.to) || 0) + 1);
  }

  // BFS topological layering (cycle-safe)
  const layerOf = new Map<string, number>();
  const queue: string[] = [];
  for (const n of nodes) {
    if ((inDeg.get(n.id) || 0) === 0) {
      layerOf.set(n.id, 0);
      queue.push(n.id);
    }
  }
  if (queue.length === 0) {
    layerOf.set(nodes[0].id, 0);
    queue.push(nodes[0].id);
  }

  const processed = new Set<string>();
  const tempIn = new Map(inDeg);
  let head = 0;

  while (head < queue.length) {
    const u = queue[head++];
    if (processed.has(u)) continue;
    processed.add(u);
    const uLayer = layerOf.get(u) ?? 0;
    for (const v of adj.get(u) || []) {
      const nextLayer = Math.max(layerOf.get(v) ?? 0, uLayer + 1);
      // Guard against runaway cycle depth
      if (nextLayer < nodes.length) {
        layerOf.set(v, nextLayer);
      }
      const rem = (tempIn.get(v) || 1) - 1;
      tempIn.set(v, rem);
      if (rem <= 0 && !processed.has(v)) {
        queue.push(v);
      }
    }
  }

  // Assign any remaining cyclic or disconnected nodes cleanly
  for (const n of nodes) {
    if (!layerOf.has(n.id)) {
      const preds = (revAdj.get(n.id) || []).filter((p) => layerOf.has(p));
      const maxPred = preds.length
        ? Math.max(...preds.map((p) => layerOf.get(p)!))
        : -1;
      layerOf.set(n.id, maxPred + 1);
    }
  }

  // Group into layers
  const maxLayer = Math.max(0, ...[...layerOf.values()]);
  const layers: DagNodeInput[][] = Array.from({ length: maxLayer + 1 }, () => []);
  for (const n of nodes) {
    layers[layerOf.get(n.id) ?? 0].push(n);
  }

  // Single barycenter pass to reduce edge crossings
  const posInLayer = new Map<string, number>();
  layers[0].forEach((n, i) => posInLayer.set(n.id, i));
  for (let l = 1; l < layers.length; l++) {
    layers[l].sort((a, b) => {
      const aPreds = (revAdj.get(a.id) || []).filter((p) => posInLayer.has(p));
      const bPreds = (revAdj.get(b.id) || []).filter((p) => posInLayer.has(p));
      const aScore = aPreds.length
        ? aPreds.reduce((s, p) => s + (posInLayer.get(p) || 0), 0) / aPreds.length
        : 999;
      const bScore = bPreds.length
        ? bPreds.reduce((s, p) => s + (posInLayer.get(p) || 0), 0) / bPreds.length
        : 999;
      return aScore - bScore;
    });
    layers[l].forEach((n, i) => posInLayer.set(n.id, i));
  }

  // Compute node text wrapping & dimensions
  const isLR = direction === "LR";
  const maxChars = isLR ? 26 : 28;
  const measured = new Map<
    string,
    { w: number; h: number; labelLines: string[]; sublabelLines: string[] }
  >();

  for (const n of nodes) {
    const labelLines = wrapText(n.label || n.id, maxChars, 2);
    const sublabelLines = n.sublabel ? wrapText(n.sublabel, maxChars + 4, 3) : [];
    const maxLabelLen = Math.max(
      ...labelLines.map((l) => l.length),
      ...sublabelLines.map((l) => Math.ceil(l.length * 0.86)),
      8
    );
    const w = Math.max(136, Math.min(248, Math.round(maxLabelLen * 7.4 + 34)));
    const h =
      22 +
      labelLines.length * 17 +
      (sublabelLines.length ? 4 + sublabelLines.length * 14 : 0);
    measured.set(n.id, { w, h, labelLines, sublabelLines });
  }

  const PAD_X = 28;
  const PAD_Y = 24;
  const hasEdgeLabels = edges.some((e) => e.label && e.label.trim().length > 0);
  const LAYER_GAP_LR = hasEdgeLabels ? 86 : 64;
  const NODE_GAP_LR = 22;
  const LAYER_GAP_TD = hasEdgeLabels ? 64 : 52;
  const NODE_GAP_TD = 24;

  const positionedMap = new Map<string, PositionedNode>();
  let totalW = 0;
  let totalH = 0;

  if (isLR) {
    const colWidths = layers.map((grp) =>
      Math.max(...grp.map((n) => measured.get(n.id)!.w), 132)
    );
    const colHeights = layers.map(
      (grp) =>
        grp.reduce((s, n) => s + measured.get(n.id)!.h, 0) +
        Math.max(0, grp.length - 1) * NODE_GAP_LR
    );
    const maxColH = Math.max(...colHeights, 60);

    let curX = PAD_X;
    for (let l = 0; l < layers.length; l++) {
      const grp = layers[l];
      const cw = colWidths[l];
      const ch = colHeights[l];
      let curY = PAD_Y + (maxColH - ch) / 2;

      for (const n of grp) {
        const m = measured.get(n.id)!;
        const x = curX + (cw - m.w) / 2;
        positionedMap.set(n.id, {
          ...n,
          x,
          y: curY,
          w: m.w,
          h: m.h,
          layer: l,
          labelLines: m.labelLines,
          sublabelLines: m.sublabelLines,
        });
        curY += m.h + NODE_GAP_LR;
      }
      curX += cw + (l < layers.length - 1 ? LAYER_GAP_LR : 0);
    }
    totalW = curX + PAD_X;
    totalH = maxColH + PAD_Y * 2;
  } else {
    const rowHeights = layers.map((grp) =>
      Math.max(...grp.map((n) => measured.get(n.id)!.h), 46)
    );
    const rowWidths = layers.map(
      (grp) =>
        grp.reduce((s, n) => s + measured.get(n.id)!.w, 0) +
        Math.max(0, grp.length - 1) * NODE_GAP_TD
    );
    const maxRowW = Math.max(...rowWidths, 200);

    let curY = PAD_Y;
    for (let l = 0; l < layers.length; l++) {
      const grp = layers[l];
      const rh = rowHeights[l];
      const rw = rowWidths[l];
      let curX = PAD_X + (maxRowW - rw) / 2;

      for (const n of grp) {
        const m = measured.get(n.id)!;
        const y = curY + (rh - m.h) / 2;
        positionedMap.set(n.id, {
          ...n,
          x: curX,
          y,
          w: m.w,
          h: m.h,
          layer: l,
          labelLines: m.labelLines,
          sublabelLines: m.sublabelLines,
        });
        curX += m.w + NODE_GAP_TD;
      }
      curY += rh + (l < layers.length - 1 ? LAYER_GAP_TD : 0);
    }
    totalW = maxRowW + PAD_X * 2;
    totalH = curY + PAD_Y;
  }

  // Compute smooth edge paths and label positions
  let extraBottom = 0;
  const positionedEdges: PositionedEdge[] = edges.map((e) => {
    const src = positionedMap.get(e.from)!;
    const dst = positionedMap.get(e.to)!;
    const isBackEdge = dst.layer <= src.layer;

    if (isLR) {
      if (isBackEdge) {
        // Clean curved arc beneath nodes for back-edges
        const sx = src.x + src.w / 2;
        const sy = src.y + src.h;
        const dx = dst.x + dst.w / 2;
        const dy = dst.y + dst.h;
        const arcY = Math.max(sy, dy) + 32;
        extraBottom = Math.max(extraBottom, arcY + 18 - totalH);
        const path = `M ${sx} ${sy} C ${sx} ${arcY}, ${dx} ${arcY}, ${dx} ${dy + 4}`;
        return {
          ...e,
          path,
          labelX: (sx + dx) / 2,
          labelY: arcY - 6,
          isBackEdge: true,
        };
      }
      const sx = src.x + src.w;
      const sy = src.y + src.h / 2;
      const dx = dst.x - 4;
      const dy = dst.y + dst.h / 2;
      const span = Math.max(24, (dx - sx) * 0.48);
      const path = `M ${sx} ${sy} C ${sx + span} ${sy}, ${dx - span} ${dy}, ${dx} ${dy}`;
      return {
        ...e,
        path,
        labelX: (sx + dx) / 2,
        labelY: (sy + dy) / 2 - (Math.abs(dy - sy) < 6 ? 10 : 0),
        isBackEdge: false,
      };
    } else {
      if (isBackEdge) {
        const sx = src.x + src.w;
        const sy = src.y + src.h / 2;
        const dx = dst.x + dst.w;
        const dy = dst.y + dst.h / 2;
        const arcX = Math.max(sx, dx) + 34;
        const path = `M ${sx} ${sy} C ${arcX} ${sy}, ${arcX} ${dy}, ${dx + 4} ${dy}`;
        totalW = Math.max(totalW, arcX + 32);
        return {
          ...e,
          path,
          labelX: arcX + 4,
          labelY: (sy + dy) / 2,
          isBackEdge: true,
        };
      }
      const sx = src.x + src.w / 2;
      const sy = src.y + src.h;
      const dx = dst.x + dst.w / 2;
      const dy = dst.y - 4;
      const span = Math.max(20, (dy - sy) * 0.48);
      const path = `M ${sx} ${sy} C ${sx} ${sy + span}, ${dx} ${dy - span}, ${dx} ${dy}`;
      return {
        ...e,
        path,
        labelX: (sx + dx) / 2,
        labelY: (sy + dy) / 2,
        isBackEdge: false,
      };
    }
  });

  if (extraBottom > 0) {
    totalH += extraBottom;
  }

  return {
    width: Math.ceil(totalW),
    height: Math.ceil(totalH),
    nodes: [...positionedMap.values()],
    edges: positionedEdges,
  };
}
