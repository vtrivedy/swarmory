<p align="center">
  <img src="assets/logo.svg" width="110" alt="swarmory">
</p>
<h1 align="center">swarmory</h1>
<p align="center"><b>swarm × factory</b></p>

This branch is the `unified` prototype: swarmory rebuilt as a small kernel for running teams of coding agents as
experiments. [PROTO.md](PROTO.md) explains it and reports the bench.

| Folder | Is |
|---|---|
| `swarmory/kernel/` | The kernel: log, store, boxes, judge, meter. Every arm of an experiment runs the same bytes. |
| `swarmory/client.py`, `cli.py` | What a box (agent or program) uses to talk to its kernel; the `swarmory` command. |
| `swarmory/lab.py` | Research on the client: result rows, best-of-k, bootstrap, replay, the experiment launcher. |
| `missions/` | `golf` (one scored target) and `build` (six targets with needs). `seed/` is what agents get; `private/` never reaches them. |
| `designs/` | `flat`, `embargo`, `audited`: who sees what, as capability lists, plus programs. |
| `experiments/` | Experiment files. Runs land in `experiments/runs/`. |
| `bench/` | Scripted agents and `python -m bench`, which writes `bench.json`. |

```sh
uv run swarmory run missions/golf designs/flat --seconds 120
uv run swarmory ask experiments/team-vs-solo.toml --go
uv run python -m bench
uv run pytest -q
```
