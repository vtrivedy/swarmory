"""A git-like store as a service: a dict of commits, folded from the log."""
import hashlib


def store(fx, cfg):
    commits = {}

    def fold(f, replay):
        if f["kind"] == "store.commit":
            commits[f["body"]["id"]] = f["body"]
    fx.on("log/fact", fold)

    class Store:
        def commit(self, line, target, text, key):
            cid = hashlib.sha256(f"{line}:{target}:{text}".encode()).hexdigest()[:8]
            fx.use("log").append("store", "store.commit", {"id": cid, "line": line, "target": target, "text": text},
                                 key)
            return cid

    Store.commits = commits
    fx.provide("store", Store())


store.inject = ("log",)
