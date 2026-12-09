import React, { useState } from "react";
import { Send } from "lucide-react";

interface SteerBarProps {
  editorName: string;
  token: string;
  onSent: () => void;
  onTypingChange: (typing: boolean) => void;
}

export function SteerBar({
  editorName,
  token,
  onSent,
  onTypingChange,
}: SteerBarProps): React.ReactElement {
  const [draft, setDraft] = useState("");
  const [status, setStatus] = useState("");
  const [sending, setSending] = useState(false);

  const handleSend = async () => {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    setStatus("Sending…");
    try {
      const headers: Record<string, string> = {
        "Content-Type": "application/json",
      };
      if (token) headers.Authorization = `Bearer ${token}`;
      const payload = {
        action: "steer",
        to: editorName,
        text,
        key: `rev-steer-${Date.now()}`,
      };
      const res = await fetch("/op", {
        method: "POST",
        headers,
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const err = (await res.json()) as { detail?: string; error?: string };
          detail = err.detail || err.error || detail;
        } catch {
          // keep HTTP status
        }
        setStatus(`Error: ${detail}`);
      } else {
        setDraft("");
        setStatus(`Sent to ${editorName} — waking in hot path`);
        onSent();
      }
    } catch (err: unknown) {
      setStatus(`Error: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSending(false);
    }
  };

  return (
    <div
      id="revSteerBar"
      className="mt-2 flex flex-col gap-2 border-t border-[var(--line)] pt-4"
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2 text-[12.5px]">
        <label htmlFor="revSteerInput" className="text-[var(--ink-2)]">
          <span className="font-medium text-[var(--ink)]">
            Ask or steer {editorName}
          </span>
          <span className="text-[var(--ink-3)]">
            {" "}
            — wakes immediately to investigate or relay direction
          </span>
        </label>
        <span
          id="revSteerStatus"
          className="text-[12px] text-[var(--ink-3)]"
          aria-live="polite"
        >
          {status}
        </span>
      </div>
      <div className="flex items-center gap-2">
        <input
          id="revSteerInput"
          type="text"
          value={draft}
          data-steer-target={editorName}
          onChange={(e) => setDraft(e.target.value)}
          onFocus={() => onTypingChange(true)}
          onBlur={() => onTypingChange(false)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              void handleSend();
            }
          }}
          placeholder="Ask a question or give direction to relay to the team…"
          className="h-9 min-w-0 flex-1 rounded-md border border-[var(--line)] bg-[var(--bg)] px-3 text-[13.5px] text-[var(--ink)] placeholder:text-[var(--ink-3)] focus:border-[var(--accent)]"
        />
        <button
          id="revSteerSend"
          type="button"
          disabled={sending || !draft.trim()}
          onClick={() => void handleSend()}
          className="inline-flex h-9 shrink-0 cursor-pointer items-center gap-1.5 rounded-md px-3.5 text-[13px] font-medium transition-opacity disabled:cursor-default disabled:opacity-45"
          style={{
            background: "var(--accent)",
            color: "var(--on-accent)",
          }}
        >
          <Send className="h-3.5 w-3.5" />
          Send
        </button>
      </div>
    </div>
  );
}
