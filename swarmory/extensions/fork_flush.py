"""Fork-and-Flush ServiceExtension (arXiv:2610.07447v1): isolated branches, scheduled workspace fork + context flush."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from typing import Any, Callable

import httpx

from swarmory.core.extensions import BaseExtension, Event, RouteDirective, RunView
from swarmory.extensions.git import run_git
from swarmory.extensions.verify import beats
from swarmory.extensions.view import schedule_on_loop, unwrap_runtime

logger = logging.getLogger(__name__)

_MAX_DIFF_BYTES = 10000


def _model_tier(model: str) -> tuple[int, str]:
    """Heuristic capability rank so `judge_model=None` defaults to the strongest configured agent model."""
    m = (model or "").lower()
    if any(k in m for k in ("haiku", "mini", "nano", "lite", "luna")):
        return (1, m)
    if any(k in m for k in ("opus", "pro", "o3", "o1", "gpt-5", "gpt-6")):
        return (3, m)
    return (2, m)


def _pick_judge_model(agents: dict[str, dict[str, Any]]) -> str | None:
    models = [str(a.get("model") or "").strip() for a in agents.values() if a.get("model")]
    return max(models, key=_model_tier) if models else None


def _provider_for_model(model: str) -> str:
    s = (model or "").lower().strip()
    if "/" in s:
        p = s.split("/", 1)[0]
        if p in ("anthropic", "openai", "google", "gemini"):
            return "google" if p == "gemini" else p
    if s.startswith("claude"):
        return "anthropic"
    if s.startswith("gemini"):
        return "google"
    return "openai"


def _candidate_label(idx: int) -> str:
    """1-based excel-style label: A..Z, AA..AZ, ... (supports >26 branches cleanly)."""
    out = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _extract_llm_text(provider: str, data: dict[str, Any]) -> str:
    if provider == "anthropic":
        return "\n".join(str(b.get("text") or "") for b in (data.get("content") or ()) if isinstance(b, dict) and b.get("type") == "text")
    if provider == "google":
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands and isinstance(cands[0], dict) else []
        return "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    out_parts: list[str] = []
    for item in data.get("output") or ():
        if isinstance(item, dict):
            for c in item.get("content") or ():
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    out_parts.append(c["text"])
    if out_parts:
        return "\n".join(out_parts)
    choices = data.get("choices") or []
    if choices and isinstance(choices[0], dict):
        return str(((choices[0].get("message") or {}).get("content")) or "")
    return ""


async def _call_proxy_llm(rt: Any, model: str, prompt: str, *, round_num: int, timeout: float = 60.0) -> str:
    proxy_url = str(rt.config.get("proxy_url") or "").rstrip("/")
    if not proxy_url:
        raise RuntimeError("proxy_url is not configured on runtime")
    billing_agent = next(
        (a for a in sorted(rt.agents) if rt.agent_states.get(a) != "removed" and rt.sessions.get(a, 0) > 0),
        None,
    )
    if not billing_agent:
        raise RuntimeError("no active agent available for proxy token")
    tok = rt.job_proxy_token(billing_agent, f"ff-r{round_num}")
    prov = _provider_for_model(model)
    bare_model = model.split("/", 1)[-1] if "/" in model else model

    if prov == "anthropic":
        url = f"{proxy_url}/anthropic/v1/messages"
        headers = {"x-api-key": tok, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        payload: dict[str, Any] = {
            "model": bare_model,
            "max_tokens": 1024,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": prompt}],
        }
    elif prov == "google":
        url = f"{proxy_url}/google/v1beta/models/{bare_model}:generateContent"
        headers = {"x-goog-api-key": tok, "content-type": "application/json"}
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 1024},
        }
    else:
        url = f"{proxy_url}/openai/v1/responses"
        headers = {"authorization": f"Bearer {tok}", "content-type": "application/json"}
        payload = {"model": bare_model, "input": prompt, "max_output_tokens": 1024}

    trust_env = not proxy_url.startswith(("http://127.0.0.1", "http://localhost"))
    async with httpx.AsyncClient(timeout=timeout, trust_env=trust_env) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
    return _extract_llm_text(prov, data)


def _parse_verdict_json(raw: str, valid_labels: set[str]) -> tuple[str | None, str]:
    """Extract strict `{"winner": "<label>", "rationale": "..."}` JSON without prose false-positives."""
    text = (raw or "").strip()
    dec = json.JSONDecoder()
    last_match: tuple[str, str] | None = None
    idx = 0
    while (pos := text.find("{", idx)) != -1:
        try:
            obj, end = dec.raw_decode(text, pos)
        except ValueError:
            idx = pos + 1
            continue
        idx = max(pos + 1, end)
        if isinstance(obj, dict) and "winner" in obj:
            w = str(obj.get("winner") or "").strip()
            if w.lower().startswith("candidate "):
                w = w[10:].strip()
            w = w.upper()
            rat = str(obj.get("rationale") or obj.get("reason") or "").strip()[:400]
            if w in valid_labels:
                last_match = (w, rat)
    if last_match is not None:
        return last_match
    # Strict fallback: only match explicit "winner: Candidate X" / "winner: X", never bare prose articles like "A ..."
    if m := re.search(r'(?i)\bwinner\b\s*[:=]\s*["\']?(?:candidate\s+)?([A-Z]+)["\']?', text):
        cand = m.group(1).upper()
        if cand in valid_labels:
            return cand, text[:240]
    return None, text[:240]


class ForkFlushExtension(BaseExtension):
    """Scheduled Fork-and-Flush orchestrator: parallel branch fan-out, blind selection, monotonic trunk, context flush."""

    name = "fork_flush"
    needs: tuple[str, ...] = ("git",)
    team_scoped = False

    def __init__(
        self,
        triggers: list[float] | tuple[float, ...] = (0.33, 0.67),
        branch_frac: float = 0.06,
        fanout_frac: float | None = None,
        fork: bool = True,
        flush: bool = True,
        selector: str = "auto",
        judge_model: str | None = None,
        rubric: str = "",
        trunk: str = "main",
        check_interval: float = 2.0,
        clock_fn: Callable[[Any], tuple[float, str, dict[str, Any]]] | None = None,
        llm_select_fn: Callable[[list[dict[str, Any]], str, str], Any] | None = None,
    ) -> None:
        raw_t = [float(x) for x in triggers]
        if any(not math.isfinite(x) or x <= 0.0 or x >= 1.0 for x in raw_t):
            raise ValueError(f"triggers must be fractions in (0, 1), got {triggers!r}")
        if not math.isfinite(float(branch_frac)) or float(branch_frac) <= 0.0 or float(branch_frac) >= 1.0:
            raise ValueError(f"branch_frac must be in (0, 1), got {branch_frac!r}")
        if fanout_frac is not None and (not math.isfinite(float(fanout_frac)) or float(fanout_frac) <= 0.0 or float(fanout_frac) >= 1.0):
            raise ValueError(f"fanout_frac must be in (0, 1), got {fanout_frac!r}")
        if selector not in ("auto", "verify", "llm"):
            raise ValueError(f"selector must be 'auto', 'verify', or 'llm', got {selector!r}")
        self.triggers: tuple[float, ...] = tuple(sorted(set(raw_t)))
        self.branch_frac = float(branch_frac)
        self.fanout_frac = float(fanout_frac) if fanout_frac is not None else None
        self.fork = bool(fork)
        self.flush = bool(flush)
        self.selector = str(selector)
        self.judge_model = str(judge_model).strip() if judge_model else None
        self.rubric = str(rubric or "").strip()
        self.trunk = str(trunk or "main")
        self.check_interval = max(0.05, float(check_interval))
        self._clock_fn = clock_fn
        self._llm_select_fn = llm_select_fn

        self._phase: str = "fanout"
        self._round: int = 0
        self._next_trigger_idx: int = 0
        self._branch_teams: list[str] = []
        self._parked_teams: set[str] = set()
        self._leader: str | None = None
        self._best_sha: str | None = None
        self._best_score: float | None = None
        self._round_base_sha: str | None = None
        self._fanout_soft_end: float = 0.0
        self._fanout_hard_end: float = 0.0
        self._rounds_history: list[dict[str, Any]] = []
        self._latest_push_by_team: dict[str, tuple[int, str]] = {}
        self._seen_shas_at_close: dict[str, str | None] = {}
        self._team_agents: dict[str, set[str]] = {}
        self._last_progress: float = 0.0
        self._last_axis: str = "seconds"

        self._server_rt: Any = None
        self._sync_rt: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_ev: asyncio.Event | None = None
        self._monitor_task: asyncio.Task[Any] | None = None
        self._stepping = False

    def _effective_selector(self, rt: Any) -> str:
        if self.selector != "auto":
            return self.selector
        vext = rt.exts.by_name.get("verify") if rt is not None else None
        return "verify" if (vext is not None and bool(getattr(vext, "has_verifier", False))) else "llm"

    def _active_verifier(self, rt: Any) -> tuple[str, Any]:
        eff = self._effective_selector(rt)
        return eff, (rt.exts.by_name.get("verify") if eff == "verify" else None)

    def _clock(self, rt: Any) -> tuple[float, str, dict[str, Any]]:
        if self._clock_fn is not None:
            return self._clock_fn(rt)
        candidates: list[tuple[float, str, float, float]] = []
        run_lim = rt.budgets.limits.get("run") or {}
        if (usd_lim := float(run_lim.get("usd") or 0.0)) > 0:
            used = float(rt.budgets.spent_of("run", "usd"))
            candidates.append((used / usd_lim, "usd", used, usd_lim))
        if (tok_lim := float(run_lim.get("tokens") or 0.0)) > 0:
            used = float(rt.budgets.spent_of("run", "tokens"))
            candidates.append((used / tok_lim, "tokens", used, tok_lim))
        sec_lim = float((rt.config.get("budget") or {}).get("seconds") or rt.config.get("seconds") or 0.0)
        if sec_lim > 0:
            used = max(0.0, time.time() - float(rt.started_at))
            candidates.append((used / sec_lim, "seconds", used, sec_lim))
        if not candidates:
            return 0.0, "seconds", {"axis": "seconds", "used": 0.0, "total": 0.0, "progress": 0.0}
        prog, axis, used, total = max(candidates, key=lambda c: c[0])
        return prog, axis, {"axis": axis, "used": round(used, 4), "total": round(total, 4), "progress": round(prog, 4)}

    def _compute_fanout_window(self, start_prog: float, axis: str) -> tuple[float, float]:
        next_t = self.triggers[self._next_trigger_idx] if self._next_trigger_idx < len(self.triggers) else 1.0
        gap = max(0.05, next_t - start_prog)
        n = max(1, len(self._branch_teams))
        if self.fanout_frac is not None:
            soft = min(self.fanout_frac, 0.70 * gap)
        elif axis in ("usd", "tokens"):
            soft = min(n * self.branch_frac, 0.70 * gap)
        else:
            soft = min(max(self.branch_frac * 2.5, 0.15), 0.60 * gap)
        hard = min(0.75 * gap, max(soft, soft * 1.4))
        return start_prog + soft, start_prog + hard

    def _team_candidate_sha(self, tm: str, git_ext: Any, vext: Any) -> tuple[str | None, float | None, bool]:
        """Return `(sha, score, verified_passed)` for team `tm`."""
        branch = git_ext.team_branch(tm)
        tip = git_ext.branch_tip(branch)
        pushed = self._latest_push_by_team.get(tm)
        sha = tip
        if pushed and (tip is None or tip == self._round_base_sha or tip == git_ext.seed_sha()):
            if git_ext._rev_parse(pushed[1]):
                sha = pushed[1]
        if vext is not None:
            st = vext._team(tm)
            if sha and (rec := st.verified_shas.get((branch, sha))):
                sc = float(rec["score"]) if rec.get("score") is not None else None
                passed = bool(rec.get("ok")) or (
                    vext.metric == "reward" and sc is not None and vext.better == "higher" and sc > 0.0 and rec.get("state") != "error"
                )
                return sha, sc, passed
            if best := st.best.get(branch):
                if best.get("tip") and (not sha or sha == best.get("tip") or sha == self._round_base_sha or sha == git_ext.seed_sha()):
                    return str(best["tip"]), (float(best["score"]) if best.get("score") is not None else None), True
        return sha, None, False

    def _any_branch_changed(self, git_ext: Any, vext: Any) -> bool:
        base = self._round_base_sha or git_ext.seed_sha()
        for tm in self._branch_teams:
            sha, _, _ = self._team_candidate_sha(tm, git_ext, vext)
            if sha and sha != base:
                return True
        return False

    def _new_branch_teams(self, git_ext: Any, vext: Any) -> set[str]:
        """Teams whose candidate commit changed since the last fan-out close (and differs from incumbent)."""
        out: set[str] = set()
        for tm in self._branch_teams:
            sha, _, _ = self._team_candidate_sha(tm, git_ext, vext)
            if sha and sha != self._best_sha and sha != self._seen_shas_at_close.get(tm):
                out.add(tm)
        return out

    def _branch_facts(self, rt: Any, tm: str) -> list[str]:
        ui_ext = rt.exts.by_name.get("ui")
        if ui_ext is None:
            return []
        facts = list(ui_ext._team(tm).facts.values())
        return [
            f"- [{f.get('kind', 'note')}] {f.get('label', '')}: {f.get('value', '')}" + (f" ({f['detail']})" if f.get("detail") else "")
            for f in facts[-10:]
        ]

    def _diff_summary(self, git_ext: Any, seed_sha: str, sha: str) -> str:
        store = git_ext.store_path
        stat = run_git(store, "diff", "--stat", f"{seed_sha}..{sha}", check=False) or ""
        patch = run_git(store, "diff", f"{seed_sha}..{sha}", check=False) or ""
        if len(patch) > _MAX_DIFF_BYTES:
            patch = patch[:_MAX_DIFF_BYTES] + "\n... [diff truncated] ..."
        return f"Diff stat:\n{stat}\n\nDiff:\n{patch}"

    async def _promote_to_trunk(
        self,
        rt: Any,
        git_ext: Any,
        winner: str,
        sha: str,
        score: float | None,
        reason: str,
        *,
        key_suffix: str,
    ) -> bool:
        if not sha or sha == self._best_sha:
            if score is not None and self._best_score is None:
                self._best_score = score
            return False
        old_sha = self._best_sha
        await asyncio.to_thread(git_ext.set_branch_tip, self.trunk, sha)
        wbr = git_ext.team_branch(winner)
        await asyncio.to_thread(git_ext.set_branch_tip, wbr, sha, team=winner)
        self._best_sha = sha
        self._leader = winner
        if score is not None:
            self._best_score = score
        rt.append(
            "ext:fork_flush",
            "fork_flush.promoted",
            {
                "round": self._round,
                "branch": winner,
                "trunk": self.trunk,
                "sha": sha,
                "old_sha": old_sha,
                "score": self._best_score,
                "reason": reason,
            },
            key=f"#ff:promote:{self._round}:{key_suffix}:{sha[:12]}",
        )
        return True

    async def _select_winner(
        self,
        rt: Any,
        git_ext: Any,
        vext: Any,
        selector: str,
        *,
        only_teams: set[str] | None = None,
    ) -> tuple[str, str | None, float | None, str, bool, list[dict[str, Any]]]:
        """Return (winner_team, winner_sha, winner_score, rationale, incumbent_protected, candidate_records)."""
        seed_sha = git_ext.seed_sha() or ""
        eval_teams = [tm for tm in self._branch_teams if only_teams is None or tm in only_teams]

        if selector == "verify" and vext is not None and getattr(vext, "has_verifier", False):
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(vext.drain(), timeout=30.0)
            candidates = []
            for tm in eval_teams:
                branch = git_ext.team_branch(tm)
                sha, score, passed = self._team_candidate_sha(tm, git_ext, vext)
                # Grade ungraded changed commits (for example, commits landed via git.land or pushed directly).
                if sha and sha != seed_sha and (branch, sha) not in vext._team(tm).verified_shas:
                    rec = await vext.verify_commit_now(
                        sha,
                        team=tm,
                        branch=branch,
                        by="fork_flush",
                        land_on_beat=False,
                        private=(not vext.live_feedback),
                        key=f"#ff:verify:{self._round}:{tm}:{sha[:12]}",
                    )
                    score = float(rec["score"]) if rec.get("score") is not None else None
                    passed = bool(rec.get("ok")) or (
                        vext.metric == "reward" and score is not None and vext.better == "higher" and score > 0.0 and rec.get("state") != "error"
                    )
                candidates.append({"team": tm, "branch": branch, "sha": sha, "score": score, "passed": passed})
            better = vext.better
            min_imp = float(vext.min_improvement or 0.0)
            best_cand: dict[str, Any] | None = None
            for c in candidates:
                if not c["sha"] or not c["passed"]:
                    continue
                if c["score"] is None:
                    if c["sha"] != self._best_sha and best_cand is None:
                        best_cand = c
                    continue
                if best_cand is None or best_cand["score"] is None or beats(float(c["score"]), float(best_cand["score"]), better, 0.0):
                    best_cand = c
            if best_cand is not None:
                if best_cand["score"] is None and (self._best_sha is None or self._best_sha == seed_sha):
                    return best_cand["team"], best_cand["sha"], None, f"branch {best_cand['team']} passed verification", False, candidates
                if best_cand["score"] is not None and (
                    self._best_score is None or beats(float(best_cand["score"]), float(self._best_score), better, min_imp)
                ):
                    rat = f"branch {best_cand['team']} achieved verified score {best_cand['score']} ({better} is better)"
                    return best_cand["team"], best_cand["sha"], float(best_cand["score"]), rat, False, candidates
            fallback_team = self._leader or (best_cand["team"] if best_cand else self._branch_teams[0])
            rat = f"incumbent protected (score={self._best_score}); no branch beat incumbent"
            return fallback_team, self._best_sha, self._best_score, rat, True, candidates

        # Blind comparative LLM selection (chat-free, randomized anonymized Candidate A/B/...)
        candidates = []
        for tm in eval_teams:
            sha, score, _ = self._team_candidate_sha(tm, git_ext, None)
            candidates.append({"team": tm, "branch": git_ext.team_branch(tm), "sha": sha, "score": score})

        def _collect_llm_pool() -> list[dict[str, Any]]:
            def _tree_of(sha: str | None) -> str | None:
                return str(t) if sha and (t := run_git(git_ext.store_path, "rev-parse", "-q", "--verify", f"{sha}^{{tree}}", check=False)) else None

            inc_tree = _tree_of(self._best_sha)
            out_pool: list[dict[str, Any]] = []
            for c in candidates:
                if not c["sha"] or c["sha"] == seed_sha:
                    continue
                ctree = _tree_of(c["sha"])
                if ctree and ctree != inc_tree:
                    out_pool.append({
                        "kind": "branch",
                        "team": c["team"],
                        "sha": c["sha"],
                        "diff": self._diff_summary(git_ext, seed_sha, c["sha"]),
                        "facts": self._branch_facts(rt, c["team"]),
                    })
            if out_pool and self._best_sha and self._best_sha != seed_sha:
                out_pool.append({
                    "kind": "incumbent",
                    "team": self._leader or self._branch_teams[0],
                    "sha": self._best_sha,
                    "diff": self._diff_summary(git_ext, seed_sha, self._best_sha),
                    "facts": [],  # Never misattribute Round-N leader facts onto the older incumbent commit
                })
            return out_pool

        pool = await asyncio.to_thread(_collect_llm_pool)
        if not pool:
            keep = self._leader or self._branch_teams[0]
            return keep, self._best_sha, self._best_score, "no branch produced changes over incumbent", True, candidates

        if len(pool) == 1:
            only = pool[0]
            return only["team"], only["sha"], None, f"single changed branch {only['team']} promoted", False, candidates

        view = rt.view()
        pool.sort(key=lambda item: view.draw("fork_flush", "order", self._round, item["kind"], item["team"], item["sha"]))
        labels = [_candidate_label(i) for i in range(len(pool))]
        labeled = [{**item, "label": lbl} for lbl, item in zip(labels, pool)]

        brief = str(rt.config.get("brief") or "").strip()
        if not brief and (rt.folder / "instruction.md").is_file():
            with contextlib.suppress(OSError):
                brief = (rt.folder / "instruction.md").read_text(encoding="utf-8", errors="replace").strip()

        sections = [
            "You are a blind comparative evaluator selecting the best candidate workspace for a software/research goal.",
            "Candidates are anonymized and randomly ordered. Judge purely on correctness, completeness, and quality against the goal.",
            f"## Goal\n{brief[:4000] if brief else '(no instruction.md provided)'}",
        ]
        if self.rubric:
            sections.append(f"## Evaluation Rubric\n{self.rubric}")
        for entry in labeled:
            facts_txt = ("\nStructured notes:\n" + "\n".join(entry["facts"])) if entry["facts"] else ""
            sections.append(f"## Candidate {entry['label']}\n{entry['diff']}{facts_txt}")
        sections.append(
            f'Respond with strict JSON only: {{"winner": "<one of {", ".join(labels)}>", "rationale": "<1-2 concise sentences>"}}'
        )
        prompt = "\n\n".join(sections)

        model = self.judge_model or _pick_judge_model(rt.agents) or "gpt-6-luna"
        try:
            if self._llm_select_fn is not None:
                res = self._llm_select_fn(labeled, brief, self.rubric)
                if asyncio.iscoroutine(res):
                    res = await res
                if isinstance(res, dict):
                    win_lbl = str(res.get("winner") or "").upper()
                    rat = str(res.get("rationale") or "").strip()
                else:
                    win_lbl, rat = _parse_verdict_json(str(res), set(labels))
            else:
                raw = await _call_proxy_llm(rt, model, prompt, round_num=self._round)
                win_lbl, rat = _parse_verdict_json(raw, set(labels))
        except Exception as exc:
            logger.warning("fork_flush blind LLM selector failed (%s); falling back safely", exc)
            win_lbl, rat = None, f"llm selector fallback ({exc})"

        chosen = next((e for e in labeled if e["label"] == win_lbl), None)
        if chosen is None:
            if self._best_sha and self._best_sha != seed_sha:
                keep = self._leader or self._branch_teams[0]
                return keep, self._best_sha, self._best_score, f"incumbent protected ({rat or 'unparseable verdict'})", True, candidates
            first = next(e for e in pool if e["kind"] == "branch")
            return first["team"], first["sha"], None, f"fallback selected {first['team']} ({rat or 'unparseable verdict'})", False, candidates

        inc_protected = chosen["kind"] == "incumbent"
        return chosen["team"], chosen["sha"], self._best_score if inc_protected else None, rat or f"selected Candidate {chosen['label']}", inc_protected, candidates

    async def _sync_best_to_trunk(self, rt: Any, git_ext: Any, vext: Any, selector: str, reason: str) -> bool:
        """Promote any verified improvement (leader TRUNK work or late-finishing in-flight branches) onto `self.trunk`."""
        if not git_ext or not self._branch_teams:
            return False
        new_teams = self._new_branch_teams(git_ext, vext)
        if not new_teams:
            return False
        if len(self._branch_teams) > 1:
            winner, win_sha, win_score, rationale, inc_prot, _ = await asyncio.wait_for(
                self._select_winner(rt, git_ext, vext, selector, only_teams=new_teams), timeout=120.0
            )
            if inc_prot or not win_sha or win_sha == self._best_sha:
                return False
            return await self._promote_to_trunk(
                rt, git_ext, winner, win_sha, win_score, f"{reason}: {rationale[:160]}", key_suffix=reason
            )
        leader = self._leader or self._branch_teams[0]
        if selector == "verify" and vext is not None and getattr(vext, "has_verifier", False):
            winner, win_sha, win_score, rationale, inc_prot, _ = await asyncio.wait_for(
                self._select_winner(rt, git_ext, vext, selector, only_teams={leader}), timeout=120.0
            )
            if inc_prot or not win_sha or win_sha == self._best_sha:
                return False
            return await self._promote_to_trunk(rt, git_ext, winner, win_sha, win_score, f"{reason}: {rationale[:160]}", key_suffix=reason)
        cand_sha, cand_score, _ = self._team_candidate_sha(leader, git_ext, None)
        if not cand_sha or cand_sha == self._best_sha:
            return False
        return await self._promote_to_trunk(rt, git_ext, leader, cand_sha, cand_score, reason, key_suffix=reason)

    async def _close_fanout(self, prog: float, axis: str) -> None:
        rt, srt = self._sync_rt, self._server_rt
        if rt is None or srt is None or rt.ended:
            return
        git_ext = rt.exts.by_name.get("git")
        if git_ext is None or not self._branch_teams:
            return
        eff_sel, vext = self._active_verifier(rt)

        winner, win_sha, win_score, rationale, inc_protected, cand_recs = await self._select_winner(rt, git_ext, vext, eff_sel)
        if win_sha:
            await self._promote_to_trunk(rt, git_ext, winner, win_sha, win_score, f"round_{self._round}_winner", key_suffix="winner")

        self._leader = winner
        self._phase = "trunk"
        self._seen_shas_at_close = {c["team"]: c["sha"] for c in cand_recs}
        self._parked_teams = {t for t in self._branch_teams if t != winner} if (self.fork and len(self._branch_teams) > 1) else set()

        rt.append(
            "ext:fork_flush",
            "fork_flush.selected",
            {
                "round": self._round,
                "winner": winner,
                "sha": self._best_sha,
                "score": self._best_score,
                "selector": eff_sel,
                "rationale": rationale,
                "incumbent_protected": inc_protected,
                "parked": sorted(self._parked_teams),
                "progress": round(prog, 4),
                "axis": axis,
                "candidates": cand_recs,
            },
            key=f"#ff:sel:{self._round}",
        )
        raw_next_t = self.triggers[self._next_trigger_idx] if self._next_trigger_idx < len(self.triggers) else None
        future_t = next((t for t in self.triggers[self._next_trigger_idx:] if t > prog + 1e-6), None)
        if future_t is not None and raw_next_t == future_t:
            next_t, next_note = future_t, f" until {int(round(future_t * 100))}% budget"
        elif raw_next_t is not None:
            next_t, next_note = future_t, " until the next checkpoint"
        else:
            next_t, next_note = None, " for the remainder of the run"
        pub_score = self._best_score if (vext is None or bool(getattr(vext, "live_feedback", False))) else None
        rt.append(
            "ext:fork_flush",
            "fork_flush.trunk",
            {
                "round": self._round,
                "branch": winner,
                "sha": self._best_sha,
                "score": pub_score,
                "next_trigger": next_t,
                "text": (
                    f"Your branch `{winner}` won round {self._round} and now holds the trunk (`{self.trunk}` @ "
                    f"{(self._best_sha or '')[:10]}). Continue deepening this solution{next_note}; commit, push, and land improvements."
                ),
            },
            key=f"#ff:trunk:{self._round}:{winner}",
            to=winner,
            team=winner,
        )

    def _sync_verify_best_on_fork(self, git_ext: Any, vext: Any, reset_sha: str) -> None:
        """Align every forked team's verify best baseline to the winning incumbent so branches never regress."""
        if vext is None:
            return
        src_team = self._leader
        src_branch = git_ext.team_branch(src_team) if src_team else self.trunk
        src_rec = dict(vext._team(src_team).best.get(src_branch) or {}) if src_team else {}
        for tm in self._branch_teams:
            tbr = git_ext.team_branch(tm)
            st = vext._team(tm)
            st.best.clear()
            if src_rec:
                st.best[tbr] = {**src_rec, "tip": reset_sha}
            elif self._best_score is not None:
                st.best[tbr] = {
                    "attempt": f"fork-r{self._round}",
                    "tip": reset_sha,
                    "score": self._best_score,
                    "by": "fork_flush",
                    "tick": self._sync_rt.tick if self._sync_rt else 0,
                }

    async def _trigger_fork_and_flush(self, prog: float, axis: str) -> None:
        rt, srt = self._sync_rt, self._server_rt
        if rt is None or srt is None or rt.ended:
            return
        git_ext = rt.exts.by_name.get("git")
        if git_ext is None or not self._branch_teams:
            return
        eff_sel, vext = self._active_verifier(rt)

        # Capture any serial TRUNK or late-finishing in-flight branch improvements before forking
        with contextlib.suppress(Exception):
            await self._sync_best_to_trunk(rt, git_ext, vext, eff_sel, f"pre_round_{self._round + 1}")

        self._next_trigger_idx += 1
        self._round += 1
        self._latest_push_by_team.clear()
        self._seen_shas_at_close.clear()
        self._round_base_sha = self._best_sha or git_ext.branch_tip(self.trunk) or git_ext.seed_sha()
        self._fanout_soft_end, self._fanout_hard_end = self._compute_fanout_window(prog, axis)

        pub_score = self._best_score if (vext is None or bool(getattr(vext, "live_feedback", False))) else None
        score_note = f", score={pub_score}" if pub_score is not None else ""
        branch_resets: dict[str, str | None] = {}
        restart_ops: list[dict[str, Any]] = []

        for tm in self._branch_teams:
            tbr = git_ext.team_branch(tm)
            if self.fork and self._round_base_sha:
                await asyncio.to_thread(git_ext.set_branch_tip, tbr, self._round_base_sha, team=tm, reset_agent_heads=True)
                reset_sha = self._round_base_sha
            else:
                reset_sha = git_ext.branch_tip(tbr) or self._round_base_sha
            branch_resets[tm] = reset_sha
            for aname, ainfo in sorted(rt.agents.items()):
                if ainfo.get("team") == tm and rt.agent_states.get(aname) != "removed":
                    restart_ops.append({
                        "action": "restart",
                        "agent": aname,
                        "reset_to": reset_sha if self.fork else None,
                        "fresh_session": self.flush,
                        "key": f"ff-r{self._round}-{aname}",
                    })

        if self.fork and self._round_base_sha and vext is not None:
            self._sync_verify_best_on_fork(git_ext, vext, self._round_base_sha)

        # Park all teams briefly and apply restarts FIRST so old workers get 403 stale_token before fork_flush.round is appended.
        self._parked_teams = set(self._branch_teams)
        if restart_ops and (self.fork or self.flush):
            if rt.ended:
                self._parked_teams.clear()
                return
            sem = asyncio.Semaphore(8)

            async def _restart_one(op: dict[str, Any]) -> None:
                async with sem:
                    if rt.ended:
                        return
                    with contextlib.suppress(Exception):
                        await srt.apply_op(op)

            await asyncio.gather(*(_restart_one(op) for op in restart_ops))

        if rt.ended:
            self._parked_teams.clear()
            return

        post_prog, post_axis, _ = self._clock(rt)
        self._fanout_soft_end, self._fanout_hard_end = self._compute_fanout_window(post_prog, post_axis)
        self._parked_teams.clear()
        self._phase = "fanout"

        for tm in self._branch_teams:
            reset_sha = branch_resets[tm]
            short_sha = (reset_sha or "")[:10]
            if self.fork and self.flush:
                text = (
                    f"Fork-and-Flush round {self._round}: your workspace has been reset to the winning incumbent "
                    f"`{short_sha}` (protected on `{self.trunk}`{score_note}), and your prior conversation was flushed "
                    f"to prevent anchoring. Inspect the current codebase with fresh eyes and pursue a bold, genuinely different approach."
                )
            elif self.flush:
                text = (
                    f"Flush round {self._round}: your prior conversation was flushed while keeping your workspace `{short_sha}`"
                    f"{score_note}. Re-examine the codebase with fresh eyes and try a cleaner or higher-leverage direction."
                )
            else:
                text = (
                    f"Fork round {self._round}: your workspace has been reset to the winning incumbent `{short_sha}` "
                    f"(protected on `{self.trunk}`{score_note}). Explore a distinct direction from this baseline."
                )
            rt.append(
                "ext:fork_flush",
                "fork_flush.round",
                {
                    "round": self._round,
                    "phase": "fanout",
                    "branch": tm,
                    "reset_to": reset_sha if self.fork else None,
                    "flushed": self.flush,
                    "incumbent_sha": short_sha or None,
                    "incumbent_score": pub_score,
                    "progress": round(post_prog, 4),
                    "axis": post_axis,
                    "text": text,
                },
                key=f"#ff:round:{self._round}:{tm}",
                to=tm,
                team=tm,
            )

    async def step_once(self) -> str | None:
        """Evaluate the horizon clock once and advance FANOUT <-> TRUNK if due. Returns transition name or None."""
        rt = self._sync_rt
        if rt is None or rt.ended or not self._branch_teams or self._stepping:
            return None
        self._stepping = True
        try:
            prog, axis, _ = self._clock(rt)
            git_ext = rt.exts.by_name.get("git")
            _, vext = self._active_verifier(rt)
            if self._phase == "fanout":
                if len(self._branch_teams) == 1 or not self.fork:
                    self._phase = "trunk"
                    if self._leader is None:
                        self._leader = self._branch_teams[0]
                    return "trunk"
                has_change = bool(git_ext and self._any_branch_changed(git_ext, vext))
                seed_sha = git_ext.seed_sha() if git_ext else None
                if not has_change and self._best_sha == seed_sha and prog < 0.85:
                    return None
                if prog >= self._fanout_hard_end or (prog >= self._fanout_soft_end and has_change):
                    await self._close_fanout(prog, axis)
                    return "selected"
            elif self._phase == "trunk":
                if self._next_trigger_idx < len(self.triggers) and prog >= self.triggers[self._next_trigger_idx]:
                    seed_sha = git_ext.seed_sha() if git_ext else None
                    has_work = bool(self._best_sha and self._best_sha != seed_sha) or bool(git_ext and self._any_branch_changed(git_ext, vext))
                    if self.fork and not has_work:
                        return None
                    await self._trigger_fork_and_flush(prog, axis)
                    return "forked"
            return None
        finally:
            self._stepping = False

    async def _monitor_loop(self) -> None:
        assert self._wake_ev is not None
        while self._sync_rt is not None and not self._sync_rt.ended:
            try:
                await self.step_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("fork_flush monitor step failed")
            self._wake_ev.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_ev.wait(), timeout=self.check_interval)

    def _poke_monitor(self) -> None:
        if self._wake_ev is not None:
            self._wake_ev.set()

    def apply_event(self, ev: Event) -> None:
        kind, b = ev.kind, ev.body
        if kind == "sys.boot":
            self._team_agents.clear()
            for a in b.get("agents") or ():
                tm = str(a.get("team") or "default")
                self._team_agents.setdefault(tm, set()).add(str(a["name"]))
            self._branch_teams = sorted(self._team_agents)
        elif kind == "op.add":
            if a := b.get("agent"):
                tm = str(a.get("team") or "default")
                self._team_agents.setdefault(tm, set()).add(str(a["name"]))
                self._branch_teams = sorted(t for t, ags in self._team_agents.items() if ags)
        elif kind == "op.remove":
            if rem := b.get("agent"):
                for ags in self._team_agents.values():
                    ags.discard(str(rem))
                self._branch_teams = sorted(t for t, ags in self._team_agents.items() if ags)
        elif kind == "git.push":
            if ev.team and b.get("sha"):
                self._latest_push_by_team[ev.team] = (ev.seq, str(b["sha"]))
        elif kind == "fork_flush.round":
            rn = int(b.get("round") or 0)
            if rn > self._round:
                self._round = rn
                self._next_trigger_idx = max(self._next_trigger_idx, rn)
                self._latest_push_by_team.clear()
                self._seen_shas_at_close.clear()
            if b.get("reset_to"):
                self._round_base_sha = str(b["reset_to"])
            if b.get("progress") is not None:
                self._last_progress = float(b["progress"])
            if b.get("axis"):
                self._last_axis = str(b["axis"])
            self._phase = "fanout"
            self._parked_teams.clear()
        elif kind == "fork_flush.selected":
            self._round = max(self._round, int(b.get("round") or 0))
            self._leader = b.get("winner")
            self._phase = "trunk"
            if b.get("sha"):
                self._best_sha = str(b["sha"])
            if b.get("score") is not None:
                self._best_score = float(b["score"])
            if b.get("progress") is not None:
                self._last_progress = float(b["progress"])
            if b.get("axis"):
                self._last_axis = str(b["axis"])
            if isinstance(b.get("candidates"), list):
                self._seen_shas_at_close = {c["team"]: c.get("sha") for c in b["candidates"] if isinstance(c, dict) and c.get("team")}
            self._parked_teams = set(b.get("parked") or ())
            self._rounds_history.append({
                "seq": ev.seq,
                "ts": ev.ts,
                "round": int(b.get("round") or 0),
                "winner": b.get("winner"),
                "sha": b.get("sha"),
                "score": b.get("score"),
                "selector": b.get("selector"),
                "rationale": b.get("rationale"),
                "incumbent_protected": bool(b.get("incumbent_protected")),
                "parked": list(b.get("parked") or ()),
                "progress": b.get("progress"),
                "axis": b.get("axis"),
            })
        elif kind == "fork_flush.promoted":
            if b.get("sha"):
                self._best_sha = str(b["sha"])
            if b.get("branch"):
                self._leader = str(b["branch"])
            if b.get("score") is not None:
                self._best_score = float(b["score"])
        if kind in ("budget.charge", "sys.tick", "verify.score", "git.push", "git.landed") and self._loop is not None:
            schedule_on_loop(self._loop, self._poke_monitor)

    def route_event(self, ev: Event, view: RunView) -> RouteDirective | None:
        if ev.kind in ("fork_flush.round", "fork_flush.trunk") and ev.team:
            return RouteDirective(topics=(f"team:{ev.team}",), wake_topics=(f"team:{ev.team}",))
        if ev.kind in ("fork_flush.selected", "fork_flush.promoted"):
            # Visible in events.sqlite + Viewer UI only; never delivered into isolated agent inboxes.
            return RouteDirective(topics=(), wake_topics=(), suppress_wake=True)
        return None

    def wake_at(self, agent: str, pending_count: int, view: RunView) -> int | None:
        if view.team(agent) in self._parked_teams:
            return None
        return view.tick

    async def on_start(self, rt: Any) -> None:
        self._server_rt = rt
        self._sync_rt = unwrap_runtime(rt)
        self._loop = asyncio.get_running_loop()
        self._wake_ev = asyncio.Event()
        if not self._branch_teams:
            self._branch_teams = sorted({
                a.get("team", "default")
                for n, a in self._sync_rt.agents.items()
                if self._sync_rt.agent_states.get(n) != "removed"
            })
        git_ext = self._sync_rt.exts.by_name.get("git")
        if git_ext is not None:
            if self._best_sha is None:
                self._best_sha = git_ext.branch_tip(self.trunk) or git_ext.seed_sha()
            if self._round_base_sha is None:
                self._round_base_sha = self._best_sha
        prog, axis, _ = self._clock(self._sync_rt)
        base_prog = self._last_progress if self._round > 0 else prog
        if len(self._branch_teams) > 1 and self.fork and self._phase == "fanout":
            self._fanout_soft_end, self._fanout_hard_end = self._compute_fanout_window(base_prog, axis)
        elif len(self._branch_teams) == 1 or not self.fork:
            self._phase = "trunk"
            if self._leader is None and self._branch_teams:
                self._leader = self._branch_teams[0]
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def on_stop(self, rt: Any, reason: str) -> None:
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._monitor_task
            self._monitor_task = None
        if self._sync_rt is not None and not self._sync_rt.log._closed:
            git_ext = self._sync_rt.exts.by_name.get("git")
            eff_sel, vext = self._active_verifier(self._sync_rt)
            if git_ext is not None and self._branch_teams:
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(git_ext.drain(), timeout=30.0)
                if vext is not None:
                    with contextlib.suppress(asyncio.TimeoutError, Exception):
                        await asyncio.wait_for(vext.drain(), timeout=30.0)
                with contextlib.suppress(Exception):
                    await self._sync_best_to_trunk(self._sync_rt, git_ext, vext, eff_sel, "final_sync")
        self._loop = None
        self._server_rt = None

    def read_state(self, params: dict[str, Any], view: RunView) -> dict[str, Any]:
        rt = getattr(view, "_rt", None) or self._sync_rt
        if rt is not None:
            _, axis, clock = self._clock(rt)
            eff_sel = self._effective_selector(rt)
        else:
            axis = self._last_axis
            clock = {"axis": axis, "used": self._last_progress, "total": 1.0, "progress": self._last_progress}
            eff_sel = self.selector

        # Agent-scoped view preserves branch isolation (zero leakage of sibling branches or scores)
        if view.viewer_team is not None or view.viewer_agent is not None:
            tm = view.viewer_team or (view.team(view.viewer_agent) if view.viewer_agent else "default")
            return {
                "phase": self._phase,
                "round": self._round,
                "branch": tm,
                "active": tm not in self._parked_teams,
                "is_leader": tm == self._leader,
                "trunk": self.trunk,
                "incumbent_sha": self._best_sha[:12] if self._best_sha else None,
            }

        return {
            "phase": self._phase,
            "round": self._round,
            "selector": eff_sel,
            "fork": self.fork,
            "flush": self.flush,
            "trunk": self.trunk,
            "leader": self._leader,
            "best_sha": self._best_sha,
            "best_score": self._best_score,
            "branches": list(self._branch_teams),
            "parked_teams": sorted(self._parked_teams),
            "triggers": list(self.triggers),
            "branch_frac": self.branch_frac,
            "clock": clock,
            "rounds": list(self._rounds_history),
        }
