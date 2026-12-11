import React from "react";
import {
  ArrowLeft,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  CircleDot,
  ExternalLink,
  FileCode2,
  GitBranch,
  GitCommitHorizontal,
} from "lucide-react";
import { SpecRenderer } from "./SpecRenderer";
import { InlineRichText, MarkdownText } from "./RichText";
import { agentColor, fmtRel, initials, matchWorkstreamLive } from "../lib/format";
import type {
  NewsroomInterface,
  ReviewCallbacks,
  ReviewModel,
  RoomSnapshot,
  WorkstreamItem,
} from "../types";

interface LocalSheetProps {
  workstream: WorkstreamItem;
  beatIface: NewsroomInterface | null;
  model: ReviewModel;
  room: RoomSnapshot | null;
  brief: string;
  callbacks: ReviewCallbacks;
  rawOpen: boolean;
  onToggleRaw: (open: boolean) => void;
  onBack: () => void;
}

function noteStatusStyle(status?: string): { label: string; color: string; bg: string; line: string } | null {
  const s = String(status || "").trim().toLowerCase();
  if (!s || s === "ok" || s === "done" || s === "verified" || s === "landed") return null;
  if (s === "failed" || s === "rejected" || s === "blocked" || s === "bad") {
    return {
      label: s.charAt(0).toUpperCase() + s.slice(1),
      color: "var(--bad)",
      bg: "var(--bad-soft)",
      line: "var(--bad-line)",
    };
  }
  return {
    label: s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase()),
    color: "var(--warn)",
    bg: "var(--warn-soft)",
    line: "var(--warn-line)",
  };
}

