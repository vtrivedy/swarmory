"""Review plugin: advisory peer review anchored strictly via top-level Fact.on (no body Ref())."""
from swarmory.kernel.door import Refusal


def review(max_bytes: int = 2048):
    """Request or give advisory review using `--on ORDINAL` (`swarmory review ask --on N`, `review approve --on N --verdict ok|concern --text ...`)."""
    def refuse(act, run):
        if act["kind"] not in ("a.review.ask", "a.review.approve"):
            return None
        target_seq = act.get("on")
        if target_seq is None:
            return Refusal("bad_schema", "review acts require top-level --on ORDINAL")
        if act["kind"] == "a.review.approve":
            target = next((f for f in run.facts("") if f["seq"] == target_seq), None)
            if target is not None and target["by"] == act["by"]:
                return Refusal("self_review", "cannot review your own fact")
        return None

    return {
        "acts": {
            "ask": {"note": ("opt", ("str", max_bytes))},
            "approve": {
                "verdict": ("enum", ("ok", "concern")),
                "text": ("str", max_bytes),
            },
        },
        "refuse": refuse,
    }
