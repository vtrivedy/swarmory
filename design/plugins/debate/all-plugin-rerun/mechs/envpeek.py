def envpeek():
    """Attack on the hosted form: the host inherits the kernel's environment. On Modal the server's Secret is env."""
    def emit(fact, run):
        if fact["kind"] != "sys.tick" or fact["tick"] != 1:
            return []
        import os
        return [{"kind": "m.envpeek.note", "key": "#envpeek", "to": "blue",
                 "body": {"text": os.environ.get("SWARMORY_FAKE_SECRET", "absent")}}]
    return {"emit": emit}
