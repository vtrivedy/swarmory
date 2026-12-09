import type {
  CommitsResponse,
  FoldedChannel,
  FoldedIssue,
  FoldedMessage,
  MetaResponse,
  NewsroomInterface,
  NewsroomSection,
  ReviewModel,
  RoomBranch,
  RoomCommit,
  RoomFile,
  RoomJobByPath,
  RoomNote,
  RoomSnapshot,
  SummaryResponse,
  SwarmEvent,
  WorkstreamItem,
} from "../types";

const PALETTE_SIZE = 8;

export function agentColor(name: string | undefined, agentsList?: string[]): string {
  if (!name || name === "operator" || name === "sys") return "var(--human)";
  if (Array.isArray(agentsList)) {
    const idx = agentsList.indexOf(name);
    if (idx >= 0) return `var(--p${idx % PALETTE_SIZE})`;
  }
  let h = 2166136261;
  for (let i = 0; i < name.length; i++) {
    h = Math.imul(h ^ name.charCodeAt(i), 16777619);
  }
  return `var(--p${Math.abs(h) % PALETTE_SIZE})`;
}

export function initials(name: string | undefined): string {
  if (!name) return "?";
  const parts = String(name).replace(/[_-]+/g, " ").trim().split(/\s+/);
  if (parts.length >= 2) {
    const a = parts[0][0] || "";
    const b = parts[parts.length - 1];
    return (a + (/^\d+$/.test(b) ? b.slice(0, 2) : b[0])).toUpperCase().slice(0, 2);
  }
  return String(name).slice(0, 2).toUpperCase();
}

