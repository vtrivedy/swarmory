import React from "react";
import type { ParentNavPayload } from "../types";

interface InlineProps {
  text: string;
  knownIssues?: Set<string>;
  knownShas?: Set<string>;
  onNav?: (payload: ParentNavPayload) => void;
  _depth?: number;
}

const INLINE_TOKEN_RE =
  /(`[^`\n]+`|\*\*[^*\n]+\*\*|(?<![A-Za-z0-9_.-])@[A-Za-z0-9][A-Za-z0-9_.-]{0,63}|\bi\d+\b|\b[0-9a-f]{7,40}\b)/g;

export function InlineRichText({
  text,
  knownIssues,
  knownShas,
  onNav,
  _depth = 0,
}: InlineProps): React.ReactElement {
  const src = String(text ?? "");
  const parts: React.ReactNode[] = [];
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let keyIdx = 0;

  // Use a fresh RegExp instance so recursive calls never clobber lastIndex
  const re = new RegExp(INLINE_TOKEN_RE.source, "g");
  while ((match = re.exec(src)) !== null) {
    if (match.index > lastIdx) {
      parts.push(src.slice(lastIdx, match.index));
    }
    const tok = match[0];
    keyIdx += 1;

    if (tok.startsWith("`") && tok.endsWith("`")) {
      const inner = tok.slice(1, -1);
      const isKnownSha =
        /^[0-9a-f]{7,40}$/.test(inner) &&
        !/^\d+$/.test(inner) &&
        ((/\d/.test(inner) && /[a-f]/.test(inner)) ||
          Boolean(knownShas && knownShas.has(inner.slice(0, 8))));
      if (isKnownSha && onNav) {
        parts.push(
          <button
            key={keyIdx}
            type="button"
            onClick={() => onNav({ commit: inner })}
            className="font-mono-code cursor-pointer rounded-[4px] border border-[var(--line)] bg-[var(--code-bg)] px-1 text-[0.86em] font-medium text-[var(--accent-ink)] hover:border-[var(--accent)]/40 hover:underline"
          >
            {inner.slice(0, 8)}
          </button>
        );
      } else {
        parts.push(
          <code
            key={keyIdx}
            className="font-mono-code rounded-[4px] border border-[var(--line)] bg-[var(--code-bg)] px-1 text-[0.86em] font-normal text-[var(--ink)]"
          >
            {inner}
          </code>
        );
      }
    } else if (tok.startsWith("**") && tok.endsWith("**") && _depth < 2) {
      parts.push(
        <strong key={keyIdx} className="font-semibold text-[var(--ink)]">
          <InlineRichText
            text={tok.slice(2, -2)}
            knownIssues={knownIssues}
            knownShas={knownShas}
            onNav={onNav}
            _depth={_depth + 1}
          />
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

    lastIdx = re.lastIndex;
  }

  if (lastIdx < src.length) {
    parts.push(src.slice(lastIdx));
  }

  return <>{parts}</>;
}

const TABLE_SEP_RE = /^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;

function splitPipeRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  // Split on unescaped pipes
  const cells: string[] = [];
  let cur = "";
  for (let idx = 0; idx < trimmed.length; idx++) {
    const ch = trimmed[idx];
    if (ch === "\\" && idx + 1 < trimmed.length && trimmed[idx + 1] === "|") {
      cur += "|";
      idx += 1;
    } else if (ch === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableAlignments(sepLine: string): Array<"left" | "center" | "right"> {
  return splitPipeRow(sepLine).map((cell) => {
    const s = cell.trim();
    if (s.startsWith(":") && s.endsWith(":")) return "center";
    if (s.endsWith(":")) return "right";
    return "left";
  });
}

function isTableStart(lines: string[], i: number): boolean {
  if (i + 1 >= lines.length) return false;
  const header = lines[i].trim();
  const sep = lines[i + 1].trim();
  if (!header.includes("|") || !sep.includes("-")) return false;
  if (!TABLE_SEP_RE.test(sep)) return false;
  const headerCells = splitPipeRow(header);
  const sepCells = splitPipeRow(sep);
  return headerCells.length >= 2 && sepCells.length >= 2;
}

function looksNumericCell(cell: string): boolean {
  const s = cell.replace(/[`*]/g, "").trim();
  if (!s || s.length > 26) return false;
  return /^[~<>≤≥±+-]?\d[\d.,/\s–-]*((to|-|–)\s*\d[\d.,]*)?\s*(ms|s|us|µs|ns|MB|KB|GB|B|%|x\d*|×\d*)?$/i.test(
    s
  );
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

      if (/^[-*_]{3,}\s*$/.test(trimmed)) {
        blockKey += 1;
        blocks.push(
          <hr key={blockKey} className="my-4 border-0 border-t border-[var(--line-subtle)]" />
        );
        i += 1;
        continue;
      }

      if (trimmed.startsWith("### ")) {
        blockKey += 1;
        blocks.push(
          <h4
            key={blockKey}
            className="mt-4 mb-1.5 text-[14px] font-semibold tracking-[-0.01em] text-[var(--ink)] first:mt-0"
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
            className="mt-5 mb-2 text-[15.5px] font-semibold tracking-[-0.015em] text-[var(--ink)] first:mt-0"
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

      // GitHub-style Markdown pipe table
      if (isTableStart(lines, i)) {
        const headers = splitPipeRow(lines[i]);
        const aligns = parseTableAlignments(lines[i + 1]);
        i += 2;
        const rows: string[][] = [];
        while (i < lines.length) {
          const t = lines[i].trim();
          if (!t || !t.includes("|") || /^#{1,3}\s+/.test(t)) break;
          rows.push(splitPipeRow(lines[i]));
          i += 1;
        }
        const colCount = headers.length;
        const colShort = headers.map((_, cIdx) => {
          const vals = rows.map((r) => (r[cIdx] || "").replace(/[`*]/g, "").trim());
          return vals.length > 0 && vals.every((v) => v.length <= 20);
        });
        blockKey += 1;
        blocks.push(
          <div
            key={blockKey}
            className="my-3 overflow-x-auto rounded-lg border border-[var(--line-subtle)] bg-[var(--bg)]"
          >
            <table className="w-full border-collapse text-left text-[13px]">
              <thead>
                <tr className="border-b border-[var(--line)] bg-[var(--surface)]">
                  {headers.map((h, hIdx) => {
                    const align = aligns[hIdx] || "left";
                    const alignCls =
                      align === "right"
                        ? "text-right"
                        : align === "center"
                        ? "text-center"
                        : "text-left";
                    return (
                      <th
                        key={hIdx}
                        className={`px-3 py-2 text-[11.5px] font-medium whitespace-nowrap text-[var(--ink-3)] ${alignCls}`}
                      >
                        <InlineRichText
                          text={h}
                          knownIssues={knownIssues}
                          knownShas={knownShas}
                          onNav={onNav}
                        />
                      </th>
                    );
                  })}
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--line-subtle)]">
                {rows.map((row, rIdx) => (
                  <tr key={rIdx} className="hover:bg-[var(--hover)]">
                    {Array.from({ length: colCount }).map((_, cIdx) => {
                      const cell = row[cIdx] ?? "";
                      const align = aligns[cIdx] || "left";
                      const alignCls =
                        align === "right"
                          ? "text-right"
                          : align === "center"
                          ? "text-center"
                          : "text-left";
                      const isFirst = cIdx === 0;
                      const isNum = looksNumericCell(cell);
                      return (
                        <td
                          key={cIdx}
                          className={`px-3 py-2 align-top ${alignCls} ${
                            isFirst
                              ? "font-medium text-[var(--ink)]"
                              : "text-[var(--ink-2)]"
                          } ${isNum ? "tnum whitespace-nowrap" : ""} ${
                            isFirst && colShort[cIdx] ? "whitespace-nowrap" : ""
                          }`}
                        >
                          <InlineRichText
                            text={cell}
                            knownIssues={knownIssues}
                            knownShas={knownShas}
                            onNav={onNav}
                          />
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
        continue;
      }

      // Blockquote
      if (trimmed.startsWith("> ")) {
        const qLines: string[] = [];
        while (i < lines.length && lines[i].trim().startsWith("> ")) {
          qLines.push(lines[i].trim().slice(2));
          i += 1;
        }
        blockKey += 1;
        blocks.push(
          <blockquote
            key={blockKey}
            className="my-2.5 border-l-2 border-[var(--line)] pl-3.5 text-[13.5px] leading-[1.6] text-[var(--ink-2)]"
          >
            <InlineRichText
              text={qLines.join(" ")}
              knownIssues={knownIssues}
              knownShas={knownShas}
              onNav={onNav}
            />
          </blockquote>
        );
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

      // Paragraph (accumulate consecutive plain lines)
      const paraLines: string[] = [];
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !/^#{1,3}\s+/.test(lines[i].trim()) &&
        !/^[-*•]\s+/.test(lines[i].trim()) &&
        !/^\d+\.\s+/.test(lines[i].trim()) &&
        !/^[-*_]{3,}\s*$/.test(lines[i].trim()) &&
        !lines[i].trim().startsWith("> ") &&
        !isTableStart(lines, i)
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
