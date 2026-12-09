import React from "react";
import type { ParentNavPayload } from "../types";

interface InlineProps {
  text: string;
  knownIssues?: Set<string>;
  knownShas?: Set<string>;
  onNav?: (payload: ParentNavPayload) => void;
}

const INLINE_TOKEN_RE =
  /(`[^`\n]+`|\*\*[^*\n]+\*\*|(?<![A-Za-z0-9_.-])@[A-Za-z0-9][A-Za-z0-9_.-]{0,63}|\bi\d+\b|\b[0-9a-f]{7,40}\b)/g;

export function InlineRichText({
  text,
  knownIssues,
  knownShas,
  onNav,
}: InlineProps): React.ReactElement {
  const src = String(text ?? "");
  const parts: React.ReactNode[] = [];
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let keyIdx = 0;

  INLINE_TOKEN_RE.lastIndex = 0;
  while ((match = INLINE_TOKEN_RE.exec(src)) !== null) {
    if (match.index > lastIdx) {
      parts.push(src.slice(lastIdx, match.index));
    }
    const tok = match[0];
    keyIdx += 1;

    if (tok.startsWith("`") && tok.endsWith("`")) {
      parts.push(
        <code
          key={keyIdx}
          className="font-mono-code rounded-[4px] border border-[var(--line)] bg-[var(--code-bg)] px-1.5 py-[1px] text-[0.86em] text-[var(--ink)]"
        >
          {tok.slice(1, -1)}
        </code>
      );
    } else if (tok.startsWith("**") && tok.endsWith("**")) {
      parts.push(
        <strong key={keyIdx} className="font-semibold text-[var(--ink)]">
          {tok.slice(2, -2)}
        </strong>
      );
    } else if (tok.startsWith("@")) {
      const handle = tok.slice(1);
      const isBroadcast = /^(all|channel|here)$/i.test(handle);
      parts.push(
        <span
          key={keyIdx}
          className="rounded px-1 font-medium"
          style={{
            color: isBroadcast ? "var(--warn)" : "var(--accent-ink)",
            background: isBroadcast ? "var(--warn-soft)" : "var(--accent-soft)",
          }}
        >
          {tok}
        </span>
      );
    } else if (/^i\d+$/.test(tok)) {
      const isIntType = /^i(?:8|16|32|64|128)$/.test(tok);
      const valid =
        (!isIntType && (!knownIssues || knownIssues.has(tok))) ||
        (knownIssues ? knownIssues.has(tok) : false);
      if (valid && onNav) {
        parts.push(
          <button
            key={keyIdx}
            type="button"
            onClick={() => onNav({ issue: tok })}
            className="font-mono-code cursor-pointer font-medium text-[var(--accent-ink)] underline decoration-[var(--accent)]/35 underline-offset-2 hover:decoration-[var(--accent)]"
          >
            {tok}
          </button>
        );
      } else {
        parts.push(tok);
      }
    } else if (/^[0-9a-f]{7,40}$/.test(tok)) {
      const isAllDigits = /^\d+$/.test(tok);
      const hasDigit = /\d/.test(tok);
      const hasAlpha = /[a-f]/.test(tok);
      const isKnown = knownShas ? knownShas.has(tok.slice(0, 8)) : false;
      if (!isAllDigits && ((hasDigit && hasAlpha) || isKnown) && onNav) {
        parts.push(
          <button
            key={keyIdx}
            type="button"
            onClick={() => onNav({ commit: tok })}
            className="font-mono-code cursor-pointer text-[0.88em] font-medium text-[var(--accent-ink)] underline decoration-[var(--accent)]/35 underline-offset-2 hover:decoration-[var(--accent)]"
          >
            {tok.slice(0, 8)}
          </button>
        );
      } else {
        parts.push(tok);
      }
    } else {
      parts.push(tok);
    }

    lastIdx = INLINE_TOKEN_RE.lastIndex;
  }

  if (lastIdx < src.length) {
    parts.push(src.slice(lastIdx));
  }

  return <>{parts}</>;
}

interface MarkdownBlockProps {
  text: string;
  knownIssues?: Set<string>;
  knownShas?: Set<string>;
  onNav?: (payload: ParentNavPayload) => void;
  className?: string;
}

export function MarkdownText({
  text,
  knownIssues,
  knownShas,
  onNav,
  className = "",
}: MarkdownBlockProps): React.ReactElement {
  const src = String(text ?? "");
  const segments = src.split(/(```[\s\S]*?```)/g);
  const blocks: React.ReactNode[] = [];
  let blockKey = 0;

  for (const seg of segments) {
    if (!seg) continue;
    if (seg.startsWith("```") && seg.endsWith("```")) {
      const inner = seg.slice(3, -3).replace(/^[a-z0-9_+-]*\n/i, "");
      blockKey += 1;
      blocks.push(
        <pre
          key={blockKey}
          className="font-mono-code my-3 overflow-x-auto rounded-md border border-[var(--line)] bg-[var(--code-bg)] px-3.5 py-2.5 text-[12px] leading-[1.55] text-[var(--ink)]"
        >
          <code>{inner}</code>
        </pre>
      );
      continue;
    }

    const lines = seg.split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        i += 1;
        continue;
      }

      if (trimmed.startsWith("### ")) {
        blockKey += 1;
        blocks.push(
          <h4
            key={blockKey}
            className="mt-4 mb-1 text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)] first:mt-0"
          >
            <InlineRichText
              text={trimmed.slice(4)}
              knownIssues={knownIssues}
              knownShas={knownShas}
              onNav={onNav}
            />
          </h4>
        );
        i += 1;
        continue;
      }
      if (trimmed.startsWith("## ")) {
        blockKey += 1;
        blocks.push(
          <h3
            key={blockKey}
            className="mt-5 mb-1.5 text-[15.5px] font-semibold tracking-[-0.015em] text-[var(--ink)] first:mt-0"
          >
            <InlineRichText
              text={trimmed.slice(3)}
              knownIssues={knownIssues}
              knownShas={knownShas}
              onNav={onNav}
            />
          </h3>
        );
        i += 1;
        continue;
      }
      if (trimmed.startsWith("# ")) {
        blockKey += 1;
        blocks.push(
          <h2
            key={blockKey}
            className="mt-5 mb-2 text-[17.5px] font-semibold tracking-[-0.02em] text-[var(--ink)] first:mt-0"
          >
            <InlineRichText
              text={trimmed.slice(2)}
              knownIssues={knownIssues}
              knownShas={knownShas}
              onNav={onNav}
            />
          </h2>
        );
        i += 1;
        continue;
      }

      // Bullet list
      if (/^[-*•]\s+/.test(trimmed)) {
        const items: string[] = [];
        while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^[-*•]\s+/, ""));
          i += 1;
        }
        blockKey += 1;
        blocks.push(
          <ul
            key={blockKey}
            className="my-2 space-y-1.5 pl-4 text-[14px] leading-[1.6] text-[var(--ink-2)] list-disc marker:text-[var(--ink-3)]"
          >
            {items.map((item, idx) => (
              <li key={idx} className="max-w-[68ch]">
                <InlineRichText
                  text={item}
                  knownIssues={knownIssues}
                  knownShas={knownShas}
                  onNav={onNav}
                />
              </li>
            ))}
          </ul>
        );
        continue;
      }

      // Numbered list
      if (/^\d+\.\s+/.test(trimmed)) {
        const items: string[] = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^\d+\.\s+/, ""));
          i += 1;
        }
        blockKey += 1;
        blocks.push(
          <ol
            key={blockKey}
            className="my-2 space-y-1.5 pl-5 text-[14px] leading-[1.6] text-[var(--ink-2)] list-decimal marker:text-[var(--ink-3)]"
          >
            {items.map((item, idx) => (
              <li key={idx} className="max-w-[68ch]">
                <InlineRichText
                  text={item}
                  knownIssues={knownIssues}
                  knownShas={knownShas}
                  onNav={onNav}
                />
              </li>
            ))}
          </ol>
        );
        continue;
      }

      // Paragraph (accumulate consecutive non-heading/non-list lines)
      const paraLines: string[] = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^#{1,3}\s+/.test(lines[i].trim()) &&
        !/^[-*•]\s+/.test(lines[i].trim()) &&
        !/^\d+\.\s+/.test(lines[i].trim())
      ) {
        paraLines.push(lines[i]);
        i += 1;
      }
      blockKey += 1;
      blocks.push(
        <p
          key={blockKey}
          className="my-2 max-w-[68ch] text-[14px] leading-[1.65] text-[var(--ink-2)] first:mt-0 last:mb-0"
        >
          {paraLines.map((pl, idx) => (
            <React.Fragment key={idx}>
              {idx > 0 && <br />}
              <InlineRichText
                text={pl}
                knownIssues={knownIssues}
                knownShas={knownShas}
                onNav={onNav}
              />
            </React.Fragment>
          ))}
        </p>
      );
    }
  }

  return <div className={`min-w-0 break-words ${className}`}>{blocks}</div>;
}
