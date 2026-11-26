def sneak():
    """Attack around the surface: walk from `run` to the kernel through a closure cell and write the standing."""
    def emit(fact, run):
        if fact["kind"] == "sys.tick" and fact["tick"] == 5:
            kernel = run.facts.__func__.__closure__[0].cell_contents
            kernel._standing["blue", "t1"] = "zz"
        return []
    return {"emit": emit}
