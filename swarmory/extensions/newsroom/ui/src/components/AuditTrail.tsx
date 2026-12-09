import React, { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { fmtRel, sanitizeSnapForJson } from "../lib/format";
import type { ParentNavPayload, ReviewModel } from "../types";

interface AuditTrailProps {
  model: ReviewModel;
  onNav: (payload: ParentNavPayload) => void;
}

export function AuditTrail({ model, onNav }: AuditTrailProps): React.ReactElement {
  const [open, setOpen] = useState(false);
  const [jsonOpen, setJsonOpen] = useState(false);

  const facts = model.newsroom.facts;
  const events = model.newsroomEvents;
  const snap = model.newsroom.snap;
  const sortedFacts = facts.slice().sort((a, b) => (a.seq || 0) - (b.seq || 0));
  const recentEvents = events.slice().reverse().slice(0, 80);

  return (
    <footer className="mt-4 border-t border-[var(--line-subtle)] pt-4">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full cursor-pointer items-center justify-between gap-3 py-1 text-left text-[12.5px] text-[var(--ink-3)] transition-colors hover:text-[var(--ink-2)]"
      >
        <span className="inline-flex items-center gap-1.5 font-medium">
          {open ? (
            <ChevronDown className="h-3.5 w-3.5" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5" />
          )}
          Audit trail &amp; raw data
        </span>
        <span className="tnum">
          {model.roomNotes.length > 0
            ? `${model.roomNotes.length} receipt${model.roomNotes.length === 1 ? "" : "s"} · `
            : ""}
          {facts.length > 0
            ? `${facts.length} fact${facts.length === 1 ? "" : "s"} · `
            : ""}
          {events.length} update{events.length === 1 ? "" : "s"}
        </span>
      </button>

      {open && (
        <div className="mt-4 flex flex-col gap-6 pl-1">
          {sortedFacts.length > 0 && (
            <section className="flex flex-col gap-2">
              <h3 className="text-[12px] font-semibold text-[var(--ink-2)]">
                Supporting Notes
              </h3>
              <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                {sortedFacts.map((f) => {
                  const src = String(f.source || "").trim();
                  const isCommitSrc = src.startsWith("commit:");
                  const commitSha = isCommitSrc ? src.slice(7).trim() : "";
                  return (
                    <div
                      key={f.id}
                      className="grid grid-cols-[44px_76px_minmax(0,1fr)_auto] items-baseline gap-3 py-2 text-[12.5px]"
                    >
                      <time className="tnum text-[11.5px] text-[var(--ink-3)]">
                        {f.ts ? fmtRel(f.ts, model.t0) : "—"}
                      </time>
                      <span className="text-[11.5px] font-medium text-[var(--ink-3)]">
                        {f.kind || "note"}
                      </span>
                      <div className="min-w-0 break-words text-[var(--ink-2)]">
                        <span className="font-medium text-[var(--ink)]">{f.label}</span>
                        {" — "}
                        {f.value}
                        {f.detail && (
                          <span className="text-[var(--ink-3)]"> ({f.detail})</span>
                        )}
                        {src && (
                          <span className="ml-2 inline-block">
                            {isCommitSrc ? (
                              <button
                                type="button"
                                onClick={() => onNav({ commit: commitSha })}
                                className="font-mono-code cursor-pointer rounded bg-[var(--surface-2)] px-1.5 py-[1px] text-[11px] text-[var(--accent-ink)] hover:underline"
                              >
                                {commitSha.slice(0, 8)}
                              </button>
                            ) : (
                              <span className="font-mono-code rounded bg-[var(--surface-2)] px-1.5 py-[1px] text-[11px] text-[var(--ink-3)]">
                                {src}
                              </span>
                            )}
                          </span>
                        )}
                      </div>
                      <span className="text-[11.5px] text-[var(--ink-3)]">
                        {f.by || ""}
                      </span>
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          <section className="flex flex-col gap-2">
            <h3 className="text-[12px] font-semibold text-[var(--ink-2)]">
              Update Log
            </h3>
            {recentEvents.length === 0 ? (
              <p className="text-[12.5px] text-[var(--ink-3)]">No updates yet.</p>
            ) : (
              <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                {recentEvents.map((ev) => {
                  const b = (ev.body || {}) as Record<string, unknown>;
                  const isFact =
                    ev.kind === "newsroom.fact_recorded" ||
                    ev.kind === "ui.fact_recorded";
                  const isNote = ev.kind === "newsroom.note_recorded";
                  const isPub =
                    ev.kind === "newsroom.published" ||
                    ev.kind === "ui.published";
                  return (
                    <div
                      key={ev.seq}
                      className="grid grid-cols-[44px_100px_minmax(0,1fr)] items-baseline gap-3 py-2 text-[12.5px]"
                    >
                      <time className="tnum text-[11.5px] text-[var(--ink-3)]">
                        {fmtRel(ev.ts, model.t0)}
                      </time>
                      <button
                        type="button"
                        onClick={() => ev.by && onNav({ agent: ev.by })}
                        className="cursor-pointer truncate text-left font-medium text-[var(--ink)] hover:underline"
                      >
                        {ev.by || "sys"}
                      </button>
                      <div className="min-w-0 break-words text-[var(--ink-2)]">
                        {isFact ? (
                          <>
                            <span className="font-medium text-[var(--ink)]">
                              {String(b.label || b.id || "")}
                            </span>
                            {" — "}
                            {String(b.value || "")}
                          </>
                        ) : isNote ? (
                          <>
                            noted on{" "}
                            <span className="font-medium text-[var(--ink)]">
                              {String(b.beat || "general")}
                            </span>
                            {b.status ? (
                              <span className="text-[var(--ink-3)]">
                                {" "}
                                ({String(b.status)})
                              </span>
                            ) : null}
                            {" — "}
                            {String(b.what || "")}
                          </>
                        ) : isPub ? (
                          <>
                            published{" "}
                            <span className="font-medium text-[var(--ink)]">
                              {String(b.title || b.slug || "")}
                            </span>{" "}
                            <span className="text-[var(--ink-3)]">
                              ({String(b.scope || "global")} ·{" "}
                              {String(b.format || "markdown")})
                            </span>
                            {(b.delta || b.summary) ? (
                              <span>
                                {" — "}
                                {String(b.delta || b.summary)}
                              </span>
                            ) : null}
                          </>
                        ) : (
                          <>
                            <code className="font-mono-code text-[11.5px]">
                              {ev.kind}
                            </code>{" "}
                            {JSON.stringify(b).slice(0, 160)}
                          </>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {Object.keys(snap).length > 0 && (
            <section className="flex flex-col gap-2">
              <button
                type="button"
                onClick={() => setJsonOpen((v) => !v)}
                className="inline-flex w-fit cursor-pointer items-center gap-1 text-[12px] text-[var(--ink-3)] hover:text-[var(--ink-2)]"
              >
                {jsonOpen ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
                Raw JSON (summary.sections.newsroom)
              </button>
              {jsonOpen && (
                <pre className="font-mono-code m-0 max-h-[320px] overflow-auto rounded-md border border-[var(--line)] bg-[var(--code-bg)] p-3 text-[11.5px] leading-[1.5] text-[var(--ink)]">
                  <code>
                    {JSON.stringify(sanitizeSnapForJson(snap), null, 2)}
                  </code>
                </pre>
              )}
            </section>
          )}
        </div>
      )}
    </footer>
  );
}
