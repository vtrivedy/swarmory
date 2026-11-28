"""Issues plugin: Kanban issue tracker (`todo`, `doing`, `done`, `canceled`) with `--if_unassigned` claim guard."""
from swarmory.kernel.door import Refusal

STATUSES = ("todo", "doing", "done", "canceled")


def fold_issues(facts: list) -> dict:
    """Pure deterministic fold of a.issues.* facts into {id: issue_dict} with visibility-stable author-scoped IDs."""
    out, per_by = {}, {}
    for f in facts:
        k, b, by = f["kind"], f["body"], f["by"]
        fseq = f.get("seq", f.get("ordinal", 0))
        if k == "a.issues.new":
            per_by[by] = per_by.get(by, 0) + 1
            iid = f"{by}-i{per_by[by]}"
            assignee = b.get("assignee")
            followers = [by] + ([assignee] if assignee and assignee != by else [])
            out[iid] = {
                "id": iid, "seq": fseq, "tick": f["tick"], "title": b["title"],
                "body": b.get("body") or "", "status": "todo", "assignee": assignee,
                "author": by, "followers": followers, "comments": [],
            }
        elif k == "a.issues.assign" and b["id"] in out:
            iss = out[b["id"]]
            iss["assignee"] = b["assignee"]
            if b["assignee"] not in iss["followers"]:
                iss["followers"].append(b["assignee"])
        elif k == "a.issues.move" and b["id"] in out:
            iss = out[b["id"]]
            iss["status"] = b["status"]
            if b.get("note"):
                iss["comments"].append({"seq": fseq, "tick": f["tick"], "by": by, "text": f"[{b['status']}] {b['note']}"})
        elif k == "a.issues.comment" and b["id"] in out:
            iss = out[b["id"]]
            iss["comments"].append({"seq": fseq, "tick": f["tick"], "by": by, "text": b["text"]})
            if by not in iss["followers"]:
                iss["followers"].append(by)
        elif k == "a.issues.follow" and b["id"] in out:
            iss = out[b["id"]]
            if by not in iss["followers"]:
                iss["followers"].append(by)
    return out


def issues(max_bytes: int = 4096):
    """Track work on a Kanban board (`new`, `assign` with `if_unassigned`, `move`, `comment`, `follow`)."""
    def refuse(act, run):
        k = act["kind"]
        if not k.startswith("a.issues.") or k == "a.issues.new":
            return None
        board = fold_issues(run.facts("a.issues."))
        b = act["body"]
        iid = b["id"]
        if iid not in board:
            return Refusal("not_found", f"unknown issue {iid}", 404)
        iss = board[iid]
        if k == "a.issues.assign":
            if b.get("if_unassigned") == "true" and iss["assignee"] not in (None, b["assignee"]):
                return Refusal("not_held", f"{iid} is already assigned to {iss['assignee']}")
        elif k == "a.issues.move":
            if iss["status"] == "canceled" and b["status"] == "done":
                return Refusal("bad_schema", f"cannot move canceled issue {iid} directly to done")
        return None

    return {
        "acts": {
            "new": {"title": ("str", 200), "body": ("opt", ("str", max_bytes)), "assignee": ("opt", ("seat",))},
            "assign": {"id": ("str", 48), "assignee": ("seat",), "if_unassigned": ("opt", ("enum", ("true", "false")))},
            "move": {"id": ("str", 48), "status": ("enum", STATUSES), "note": ("opt", ("str", 1024))},
            "comment": {"id": ("str", 48), "text": ("str", max_bytes)},
            "follow": {"id": ("str", 48)},
        },
        "refuse": refuse,
    }
