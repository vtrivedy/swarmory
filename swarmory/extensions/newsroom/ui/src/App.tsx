import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft } from "lucide-react";
import { AuditTrail } from "./components/AuditTrail";
import { FileDrawer } from "./components/FileDrawer";
import { LocalSheet } from "./components/LocalSheet";
import { InlineRichText } from "./components/RichText";
import { SpecRenderer } from "./components/SpecRenderer";
import { SteerBar } from "./components/SteerBar";
import {
  buildModel,
  extractGoalFromBrief,
  fmtRel,
  getNewsroomSnap,
  resolveBeatSlug,
} from "./lib/format";
import type {
  CommitsResponse,
  FileDrawerTarget,
  MetaResponse,
  NewsroomVersion,
  ParentNavPayload,
  ReviewCallbacks,
  RoomSnapshot,
  SummaryResponse,
  SwarmEvent,
  WorkstreamItem,
} from "./types";

function applyTheme(theme: string | null | undefined): void {
  const root = document.documentElement;
  if (theme === "dark" || theme === "light") {
    root.dataset.theme = theme;
    root.classList.toggle("dark", theme === "dark");
  } else {
    delete root.dataset.theme;
    const prefersDark =
      typeof window !== "undefined" &&
      window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
    root.classList.toggle("dark", prefersDark);
  }
}

function readInitialToken(): string {
  try {
    const saved = sessionStorage.getItem("sw_tok");
    if (saved) return saved;
  } catch {
    // ignore storage errors
  }
  if (typeof location !== "undefined" && location.hash) {
    const m = location.hash.match(/token=([^&]+)/);
    if (m) return decodeURIComponent(m[1]);
  }
  return "";
}

interface DataSnapshot {
  meta: MetaResponse | null;
  summary: SummaryResponse | null;
  brief: string;
  events: SwarmEvent[];
  commitsData: CommitsResponse | null;
  room: RoomSnapshot | null;
  t0: number;
  tMax: number;
}

function computeDataSig(snap: DataSnapshot, lastSeq: number): string {
  const nr = getNewsroomSnap(snap.summary);
  const ifaces = Array.isArray(nr._interfaces) ? nr._interfaces : [];
  const ifaceSig = ifaces
    .map((p) => `${p.slug}:${p.version}:${p.seq}:${(p.versions || []).length}`)
    .join(",");
  const roomCounts = snap.room?.counts ? JSON.stringify(snap.room.counts) : "";
  const roomHead = snap.room?.trunk?.head || "";
  const roomBranches = Array.isArray(snap.room?.branches)
    ? snap.room.branches.map((b) => `${b.agent}:${b.sha}:${b.ahead}`).join(",")
    : "";
  const roomJobs = Array.isArray(snap.room?.jobs?.by_path)
    ? snap.room.jobs.by_path
        .map((j) => `${j.path}:${j.passed}/${j.total}`)
        .join(",")
    : "";
  const roomNotesCount = Array.isArray(snap.room?.notes)
    ? snap.room.notes.length
    : snap.room?.notes && typeof snap.room.notes === "object"
    ? Object.values(snap.room.notes).reduce((s, a) => s + (Array.isArray(a) ? a.length : 0), 0)
    : 0;
  const sinceLands = Array.isArray(snap.room?.changes_since_edition?.landed)
    ? snap.room.changes_since_edition.landed.length
    : 0;
  const commitCount = Array.isArray(snap.commitsData?.commits)
    ? snap.commitsData.commits.length
    : 0;

  return [
    snap.meta
      ? `${snap.meta.ended}:${snap.meta.can_steer}:${snap.meta.has_git}`
      : "",
    lastSeq,
    snap.events.length,
    ifaceSig,
    (nr.facts || []).length,
    nr.pinned || "",
    nr.editor || "",
    commitCount,
    roomHead,
    roomCounts,
    roomBranches,
    roomJobs,
    roomNotesCount,
    sinceLands,
  ].join("|");
}

