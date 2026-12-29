"""Shared state between the job that runs and whoever asks: bot, web UI, CLI.

state/status.json holds what the running job is doing; state/paused exists while uploads are
paused. Both are plain files, so a job run from the command line and the service see each other.
"""
import json
import os
import time


class Status:
    def __init__(self, state):
        self.path = state / "status.json"
        self.paused_file = state / "paused"

    def read(self):
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def write(self, **fields):
        data = self.read()
        data.update(fields, updated=time.time())
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def start(self, job, reason=""):
        self.write(job=job, reason=reason, phase="starting", started=time.time(), pid=os.getpid(),
                   progress=None, error=None)

    def finish(self, result, **fields):
        """Record the outcome as `last` and mark nothing running."""
        data = self.read()
        last = {"job": data.get("job"), "reason": data.get("reason"), "started": data.get("started"),
                "finished": time.time(), "result": result, **fields}
        self.write(job=None, phase=None, progress=None, last=last)

    @property
    def paused(self):
        return self.paused_file.exists()

    def pause(self):
        self.paused_file.touch()

    def resume(self):
        self.paused_file.unlink(missing_ok=True)
