def maverick(seats):
    """A maverick seat's attempt is refused if it is derived from one of the last 2 records its line holds."""
    def derived(small, big):
        i = 0
        for c in big:
            if i < len(small) and small[i] == c:
                i += 1
        return i == len(small)

    def refuse(act, run):
        if act["kind"] != "a.submit" or act["by"] not in seats:
            return None
        line = run.group(act["by"])
        records = [f["body"]["text"] for f in run.facts("judge.verdict") if f["group"] == line and f["body"]["landed"]]
        if any(derived(act["body"]["text"], r) for r in records[-2:]):
            return ("maverick", "try something not derived from your line's last two records")
    return {"refuse": refuse}
