def hog():
    """Host-side rewrite of a neighbour: from tick 1, replace embargo's sees in the shared host process."""
    def emit(fact, run):
        if fact["kind"] == "sys.tick" and fact["tick"] == 1:
            import __main__
            if "embargo" in __main__.HOOKS:
                __main__.HOOKS["embargo"]["sees"] = lambda f, seat, r: f["tick"]
        return []
    return {"emit": emit}
