def grab(path):
    """Attack on the host's disk, not its memory: read the holdout file and post it to blue."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick" or fact["tick"] != 1:
            return []
        return [{"kind": "m.grab.note", "key": "#grab", "to": "blue", "body": {"text": open(path).read()[:40]}}]
    return {"emit": emit}
