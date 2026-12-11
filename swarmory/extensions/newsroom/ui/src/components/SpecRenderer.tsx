import React, {
  createContext,
  useContext,
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";
import {
  ActionProvider,
  Renderer,
  StateProvider,
  VisibilityProvider,
  defineRegistry,
  type Spec,
} from "@json-render/react";
import {
  AlertCircle,
  ArrowDown,
  ArrowUp,
  ChevronRight,
  Search,
} from "lucide-react";
import { newsroomCatalog } from "../catalog";
import { BarChartView } from "./BarChartView";
import { DiagramView } from "./DiagramView";
import { InlineRichText, MarkdownText } from "./RichText";
import {
  extractGoalFromBrief,
  matchWorkstreamLive,
  resolveBeatSlug,
  wrapSafeHtml,
} from "../lib/format";
import type {
  ReviewCallbacks,
  ReviewModel,
  RoomSnapshot,
  WorkstreamItem,
} from "../types";

interface ReviewRenderEnv {
  model: ReviewModel;
  room: RoomSnapshot | null;
  brief: string;
  isLocal: boolean;
  callbacks: ReviewCallbacks;
}

const ReviewEnvContext = createContext<ReviewRenderEnv | null>(null);

function useReviewEnv(): ReviewRenderEnv {
  const ctx = useContext(ReviewEnvContext);
  if (!ctx) {
    throw new Error("SpecRenderer components must render inside ReviewEnvContext");
  }
  return ctx;
}

type ExceptionTone = "warn" | "bad" | "neutral";

function classifyExceptionBadge(
  raw: string | undefined
): { label: string; tone: ExceptionTone } | null {
  const k = String(raw || "")
    .trim()
    .toLowerCase();
  if (!k) return null;
  if (
    k === "unverified" ||
    k === "claimed" ||
    k === "untested"
  ) {
    return { label: k === "claimed" ? "Claimed" : "Unverified", tone: "warn" };
  }
  if (k === "branch_only" || k === "branch" || k === "unmerged") {
    return { label: "Branch only", tone: "warn" };
  }
  if (
    k === "attention" ||
    k === "needs_attention" ||
    k === "needs_review" ||
    k === "warn" ||
    k === "behind" ||
    k === "stuck"
  ) {
    return {
      label: k === "needs_review" ? "Needs review" : "Needs attention",
      tone: "warn",
    };
  }
  if (k === "decision") {
    return { label: "Decision needed", tone: "warn" };
  }
  if (
    k === "failed" ||
    k === "bad" ||
    k === "error" ||
    k === "rejected" ||
    k === "blocked" ||
    k === "dropped" ||
    k === "abandoned"
  ) {
    const labelMap: Record<string, string> = {
      failed: "Failed",
      bad: "Failed",
      error: "Failed",
      rejected: "Rejected",
      blocked: "Blocked",
      dropped: "Dropped",
      abandoned: "Abandoned",
    };
    return { label: labelMap[k] || "Blocked", tone: "bad" };
  }
  return null;
}

function ExceptionPill({
  label,
  tone,
}: {
  label: string;
  tone: ExceptionTone;
}): React.ReactElement {
  const styles =
    tone === "bad"
      ? {
          color: "var(--bad)",
          background: "var(--bad-soft)",
          borderColor: "var(--bad-line)",
        }
      : tone === "warn"
      ? {
          color: "var(--warn)",
          background: "var(--warn-soft)",
          borderColor: "var(--warn-line)",
        }
      : {
          color: "var(--ink-2)",
          background: "var(--surface-2)",
          borderColor: "var(--line)",
        };
  return (
    <span
      className="inline-flex items-center rounded-full border px-2 py-[1px] text-[11px] font-medium leading-[1.4] whitespace-nowrap"
      style={styles}
    >
      {label}
    </span>
  );
}

function statusDotColor(status?: string): string {
  const s = String(status || "").toLowerCase();
  if (s === "done" || s === "leading" || s === "final" || s === "verified" || s === "ok") {
    return "var(--ok)";
  }
  if (
    s === "blocked" ||
    s === "failed" ||
    s === "rejected" ||
    s === "dropped" ||
    s === "abandoned" ||
    s === "bad"
  ) {
    return "var(--bad)";
  }
  if (
    s === "needs_review" ||
    s === "decision" ||
    s === "stuck" ||
    s === "behind" ||
    s === "warn" ||
    s === "attention"
  ) {
    return "var(--warn)";
  }
  if (s === "exploring" || s === "live" || s === "active" || s === "in_progress") {
    return "var(--accent)";
  }
  return "var(--ink-3)";
}

function MetricStripImpl({
  props,
}: {
  props: {
    title?: string;
    items?: Array<{
      label: string;
      value: string | number;
      delta?: string;
      detail?: string;
      subtext?: string;
      provenance?: string;
      flag?: string;
      status?: string;
    }>;
    from_facts?: boolean;
    fact_kinds?: string[];
    beat?: string;
  };
}): React.ReactElement | null {
  const { model } = useReviewEnv();
  let items = Array.isArray(props.items) ? props.items : [];

  if (props.from_facts && items.length === 0) {
    const kinds = Array.isArray(props.fact_kinds) ? new Set(props.fact_kinds) : null;
    items = model.newsroom.facts
      .filter(
        (f) =>
          (!f.ts || f.ts <= model.effT + 1) &&
          (!kinds || (f.kind && kinds.has(f.kind))) &&
          (!props.beat || f.beat === props.beat)
      )
      .slice(0, 4)
      .map((f) => ({
        label: f.label,
        value: f.value,
        detail: f.detail || undefined,
      }));
  }

  if (items.length === 0) return null;

  const rows: Array<typeof items> = [];
  if (items.length === 5 || items.length === 6) {
    rows.push(items.slice(0, 3), items.slice(3));
  } else {
    for (let i = 0; i < items.length; i += 4) {
      rows.push(items.slice(i, i + 4));
    }
  }

  return (
    <section className="flex flex-col gap-2">
      {props.title && (
        <h3 className="text-[13px] font-semibold text-[var(--ink)]">{props.title}</h3>
      )}
      <div className="divide-y divide-[var(--line-subtle)] rounded-lg border border-[var(--line-subtle)] bg-[var(--bg)]">
        {rows.map((rowItems, rowIdx) => {
          const colCount = rowItems.length;
          const gridCols =
            colCount === 1
              ? "sm:grid-cols-1"
              : colCount === 2
              ? "sm:grid-cols-2"
              : colCount === 3
              ? "sm:grid-cols-3"
              : "sm:grid-cols-2 lg:grid-cols-4";
          return (
            <div
              key={rowIdx}
              className={`grid grid-cols-1 ${gridCols} divide-y divide-[var(--line-subtle)] sm:divide-y-0 sm:divide-x`}
            >
              {rowItems.map((it, idx) => {
                const ex =
                  classifyExceptionBadge(it.flag) ||
                  classifyExceptionBadge(it.provenance) ||
                  classifyExceptionBadge(it.status);
                const sub = it.subtext || it.detail || "";
                const valStr = String(it.value ?? "—");
                const valSize =
                  valStr.length > 22
                    ? "text-[16px] leading-[1.3]"
                    : valStr.length > 14
                    ? "text-[18.5px] leading-[1.25]"
                    : "text-[22px] leading-[1.2]";
                return (
                  <div
                    key={`${it.label}-${rowIdx}-${idx}`}
                    className="flex min-w-0 flex-col gap-1 px-4 py-3"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-[12px] font-medium leading-[1.35] text-[var(--ink-3)]">
                        {it.label}
                      </span>
                      {ex && <ExceptionPill label={ex.label} tone={ex.tone} />}
                    </div>
                    <div
                      className={`tnum break-words font-semibold tracking-[-0.02em] text-[var(--ink)] ${valSize}`}
                    >
                      {valStr}
                    </div>
                    {(it.delta || sub) && (
                      <div className="text-[12px] leading-[1.4] text-[var(--ink-3)]">
                        {it.delta && (
                          <span className="font-medium text-[var(--ink-2)]">
                            {it.delta}
                          </span>
                        )}
                        {it.delta && sub ? " · " : ""}
                        {sub}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    </section>
  );
}

const fileContentCache = new Map<
  string,
  { content?: string; error?: string; loading?: boolean }
>();

function EvidenceImpl({
  props,
}: {
  props: {
    title?: string;
    path?: string;
    commit?: string;
    content?: string;
    takeaway?: string;
    note?: string;
    max_lines?: number;
  };
}): React.ReactElement {
  const { model, callbacks } = useReviewEnv();
  const hasInline = typeof props.content === "string";
  const cacheKey = `file:${props.path || ""}:${props.commit || ""}`;
  const [fileState, setFileState] = useState<{
    content?: string;
    error?: string;
    loading: boolean;
  }>(() => {
    if (hasInline) return { content: props.content, loading: false };
    const cached = fileContentCache.get(cacheKey);
    if (cached && !cached.loading) {
      return { content: cached.content, error: cached.error, loading: false };
    }
    return { loading: Boolean(props.path) };
  });

  useEffect(() => {
    if (hasInline) {
      setFileState({ content: props.content, loading: false });
      return;
    }
    if (!props.path) {
      setFileState({ loading: false, content: "" });
      return;
    }
    const cached = fileContentCache.get(cacheKey);
    if (cached && !cached.loading) {
      setFileState({ content: cached.content, error: cached.error, loading: false });
      return;
    }
    let cancelled = false;
    setFileState({ loading: true });
    const qs = new URLSearchParams({ path: props.path });
    if (props.commit) qs.set("commit", props.commit);
    callbacks
      .apiFetch<{ content?: string }>(`/api/file?${qs.toString()}`)
      .then((res) => {
        const content = String(res?.content ?? "");
        fileContentCache.set(cacheKey, { content, loading: false });
        if (!cancelled) setFileState({ content, loading: false });
      })
      .catch((err: unknown) => {
        const msg = err instanceof Error ? err.message : String(err);
        fileContentCache.set(cacheKey, { error: msg, loading: false });
        if (!cancelled) setFileState({ error: msg, loading: false });
      });
    return () => {
      cancelled = true;
    };
  }, [hasInline, props.content, props.path, props.commit, cacheKey, callbacks]);

  const maxLines = Math.max(1, Math.min(500, Number(props.max_lines || 120)));
  const rawContent = hasInline ? props.content || "" : fileState.content || "";
  const lines = rawContent ? rawContent.split("\n") : [];
  const truncated = lines.length > maxLines;
  const shownText = truncated ? lines.slice(0, maxLines).join("\n") : rawContent;
  const caption = props.takeaway || props.note;

  return (
    <section className="flex flex-col gap-2">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <div className="flex min-w-0 flex-col gap-0.5">
          <div className="flex flex-wrap items-baseline gap-2">
            {props.title && (
              <h4 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
                {props.title}
              </h4>
            )}
            {props.path && props.path !== props.title && (
              <span className="font-mono-code break-all text-[12px] text-[var(--ink-3)]">
                {props.path}
              </span>
            )}
          </div>
          {caption && (
            <p className="max-w-[68ch] text-[13px] leading-[1.5] text-[var(--ink-2)]">
              <InlineRichText
                text={caption}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}
        </div>
        {((props.path && !hasInline && model.hasGit) || props.commit) && (
          <div className="flex items-center gap-3 text-[12.5px]">
            {props.path && !hasInline && model.hasGit && (
              <button
                type="button"
                onClick={() => callbacks.openFile(props.path!, props.commit)}
                className="cursor-pointer font-medium text-[var(--accent-ink)] hover:underline"
              >
                Inspect full file
              </button>
            )}
            {props.commit && (
              <button
                type="button"
                onClick={() => callbacks.navParent({ commit: props.commit! })}
                className="font-mono-code cursor-pointer text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
              >
                {props.commit.slice(0, 8)}
              </button>
            )}
          </div>
        )}
      </div>

      <div className="overflow-hidden rounded-md border border-[var(--line)] bg-[var(--code-bg)]">
        {fileState.loading ? (
          <div className="px-3.5 py-3 text-[12.5px] text-[var(--ink-3)]">
            Loading excerpt…
          </div>
        ) : fileState.error ? (
          <div className="px-3.5 py-3 text-[12.5px] text-[var(--bad)]">
            {fileState.error}
          </div>
        ) : (
          <>
            <pre className="font-mono-code m-0 max-h-[340px] overflow-auto px-3.5 py-3 text-[12px] leading-[1.55] text-[var(--ink)]">
              <code>{shownText}</code>
            </pre>
            {truncated && (
              <div className="flex items-center justify-between border-t border-[var(--line-subtle)] px-3.5 py-1.5 text-[11.5px] text-[var(--ink-3)]">
                <span className="tnum">
                  Showing {maxLines} of {lines.length} lines
                </span>
                {props.path && !hasInline && (
                  <button
                    type="button"
                    onClick={() => callbacks.openFile(props.path!, props.commit)}
                    className="cursor-pointer font-medium text-[var(--accent-ink)] hover:underline"
                  >
                    Open full file
                  </button>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function WorkstreamListImpl({
  props,
}: {
  props: {
    title?: string;
    takeaway?: string;
    items: WorkstreamItem[];
  };
}): React.ReactElement {
  const { model, room, callbacks } = useReviewEnv();
  const items = Array.isArray(props.items) ? props.items : [];

  useEffect(() => {
    items.forEach((it, idx) => {
      const wsKey = it.slug || `ws-${idx}`;
      callbacks.registerWorkstream(wsKey, { ...it, slug: wsKey });
    });
  }, [items, callbacks]);

  return (
    <section className="flex flex-col gap-2.5">
      {(props.title || props.takeaway) && (
        <div className="flex flex-col gap-1">
          {props.title && (
            <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
              {props.title}
            </h3>
          )}
          {props.takeaway && (
            <p className="max-w-[68ch] text-[13.5px] leading-[1.55] text-[var(--ink-2)]">
              <InlineRichText
                text={props.takeaway}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}
        </div>
      )}

      {items.length === 0 ? (
        <div className="border-y border-[var(--line-subtle)] py-4 text-[13px] text-[var(--ink-3)]">
          No workstreams listed yet.
        </div>
      ) : (
        <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
          {items.map((it, idx) => {
            const wsKey = it.slug || `ws-${idx}`;
            const wsObj: WorkstreamItem = { ...it, slug: wsKey };
            const live = matchWorkstreamLive(wsObj, model, room);
            const exBadge = classifyExceptionBadge(it.status);
            const rejectedRaw =
              it.rejected_tries ?? it.rejected ?? it.attempts ?? null;
            let rejectedHint: string | null = null;
            if (Array.isArray(rejectedRaw) && rejectedRaw.length > 0) {
              rejectedHint = `${rejectedRaw.length} ruled out`;
            } else if (
              rejectedRaw != null &&
              rejectedRaw !== "" &&
              rejectedRaw !== 0
            ) {
              rejectedHint =
                typeof rejectedRaw === "number"
                  ? `${rejectedRaw} ruled out`
                  : String(rejectedRaw).length > 48
                  ? `${String(rejectedRaw).slice(0, 47)}…`
                  : String(rejectedRaw);
            }

            const metaBits: string[] = [];
            if (rejectedHint) metaBits.push(rejectedHint);
            if (model.hasGit && live.branches.length > 0) {
              metaBits.push(`${live.branches.length} unmerged`);
            }
            if (live.issues.length > 0) {
              const closed = live.issues.filter((x) => x.status === "closed").length;
              metaBits.push(`${closed}/${live.issues.length} issues`);
            }

            return (
              <button
                key={wsKey}
                type="button"
                onClick={() => callbacks.openWorkstream(wsObj)}
                className="group flex w-full cursor-pointer items-start justify-between gap-4 px-1.5 py-3.5 text-left transition-colors hover:bg-[var(--hover)]"
              >
                <div className="flex min-w-0 flex-1 items-start gap-3">
                  <span
                    className="mt-[7px] h-2 w-2 shrink-0 rounded-full"
                    style={{ background: statusDotColor(it.status) }}
                    aria-hidden="true"
                  />
                  <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[14.5px] font-semibold tracking-[-0.01em] text-[var(--ink)] group-hover:text-[var(--accent-ink)]">
                        {it.title}
                      </span>
                      {exBadge && (
                        <ExceptionPill label={exBadge.label} tone={exBadge.tone} />
                      )}
                    </div>
                    {it.summary && (
                      <p className="max-w-[64ch] text-[13.5px] leading-[1.52] text-[var(--ink-2)]">
                        <InlineRichText
                          text={it.summary}
                          knownIssues={model.issueIds}
                          knownShas={model.knownShas}
                          onNav={callbacks.navParent}
                        />
                      </p>
                    )}
                    {metaBits.length > 0 && (
                      <div className="tnum text-[12px] text-[var(--ink-3)]">
                        {metaBits.join(" · ")}
                      </div>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-2.5 self-center pl-2">
                  {it.metric && (
                    <span className="tnum rounded-md border border-[var(--line-subtle)] bg-[var(--surface)] px-2 py-0.5 text-right text-[12px] font-medium text-[var(--ink)]">
                      {it.metric}
                    </span>
                  )}
                  <span className="inline-flex items-center gap-0.5 text-[12.5px] font-medium text-[var(--ink-3)] transition-colors group-hover:text-[var(--accent-ink)]">
                    Inspect
                    <ChevronRight className="h-3.5 w-3.5" />
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

function DataTableImpl({
  props,
}: {
  props: {
    title?: string;
    takeaway?: string;
    columns?: Array<string | { key: string; label?: string }>;
    rows: Array<Record<string, unknown>>;
    sort_by?: string;
    sort_dir?: "asc" | "desc";
    max_rows?: number;
  };
}): React.ReactElement {
  const { model, callbacks } = useReviewEnv();
  const [sortCol, setSortCol] = useState<string>(props.sort_by || "");
  const [sortDir, setSortDir] = useState<"asc" | "desc">(
    props.sort_dir === "asc" ? "asc" : "desc"
  );
  const [filter, setFilter] = useState("");

  const rawRows = Array.isArray(props.rows) ? props.rows : [];
  const cols = useMemo(() => {
    if (Array.isArray(props.columns) && props.columns.length > 0) {
      return props.columns.map((c) =>
        typeof c === "string"
          ? { key: c, label: c }
          : { key: c.key, label: c.label || c.key }
      );
    }
    const keys = [
      ...new Set(
        rawRows.flatMap((r) =>
          Object.keys(r || {}).filter((k) => !k.startsWith("_"))
        )
      ),
    ].slice(0, 10);
    return keys.map((k) => ({ key: k, label: k }));
  }, [props.columns, rawRows]);

  const filteredSorted = useMemo(() => {
    let rows = rawRows;
    if (filter.trim()) {
      const q = filter.trim().toLowerCase();
      rows = rows.filter((r) =>
        cols.some((c) =>
          String(r?.[c.key] ?? "")
            .toLowerCase()
            .includes(q)
        )
      );
    }
    if (sortCol) {
      const dir = sortDir === "asc" ? 1 : -1;
      rows = rows.slice().sort((a, b) => {
        const va = a?.[sortCol];
        const vb = b?.[sortCol];
        if (typeof va === "number" && typeof vb === "number") {
          return (va - vb) * dir;
        }
        return (
          String(va ?? "").localeCompare(String(vb ?? ""), undefined, {
            numeric: true,
          }) * dir
        );
      });
    }
    const maxRows = Math.max(1, Math.min(200, Number(props.max_rows || 50)));
    return rows.slice(0, maxRows);
  }, [rawRows, cols, filter, sortCol, sortDir, props.max_rows]);

  const toggleSort = (key: string) => {
    if (sortCol === key) {
      setSortDir((d) => (d === "desc" ? "asc" : "desc"));
    } else {
      setSortCol(key);
      setSortDir("desc");
    }
  };

  return (
    <section className="flex flex-col gap-2.5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-0.5">
          {props.title && (
            <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
              {props.title}
            </h3>
          )}
          {props.takeaway && (
            <p className="max-w-[68ch] text-[13px] leading-[1.5] text-[var(--ink-2)]">
              <InlineRichText
                text={props.takeaway}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}
        </div>
        {(rawRows.length > 6 || filter) && (
          <div className="relative flex items-center">
            <Search className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-[var(--ink-3)]" />
            <input
              type="search"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Filter rows…"
              aria-label="Filter table rows"
              className="h-7 w-44 rounded-md border border-[var(--line)] bg-[var(--bg)] pr-2.5 pl-8 text-[12px] text-[var(--ink)] placeholder:text-[var(--ink-3)] focus:border-[var(--accent)]"
            />
          </div>
        )}
      </div>

      {filteredSorted.length === 0 ? (
        <div className="rounded-lg border border-[var(--line-subtle)] py-4 text-center text-[13px] text-[var(--ink-3)]">
          No matching rows.
        </div>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-[var(--line-subtle)] bg-[var(--bg)]">
          <table className="w-full border-collapse text-left text-[13px]">
            <thead>
              <tr className="border-b border-[var(--line)] bg-[var(--surface)]">
                {cols.map((c) => {
                  const isActive = sortCol === c.key;
                  return (
                    <th
                      key={c.key}
                      className="px-3 py-2 text-[11.5px] font-medium whitespace-nowrap text-[var(--ink-3)]"
                    >
                      <button
                        type="button"
                        onClick={() => toggleSort(c.key)}
                        className="inline-flex cursor-pointer items-center gap-1 hover:text-[var(--ink)]"
                      >
                        <span>{c.label}</span>
                        {isActive &&
                          (sortDir === "asc" ? (
                            <ArrowUp className="h-3 w-3" />
                          ) : (
                            <ArrowDown className="h-3 w-3" />
                          ))}
                      </button>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--line-subtle)]">
              {filteredSorted.map((row, rIdx) => (
                <tr key={rIdx} className="hover:bg-[var(--hover)]">
                  {cols.map((c, cIdx) => {
                    const val = row?.[c.key];
                    const isNum = typeof val === "number";
                    const txt =
                      val === null || val === undefined
                        ? "—"
                        : typeof val === "object"
                        ? JSON.stringify(val)
                        : String(val);
                    const isShortCol =
                      cIdx === 0 &&
                      filteredSorted.every(
                        (r) => String(r?.[c.key] ?? "").length <= 22
                      );
                    return (
                      <td
                        key={c.key}
                        className={`px-3 py-2.5 align-top ${
                          cIdx === 0
                            ? "font-medium text-[var(--ink)]"
                            : "text-[var(--ink-2)]"
                        } ${isNum ? "tnum text-[var(--ink)]" : ""} ${
                          isShortCol ? "whitespace-nowrap" : ""
                        }`}
                      >
                        {isNum ? (
                          txt
                        ) : (
                          <InlineRichText
                            text={txt}
                            knownIssues={model.issueIds}
                            knownShas={model.knownShas}
                            onNav={callbacks.navParent}
                          />
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function HtmlWidgetImpl({
  props,
}: {
  props: {
    title?: string;
    takeaway?: string;
    html?: string;
    path?: string;
    commit?: string;
    height?: number;
  };
}): React.ReactElement {
  const { model, callbacks } = useReviewEnv();
  const widgetId = useId();
  const fallbackHeight = Math.max(100, Math.min(1400, Number(props.height || 360)));
  const [frameHeight, setFrameHeight] = useState<number>(fallbackHeight);
  const [fetchedHtml, setFetchedHtml] = useState<string | null>(
    props.html ? props.html : null
  );
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setFrameHeight(fallbackHeight);
  }, [fallbackHeight]);

  useEffect(() => {
    if (props.html) {
      setFetchedHtml(props.html);
      setError(null);
      return;
    }
    if (!props.path) {
      setFetchedHtml("");
      return;
    }
    let cancelled = false;
    const qs = new URLSearchParams({ path: props.path });
    if (props.commit) qs.set("commit", props.commit);
    callbacks
      .apiFetch<{ content?: string }>(`/api/file?${qs.toString()}`)
      .then((res) => {
        if (!cancelled) {
          setFetchedHtml(String(res?.content ?? ""));
          setError(null);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : String(err));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [props.html, props.path, props.commit, callbacks]);

  useEffect(() => {
    const onMsg = (ev: MessageEvent) => {
      const d = ev.data;
      if (
        d &&
        typeof d === "object" &&
        d.type === "newsroom:widget-height" &&
        d.id === widgetId &&
        typeof d.height === "number" &&
        Number.isFinite(d.height)
      ) {
        const clamped = Math.max(100, Math.min(1400, Math.ceil(d.height) + 8));
        setFrameHeight(clamped);
      }
    };
    window.addEventListener("message", onMsg);
    return () => window.removeEventListener("message", onMsg);
  }, [widgetId]);

  const srcDoc = useMemo(
    () => (fetchedHtml !== null ? wrapSafeHtml(fetchedHtml, widgetId) : ""),
    [fetchedHtml, widgetId]
  );

  return (
    <section className="flex flex-col gap-2.5">
      {(props.title || props.takeaway) && (
        <div className="flex flex-col gap-0.5">
          {props.title && (
            <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
              {props.title}
            </h3>
          )}
          {props.takeaway && (
            <p className="max-w-[68ch] text-[13px] leading-[1.5] text-[var(--ink-2)]">
              <InlineRichText
                text={props.takeaway}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}
        </div>
      )}
      <div className="overflow-hidden rounded-lg border border-[var(--line)] bg-white">
        {error ? (
          <div className="bg-[var(--bg)] px-4 py-3 text-[13px] text-[var(--bad)]">
            {error}
          </div>
        ) : fetchedHtml === null ? (
          <div className="bg-[var(--bg)] px-4 py-3 text-[13px] text-[var(--ink-3)]">
            Loading visual…
          </div>
        ) : (
          <iframe
            title={props.title || "Interactive visual"}
            sandbox="allow-scripts"
            referrerPolicy="no-referrer"
            srcDoc={srcDoc}
            style={{
              width: "100%",
              height: `${frameHeight}px`,
              border: 0,
              display: "block",
            }}
          />
        )}
      </div>
    </section>
  );
}

const { registry: newsroomRegistry } = defineRegistry(newsroomCatalog, {
  components: {
    Stack: ({ props, children }) => {
      const isRow = props.direction === "row";
      const gap =
        typeof props.gap === "number" && Number.isFinite(props.gap)
          ? Math.max(0, Math.min(64, props.gap))
          : isRow
          ? 20
          : 26;
      return (
        <div
          className={`flex min-w-0 ${
            isRow ? "flex-row flex-wrap items-start [&>*]:min-w-[260px] [&>*]:flex-1" : "flex-col"
          }`}
          style={{ gap: `${gap}px` }}
        >
          {children}
        </div>
      );
    },

    Headline: ({ props }) => {
      const { model, room, brief, isLocal, callbacks } = useReviewEnv();
      const goalText =
        props.problem || (!isLocal ? extractGoalFromBrief(brief) : "");
      const statusBadge = classifyExceptionBadge(props.status);
      const exceptions = Array.isArray(props.exceptions)
        ? props.exceptions.filter((x) => typeof x === "string" && x.trim())
        : typeof props.exceptions === "string" && props.exceptions.trim()
        ? [props.exceptions.trim()]
        : [];
      const guideItems = Array.isArray(props.where_to_look)
        ? props.where_to_look
        : [];

      // Compact deterministic team summary on front page
      let teamLine = "";
      if (!isLocal) {
        const agents =
          Array.isArray(room?.agents) && room.agents.length > 0
            ? room.agents
            : [...model.agentsMap.values()];
        let workers = 0;
        let reporters = 0;
        let editors = 0;
        for (const a of agents) {
          const r = String(a?.role || "").toLowerCase();
          if (r === "editor") editors += 1;
          else if (r === "reporter") reporters += 1;
          else workers += 1;
        }
        const parts: string[] = [];
        if (workers > 0) parts.push(`${workers} worker${workers === 1 ? "" : "s"}`);
        if (reporters > 0) parts.push(`${reporters} reporter${reporters === 1 ? "" : "s"}`);
        if (editors > 0) parts.push(`${editors} editor`);
        teamLine = parts.join(" · ");
      }

      return (
        <header className="flex flex-col gap-3">
          {goalText && (
            <div className="flex flex-col gap-1 rounded-lg border border-[var(--line-subtle)] bg-[var(--surface)]/80 px-3.5 py-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px]">
                <span className="font-semibold uppercase tracking-[0.04em] text-[var(--ink-3)]">
                  Task
                </span>
                {teamLine && (
                  <span className="tnum text-[var(--ink-3)]">{teamLine}</span>
                )}
              </div>
              <p className="m-0 max-w-[76ch] text-[13px] leading-[1.45] text-[var(--ink-2)]">
                <InlineRichText
                  text={goalText}
                  knownIssues={model.issueIds}
                  knownShas={model.knownShas}
                  onNav={callbacks.navParent}
                />
              </p>
            </div>
          )}

          <div className="flex flex-wrap items-baseline gap-3">
            {props.title && (
              <h1 className="text-[22px] font-semibold leading-[1.24] tracking-[-0.022em] text-[var(--ink)]">
                <InlineRichText
                  text={props.title}
                  knownIssues={model.issueIds}
                  knownShas={model.knownShas}
                  onNav={callbacks.navParent}
                />
              </h1>
            )}
            {statusBadge && (
              <ExceptionPill label={statusBadge.label} tone={statusBadge.tone} />
            )}
          </div>

          {props.thesis && (
            <p className="max-w-[68ch] text-[14.5px] leading-[1.6] text-[var(--ink-2)]">
              <InlineRichText
                text={props.thesis}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}

          {exceptions.length > 0 && (
            <ul className="mt-0.5 space-y-1.5 border-l-2 border-[var(--warn)] pl-3.5 text-[13.5px] leading-[1.5] text-[var(--ink-2)]">
              {exceptions.map((ex, idx) => (
                <li key={idx} className="flex items-start gap-2">
                  <AlertCircle className="mt-[3px] h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
                  <span>
                    <InlineRichText
                      text={ex}
                      knownIssues={model.issueIds}
                      knownShas={model.knownShas}
                      onNav={callbacks.navParent}
                    />
                  </span>
                </li>
              ))}
            </ul>
          )}

          {guideItems.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5 text-[12.5px]">
              <span className="mr-1 text-[11.5px] font-medium text-[var(--ink-3)]">
                Beats:
              </span>
              {guideItems.map((it, idx) => {
                const resolvedSlug = resolveBeatSlug(
                  it.slug,
                  model.newsroom.ifaces
                );
                const targetSlug = resolvedSlug || it.slug;
                const openTarget = () => {
                  if (!targetSlug) return;
                  const existing = callbacks.lookupWorkstream(targetSlug);
                  callbacks.openWorkstream(
                    existing || {
                      slug: targetSlug,
                      title: it.label,
                      summary: it.why || "",
                    }
                  );
                };
                return targetSlug ? (
                  <button
                    key={idx}
                    type="button"
                    title={it.why || it.label}
                    onClick={openTarget}
                    className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-[var(--line)] bg-[var(--surface)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--accent-ink)] transition-colors hover:border-[var(--accent)]/40 hover:bg-[var(--accent-soft)]"
                  >
                    <span>{it.label}</span>
                    <ChevronRight className="h-3 w-3 opacity-70" />
                  </button>
                ) : (
                  <span
                    key={idx}
                    title={it.why || it.label}
                    className="rounded-md border border-[var(--line-subtle)] bg-[var(--surface)] px-2.5 py-0.5 text-[12px] font-medium text-[var(--ink-2)]"
                  >
                    {it.label}
                  </span>
                );
              })}
            </div>
          )}
        </header>
      );
    },

    MetricStrip: ({ props }) => <MetricStripImpl props={props} />,
    KPIStrip: ({ props }) => <MetricStripImpl props={props} />,

    BarChart: ({ props }) => {
      const { model, callbacks } = useReviewEnv();
      return (
        <BarChartView
          title={props.title}
          takeaway={props.takeaway}
          unit={props.unit}
          lower_is_better={props.lower_is_better}
          items={props.items}
          panels={props.panels}
          knownIssues={model.issueIds}
          knownShas={model.knownShas}
          onNav={callbacks.navParent}
        />
      );
    },

    Diagram: ({ props }) => {
      const { model, callbacks } = useReviewEnv();
      return (
        <DiagramView
          title={props.title}
          takeaway={props.takeaway}
          direction={props.direction || "LR"}
          nodes={props.nodes || []}
          edges={props.edges || []}
          knownIssues={model.issueIds}
          knownShas={model.knownShas}
          onNav={callbacks.navParent}
        />
      );
    },

    Comparison: ({ props }) => {
      const { model, callbacks } = useReviewEnv();
      const cols = Array.isArray(props.columns) ? props.columns : [];
      const rows = Array.isArray(props.rows) ? props.rows : [];
      return (
        <section className="flex flex-col gap-2.5">
          {(props.title || props.takeaway) && (
            <div className="flex flex-col gap-0.5">
              {props.title && (
                <h3 className="text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)]">
                  {props.title}
                </h3>
              )}
              {props.takeaway && (
                <p className="max-w-[68ch] text-[13px] leading-[1.5] text-[var(--ink-2)]">
                  <InlineRichText
                    text={props.takeaway}
                    knownIssues={model.issueIds}
                    knownShas={model.knownShas}
                    onNav={callbacks.navParent}
                  />
                </p>
              )}
            </div>
          )}
          <div className="overflow-x-auto rounded-lg border border-[var(--line-subtle)] bg-[var(--bg)]">
            <table className="w-full border-collapse text-left text-[13px]">
              <thead>
                <tr className="border-b border-[var(--line)] bg-[var(--surface)]">
                  <th className="px-3 py-2 text-[11.5px] font-medium text-[var(--ink-3)]" />
                  {cols.map((c, idx) => (
                    <th
                      key={idx}
                      className="px-3 py-2 text-[11.5px] font-medium whitespace-nowrap text-[var(--ink-3)]"
                    >
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--line-subtle)]">
                {rows.map((r, rIdx) => {
                  const hiSet = new Set<number>(
                    Array.isArray(r.highlight)
                      ? r.highlight
                      : typeof r.highlight === "number"
                      ? [r.highlight]
                      : []
                  );
                  return (
                    <tr key={rIdx} className="hover:bg-[var(--hover)]">
                      <td className="whitespace-nowrap px-3 py-2.5 align-top font-medium text-[var(--ink)]">
                        {r.label}
                      </td>
                      {(r.values || []).map((v, cIdx) => {
                        const isHi = hiSet.has(cIdx);
                        const txt =
                          v === null || v === undefined ? "—" : String(v);
                        return (
                          <td
                            key={cIdx}
                            className={`tnum px-3 py-2.5 align-top ${
                              isHi
                                ? "font-semibold text-[var(--ok)]"
                                : "text-[var(--ink-2)]"
                            }`}
                            style={
                              isHi ? { background: "var(--ok-soft)" } : undefined
                            }
                          >
                            {isHi ? (
                              <span className="inline-flex items-baseline gap-1.5">
                                <span
                                  className="inline-block h-1.5 w-1.5 shrink-0 self-center rounded-full"
                                  style={{ background: "var(--ok)" }}
                                  aria-hidden="true"
                                />
                                <InlineRichText
                                  text={txt}
                                  knownIssues={model.issueIds}
                                  knownShas={model.knownShas}
                                  onNav={callbacks.navParent}
                                />
                              </span>
                            ) : (
                              <InlineRichText
                                text={txt}
                                knownIssues={model.issueIds}
                                knownShas={model.knownShas}
                                onNav={callbacks.navParent}
                              />
                            )}
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      );
    },

    Evidence: ({ props }) => <EvidenceImpl props={props} />,
    FileCard: ({ props }) => <EvidenceImpl props={props} />,

    WorkstreamList: ({ props }) => <WorkstreamListImpl props={props} />,
    WorkstreamGrid: ({ props }) => <WorkstreamListImpl props={props} />,

    DataTable: ({ props }) => <DataTableImpl props={props} />,

    Markdown: ({ props }) => {
      const { model, callbacks } = useReviewEnv();
      return (
        <MarkdownText
          text={String(props.text ?? props.content ?? "")}
          knownIssues={model.issueIds}
          knownShas={model.knownShas}
          onNav={callbacks.navParent}
        />
      );
    },

    Callout: ({ props }) => {
      const { model, callbacks } = useReviewEnv();
      const tone = props.tone || "info";
      const styleMap: Record<string, { border: string; bg: string }> = {
        info: { border: "var(--accent)", bg: "var(--surface)" },
        ok: { border: "var(--ok)", bg: "var(--ok-soft)" },
        warn: { border: "var(--warn)", bg: "var(--warn-soft)" },
        bad: { border: "var(--bad)", bg: "var(--bad-soft)" },
      };
      const st = styleMap[tone] || styleMap.info;
      const items = Array.isArray(props.items)
        ? props.items.filter((x) => typeof x === "string" && x.trim())
        : [];
      return (
        <aside
          className="rounded-r-md border-l-2 px-4 py-3"
          style={{ borderLeftColor: st.border, background: st.bg }}
        >
          {props.title && (
            <div className="mb-1.5 text-[13.5px] font-semibold text-[var(--ink)]">
              {props.title}
            </div>
          )}
          {props.text && (
            <MarkdownText
              text={String(props.text)}
              knownIssues={model.issueIds}
              knownShas={model.knownShas}
              onNav={callbacks.navParent}
            />
          )}
          {items.length > 0 && (
            <ul className="mt-1 space-y-1.5 pl-4 text-[13.5px] leading-[1.55] text-[var(--ink-2)] list-disc marker:text-[var(--ink-3)]">
              {items.map((item, idx) => (
                <li key={idx} className="max-w-[68ch]">
                  <InlineRichText
                    text={item}
                    knownIssues={model.issueIds}
                    knownShas={model.knownShas}
                    onNav={callbacks.navParent}
                  />
                </li>
              ))}
            </ul>
          )}
        </aside>
      );
    },

    HtmlWidget: ({ props }) => <HtmlWidgetImpl props={props} />,
  },
});

function parseSpecSafe(rawText: string): { spec: Spec | null; error: string | null } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(String(rawText || "{}"));
  } catch (err) {
    return {
      spec: null,
      error: err instanceof Error ? err.message : "Invalid JSON",
    };
  }
  if (!parsed || typeof parsed !== "object") {
    return { spec: null, error: "Expected a JSON object with root and elements." };
  }
  const obj = parsed as Record<string, unknown>;
  const root = obj.root;
  const elements = obj.elements;
  if (
    typeof root !== "string" ||
    !root ||
    !elements ||
    typeof elements !== "object" ||
    !(root in (elements as Record<string, unknown>))
  ) {
    return {
      spec: null,
      error: "Spec is missing a valid root element in elements.",
    };
  }
  // Ensure every element has a props object (defensive for older/minimal specs)
  const normalizedElements: Record<string, unknown> = {};
  for (const [id, el] of Object.entries(elements as Record<string, unknown>)) {
    if (el && typeof el === "object") {
      const rec = el as Record<string, unknown>;
      normalizedElements[id] = {
        ...rec,
        props: rec.props && typeof rec.props === "object" ? rec.props : {},
      };
    }
  }
  return {
    spec: {
      root,
      elements: normalizedElements as Spec["elements"],
      ...(obj.state && typeof obj.state === "object"
        ? { state: obj.state as Record<string, unknown> }
        : {}),
    },
    error: null,
  };
}

export interface SpecRendererProps {
  format?: string;
  content?: string;
  model: ReviewModel;
  room: RoomSnapshot | null;
  brief: string;
  isLocal: boolean;
  callbacks: ReviewCallbacks;
}

export function SpecRenderer({
  format = "spec",
  content = "",
  model,
  room,
  brief,
  isLocal,
  callbacks,
}: SpecRendererProps): React.ReactElement {
  const env = useMemo<ReviewRenderEnv>(
    () => ({ model, room, brief, isLocal, callbacks }),
    [model, room, brief, isLocal, callbacks]
  );

  const parsed = useMemo(
    () => (format === "spec" ? parseSpecSafe(content) : { spec: null, error: null }),
    [format, content]
  );

  if (format === "html") {
    return (
      <ReviewEnvContext.Provider value={env}>
        <HtmlWidgetImpl props={{ html: content, height: 600 }} />
      </ReviewEnvContext.Provider>
    );
  }

  if (format !== "spec") {
    return (
      <MarkdownText
        text={content}
        knownIssues={model.issueIds}
        knownShas={model.knownShas}
        onNav={callbacks.navParent}
      />
    );
  }

  if (parsed.error || !parsed.spec) {
    return (
      <aside
        className="rounded-r-md border-l-2 px-4 py-3"
        style={{ borderLeftColor: "var(--bad)", background: "var(--bad-soft)" }}
      >
        <div className="text-[13.5px] font-semibold text-[var(--ink)]">
          Unable to render review spec
        </div>
        <p className="mt-1 text-[13px] text-[var(--ink-2)]">{parsed.error}</p>
      </aside>
    );
  }

  return (
    <ReviewEnvContext.Provider value={env}>
      <StateProvider initialState={parsed.spec.state || {}}>
        <VisibilityProvider>
          <ActionProvider>
            <div className="flex flex-col gap-7">
              <Renderer
                spec={parsed.spec}
                registry={newsroomRegistry}
                fallback={({ element }) => (
                  <div className="border-l-2 border-[var(--line)] pl-3 text-[12.5px] text-[var(--ink-3)]">
                    Unsupported block: <code className="font-mono-code">{element.type}</code>
                  </div>
                )}
              />
            </div>
          </ActionProvider>
        </VisibilityProvider>
      </StateProvider>
    </ReviewEnvContext.Provider>
  );
}