export function LocalSheet({
  workstream,
  beatIface,
  model,
  room,
  brief,
  callbacks,
  rawOpen,
  onToggleRaw,
  onBack,
}: LocalSheetProps): React.ReactElement {
  const live = matchWorkstreamLive(workstream, model, room);

  let latestFormat = beatIface?.format || "spec";
  let latestContent = beatIface?.content || "";
  if (beatIface?.versions && beatIface.versions.length > 0) {
    const latest = beatIface.versions[beatIface.versions.length - 1];
    latestFormat = latest.format || beatIface.format || "spec";
    latestContent = latest.content ?? beatIface.content ?? "";
  }

  const rawBits: string[] = [];
  if (live.notes.length) {
    rawBits.push(`${live.notes.length} note${live.notes.length === 1 ? "" : "s"}`);
  }
  if (live.files.length) {
    rawBits.push(`${live.files.length} file${live.files.length === 1 ? "" : "s"}`);
  }
  if (live.jobs.length) {
    rawBits.push(`${live.jobs.length} check${live.jobs.length === 1 ? "" : "s"}`);
  }
  if (live.commits.length) {
    rawBits.push(`${live.commits.length} commit${live.commits.length === 1 ? "" : "s"}`);
  }
  if (live.branches.length) {
    rawBits.push(`${live.branches.length} branch${live.branches.length === 1 ? "" : "es"}`);
  }
  if (live.issues.length) {
    rawBits.push(`${live.issues.length} issue${live.issues.length === 1 ? "" : "s"}`);
  }
  if (live.messages.length) {
    rawBits.push(`${live.messages.length} msg${live.messages.length === 1 ? "" : "s"}`);
  }

  const hasAnyRaw = rawBits.length > 0;

  return (
    <div className="flex flex-col gap-7">
      {/* Quiet local top bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line-subtle)] pb-3">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={onBack}
            className="inline-flex cursor-pointer items-center gap-1.5 rounded-md px-2 py-1 -ml-2 text-[13px] font-medium text-[var(--accent-ink)] transition-colors hover:bg-[var(--accent-soft)]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            Back to Review
          </button>
          <span className="text-[var(--line)]">/</span>
          <span className="text-[13px] font-medium text-[var(--ink-2)]">
            {workstream.title || workstream.slug}
          </span>
        </div>

        {live.chName && (
          <button
            type="button"
            onClick={() => callbacks.navParent({ channel: live.chName })}
            className="inline-flex cursor-pointer items-center gap-1 text-[12.5px] font-medium text-[var(--accent-ink)] hover:underline"
          >
            <span>Open #{live.chName}</span>
            <ExternalLink className="h-3 w-3" />
          </button>
        )}
      </div>

      {/* Above-the-fold local editorial review */}
      {beatIface ? (
        <SpecRenderer
          format={latestFormat}
          content={latestContent}
          model={model}
          room={room}
          brief={brief}
          isLocal={true}
          callbacks={callbacks}
        />
      ) : (
        <header className="flex flex-col gap-2.5">
          <h1 className="text-[22px] font-semibold leading-[1.25] tracking-[-0.02em] text-[var(--ink)]">
            {workstream.title || workstream.slug}
          </h1>
          {workstream.summary && (
            <p className="max-w-[68ch] text-[15px] leading-[1.65] text-[var(--ink-2)]">
              <InlineRichText
                text={workstream.summary}
                knownIssues={model.issueIds}
                knownShas={model.knownShas}
                onNav={callbacks.navParent}
              />
            </p>
          )}
        </header>
      )}

      {/* Ruled-out attempts summarized cleanly inside the Local Sheet */}
      {Array.isArray(workstream.rejected) && workstream.rejected.length > 0 && (
        <section className="rounded-lg border border-[var(--line-subtle)] bg-[var(--surface)]/70 px-4 py-3">
          <h3 className="mb-1.5 text-[12.5px] font-semibold text-[var(--ink)]">
            Tried and ruled out ({workstream.rejected.length})
          </h3>
          <ul className="space-y-1 pl-4 text-[13px] leading-[1.55] text-[var(--ink-2)] list-disc marker:text-[var(--ink-3)]">
            {workstream.rejected.map((item, idx) => (
              <li key={idx}>
                <InlineRichText
                  text={String(item)}
                  knownIssues={model.issueIds}
                  knownShas={model.knownShas}
                  onNav={callbacks.navParent}
                />
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* Below-the-fold single collapsed raw evidence disclosure */}
      <div className="border-t border-[var(--line)] pt-4">
        <button
          type="button"
          onClick={() => onToggleRaw(!rawOpen)}
          aria-expanded={rawOpen}
          className="flex w-full cursor-pointer items-center justify-between gap-3 py-1 text-left text-[13px] text-[var(--ink-2)] transition-colors hover:text-[var(--ink)]"
        >
          <span className="inline-flex items-center gap-1.5 font-medium">
            {rawOpen ? (
              <ChevronDown className="h-4 w-4 text-[var(--ink-3)]" />
            ) : (
              <ChevronRight className="h-4 w-4 text-[var(--ink-3)]" />
            )}
            Inspect raw evidence
          </span>
          <span className="tnum text-[12px] text-[var(--ink-3)]">
            {hasAnyRaw ? rawBits.join(" · ") : "No raw artifacts matched yet"}
          </span>
        </button>

        {rawOpen && (
          <div className="mt-5 flex flex-col gap-7 pl-1">
            {!hasAnyRaw && (
              <p className="text-[13px] text-[var(--ink-3)]">
                No matching notes, files, checks, commits, issues, or discussion messages yet.
              </p>
            )}

            {/* 1. Worker Notes & Receipts */}
            {live.notes.length > 0 && (
              <section className="flex flex-col gap-2.5">
                <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                  Worker Notes &amp; Receipts ({live.notes.length})
                </h3>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.notes.map((n, idx) => {
                    const who = n.by || n.author || "";
                    const st = noteStatusStyle(n.status);
                    return (
                      <div key={n.id || idx} className="flex flex-col gap-1.5 py-3">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            {who && (
                              <button
                                type="button"
                                onClick={() => callbacks.navParent({ agent: who })}
                                className="cursor-pointer text-[12.5px] font-semibold text-[var(--ink)] hover:underline"
                              >
                                {who}
                              </button>
                            )}
                            {st && (
                              <span
                                className="inline-flex items-center rounded-full border px-2 py-[1px] text-[11px] font-medium"
                                style={{
                                  color: st.color,
                                  background: st.bg,
                                  borderColor: st.line,
                                }}
                              >
                                {st.label}
                              </span>
                            )}
                          </div>
                          {n.ts ? (
                            <time className="tnum text-[11.5px] text-[var(--ink-3)]">
                              {fmtRel(n.ts, model.t0)}
                            </time>
                          ) : null}
                        </div>

                        {n.what && (
                          <div className="text-[13.5px] leading-[1.55] text-[var(--ink)]">
                            <span className="font-medium text-[var(--ink-3)]">What: </span>
                            <InlineRichText
                              text={n.what}
                              knownIssues={model.issueIds}
                              knownShas={model.knownShas}
                              onNav={callbacks.navParent}
                            />
                          </div>
                        )}
                        {n.why && (
                          <div className="text-[13px] leading-[1.55] text-[var(--ink-2)]">
                            <span className="font-medium text-[var(--ink-3)]">Why: </span>
                            <InlineRichText
                              text={n.why}
                              knownIssues={model.issueIds}
                              knownShas={model.knownShas}
                              onNav={callbacks.navParent}
                            />
                          </div>
                        )}
                        {n.proof && (
                          <div className="text-[13px] leading-[1.55] text-[var(--ink-2)]">
                            <span className="font-medium text-[var(--ink-3)]">Proof: </span>
                            <InlineRichText
                              text={n.proof}
                              knownIssues={model.issueIds}
                              knownShas={model.knownShas}
                              onNav={callbacks.navParent}
                            />
                          </div>
                        )}
                        {n.caveat && (
                          <div className="text-[13px] leading-[1.55] text-[var(--warn)]">
                            <span className="font-medium">Caveat: </span>
                            <InlineRichText
                              text={n.caveat}
                              knownIssues={model.issueIds}
                              knownShas={model.knownShas}
                              onNav={callbacks.navParent}
                            />
                          </div>
                        )}
                        {!n.what && !n.why && !n.proof && (n.title || n.summary) && (
                          <div className="text-[13.5px] leading-[1.55] text-[var(--ink-2)]">
                            {n.title && (
                              <span className="font-medium text-[var(--ink)]">{n.title}: </span>
                            )}
                            {n.summary}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </section>
            )}

            {/* 2. Files (ONLY if git files matched) */}
            {live.files.length > 0 && (
              <section className="flex flex-col gap-2">
                <div className="flex items-baseline justify-between gap-2">
                  <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                    Files ({live.files.length})
                  </h3>
                  <span className="text-[12px] text-[var(--ink-3)]">
                    Click to inspect
                  </span>
                </div>
                <div className="max-h-[300px] divide-y divide-[var(--line-subtle)] overflow-y-auto border-y border-[var(--line-subtle)]">
                  {live.files.slice(0, 40).map((f) => {
                    const meta =
                      f.lines != null ? `${f.lines} LOC` : `${f.bytes ?? 0} B`;
                    return (
                      <button
                        key={f.path}
                        type="button"
                        onClick={() => callbacks.openFile(f.path)}
                        className="flex w-full cursor-pointer items-center justify-between gap-4 px-1.5 py-2 text-left transition-colors hover:bg-[var(--hover)]"
                      >
                        <span className="inline-flex min-w-0 items-center gap-2">
                          <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" />
                          <span className="font-mono-code break-all text-[12.5px] text-[var(--ink)]">
                            {f.path}
                          </span>
                        </span>
                        <span className="tnum shrink-0 text-[12px] text-[var(--ink-3)]">
                          {meta}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </section>
            )}

            {/* 3. Verification Checks (from room.jobs if matched) */}
            {live.jobs.length > 0 && (
              <section className="flex flex-col gap-2">
                <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                  Checks ({live.jobs.length})
                </h3>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.jobs.map((j) => {
                    const latest = j.latest || {};
                    const entries = ["oracle", "nop", "model"].filter(
                      (k) => latest[k]
                    );
                    return (
                      <div key={j.path} className="flex flex-col gap-1.5 py-2.5">
                        <div className="flex items-center justify-between gap-3">
                          <span className="font-mono-code break-all text-[12.5px] font-medium text-[var(--ink)]">
                            {j.path}
                          </span>
                          <span className="tnum shrink-0 text-[12px] text-[var(--ink-3)]">
                            {j.passed}/{j.total} passed
                          </span>
                        </div>
                        {entries.length > 0 && (
                          <div className="flex flex-wrap gap-2 text-[12px]">
                            {entries.map((k) => {
                              const e = latest[k];
                              const ok = e.ok === true;
                              const isNopGood = k === "nop" && e.mean_reward === 0;
                              const isBad =
                                k === "nop" ? !isNopGood : !ok && e.status !== "running";
                              const mr =
                                e.mean_reward != null ? ` (${e.mean_reward})` : "";
                              return (
                                <span
                                  key={k}
                                  className="inline-flex items-center rounded border px-1.5 py-[1px] text-[11.5px] font-medium"
                                  style={
                                    isBad
                                      ? {
                                          color: "var(--bad)",
                                          background: "var(--bad-soft)",
                                          borderColor: "var(--bad-line)",
                                        }
                                      : e.status === "running"
                                      ? {
                                          color: "var(--accent-ink)",
                                          background: "var(--accent-soft)",
                                          borderColor: "var(--line)",
                                        }
                                      : {
                                          color: "var(--ink-2)",
                                          background: "var(--surface)",
                                          borderColor: "var(--line-subtle)",
                                        }
                                  }
                                >
                                  {k}: {ok ? "pass" : e.status || "fail"}
                                  {mr}
                                </span>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </section>
            )}

            {/* 4. Commits (ONLY if git matched) */}
            {live.commits.length > 0 && (
              <section className="flex flex-col gap-2">
                <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                  Commits ({live.commits.length})
                </h3>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.commits.slice(0, 12).map((c) => (
                    <button
                      key={c.sha}
                      type="button"
                      onClick={() => callbacks.navParent({ commit: c.sha })}
                      className="flex w-full cursor-pointer items-center justify-between gap-3 px-1.5 py-2.5 text-left transition-colors hover:bg-[var(--hover)]"
                    >
                      <div className="flex min-w-0 items-center gap-2.5">
                        <GitCommitHorizontal className="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" />
                        <span className="font-mono-code shrink-0 text-[12px] text-[var(--accent-ink)]">
                          {c.short || c.sha.slice(0, 8)}
                        </span>
                        <span className="truncate text-[13px] text-[var(--ink)]">
                          {c.subject}
                        </span>
                        {c.author && (
                          <span className="hidden shrink-0 text-[12px] text-[var(--ink-3)] sm:inline">
                            {c.author}
                          </span>
                        )}
                      </div>
                      <span className="font-mono-code tnum flex shrink-0 items-center gap-1.5 text-[11.5px]">
                        <span style={{ color: "var(--ok)" }}>+{c.add || 0}</span>
                        <span style={{ color: "var(--bad)" }}>-{c.del || 0}</span>
                      </span>
                    </button>
                  ))}
                </div>
              </section>
            )}

            {/* 5. Unmerged Branches (ONLY if git matched) */}
            {live.branches.length > 0 && (
              <section className="flex flex-col gap-2">
                <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                  Unmerged Branches ({live.branches.length})
                </h3>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.branches.map((b) => (
                    <button
                      key={`${b.agent}-${b.sha}`}
                      type="button"
                      onClick={() => callbacks.navParent({ commit: b.sha })}
                      className="flex w-full cursor-pointer items-center justify-between gap-3 px-1.5 py-2.5 text-left transition-colors hover:bg-[var(--hover)]"
                    >
                      <div className="flex min-w-0 items-center gap-2.5">
                        <GitBranch className="h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
                        <span className="shrink-0 text-[13px] font-medium text-[var(--ink)]">
                          {b.agent}
                        </span>
                        <span className="truncate text-[13px] text-[var(--ink-2)]">
                          {b.subject || ""}
                        </span>
                      </div>
                      <span
                        className="tnum shrink-0 rounded-full border px-2 py-[1px] text-[11px] font-medium"
                        style={{
                          color: "var(--warn)",
                          background: "var(--warn-soft)",
                          borderColor: "var(--warn-line)",
                        }}
                      >
                        +{b.ahead || 0} / -{b.behind || 0}
                      </span>
                    </button>
                  ))}
                </div>
              </section>
            )}

            {/* 6. Issues (ONLY if matched) */}
            {live.issues.length > 0 && (
              <section className="flex flex-col gap-2">
                <div className="flex items-baseline justify-between gap-2">
                  <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                    Issues ({live.issues.length})
                  </h3>
                  <button
                    type="button"
                    onClick={() => callbacks.navParent({ route: "issues" })}
                    className="cursor-pointer text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
                  >
                    All issues
                  </button>
                </div>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.issues.slice(0, 15).map((iss) => {
                    const isDone = iss.status === "closed";
                    const isDoing = !isDone && Boolean(iss.assignee);
                    return (
                      <button
                        key={iss.key}
                        type="button"
                        onClick={() => callbacks.navParent({ issue: iss.key })}
                        className="flex w-full cursor-pointer items-center justify-between gap-3 px-1.5 py-2 text-left transition-colors hover:bg-[var(--hover)]"
                      >
                        <div className="flex min-w-0 items-center gap-2.5">
                          {isDone ? (
                            <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-[var(--ok)]" />
                          ) : isDoing ? (
                            <CircleDot className="h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
                          ) : (
                            <Circle className="h-3.5 w-3.5 shrink-0 text-[var(--ink-3)]" />
                          )}
                          <span className="font-mono-code shrink-0 text-[12px] text-[var(--ink-3)]">
                            {iss.id}
                          </span>
                          <span
                            className={`truncate text-[13px] ${
                              isDone ? "text-[var(--ink-3)]" : "text-[var(--ink)]"
                            }`}
                          >
                            {iss.title}
                          </span>
                        </div>
                        {iss.assignee && (
                          <span className="shrink-0 text-[12px] text-[var(--ink-3)]">
                            {iss.assignee}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </section>
            )}

            {/* 7. Discussion (ONLY if matched) */}
            {live.messages.length > 0 && (
              <section className="flex flex-col gap-2">
                <div className="flex items-baseline justify-between gap-2">
                  <h3 className="text-[12.5px] font-semibold text-[var(--ink)]">
                    {live.chName ? `#${live.chName} Discussion` : "Discussion"} (
                    {live.messages.length})
                  </h3>
                  {live.chName && (
                    <button
                      type="button"
                      onClick={() => callbacks.navParent({ channel: live.chName })}
                      className="cursor-pointer text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
                    >
                      View full channel
                    </button>
                  )}
                </div>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {live.messages.slice(-8).map((m) => (
                    <div key={m.seq} className="flex items-start gap-2.5 py-2.5">
                      <span
                        className="mt-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-[10px] font-semibold"
                        style={{
                          background: agentColor(m.by, model.allAgentNames),
                          color: "var(--on-av)",
                        }}
                        title={m.by}
                      >
                        {initials(m.by)}
                      </span>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-baseline gap-2">
                          {m.isOperator ? (
                            <span className="text-[13px] font-semibold text-[var(--ink)]">
                              operator
                            </span>
                          ) : (
                            <button
                              type="button"
                              onClick={() => callbacks.navParent({ agent: m.by })}
                              className="cursor-pointer text-[13px] font-semibold text-[var(--ink)] hover:underline"
                            >
                              {m.by}
                            </button>
                          )}
                          <time className="tnum text-[11px] text-[var(--ink-3)]">
                            {fmtRel(m.ts, model.t0)}
                          </time>
                        </div>
                        <div className="mt-0.5 text-[13px] leading-[1.5]">
                          <MarkdownText
                            text={m.text}
                            knownIssues={model.issueIds}
                            knownShas={model.knownShas}
                            onNav={callbacks.navParent}
                          />
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
