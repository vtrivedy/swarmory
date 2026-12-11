export interface MetaResponse {
  ended?: boolean;
  can_steer?: boolean;
  has_git?: boolean;
  run_id?: string;
  [key: string]: unknown;
}

export interface AgentSummary {
  name: string;
  team?: string;
  role?: string;
  state?: string;
  turn?: number;
}

export interface NewsroomVersion {
  version: number;
  seq?: number;
  ts?: number;
  by?: string;
  status?: string;
  summary?: string;
  delta?: string;
  format?: "spec" | "markdown" | "html" | string;
  scope?: "global" | "local" | string;
  beat?: string | null;
  content?: string;
}

export interface NewsroomInterface {
  slug: string;
  title?: string;
  format?: "spec" | "markdown" | "html" | string;
  scope?: "global" | "local" | string;
  beat?: string | null;
  status?: string;
  version?: number;
  by?: string;
  seq?: number;
  ts?: number;
  summary?: string;
  delta?: string;
  content?: string;
  versions?: NewsroomVersion[];
}

export interface NewsroomFact {
  id: string;
  kind?: string;
  label: string;
  value: string;
  detail?: string | null;
  source?: string | null;
  beat?: string | null;
  by?: string;
  seq?: number;
  ts?: number;
  version?: number;
}

export interface NewsroomSection {
  editor?: string;
  count?: number;
  facts_count?: number;
  attention_count?: number;
  pinned?: string | null;
  interfaces?: NewsroomInterface[];
  _interfaces?: NewsroomInterface[];
  facts?: NewsroomFact[];
  notes?: RoomNote[];
  [key: string]: unknown;
}

export interface SummaryResponse {
  tick?: number;
  last_seq?: number;
  ended?: boolean;
  agents?: AgentSummary[];
  sections?: {
    newsroom?: NewsroomSection;
    ui?: NewsroomSection;
    [key: string]: unknown;
  };
  [key: string]: unknown;
}

export interface SwarmEvent {
  seq: number;
  ts?: number;
  tick?: number;
  by?: string;
  to?: string | null;
  team?: string | null;
  kind?: string;
  body?: Record<string, unknown>;
}

export interface RoomFile {
  path: string;
  bytes?: number;
  lines?: number | null;
}

export interface RoomCommit {
  sha: string;
  short?: string;
  author?: string;
  ts?: number;
  subject?: string;
  files?: string[];
  add?: number;
  del?: number;
}

export interface RoomBranch {
  agent: string;
  sha: string;
  short?: string;
  ts?: number;
  subject?: string;
  ahead?: number;
  behind?: number;
  merged?: boolean;
  changed_files?: string[];
}

export interface RoomJobEntry {
  ok?: boolean;
  status?: string;
  mean_reward?: number | null;
}

export interface RoomJobByPath {
  path: string;
  total: number;
  passed: number;
  failed?: number;
  latest?: Record<string, RoomJobEntry>;
}

export interface RoomNote {
  id?: string;
  beat?: string | null;
  by?: string;
  author?: string;
  ts?: number;
  seq?: number;
  what?: string;
  why?: string;
  proof?: string;
  caveat?: string;
  status?: string;
  title?: string;
  summary?: string;
  tags?: string[];
  paths?: string[];
  channel?: string;
  [key: string]: unknown;
}

export interface RoomSnapshot {
  tick?: number;
  last_seq?: number;
  ended?: boolean;
  has_git?: boolean;
  seed?: string | null;
  last_edition?: {
    seq?: number;
    version?: number;
    ts?: number;
    slug?: string | null;
  };
  changes_since_edition?: {
    landed?: Array<{ seq?: number; ts?: number; by?: string; sha?: string; branch?: string }>;
    conflicts?: Array<{ seq?: number; ts?: number; by?: string; files?: string[]; reason?: string }>;
    issues_closed?: Array<{ seq?: number; ts?: number; by?: string; id?: string; note?: string }>;
    messages_count?: number;
    recent_messages?: Array<Record<string, unknown>>;
  };
  counts?: {
    landed?: number;
    unmerged_branches?: number;
    conflicts?: number;
    issues_open?: number;
    issues_closed?: number;
    issues_total?: number;
    jobs_total?: number;
    jobs_passed?: number;
    jobs_failed?: number;
    jobs_active?: number;
    notes_total?: number;
    [key: string]: number | undefined;
  };
  trunk?: {
    branch?: string;
    head?: string | null;
    head_full?: string | null;
    files?: RoomFile[];
    recent_commits?: RoomCommit[];
  };
  branches?: RoomBranch[];
  jobs?: {
    total?: number;
    active?: number;
    passed?: number;
    failed?: number;
    by_path?: RoomJobByPath[];
  };
  notes?: RoomNote[] | Record<string, RoomNote[]>;
  ext_summaries?: Record<string, Record<string, unknown>>;
  agents?: AgentSummary[];
  issues?: Array<Record<string, unknown>>;
}

export interface CommitsResponse {
  commits?: Array<{ sha?: string; [key: string]: unknown }>;
  branches?: Record<string, unknown>;
  agent_heads?: Record<string, unknown>;
}

export interface FoldedMessage {
  seq: number;
  ts: number;
  tick?: number;
  by: string;
  to?: string | null;
  team: string;
  channel: string;
  text: string;
  isPrivate: boolean;
  isOperator: boolean;
}

export interface FoldedChannel {
  name: string;
  about: string;
  messages: FoldedMessage[];
}

export interface FoldedIssue {
  key: string;
  id: string;
  team: string;
  seq: number;
  ts: number;
  title: string;
  tags: string[];
  needs: string[];
  status: "open" | "closed";
  author: string;
  assignee: string | null;
}

export interface WorkstreamItem {
  slug?: string;
  title: string;
  status?: string;
  summary?: string;
  metric?: string;
  channel?: string;
  tags?: string[];
  paths?: string[];
  rejected_tries?: number | string;
  rejected?: number | string | string[];
  attempts?: number | string;
  note?: string;
}

export interface ReviewModel {
  t0: number;
  effT: number;
  hasGit: boolean;
  agentsMap: Map<string, { name: string; team: string; role: string }>;
  allAgentNames: string[];
  allAgentSet: Set<string>;
  channels: Map<string, FoldedChannel>;
  allMessages: FoldedMessage[];
  issues: Map<string, FoldedIssue>;
  issueIds: Set<string>;
  knownShas: Set<string>;
  lands: Array<{ seq: number; ts: number; by: string; sha: string; branch: string }>;
  newsroomEvents: SwarmEvent[];
  roomNotes: RoomNote[];
  newsroom: {
    snap: NewsroomSection;
    ifaces: NewsroomInterface[];
    facts: NewsroomFact[];
    pinned: string | null;
    editor: string | null;
  };
}

export interface FileDrawerTarget {
  path: string;
  commit?: string;
}

export type ParentNavPayload =
  | { commit: string }
  | { issue: string }
  | { agent: string }
  | { channel: string }
  | { route: string; id?: string };

export interface ReviewCallbacks {
  apiFetch: <T = unknown>(url: string, opts?: RequestInit) => Promise<T>;
  navParent: (payload: ParentNavPayload) => void;
  openFile: (path: string, commit?: string) => void;
  openWorkstream: (ws: WorkstreamItem) => void;
  registerWorkstream: (key: string, ws: WorkstreamItem) => void;
  lookupWorkstream: (key: string) => WorkstreamItem | undefined;
}
