import React from "react";
import { InlineRichText } from "./RichText";
import type { ParentNavPayload } from "../types";

export interface BarChartItem {
  label: string;
  value: number;
  display?: string;
  highlight?: boolean;
  tone?: string;
  note?: string;
}

export interface BarChartPanel {
  title: string;
  unit?: string;
  lower_is_better?: boolean;
  items: BarChartItem[];
}

export interface BarChartViewProps {
  title?: string;
  takeaway?: string;
  unit?: string;
  lower_is_better?: boolean;
  items?: BarChartItem[];
  panels?: BarChartPanel[];
  knownIssues?: Set<string>;
  knownShas?: Set<string>;
  onNav?: (payload: ParentNavPayload) => void;
}

function formatBarValue(item: BarChartItem, unit?: string): string {
  if (item.display !== undefined && item.display !== null && String(item.display).trim() !== "") {
    return String(item.display);
  }
  const n = Number(item.value);
  if (!Number.isFinite(n)) return "—";
  const numStr = Number.isInteger(n)
    ? String(n)
    : Math.abs(n) >= 100
    ? n.toFixed(0)
    : Math.abs(n) >= 10
    ? n.toFixed(1)
    : n.toFixed(2).replace(/\.?0+$/, "");
  return unit ? `${numStr} ${unit}` : numStr;
}

function barFillColor(item: BarChartItem): string {
  const tone = String(item.tone || "").toLowerCase();
  if (tone === "ok" || tone === "good" || tone === "win") return "var(--ok)";
  if (tone === "warn" || tone === "caution") return "var(--warn)";
  if (tone === "bad" || tone === "fail") return "var(--bad)";
  if (tone === "accent" || tone === "info") return "var(--accent)";
  if (item.highlight) return "var(--ok)";
  return "color-mix(in srgb, var(--ink-3) 34%, transparent)";
}

function barValueColor(item: BarChartItem): string {
  const tone = String(item.tone || "").toLowerCase();
  if (tone === "ok" || tone === "good" || tone === "win") return "var(--ok)";
  if (tone === "warn" || tone === "caution") return "var(--warn)";
  if (tone === "bad" || tone === "fail") return "var(--bad)";
  if (tone === "accent" || tone === "info") return "var(--accent-ink)";
  if (item.highlight) return "var(--ok)";
  return "var(--ink-2)";
}

function SinglePanel({
  panel,
  compact,
}: {
  panel: BarChartPanel;
  compact: boolean;
}): React.ReactElement {
  const items = Array.isArray(panel.items) ? panel.items : [];
  const maxVal = Math.max(
    0,
    ...items.map((it) => (Number.isFinite(Number(it.value)) ? Math.max(0, Number(it.value)) : 0))
  );

  const dirCue =
    panel.lower_is_better === true
      ? "lower is better"
      : panel.lower_is_better === false
      ? "higher is better"
      : null;

  return (
    <div className="flex min-w-0 flex-col gap-3 rounded-lg border border-[var(--line-subtle)] bg-[var(--surface)]/65 px-4 py-3.5">
      {(panel.title || dirCue) && (
        <div className="flex items-baseline justify-between gap-2">
          {panel.title ? (
            <h4 className="text-[12.5px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
              {panel.title}
            </h4>
          ) : (
            <span />
          )}
          {dirCue && (
            <span className="shrink-0 text-[11px] text-[var(--ink-3)]">{dirCue}</span>
          )}
        </div>
      )}

      {items.length === 0 ? (
        <div className="py-2 text-[12.5px] text-[var(--ink-3)]">No data points.</div>
      ) : (
        <div className="flex flex-col gap-2.5">
          {items.map((it, idx) => {
            const rawVal = Number(it.value);
            const safeVal = Number.isFinite(rawVal) ? Math.max(0, rawVal) : 0;
            const pct =
              maxVal > 0 ? Math.max(safeVal > 0 ? 3.5 : 0, (safeVal / maxVal) * 100) : 0;
            const isHi = Boolean(it.highlight);
            const fill = barFillColor(it);
            const valColor = barValueColor(it);
            const valText = formatBarValue(it, panel.unit);

            return (
              <div key={`${it.label}-${idx}`} className="flex flex-col gap-1">
                <div className="flex items-baseline justify-between gap-3">
                  <div className="flex min-w-0 items-baseline gap-1.5">
                    <span
                      className={`truncate text-[12.5px] ${
                        isHi ? "font-semibold text-[var(--ink)]" : "font-medium text-[var(--ink-2)]"
                      }`}
                    >
                      {it.label}
                    </span>
                    {it.note && !compact && (
                      <span className="truncate text-[11.5px] text-[var(--ink-3)]">
                        · {it.note}
                      </span>
                    )}
                  </div>
                  <span
                    className={`tnum shrink-0 text-[12.5px] ${isHi ? "font-semibold" : "font-medium"}`}
                    style={{ color: valColor }}
                  >
                    {valText}
                  </span>
                </div>

                <div className="h-2.5 w-full overflow-hidden rounded-full bg-[var(--surface-2)]">
                  <div
                    className="h-full rounded-full transition-[width] duration-300"
                    style={{
                      width: `${Math.min(100, pct)}%`,
                      background: fill,
                    }}
                  />
                </div>

                {it.note && compact && (
                  <div className="truncate text-[11px] leading-[1.35] text-[var(--ink-3)]">
                    {it.note}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function BarChartView({
  title,
  takeaway,
  unit,
  lower_is_better,
  items,
  panels,
  knownIssues,
  knownShas,
  onNav,
}: BarChartViewProps): React.ReactElement {
  const resolvedPanels: BarChartPanel[] =
    Array.isArray(panels) && panels.length > 0
      ? panels
      : Array.isArray(items) && items.length > 0
      ? [{ title: "", unit, lower_is_better, items }]
      : [];

  const isMulti = resolvedPanels.length > 1;
  const gridCls =
    resolvedPanels.length >= 3
      ? "grid-cols-1 md:grid-cols-3"
      : resolvedPanels.length === 2
      ? "grid-cols-1 md:grid-cols-2"
      : "grid-cols-1";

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
            <p className="max-w-[68ch] text-[13.5px] leading-[1.5] text-[var(--ink-2)]">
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

      {resolvedPanels.length === 0 ? (
        <div className="rounded-lg border border-[var(--line-subtle)] py-5 text-center text-[13px] text-[var(--ink-3)]">
          No chart data to display.
        </div>
      ) : (
        <div className={`grid gap-3 ${gridCls}`}>
          {resolvedPanels.map((p, idx) => (
            <SinglePanel key={`${p.title}-${idx}`} panel={p} compact={isMulti} />
          ))}
        </div>
      )}
    </figure>
  );
}
