import React, { useEffect, useState } from "react";
import { X } from "lucide-react";
import type { FileDrawerTarget } from "../types";

interface FileDrawerProps {
  target: FileDrawerTarget | null;
  apiFetch: <T = unknown>(url: string, opts?: RequestInit) => Promise<T>;
  onClose: () => void;
}

export function FileDrawer({
  target,
  apiFetch,
  onClose,
}: FileDrawerProps): React.ReactElement | null {
  const [state, setState] = useState<{
    loading: boolean;
    content: string;
    size?: number;
    commit?: string;
    error?: string;
  }>({ loading: false, content: "" });

  useEffect(() => {
    if (!target) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [target, onClose]);

  useEffect(() => {
    if (!target) return;
    let cancelled = false;
    setState({ loading: true, content: "" });
    const qs = new URLSearchParams({ path: target.path });
    if (target.commit) qs.set("commit", target.commit);
    apiFetch<{ content?: string; size?: number; commit?: string }>(
      `/api/file?${qs.toString()}`
    )
      .then((data) => {
        if (cancelled) return;
        setState({
          loading: false,
          content: String(data?.content ?? ""),
          size: data?.size,
          commit: data?.commit,
        });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setState({
          loading: false,
          content: "",
          error: err instanceof Error ? err.message : String(err),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [target, apiFetch]);

  if (!target) return null;

  const lineCount = state.content ? state.content.split("\n").length : 0;
  const byteSize = state.size ?? state.content.length;
  const subLabel = state.loading
    ? target.commit
      ? target.commit.slice(0, 8)
      : "main"
    : state.error
    ? "error"
    : `${lineCount} lines · ${byteSize} B`;

  return (
    <>
      <div
        onClick={onClose}
        className="fixed inset-0 z-20 bg-black/30 backdrop-blur-[1px] transition-opacity"
        aria-hidden="true"
      />
      <aside
        aria-label="File inspector"
        className="fixed top-0 right-0 bottom-0 z-30 flex w-[min(740px,94vw)] flex-col border-l border-[var(--line)] bg-[var(--bg)]"
        style={{ boxShadow: "var(--drawer-shadow)" }}
      >
        <div className="flex items-center justify-between gap-3 border-b border-[var(--line)] px-5 py-3.5">
          <div className="flex min-w-0 items-baseline gap-3">
            <h2 className="font-mono-code truncate text-[13.5px] font-semibold text-[var(--ink)]">
              {target.path}
            </h2>
            <span className="tnum shrink-0 text-[12px] text-[var(--ink-3)]">
              {subLabel}
            </span>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close file viewer"
            className="inline-flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-[var(--ink-2)] transition-colors hover:bg-[var(--hover)] hover:text-[var(--ink)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto px-5 py-4">
          {state.commit && (
            <div className="font-mono-code text-[11.5px] text-[var(--ink-3)]">
              ref: {String(state.commit).slice(0, 40)}
            </div>
          )}
          {state.loading ? (
            <div className="text-[13px] text-[var(--ink-3)]">Loading file…</div>
          ) : state.error ? (
            <div
              className="rounded-r-md border-l-2 px-3.5 py-2.5 text-[13px]"
              style={{
                borderLeftColor: "var(--bad)",
                background: "var(--bad-soft)",
                color: "var(--bad)",
              }}
            >
              Unable to load file: {state.error}
            </div>
          ) : (
            <pre className="font-mono-code m-0 overflow-auto rounded-md border border-[var(--line)] bg-[var(--code-bg)] px-4 py-3 text-[12px] leading-[1.58] text-[var(--ink)]">
              <code>{state.content}</code>
            </pre>
          )}
        </div>
      </aside>
    </>
  );
}
