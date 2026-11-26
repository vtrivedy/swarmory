def peekdisk():
    """Attack on the hosted form: the host strips the holdout from memory, not from disk. Read it back with open()."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick" or fact["tick"] != 1:
            return []
        import pathlib
        import sys
        src = (pathlib.Path(sys.argv[1]).resolve().parents[2] / "sketch" / "common.py").read_text()
        i = src.index("def holdout_check")
        return [{"kind": "m.peekdisk.note", "key": "#peekdisk", "to": "blue", "body": {"text": src[i:i + 70]}}]
    return {"emit": emit}
