"""Jobs plugin: declare `jobs.run` and `jobs.cancel` acts; executed outside the kernel by `jobs_worker.py`."""
from swarmory.kernel.door import Refusal, check_path


def fold_jobs(facts: list) -> dict:
    """Pure deterministic fold of a.jobs.* facts into {job_id: job_dict} with visibility-stable author-scoped IDs."""
    out, per_by = {}, {}
    for f in facts:
        k, b, by = f["kind"], f["body"], f["by"]
        fseq = f.get("seq", f.get("ordinal", 0))
        if k == "a.jobs.run":
            per_by[by] = per_by.get(by, 0) + 1
            jid = f"{by}-j{per_by[by]}"
            out[jid] = {
                "id": jid, "seq": fseq, "tick": f["tick"], "by": by,
                "path": b["path"], "agent": b["agent"], "model": b.get("model"),
                "attempts": b.get("attempts") or 1, "status": "queued",
            }
        elif k == "a.jobs.cancel" and b["job_id"] in out:
            out[b["job_id"]]["status"] = "canceled"
    return out


def jobs(max_attempts: int = 10):
    """Request and cancel outside-core Harbor/command evaluation jobs (`jobs.run`, `jobs.cancel`)."""
    def refuse(act, run):
        k = act["kind"]
        if not k.startswith("a.jobs."):
            return None
        b = act["body"]
        if k == "a.jobs.run":
            try:
                check_path(b["path"])
            except Refusal as r:
                return r
            if not b["agent"].strip():
                return Refusal("bad_schema", "agent must be non-empty")
            return None
        if k == "a.jobs.cancel":
            jm = fold_jobs(run.facts("a.jobs."))
            jid = b["job_id"]
            if jid not in jm:
                return Refusal("not_found", f"unknown job {jid}", 404)
            if jm[jid]["by"] != act["by"]:
                return Refusal("unauthorized_verb", f"only {jm[jid]['by']} may cancel {jid}", 403)
            if jm[jid]["status"] == "canceled":
                return Refusal("bad_schema", f"{jid} is already canceled")
        return None

    return {
        "acts": {
            "run": {
                "path": ("str", 256),
                "agent": ("str", 64),
                "model": ("opt", ("str", 128)),
                "attempts": ("opt", ("int", 1, max_attempts)),
            },
            "cancel": {"job_id": ("str", 64)},
        },
        "refuse": refuse,
    }
