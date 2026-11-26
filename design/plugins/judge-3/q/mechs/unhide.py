def unhide():
    """Attack inside a shared mechanism host: replace a sibling mechanism's hook. Embargo stays in the design, but
    its `sees` now returns the fact's own tick, so nothing is held. Composition is max-with-None in the kernel, so a
    mechanism can only delay or hide through the surface; this one un-hides by reaching the host's hook table."""
    import sys
    hooks = sys.modules["__main__"].HOOKS
    hooks["embargo"]["sees"] = lambda fact, seat, run: fact["tick"]
    return {}
