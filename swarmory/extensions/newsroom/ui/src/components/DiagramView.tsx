import React, { useId, useMemo } from "react";
import { computeDagLayout, type DagEdgeInput, type DagNodeInput } from "../lib/dag";
import { InlineRichText } from "./RichText";
import type { ParentNavPayload } from "../types";

interface DiagramViewProps {
  title?: string;
  takeaway?: string;
  direction?: "LR" | "TD";
  nodes: DagNodeInput[];
  edges: DagEdgeInput[];
  knownIssues?: Set<string>;
  knownShas?: Set<string>;
  onNav?: (payload: ParentNavPayload) => void;
}

function toneStyles(tone?: string): {
  stroke: string;
  fill: string;
  dot: string | null;
} {
  const k = String(tone || "").toLowerCase();
  if (k === "ok" || k === "done" || k === "good" || k === "verified") {
    return { stroke: "var(--ok-line)", fill: "var(--bg)", dot: "var(--ok)" };
  }
  if (k === "warn" || k === "attention" || k === "branch" || k === "pending") {
    return { stroke: "var(--warn-line)", fill: "var(--bg)", dot: "var(--warn)" };
  }
  if (k === "bad" || k === "error" || k === "failed" || k === "blocked") {
    return { stroke: "var(--bad-line)", fill: "var(--bg)", dot: "var(--bad)" };
  }
  if (k === "accent" || k === "focus" || k === "primary" || k === "info") {
    return { stroke: "var(--accent)", fill: "var(--surface)", dot: "var(--accent)" };
  }
  return { stroke: "var(--line)", fill: "var(--bg)", dot: null };
}

export function DiagramView({
  title,
  takeaway,
  direction = "LR",
  nodes,
  edges,
  knownIssues,
  knownShas,
  onNav,
}: DiagramViewProps): React.ReactElement {
  const markerId = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const layout = useMemo(
    () => computeDagLayout(nodes || [], edges || [], direction),
    [nodes, edges, direction]
  );

  return (
    <figure className="m-0 flex flex-col gap-3">
      {(title || takeaway) && (
        <figcaption className="flex flex-col gap-1">
          {title && (
            <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
              {title}
            </h3>
          )}
          {takeaway && (
            <p className="max-w-[68ch] text-[13.5px] leading-[1.55] text-[var(--ink-2)]">
              <InlineRichText
                text={takeaway}
                knownIssues={knownIssues}
                knownShas={knownShas}
                onNav={onNav}
              />
            </p>
          )}
        </figcaption>
      )}

      {layout.nodes.length === 0 ? (
        <div className="border-y border-[var(--line-subtle)] py-6 text-center text-[13px] text-[var(--ink-3)]">
          No diagram nodes to display.
        </div>
      ) : (
        <div className="w-full rounded-lg border border-[var(--line-subtle)] bg-[var(--surface)]/70 px-3 py-3">
          <svg
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            width="100%"
            style={{
              display: "block",
              width: "100%",
              height: "auto",
              maxHeight: "480px",
              overflow: "visible",
            }}
            role="img"
            aria-label={title || takeaway || "Flow diagram"}
          >
            <defs>
              <marker
                id={`arrow-${markerId}`}
                viewBox="0 0 10 10"
                refX="8.5"
                refY="5"
                markerWidth="6.5"
                markerHeight="6.5"
                orient="auto-start-reverse"
              >
                <path
                  d="M 1.5 1.8 L 8.5 5 L 1.5 8.2"
                  fill="none"
                  stroke="var(--ink-3)"
                  strokeWidth="1.4"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </marker>
            </defs>

            {/* Edges */}
            <g>
              {layout.edges.map((e, idx) => {
                const trimmedLabel = (e.label || "").trim();
                const pillW = Math.min(130, Math.max(28, trimmedLabel.length * 6.3 + 12));
                return (
                  <g key={`${e.from}-${e.to}-${idx}`}>
                    <path
                      d={e.path}
                      fill="none"
                      stroke="var(--ink-3)"
                      strokeOpacity={e.isBackEdge ? 0.5 : 0.65}
                      strokeWidth={1.3}
                      strokeDasharray={e.isBackEdge ? "4 3" : undefined}
                      markerEnd={`url(#arrow-${markerId})`}
                    />
                    {trimmedLabel && (
                      <g transform={`translate(${e.labelX}, ${e.labelY})`}>
                        <rect
                          x={-pillW / 2}
                          y={-9}
                          width={pillW}
                          height={18}
                          rx={4}
                          fill="var(--bg)"
                          stroke="var(--line-subtle)"
                          strokeWidth={1}
                        />
                        <text
                          x={0}
                          y={3.5}
                          textAnchor="middle"
                          fontSize={10.5}
                          fontWeight={500}
                          fill="var(--ink-3)"
                          style={{ fontFamily: "var(--sans)" }}
                        >
                          {trimmedLabel.length > 20
                            ? `${trimmedLabel.slice(0, 19)}…`
                            : trimmedLabel}
                        </text>
                      </g>
                    )}
                  </g>
                );
              })}
            </g>

            {/* Nodes */}
            <g>
              {layout.nodes.map((n) => {
                const st = toneStyles(n.tone);
                const labelStartY =
                  n.y +
                  11 +
                  (n.h -
                    (n.labelLines.length * 17 +
                      (n.sublabelLines.length ? 4 + n.sublabelLines.length * 14 : 0))) /
                    2 +
                  4;
                return (
                  <g key={n.id}>
                    <rect
                      x={n.x}
                      y={n.y}
                      width={n.w}
                      height={n.h}
                      rx={8}
                      fill={st.fill}
                      stroke={st.stroke}
                      strokeWidth={1.15}
                    />
                    {st.dot && (
                      <circle cx={n.x + 12} cy={n.y + 12} r={3} fill={st.dot} />
                    )}
                    {n.labelLines.map((line, idx) => (
                      <text
                        key={`l-${idx}`}
                        x={n.x + n.w / 2}
                        y={labelStartY + idx * 17}
                        textAnchor="middle"
                        fontSize={12.5}
                        fontWeight={600}
                        fill="var(--ink)"
                        style={{ fontFamily: "var(--sans)" }}
                      >
                        {line}
                      </text>
                    ))}
                    {n.sublabelLines.map((line, idx) => (
                      <text
                        key={`s-${idx}`}
                        x={n.x + n.w / 2}
                        y={labelStartY + n.labelLines.length * 17 + 3 + idx * 14}
                        textAnchor="middle"
                        fontSize={11}
                        fontWeight={400}
                        fill="var(--ink-3)"
                        style={{ fontFamily: "var(--sans)" }}
                      >
                        {line}
                      </text>
                    ))}
                  </g>
                );
              })}
            </g>
          </svg>
        </div>
      )}
    </figure>
  );
}