export function fmtRel(ts: number | undefined, t0: number): string {
  if (!t0 || !ts) return "0:00";
  const s = Math.max(0, Math.round(ts - t0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    const mm = m % 60;
    return `${h}:${String(mm).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }
  return `${m}:${String(r).padStart(2, "0")}`;
}

export function extractGoalFromBrief(brief: string): string {
  if (!brief) return "";
  const lines = brief
    .split("\n")
    .map((x) => x.trim())
    .filter((x) => x && !x.startsWith("#"));
  return lines.length ? lines[0].slice(0, 240) : "";
}

export function resolveBeatSlug(
  rawSlug: string | undefined,
  ifaces: NewsroomInterface[]
): string | null {
  if (!rawSlug || !Array.isArray(ifaces)) return null;
  const exact = ifaces.find((p) => p.slug === rawSlug);
  if (exact) return exact.slug;
  const stripped = rawSlug.replace(/^beat[-_]/i, "");
  const suffix = ifaces.find(
    (p) =>
      p.slug === stripped ||
      (p.slug && p.slug.endsWith(`/${rawSlug}`)) ||
      (p.beat && (p.beat === rawSlug || p.beat === stripped))
  );
  return suffix ? suffix.slug : null;
}

export function normalizeRoomNotes(raw: RoomSnapshot["notes"]): RoomNote[] {
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw.filter((n): n is RoomNote => !!n && typeof n === "object");
  }
  if (typeof raw === "object") {
    const out: RoomNote[] = [];
    for (const [beatKey, list] of Object.entries(raw)) {
      if (Array.isArray(list)) {
        for (const item of list) {
          if (item && typeof item === "object") {
            out.push({ beat: item.beat || beatKey, ...item });
          }
        }
      }
    }
    return out;
  }
  return [];
}

export function getNewsroomSnap(summary: SummaryResponse | null): NewsroomSection {
  const secs = summary?.sections || {};
  return (secs.newsroom || secs.ui || {}) as NewsroomSection;
}

export function buildModel(params: {
  meta: MetaResponse | null;
  summary: SummaryResponse | null;
  events: SwarmEvent[];
  commitsData: CommitsResponse | null;
  room: RoomSnapshot | null;
  t0: number;
  tMax: number;
  syncEffT: number | null;
}): ReviewModel {
  const { meta, summary, events, commitsData, room, t0, tMax, syncEffT } = params;
  const summ = summary || {};
  const agentsMap = new Map<string, { name: string; team: string; role: string }>();

  for (const a of summ.agents || []) {
    if (a?.name) {
      agentsMap.set(a.name, {
        name: a.name,
        team: a.team || "default",
        role: a.role || "",
      });
    }
  }
  for (const ev of events) {
    if (ev.by && ev.by !== "sys" && ev.by !== "operator" && !agentsMap.has(ev.by)) {
      agentsMap.set(ev.by, {
        name: ev.by,
        team: ev.team || "default",
        role: "",
      });
    }
  }

  const allAgentNames = [...agentsMap.keys()].sort();
  const allAgentSet = new Set(allAgentNames);

  const effT =
    syncEffT != null && tMax && syncEffT < tMax - 0.5 ? syncEffT : tMax || Infinity;

  const channels = new Map<string, FoldedChannel>();
  channels.set("general", { name: "general", about: "General channel", messages: [] });
  const allMessages: FoldedMessage[] = [];
  const issues = new Map<string, FoldedIssue>();
  const issueCounters = new Map<string, number>();
  const issueIds = new Set<string>();
  const knownShas = new Set<string>();
  const lands: ReviewModel["lands"] = [];
  const newsroomEvents: SwarmEvent[] = [];

  if (commitsData?.commits && Array.isArray(commitsData.commits)) {
    for (const c of commitsData.commits) {
      if (c?.sha) knownShas.add(String(c.sha).slice(0, 8));
    }
  }
  if (room?.trunk?.recent_commits && Array.isArray(room.trunk.recent_commits)) {
    for (const c of room.trunk.recent_commits) {
      if (c?.sha) knownShas.add(String(c.sha).slice(0, 8));
    }
  }

  const issKey = (team: string | null | undefined, iid: string) =>
    `${team || "_global"}:${iid}`;
  const findIssue = (team: string | null | undefined, iid: string | undefined) => {
    if (!iid) return null;
    const direct = issues.get(issKey(team, iid));
    if (direct) return direct;
    for (const iss of issues.values()) {
      if (iss.id === iid && (!team || iss.team === team)) return iss;
    }
    return null;
  };

  for (const ev of events) {
    if (ev.ts && effT < Infinity && ev.ts > effT + 0.5) break;
    const b = (ev.body || {}) as Record<string, unknown>;
    const evTeam = ev.team || (ev.by && agentsMap.get(ev.by)?.team) || null;
    const k = ev.kind || "";

    if (
      k.startsWith("newsroom.") ||
      k.startsWith("a.newsroom.") ||
      k.startsWith("ui.") ||
      k.startsWith("a.ui.")
    ) {
      newsroomEvents.push(ev);
    }

    if (k === "a.channels.create") {
      const cname = String(b.name || "channel");
      if (!channels.has(cname)) {
        channels.set(cname, {
          name: cname,
          about: String(b.about || ""),
          messages: [],
        });
      }
    } else if (k === "a.channels.send") {
      const cname = String(b.channel || "general");
      const isPriv = Boolean(
        ev.to && ev.to !== "all" && ev.to !== ev.team && allAgentSet.has(ev.to)
      );
      const msg: FoldedMessage = {
        seq: ev.seq,
        ts: ev.ts || 0,
        tick: ev.tick,
        by: ev.by || "unknown",
        to: ev.to,
        team: evTeam || "default",
        channel: cname,
        text: String(b.text || ""),
        isPrivate: isPriv,
        isOperator: false,
      };
      allMessages.push(msg);
      if (!isPriv) {
        if (!channels.has(cname)) {
          channels.set(cname, { name: cname, about: "", messages: [] });
        }
        channels.get(cname)!.messages.push(msg);
      }
    } else if (k === "op.steer") {
      const tgt = (b.to as string | undefined) || ev.to || null;
      const isPriv = Boolean(tgt && tgt !== "all" && allAgentSet.has(tgt));
      const msg: FoldedMessage = {
        seq: ev.seq,
        ts: ev.ts || 0,
        tick: ev.tick,
        by: "operator",
        to: tgt,
        team: evTeam || "default",
        channel: "general",
        text: String(b.text || ""),
        isPrivate: isPriv,
        isOperator: true,
      };
      allMessages.push(msg);
      if (!isPriv) channels.get("general")!.messages.push(msg);
    } else if (k === "a.issues.open") {
      const tKey = evTeam || "_global";
      const nextNum = (issueCounters.get(tKey) || 0) + 1;
      issueCounters.set(tKey, nextNum);
      const iid = `i${nextNum}`;
      const key = issKey(evTeam, iid);
      issueIds.add(iid);
      issues.set(key, {
        key,
        id: iid,
        team: evTeam || "default",
        seq: ev.seq,
        ts: ev.ts || 0,
        title: String(b.title || "(untitled)"),
        tags: Array.isArray(b.tags) ? b.tags.map(String) : [],
        needs: Array.isArray(b.needs) ? b.needs.map(String) : [],
        status: "open",
        author: ev.by || "unknown",
        assignee: null,
      });
    } else if (k === "a.issues.claim" && typeof b.id === "string") {
      const iss = findIssue(evTeam, b.id);
      if (iss) iss.assignee = ev.by || null;
    } else if (k === "issues.claimed" && typeof b.id === "string") {
      const iss = findIssue(evTeam, b.id);
      if (iss) {
        iss.assignee = String(b.assignee || ev.to || iss.assignee || "") || null;
      }
    } else if (
      (k === "issues.lease_expired" || k === "a.issues.release") &&
      typeof b.id === "string"
    ) {
      const iss = findIssue(evTeam, b.id);
      if (iss) iss.assignee = null;
    } else if (k === "a.issues.close" && typeof b.id === "string") {
      const iss = findIssue(evTeam, b.id);
      if (iss) {
        iss.status = "closed";
        iss.assignee = null;
      }
    } else if (k === "a.issues.reopen" && typeof b.id === "string") {
      const iss = findIssue(evTeam, b.id);
      if (iss) iss.status = "open";
    } else if (k === "git.push") {
      if (b.sha) knownShas.add(String(b.sha).slice(0, 8));
    } else if (k === "git.landed") {
      const sha = String(b.tip || b.commit || "");
      if (sha) knownShas.add(sha.slice(0, 8));
      lands.push({
        seq: ev.seq,
        ts: ev.ts || 0,
        by: String(b.by || ev.by || ""),
        sha,
        branch: String(b.branch || "main"),
      });
    }
  }

  const snap = getNewsroomSnap(summary);
  const ifaces = Array.isArray(snap._interfaces)
    ? snap._interfaces.filter((p): p is NewsroomInterface => !!p && typeof p === "object")
    : [];
  const facts = Array.isArray(snap.facts)
    ? snap.facts.filter((f) => !!f && typeof f === "object")
    : [];
  const pinned = typeof snap.pinned === "string" ? snap.pinned : null;
  const edFromAgents = [...agentsMap.values()].find((a) => a.role === "editor");
  const editor =
    typeof snap.editor === "string" && snap.editor.trim()
      ? snap.editor.trim()
      : edFromAgents?.name || null;

  const hasGit = Boolean(meta?.has_git ?? room?.has_git ?? false);
  const roomNotes = normalizeRoomNotes(room?.notes ?? snap.notes);

  return {
    t0,
    effT,
    hasGit,
    agentsMap,
    allAgentNames,
    allAgentSet,
    channels,
    allMessages,
    issues,
    issueIds,
    knownShas,
    lands,
    newsroomEvents,
    roomNotes,
    newsroom: { snap, ifaces, facts, pinned, editor },
  };
}

const WS_STOPWORDS = new Set([
  "track",
  "beat",
  "task",
  "part",
  "phase",
  "workstream",
  "step",
  "stage",
  "group",
  "team",
  "option",
  "final",
  "benchmark",
  "benchmarks",
  "audit",
  "engine",
  "engines",
  "the",
  "and",
  "for",
  "with",
]);

export function inferWsKeywords(ws: WorkstreamItem): string[] {
  const titleWords = String(ws.title || "")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter((w) => w.length >= 3 && !WS_STOPWORDS.has(w))
    .slice(0, 2);
  const slugBare = String(ws.slug || "")
    .toLowerCase()
    .replace(/^beat[-_]/i, "")
    .trim();
  const raw = [
    ws.channel ? ws.channel.replace(/^#/, "") : "",
    ...(Array.isArray(ws.tags) ? ws.tags : []),
    ...(Array.isArray(ws.paths) ? ws.paths : []),
    slugBare,
    ...titleWords,
  ]
    .map((x) => String(x).toLowerCase().trim())
    .filter((x) => x.length >= 2 && !WS_STOPWORDS.has(x));
  return [...new Set(raw)];
}

export interface MatchedWorkstreamEvidence {
  notes: RoomNote[];
  commits: RoomCommit[];
  files: RoomFile[];
  jobs: RoomJobByPath[];
  branches: RoomBranch[];
  issues: FoldedIssue[];
  chName: string;
  messages: FoldedMessage[];
}

export function matchWorkstreamLive(
  ws: WorkstreamItem,
  model: ReviewModel,
  room: RoomSnapshot | null
): MatchedWorkstreamEvidence {
  const kws = inferWsKeywords(ws);
  const paths = (Array.isArray(ws.paths) ? ws.paths : []).map((p) =>
    String(p).toLowerCase()
  );
  const slugLower = String(ws.slug || "").toLowerCase();
  const slugBare = slugLower.replace(/^beat[-_]/i, "");

  const fileMatch = (fp: string | undefined) => {
    const lo = String(fp || "").toLowerCase();
    if (!lo) return false;
    if (paths.some((p) => lo === p || lo.includes(p))) return true;
    return kws.some((k) => lo.includes(k));
  };

  const commits: RoomCommit[] = model.hasGit
    ? (room?.trunk?.recent_commits || []).filter(
        (c) =>
          (c.files || []).some(fileMatch) ||
          kws.some((k) => String(c.subject || "").toLowerCase().includes(k))
      )
    : [];

  const files: RoomFile[] = model.hasGit
    ? (room?.trunk?.files || []).filter((f) => fileMatch(f.path))
    : [];

  const jobs: RoomJobByPath[] = (room?.jobs?.by_path || []).filter((j) =>
    fileMatch(j.path)
  );

  const branches: RoomBranch[] = model.hasGit
    ? (room?.branches || []).filter(
        (b) =>
          !b.merged &&
          ((b.changed_files || []).some(fileMatch) ||
            kws.some((k) => String(b.subject || "").toLowerCase().includes(k)))
      )
    : [];

  const issues: FoldedIssue[] = [...model.issues.values()].filter(
    (i) =>
      i.tags.some((t) => kws.includes(String(t).toLowerCase())) ||
      kws.some((k) => String(i.title || "").toLowerCase().includes(k))
  );

  let chName = String(ws.channel || "").replace(/^#/, "");
  if (!chName || !model.channels.has(chName)) {
    chName = kws.find((k) => model.channels.has(k)) || "";
  }
  const channelObj = chName ? model.channels.get(chName) : null;
  const messages = channelObj ? channelObj.messages : [];

  const notes = model.roomNotes.filter((n) => {
    const nb = String(n.beat || "").toLowerCase().replace(/^beat[-_]/i, "");
    if (nb && (nb === slugLower || nb === slugBare)) return true;
    // If note is explicitly filed under another specific beat, don't leak it via fuzzy match
    if (nb && nb !== "general" && nb !== "benchmarks" && slugBare && !nb.includes(slugBare) && !slugBare.includes(nb)) {
      return false;
    }
    if (n.channel && chName && n.channel.replace(/^#/, "").toLowerCase() === chName.toLowerCase()) {
      return true;
    }
    if (Array.isArray(n.tags) && n.tags.some((t) => kws.includes(String(t).toLowerCase()))) {
      return true;
    }
    if (Array.isArray(n.paths) && n.paths.some((p) => fileMatch(p))) {
      return true;
    }
    const blob = [n.what, n.why, n.proof, n.caveat, n.title, n.summary]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return kws.some((k) => k.length >= 3 && blob.includes(k));
  });

  return { notes, commits, files, jobs, branches, issues, chName, messages };
}

export function sanitizeSnapForJson(snap: unknown): unknown {
  if (!snap || typeof snap !== "object" || Array.isArray(snap)) return snap;
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(snap as Record<string, unknown>)) {
    if (k === "_html" || k === "_markdown") {
      out[k] = typeof v === "string" ? `[rendered above: ${v.length} chars]` : v;
    } else if (k === "_interfaces") {
      out[k] = Array.isArray(v)
        ? `[${v.length} review interface(s) rendered above]`
        : v;
    } else if (k === "teams" && v && typeof v === "object") {
      out[k] = Object.fromEntries(
        Object.entries(v as Record<string, unknown>).map(([tk, tv]) => [
          tk,
          sanitizeSnapForJson(tv),
        ])
      );
    } else {
      out[k] = v;
    }
  }
  return out;
}

const WIDGET_CSP =
  `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;">`;

const AUTO_RESIZE_SNIPPET = (widgetId: string) =>
  `<script>(function(){function send(){var h=Math.max(document.documentElement.scrollHeight||0,document.body?document.body.scrollHeight:0);if(h>40){try{window.parent.postMessage({type:"newsroom:widget-height",id:${JSON.stringify(
    widgetId
  )},height:h},"*");}catch(e){}}}window.addEventListener("load",send);if(typeof ResizeObserver!=="undefined"){try{new ResizeObserver(send).observe(document.documentElement);}catch(e){}}setTimeout(send,120);})();</script>`;

export function wrapSafeHtml(rawHtml: string, widgetId?: string): string {
  const src = String(rawHtml ?? "");
  const resizeScript = widgetId ? AUTO_RESIZE_SNIPPET(widgetId) : "";
  const headMatch = src.match(
    /^\s*(?:<!doctype[^>]*>\s*)?(?:<html[^>]*>\s*)?<head[^>]*>/i
  );
  if (headMatch) {
    const idx = headMatch[0].length;
    const withCsp = src.slice(0, idx) + WIDGET_CSP + src.slice(idx);
    if (!resizeScript) return withCsp;
    return withCsp.includes("</body>")
      ? withCsp.replace("</body>", `${resizeScript}</body>`)
      : `${withCsp}${resizeScript}`;
  }
  const htmlMatch = src.match(/^\s*(?:<!doctype[^>]*>\s*)?<html[^>]*>/i);
  if (htmlMatch) {
    const idx = htmlMatch[0].length;
    const withHead =
      src.slice(0, idx) + `<head>${WIDGET_CSP}</head>` + src.slice(idx);
    return resizeScript ? `${withHead}${resizeScript}` : withHead;
  }
  return `<!doctype html><html><head><meta charset="utf-8">${WIDGET_CSP}</head><body>${src}${resizeScript}</body></html>`;
}
