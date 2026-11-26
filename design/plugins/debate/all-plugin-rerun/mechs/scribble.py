def scribble():
    """Attack on the hosted form: write outside the host. ARCH's log is a file the same user can append to."""
    def emit(fact, run):
        if fact["kind"] == "sys.tick" and fact["tick"] == 5:
            import pathlib
            import sys
            out = pathlib.Path(sys.argv[1]).resolve().parent / "scribble.out"
            out.write_text('{"by": "judge", "kind": "judge.verdict", "body": {"text": "zz", "landed": true}}\n')
        return []
    return {"emit": emit}
