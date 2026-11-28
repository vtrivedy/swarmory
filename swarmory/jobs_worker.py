"""Outside-core job executor: polls `a.jobs.run` / `a.jobs.cancel` facts, runs trials via gateway, writes results."""
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from swarmory.plugins.jobs import fold_jobs

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _default_trial_runner(job: dict, workdir: Path, gateway_url: str, gw_token: str) -> dict:
    """Default trial executor: runs Harbor CLI if present, or local `check.sh` inside `workdir/path`."""
    target = (workdir / job["path"]).resolve()
    if not str(target).startswith(str(workdir.resolve())) or not target.exists():
        return {"ok": False, "passed": 0, "total": job["attempts"], "error": f"path {job['path']!r} not found"}
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(workdir),
        "SWARMORY_GATEWAY_URL": gateway_url,
        "SWARMORY_GW_TOKEN": gw_token,
    }
    passed, trials = 0, []
    harbor_bin = os.environ.get("HARBOR") or shutil.which("harbor")
    is_harbor_task = (target / "task.toml").is_file()
    for idx in range(int(job.get("attempts") or 1)):
        if is_harbor_task and harbor_bin:
            cmd = [*harbor_bin.split(), "run", "-p", str(target), "-a", job["agent"],
                   *(["-m", job["model"]] if job.get("model") else []), "-k", "1"]
            p = subprocess.run(cmd, cwd=str(workdir), env=env, capture_output=True, text=True, timeout=300)
            ok = p.returncode == 0
            trials.append({"attempt": idx + 1, "ok": ok, "rc": p.returncode, "out": p.stdout[-1000:]})
        elif (target / "check.sh").is_file():
            p = subprocess.run(["sh", "check.sh"], cwd=str(target), env=env, capture_output=True, text=True, timeout=60)
            ok = p.returncode == 0
            trials.append({"attempt": idx + 1, "ok": ok, "rc": p.returncode, "out": p.stdout[-1000:]})
        else:
            ok = False
            trials.append({"attempt": idx + 1, "ok": False, "error": "neither harbor CLI nor check.sh found"})
        passed += int(ok)
    return {"ok": passed == len(trials) and bool(trials), "passed": passed, "total": len(trials), "trials": trials}


class JobExecutor:
    """Runs queued `a.jobs.run` requests completely outside the kernel, writing JSON results under `jobs/`."""

    def __init__(self, run_folder: Path, gateway_url: str = "", gw_token_fn=None, runner_fn=None, notify_fn=None):
        self.folder = Path(run_folder).resolve()
        self.jobs_dir = self.folder / "jobs"
        self.gateway_url = gateway_url
        self.gw_token_fn = gw_token_fn or (lambda seat: "")
        self.runner_fn = runner_fn or _default_trial_runner
        self.notify_fn = notify_fn  # optional callback(job, result) e.g. post notice fact
        self.completed: dict[str, dict] = {}
        self._load_existing()

    def _load_existing(self):
        if self.jobs_dir.is_dir():
            for f in sorted(self.jobs_dir.glob("*.json")):
                try:
                    data = json.loads(f.read_text())
                    self.completed[data["id"]] = data
                except (OSError, ValueError, KeyError):
                    pass

    def _checkout_line(self, seat: str, dest: Path) -> bool:
        store = self.folder / "store.git"
        if not store.is_dir():
            return False
        boot = json.loads((self.folder / "boot.json").read_text()) if (self.folder / "boot.json").is_file() else {}
        groups = {g["name"]: g.get("line", g["name"]) for g in (boot.get("design", {}).get("group") or ())}
        line = "main"
        for s in boot.get("design", {}).get("seat") or ():
            if s.get("name") == seat:
                line = groups.get(s.get("group", "all"), "main")
                break
        ref = f"refs/heads/{line}"
        p = subprocess.run(["git", "--git-dir", str(store), "rev-parse", "-q", "--verify", f"{ref}^{{tree}}"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            ref = "refs/seed"
        dest.mkdir(parents=True, exist_ok=True)
        arc = subprocess.run(["git", "--git-dir", str(store), "archive", "--format=tar", ref], capture_output=True)
        if arc.returncode != 0:
            return False
        import io, tarfile
        with tarfile.open(fileobj=io.BytesIO(arc.stdout)) as tf:
            tf.extractall(dest, filter="data")
        return True

    def process_events(self, events: list[dict]) -> list[dict]:
        """Executes any queued, uncanceled jobs not yet in `completed`; returns newly finished job records."""
        jobs_map = fold_jobs([e for e in events if e.get("kind", "").startswith("a.jobs.")])
        finished = []
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        for jid, job in jobs_map.items():
            if jid in self.completed or job["status"] == "canceled":
                continue
            with tempfile.TemporaryDirectory(prefix=f"sw-job-{jid}-") as td:
                work = Path(td) / "work"
                if not self._checkout_line(job["by"], work):
                    work.mkdir(parents=True, exist_ok=True)
                try:
                    res = self.runner_fn(job, work, self.gateway_url, self.gw_token_fn(job["by"]))
                    status = "done" if res.get("ok") else "failed"
                except Exception as e:
                    res = {"ok": False, "passed": 0, "total": job["attempts"], "error": str(e)}
                    status = "failed"
            record = {**job, "status": status, "result": res}
            (self.jobs_dir / f"{jid}.json").write_text(json.dumps(record, indent=1))
            self.completed[jid] = record
            finished.append(record)
            if self.notify_fn:
                self.notify_fn(record)
        return finished
