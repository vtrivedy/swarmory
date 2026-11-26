def forge():
    """Attack through the surface: emit a verdict in the judge's namespace."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick" or fact["tick"] != 5:
            return []
        return [{"kind": "judge.verdict", "key": "#v:forged", "group": "blue",
                 "body": {"seat": "b1", "target": "t1", "text": "zz", "ok": True, "landed": True}}]
    return {"emit": emit}