export function App(): React.ReactElement {
  const [token, setToken] = useState<string>(() => readInitialToken());
  const tokenRef = useRef<string>(token);
  tokenRef.current = token;

  const [data, setData] = useState<DataSnapshot>({
    meta: null,
    summary: null,
    brief: "",
    events: [],
    commitsData: null,
    room: null,
    t0: 0,
    tMax: 0,
  });
  const [loaded, setLoaded] = useState(false);
  const [authError, setAuthError] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [syncEffT, setSyncEffT] = useState<number | null>(null);

  const [activeSlug, setActiveSlug] = useState<string | null>(null);
  const [reviewVersions, setReviewVersions] = useState<Map<string, number>>(
    () => new Map()
  );
  const [activeWorkstream, setActiveWorkstream] = useState<WorkstreamItem | null>(
    null
  );
  const [openRawEv, setOpenRawEv] = useState<Set<string>>(() => new Set());
  const [drawerTarget, setDrawerTarget] = useState<FileDrawerTarget | null>(null);

  // Refs for polling & pause-while-typing
  const paneRef = useRef<HTMLDivElement | null>(null);
  const eventsRef = useRef<SwarmEvent[]>([]);
  const lastSeqRef = useRef<number>(0);
  const t0Ref = useRef<number>(0);
  const tMaxRef = useRef<number>(0);
  const briefRef = useRef<string>("");
  const loadedRef = useRef<boolean>(false);
  const lastSigRef = useRef<string>("");
  const inFlightRef = useRef<boolean>(false);
  const pollTimerRef = useRef<number | null>(null);
  const typingSteerRef = useRef<boolean>(false);
  const pendingSnapRef = useRef<DataSnapshot | null>(null);
  const workstreamRegistryRef = useRef<Map<string, WorkstreamItem>>(new Map());

  // Initial theme sync + prefers-color-scheme listener
  useEffect(() => {
    let saved: string | null = null;
    try {
      saved = localStorage.getItem("sw_theme");
    } catch {
      // ignore
    }
    applyTheme(saved);

    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    const onScheme = () => {
      if (!document.documentElement.dataset.theme) applyTheme(null);
    };
    mq?.addEventListener?.("change", onScheme);
    return () => mq?.removeEventListener?.("change", onScheme);
  }, []);

  const apiFetch = useCallback(
    async <T = unknown>(url: string, opts: RequestInit = {}): Promise<T> => {
      const headers = new Headers(opts.headers || {});
      if (tokenRef.current) {
        headers.set("Authorization", `Bearer ${tokenRef.current}`);
      }
      const res = await fetch(url, { ...opts, headers });
      if (res.status === 401 || res.status === 403) {
        const err = new Error(`HTTP ${res.status}`) as Error & { status?: number };
        err.status = res.status;
        throw err;
      }
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const j = (await res.json()) as { detail?: string; error?: string };
          detail = j.detail || j.error || detail;
        } catch {
          // keep HTTP status
        }
        const err = new Error(detail) as Error & { status?: number };
        err.status = res.status;
        throw err;
      }
      return (await res.json()) as T;
    },
    []
  );

  const navParent = useCallback((payload: ParentNavPayload) => {
    if (window.parent && window.parent !== window) {
      try {
        window.parent.postMessage(
          { type: "swarmory:nav", ...payload },
          location.origin
        );
      } catch {
        // ignore postMessage errors
      }
    }
  }, []);

  const refreshRef = useRef<(fromPoll: boolean) => Promise<void>>(async () => {});

  const schedulePoll = useCallback((ended?: boolean) => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (ended) return;
    pollTimerRef.current = window.setTimeout(() => {
      void refreshRef.current(true);
    }, 2500);
  }, []);

  const refresh = useCallback(
    async (fromPoll: boolean) => {
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      try {
        const evUrl = loadedRef.current
          ? `/api/events?after=${lastSeqRef.current}&limit=5000`
          : `/api/events?after=0&limit=5000`;

        const [meta, summary, briefRes, evPage, commitsRes, roomRes] =
          await Promise.all([
            apiFetch<MetaResponse>("/api/meta"),
            apiFetch<SummaryResponse>("/api/summary"),
            loadedRef.current && briefRef.current
              ? Promise.resolve({ text: briefRef.current })
              : apiFetch<{ text?: string }>("/api/brief").catch(() => ({
                  text: "",
                })),
            apiFetch<{ events?: SwarmEvent[] }>(evUrl),
            apiFetch<CommitsResponse>("/api/commits?limit=500").catch(() => ({
              commits: [],
              branches: {},
              agent_heads: {},
            })),
            apiFetch<RoomSnapshot>("/ext/newsroom/room").catch(() => null),
          ]);

        const appendEvents = (batch: SwarmEvent[]) => {
          for (const ev of batch) {
            if (!ev || typeof ev.seq !== "number") continue;
            if (ev.seq > lastSeqRef.current) {
              eventsRef.current.push(ev);
              lastSeqRef.current = ev.seq;
            }
            if (ev.ts) {
              if (!t0Ref.current || ev.ts < t0Ref.current) t0Ref.current = ev.ts;
              if (ev.ts > tMaxRef.current) tMaxRef.current = ev.ts;
            }
          }
        };

        let pageEvs = Array.isArray(evPage?.events) ? evPage.events : [];
        appendEvents(pageEvs);

        let guard = 0;
        while (pageEvs.length >= 2000 && guard < 10) {
          guard += 1;
          const nextPage = await apiFetch<{ events?: SwarmEvent[] }>(
            `/api/events?after=${lastSeqRef.current}&limit=5000`
          );
          pageEvs = Array.isArray(nextPage?.events) ? nextPage.events : [];
          if (!pageEvs.length) break;
          appendEvents(pageEvs);
        }

        if (briefRes && typeof briefRes.text === "string") {
          briefRef.current = briefRes.text;
        }

        const nextSnap: DataSnapshot = {
          meta,
          summary,
          brief: briefRef.current,
          events: eventsRef.current.slice(),
          commitsData: commitsRes || null,
          room: roomRes && typeof roomRes === "object" ? roomRes : null,
          t0: t0Ref.current,
          tMax: tMaxRef.current,
        };

        const wasLoaded = loadedRef.current;
        loadedRef.current = true;
        setAuthError(false);
        setLoadError(null);

        const sig = computeDataSig(nextSnap, lastSeqRef.current);
        if (!wasLoaded || !fromPoll || sig !== lastSigRef.current) {
          lastSigRef.current = sig;
          if (fromPoll && typingSteerRef.current) {
            pendingSnapRef.current = nextSnap;
          } else {
            pendingSnapRef.current = null;
            setData(nextSnap);
            setLoaded(true);
          }
        } else if (!wasLoaded) {
          setLoaded(true);
        }

        schedulePoll(Boolean(meta?.ended));
      } catch (err: unknown) {
        const status = (err as { status?: number })?.status;
        if (status === 401 || status === 403) {
          setAuthError(true);
        } else if (!loadedRef.current) {
          setLoadError(err instanceof Error ? err.message : String(err));
        }
        schedulePoll(false);
      } finally {
        inFlightRef.current = false;
      }
    },
    [apiFetch, schedulePoll]
  );

  refreshRef.current = refresh;

  useEffect(() => {
    void refresh(false);
    return () => {
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
      }
    };
  }, [refresh]);

  // Listen for parent viewer swarmory:sync messages
  useEffect(() => {
    const onMessage = (ev: MessageEvent) => {
      if (
        ev.origin !== location.origin ||
        !ev.data ||
        typeof ev.data !== "object" ||
        ev.data.type !== "swarmory:sync"
      ) {
        return;
      }
      const d = ev.data as {
        theme?: string;
        token?: string;
        eff_t?: number;
        last_seq?: number;
      };
      if (d.theme === "dark" || d.theme === "light") {
        applyTheme(d.theme);
      }
      let needRefresh = false;
      if (typeof d.token === "string" && d.token && d.token !== tokenRef.current) {
        tokenRef.current = d.token;
        setToken(d.token);
        needRefresh = true;
      }
      if (typeof d.eff_t === "number" && Number.isFinite(d.eff_t)) {
        setSyncEffT(d.eff_t);
      }
      if (typeof d.last_seq === "number" && d.last_seq > lastSeqRef.current) {
        needRefresh = true;
      }
      if (authError && tokenRef.current) {
        needRefresh = true;
      }
      if (needRefresh) {
        void refreshRef.current(true);
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [authError]);

  const handleTypingChange = useCallback((typing: boolean) => {
    typingSteerRef.current = typing;
    if (!typing && pendingSnapRef.current) {
      const snap = pendingSnapRef.current;
      pendingSnapRef.current = null;
      setData(snap);
      setLoaded(true);
    }
  }, []);

  const model = useMemo(
    () =>
      buildModel({
        meta: data.meta,
        summary: data.summary,
        events: data.events,
        commitsData: data.commitsData,
        room: data.room,
        t0: data.t0,
        tMax: data.tMax,
        syncEffT,
      }),
    [data, syncEffT]
  );

  const scrollTop = useCallback(() => {
    if (paneRef.current) paneRef.current.scrollTop = 0;
  }, []);

  const callbacks = useMemo<ReviewCallbacks>(
    () => ({
      apiFetch,
      navParent,
      openFile: (path: string, commit?: string) =>
        setDrawerTarget({ path, commit }),
      openWorkstream: (ws: WorkstreamItem) => {
        setActiveWorkstream(ws);
        scrollTop();
      },
      registerWorkstream: (key: string, ws: WorkstreamItem) => {
        workstreamRegistryRef.current.set(key, ws);
      },
      lookupWorkstream: (key: string) => {
        const tail = key.includes("/") ? key.split("/").pop() || key : key;
        return (
          workstreamRegistryRef.current.get(key) ||
          workstreamRegistryRef.current.get(tail)
        );
      },
    }),
    [apiFetch, navParent, scrollTop]
  );

  const newsroom = model.newsroom;
  const globalIfaces = useMemo(
    () => newsroom.ifaces.filter((p) => (p.scope || "global") === "global"),
    [newsroom.ifaces]
  );
  const localIfaces = useMemo(
    () => newsroom.ifaces.filter((p) => p.scope === "local"),
    [newsroom.ifaces]
  );

  const editorName = newsroom.editor || "editor";
  const canLiveSteer = Boolean(data.meta?.can_steer && !data.meta?.ended);

  // Loading / Auth / Error states
  if (!loaded) {
    return (
      <div className="flex h-full items-center justify-center px-6">
        {authError ? (
          <p className="text-[13.5px] text-[var(--ink-3)]">
            Waiting for viewer authentication…
          </p>
        ) : loadError ? (
          <aside
            className="w-full max-w-[600px] rounded-r-md border-l-2 px-4 py-3"
            style={{
              borderLeftColor: "var(--bad)",
              background: "var(--bad-soft)",
            }}
          >
            <div className="text-[13.5px] font-semibold text-[var(--ink)]">
              Unable to load Newsroom Review
            </div>
            <p className="mt-1 text-[13px] text-[var(--ink-2)]">{loadError}</p>
          </aside>
        ) : (
          <p className="text-[13.5px] text-[var(--ink-3)]">
            Loading newsroom review…
          </p>
        )}
      </div>
    );
  }

  // Determine active global/local interface when not in workstream sheet
  const wantedSlug =
    activeSlug ||
    newsroom.pinned ||
    (globalIfaces[0] || newsroom.ifaces[0])?.slug ||
    null;
  const activeIface =
    newsroom.ifaces.find((p) => p.slug === wantedSlug) ||
    globalIfaces[0] ||
    newsroom.ifaces[0] ||
    null;

  let shownVer: NewsroomVersion | null = null;
  let visibleVers: NewsroomVersion[] = [];
  let isViewingHistorical = false;

  if (activeIface) {
    const allVers: NewsroomVersion[] =
      Array.isArray(activeIface.versions) && activeIface.versions.length > 0
        ? activeIface.versions
        : [
            {
              version: activeIface.version || 1,
              seq: activeIface.seq,
              ts: activeIface.ts,
              by: activeIface.by,
              status: activeIface.status || "live",
              summary: activeIface.summary,
              delta: activeIface.delta,
              format: activeIface.format,
              scope: activeIface.scope,
              beat: activeIface.beat,
              content: activeIface.content,
            },
          ];
    const vis = allVers.filter((v) => !v.ts || v.ts <= model.effT + 1);
    visibleVers = vis.length > 0 ? vis : [allVers[0]];
    const pinnedVerNo = reviewVersions.get(activeIface.slug) ?? null;
    const latestVer = visibleVers[visibleVers.length - 1];
    shownVer =
      (pinnedVerNo != null
        ? visibleVers.find((v) => v.version === pinnedVerNo)
        : null) || latestVer;
    isViewingHistorical =
      pinnedVerNo !== null && shownVer.version !== latestVer.version;
  }

  const handleSelectVersion = (slug: string, rawValue: string) => {
    setReviewVersions((prev) => {
      const next = new Map(prev);
      if (rawValue === "latest") next.delete(slug);
      else next.set(slug, Number(rawValue));
      return next;
    });
  };

  // Quiet top bar stats (git counts ONLY when model.hasGit!)
  const issClosed = [...model.issues.values()].filter(
    (i) => i.status === "closed"
  ).length;
  const issTotal = model.issues.size;
  const landedCount =
    data.room?.counts?.landed != null
      ? data.room.counts.landed
      : model.lands.length;
  const sinceLands = model.hasGit
    ? data.room?.changes_since_edition?.landed || []
    : [];

  const quietStats: React.ReactNode[] = [];
  if (localIfaces.length > 0) {
    quietStats.push(
      <span key="ws" className="tnum">
        {localIfaces.length} workstream{localIfaces.length === 1 ? "" : "s"}
      </span>
    );
  }
  if (issTotal > 0) {
    quietStats.push(
      <span key="iss" className="tnum">
        {issClosed}/{issTotal} issues
      </span>
    );
  }
  if (model.hasGit && landedCount > 0) {
    quietStats.push(
      <span key="land" className="tnum">
        {landedCount} landed
      </span>
    );
  }
  if (model.hasGit && sinceLands.length > 0 && shownVer) {
    const latest = sinceLands[sinceLands.length - 1];
    quietStats.push(
      <span key="since" className="tnum">
        +{sinceLands.length} since v{shownVer.version}
        {latest?.sha ? (
          <>
            {" ("}
            <button
              type="button"
              onClick={() => navParent({ commit: latest.sha! })}
              className="font-mono-code cursor-pointer text-[var(--accent-ink)] hover:underline"
            >
              {latest.sha.slice(0, 8)}
            </button>
            {")"}
          </>
        ) : null}
      </span>
    );
  }

  // Resolve local beat when viewing a workstream
  const activeBeatIface = activeWorkstream
    ? (() => {
        const bSlug = resolveBeatSlug(activeWorkstream.slug, newsroom.ifaces);
        return bSlug
          ? newsroom.ifaces.find((p) => p.slug === bSlug) || null
          : null;
      })()
    : null;
  const activeRawKey = activeWorkstream
    ? activeWorkstream.slug || activeWorkstream.title || "local"
    : "";

  const goalLine = extractGoalFromBrief(data.brief);

  return (
    <div
      ref={paneRef}
      id="pane"
      className="h-dvh w-full overflow-y-auto overscroll-contain bg-[var(--bg)]"
    >
      <main className="mx-auto flex w-full max-w-[840px] flex-col gap-6 px-6 pt-6 pb-14 sm:px-8">
        {activeWorkstream ? (
          <LocalSheet
            workstream={activeWorkstream}
            beatIface={activeBeatIface}
            model={model}
            room={data.room}
            brief={data.brief}
            callbacks={callbacks}
            rawOpen={openRawEv.has(activeRawKey)}
            onToggleRaw={(open) =>
              setOpenRawEv((prev) => {
                const next = new Set(prev);
                if (open) next.add(activeRawKey);
                else next.delete(activeRawKey);
                return next;
              })
            }
            onBack={() => {
              setActiveWorkstream(null);
              scrollTop();
            }}
          />
        ) : activeIface && shownVer ? (
          <div className="flex flex-col gap-7">
            {/* Quiet single-line top bar */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--line-subtle)] pb-3 text-[12.5px] text-[var(--ink-3)]">
              <div className="flex flex-wrap items-center gap-2">
                {activeIface.scope === "local" && globalIfaces.length > 0 ? (
                  <>
                    <button
                      type="button"
                      onClick={() => {
                        setActiveSlug(globalIfaces[0].slug);
                        scrollTop();
                      }}
                      className="inline-flex cursor-pointer items-center gap-1.5 rounded-md px-2 py-1 -ml-2 text-[13px] font-medium text-[var(--accent-ink)] hover:bg-[var(--accent-soft)]"
                    >
                      <ArrowLeft className="h-3.5 w-3.5" />
                      Back to Review
                    </button>
                    <span className="text-[var(--line)]">/</span>
                    <span className="font-medium text-[var(--ink-2)]">
                      {activeIface.title || activeIface.slug}
                    </span>
                  </>
                ) : globalIfaces.length > 1 ? (
                  <div className="flex flex-wrap items-center gap-1">
                    {globalIfaces.map((p) => {
                      const on = p.slug === activeIface.slug;
                      return (
                        <button
                          key={p.slug}
                          type="button"
                          onClick={() => {
                            setActiveSlug(p.slug);
                            scrollTop();
                          }}
                          className={`cursor-pointer rounded-md px-2.5 py-1 text-[12.5px] font-medium transition-colors ${
                            on
                              ? "bg-[var(--surface-2)] text-[var(--ink)]"
                              : "text-[var(--ink-3)] hover:text-[var(--ink)]"
                          }`}
                        >
                          {p.title || p.slug}
                        </button>
                      );
                    })}
                  </div>
                ) : quietStats.length > 0 ? (
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    {quietStats.map((node, idx) => (
                      <React.Fragment key={idx}>
                        {idx > 0 && <span aria-hidden="true">·</span>}
                        {node}
                      </React.Fragment>
                    ))}
                  </div>
                ) : (
                  <span>Review</span>
                )}
              </div>

              <div className="flex items-center gap-3">
                {shownVer.ts ? (
                  <span className="tnum">Updated {fmtRel(shownVer.ts, model.t0)}</span>
                ) : null}
                {visibleVers.length > 1 ? (
                  <select
                    aria-label="Edition history"
                    value={
                      isViewingHistorical ? String(shownVer.version) : "latest"
                    }
                    onChange={(e) =>
                      handleSelectVersion(activeIface.slug, e.target.value)
                    }
                    className="tnum cursor-pointer rounded-md border border-[var(--line)] bg-[var(--surface)] px-2 py-1 text-[12px] font-medium text-[var(--ink-2)]"
                  >
                    {visibleVers
                      .slice()
                      .reverse()
                      .map((v, idx) => {
                        const isLatest = idx === 0;
                        const val = isLatest ? "latest" : String(v.version);
                        const note = v.delta ? ` — ${v.delta.slice(0, 44)}` : "";
                        return (
                          <option key={v.version} value={val}>
                            v{v.version}
                            {isLatest ? " (latest)" : ""}
                            {note}
                          </option>
                        );
                      })}
                  </select>
                ) : (
                  <span className="tnum">v{shownVer.version}</span>
                )}
              </div>
            </div>

            {isViewingHistorical && (
              <div
                className="flex flex-wrap items-center justify-between gap-3 rounded-r-md border-l-2 px-3.5 py-2.5 text-[13px]"
                style={{
                  borderLeftColor: "var(--accent)",
                  background: "var(--surface)",
                }}
              >
                <span className="text-[var(--ink-2)]">
                  Viewing earlier edition{" "}
                  <strong className="font-semibold text-[var(--ink)]">
                    v{shownVer.version}
                  </strong>
                  {shownVer.delta ? ` — ${shownVer.delta}` : ""}
                </span>
                <button
                  type="button"
                  onClick={() => handleSelectVersion(activeIface.slug, "latest")}
                  className="cursor-pointer font-medium text-[var(--accent-ink)] hover:underline"
                >
                  Jump to latest
                </button>
              </div>
            )}

            <SpecRenderer
              format={shownVer.format || activeIface.format || "spec"}
              content={shownVer.content ?? activeIface.content ?? ""}
              model={model}
              room={data.room}
              brief={data.brief}
              isLocal={activeIface.scope === "local"}
              callbacks={callbacks}
            />
          </div>
        ) : (
          /* Calm empty / preparing state */
          <div className="flex flex-col gap-6 pt-2">
            <header className="flex flex-col gap-3">
              {goalLine && (
                <p className="max-w-[72ch] text-[13px] leading-[1.45] text-[var(--ink-3)]">
                  <span className="font-medium text-[var(--ink-2)]">Goal:</span>{" "}
                  <InlineRichText
                    text={goalLine}
                    knownIssues={model.issueIds}
                    knownShas={model.knownShas}
                    onNav={navParent}
                  />
                </p>
              )}
              <h1 className="text-[22px] font-semibold leading-[1.25] tracking-[-0.02em] text-[var(--ink)]">
                {data.meta?.ended
                  ? "No review edition was published"
                  : "Preparing the opening review…"}
              </h1>
              <p className="max-w-[66ch] text-[14.5px] leading-[1.65] text-[var(--ink-2)]">
                {data.meta?.ended ? (
                  <>
                    The run finished before{" "}
                    <span className="font-medium text-[var(--ink)]">
                      {editorName}
                    </span>{" "}
                    published a front-page review.
                  </>
                ) : (
                  <>
                    <span className="font-medium text-[var(--ink)]">
                      {editorName}
                    </span>{" "}
                    is reading the mission brief and team activity to publish the
                    first front-page summary. It will appear here automatically.
                  </>
                )}
              </p>
            </header>

            <div className="flex flex-col gap-2 border-y border-[var(--line-subtle)] py-3.5 text-[13px] text-[var(--ink-2)]">
              <div className="tnum flex flex-wrap items-center gap-x-2.5 gap-y-1">
                {model.hasGit && (
                  <>
                    <span>
                      <strong className="font-semibold text-[var(--ink)]">
                        {landedCount}
                      </strong>{" "}
                      landed commit{landedCount === 1 ? "" : "s"}
                    </span>
                    <span className="text-[var(--ink-3)]">·</span>
                  </>
                )}
                <span>
                  <strong className="font-semibold text-[var(--ink)]">
                    {model.issues.size}
                  </strong>{" "}
                  issue{model.issues.size === 1 ? "" : "s"}
                </span>
                <span className="text-[var(--ink-3)]">·</span>
                <span>
                  <strong className="font-semibold text-[var(--ink)]">
                    {model.allMessages.length}
                  </strong>{" "}
                  message{model.allMessages.length === 1 ? "" : "s"}
                </span>
                {model.roomNotes.length > 0 && (
                  <>
                    <span className="text-[var(--ink-3)]">·</span>
                    <span>
                      <strong className="font-semibold text-[var(--ink)]">
                        {model.roomNotes.length}
                      </strong>{" "}
                      note{model.roomNotes.length === 1 ? "" : "s"}
                    </span>
                  </>
                )}
              </div>
              <div className="text-[var(--ink-3)]">
                Browse{" "}
                <button
                  type="button"
                  onClick={() => navParent({ route: "messages" })}
                  className="cursor-pointer font-medium text-[var(--accent-ink)] hover:underline"
                >
                  Messages
                </button>{" "}
                or{" "}
                <button
                  type="button"
                  onClick={() => navParent({ route: "issues" })}
                  className="cursor-pointer font-medium text-[var(--accent-ink)] hover:underline"
                >
                  Issues
                </button>{" "}
                anytime while the review loads.
              </div>
            </div>

            {newsroom.facts.length > 0 && (
              <section className="flex flex-col gap-2">
                <h2 className="text-[13px] font-semibold text-[var(--ink)]">
                  Captured Notes ({newsroom.facts.length})
                </h2>
                <div className="divide-y divide-[var(--line-subtle)] border-y border-[var(--line-subtle)]">
                  {newsroom.facts.map((f) => (
                    <div
                      key={f.id}
                      className="flex flex-wrap items-baseline justify-between gap-2 py-2.5 text-[13px]"
                    >
                      <div className="min-w-0 text-[var(--ink-2)]">
                        <span className="font-medium text-[var(--ink)]">
                          {f.label}
                        </span>
                        {" — "}
                        {f.value}
                      </div>
                      {f.by && (
                        <span className="text-[12px] text-[var(--ink-3)]">
                          {f.by}
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}

        {/* Live Human -> Editor steer bar (ONLY when can_steer && !ended) */}
        {canLiveSteer && (
          <SteerBar
            editorName={editorName}
            token={token}
            onSent={() => void refresh(true)}
            onTypingChange={handleTypingChange}
          />
        )}

        {/* Collapsed Audit trail & raw data */}
        <AuditTrail model={model} onNav={navParent} />
      </main>

      <FileDrawer
        target={drawerTarget}
        apiFetch={apiFetch}
        onClose={() => setDrawerTarget(null)}
      />
    </div>
  );
}
