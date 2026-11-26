"""Variant P framework: a minimal Cordis-style context, meaning (a). Services by name with one provider each, inject,
events in three dispatch modes (emit, bail, waterfall), effects that return disposers, and a plugin tree built from
config rows. Every service read goes through the `internal/get` waterfall, as Cordis's proxy does."""
import hashlib
import inspect
import json


class Context:
    def __init__(self):
        self.services, self.listeners = {}, {}

    def provide(self, name, value, fiber):
        if name in self.services:
            raise RuntimeError(f'service "{name}" has been registered at {self.services[name][1].id}')
        self.services[name] = (value, fiber)
        fiber.disposers.append(lambda: self.services.pop(name, None))

    def get(self, name):
        return self.waterfall("internal/get", name, default=lambda name: self.services[name][0])

    def on(self, event, fn, fiber, prepend=False):
        entry, chain = (fn, fiber), self.listeners.setdefault(event, [])
        chain.insert(0, entry) if prepend else chain.append(entry)
        fiber.disposers.append(lambda: chain.remove(entry))

    def emit(self, event, *args):
        for fn, _ in list(self.listeners.get(event, [])):
            fn(*args)

    def bail(self, event, *args):
        for fn, _ in list(self.listeners.get(event, [])):
            out = fn(*args)
            if out not in (None, False):
                return out

    def waterfall(self, event, *args, default):
        chain = list(self.listeners.get(event, []))

        def step(i):
            if i == len(chain):
                return default(*args)
            called = []

            def next_():
                if called:
                    raise RuntimeError("next() called twice")
                called.append(1)
                return step(i + 1)
            return chain[i][0](*args, next_)
        return step(0)


class Fiber:
    """One applied row. A plugin sees only this handle; `use` checks inject, `get` does not (reflect.ts:17-19)."""

    def __init__(self, ctx, row, plugin):
        self.ctx, self.id, self.row, self.plugin, self.disposers = ctx, row["id"], row, plugin, []

    def provide(self, name, value):
        self.ctx.provide(name, value, self)

    def on(self, event, fn, prepend=False):
        self.ctx.on(event, fn, self, prepend)

    def effect(self, body):
        self.disposers.append(body())

    def use(self, name):
        if name not in getattr(self.plugin, "inject", ()):
            raise RuntimeError(f'cannot get property "{name}" without inject')
        return self.ctx.get(name)

    def get(self, name):
        return self.ctx.get(name)

    def emit(self, event, *args):
        return self.ctx.emit(event, *args)

    def bail(self, event, *args):
        return self.ctx.bail(event, *args)

    def waterfall(self, event, *args, default):
        return self.ctx.waterfall(event, *args, default=default)


def load(rows, registry):
    """Activate each row once every name it injects has a provider; among ready rows, row order decides."""
    ctx, fibers = Context(), []
    pending = [Fiber(None, r, registry[r["use"]]) for r in rows if not r.get("disabled")]
    while pending:
        ready = [f for f in pending if all(n in ctx.services for n in getattr(f.plugin, "inject", ()))]
        if not ready:
            raise RuntimeError(f"unmet inject: {[f.id for f in pending]}")
        f = ready[0]
        f.ctx = ctx
        f.plugin(f, f.row.get("config", {}))
        pending.remove(f)
        fibers.append(f)
    return ctx, fibers


def unload(fiber):
    for dispose in reversed(fiber.disposers):
        dispose()


def condition(rows, registry, ordered=False, sources=False):
    """A hash of the composed tree. dsh records none (dsh-trust.md:98); this is what one could compute."""
    body = list(rows) if ordered else sorted(rows, key=lambda r: r["id"])
    if sources:
        body = [{**r, "src": inspect.getsource(registry[r["use"]])} for r in body]
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
