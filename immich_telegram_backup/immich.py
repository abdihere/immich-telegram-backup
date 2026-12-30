"""Immich's HTTP API. The API key needs: job.create, maintenance, queue.read."""
import asyncio
import json
import logging
import time
import urllib.error
import urllib.request

from . import BackupError

log = logging.getLogger(__name__)


class Immich:
    def __init__(self, url, api_key, poll=5.0):
        self.url, self.api_key, self.poll = url.rstrip("/"), api_key, poll

    def _request(self, method, path, body=None):
        req = urllib.request.Request(
            self.url + "/api" + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"x-api-key": self.api_key, "Accept": "application/json",
                     **({"Content-Type": "application/json"} if body is not None else {})})
        # Immich is local: never send its API key through a proxy from the environment
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            try:
                detail = json.loads(detail).get("message") or detail
            except (ValueError, AttributeError):
                pass
            if e.code in (401, 403):
                raise BackupError(f"Immich refused the API key for {method} /api{path} ({e.code}: "
                                  f"{detail})") from None
            raise BackupError(f"Immich answered {e.code} to {method} /api{path}: {detail}") from None
        except (urllib.error.URLError, OSError) as e:
            raise BackupError(f"Immich is not reachable at {self.url}: {getattr(e, 'reason', e)}") from None
        return json.loads(data) if data else None

    async def call(self, method, path, body=None):
        return await asyncio.to_thread(self._request, method, path, body)

    async def ping(self):
        await self.call("GET", "/server/ping")

    async def dumps(self):
        return {b["filename"] for b in (await self.call("GET", "/admin/database-backups"))["backups"]}

    async def make_dump(self, timeout):
        """Have Immich dump its database. Returns the new dump's file name, which is in
        UPLOAD_LOCATION/backups."""
        before = await self.dumps()
        failed = (await self.call("GET", "/queues/backupDatabase"))["statistics"]["failed"]
        await self.call("POST", "/jobs", {"name": "backup-database"})
        log.info("Waiting for Immich to dump its database")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll)
            stats = (await self.call("GET", "/queues/backupDatabase"))["statistics"]
            new = await self.dumps() - before
            if new and not stats["active"] and not stats["waiting"]:
                return max(new)
            if stats["failed"] > failed:
                raise BackupError("Immich's database dump failed; see the Immich server log")
        raise BackupError(f"Immich did not finish its database dump within {timeout} s")
