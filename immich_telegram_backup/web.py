"""Local dashboard. HTTP threads submit commands to the service's asyncio loop."""
import asyncio
import base64
import collections
import json
import logging
import secrets
import sqlite3
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import BackupError, heal, jobs, maintenance
from .backup import locked
from .restore import load_index, restore

log = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}


def history(config, cached):
    path = config.state / "index.db"
    if not path.exists():
        return [], None, False, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        meta = dict(db.execute("SELECT key,value FROM meta"))
        rows = [dict(row) for row in db.execute("""SELECT id,created,completed,status,flagged,warnings
            FROM snapshots ORDER BY id DESC""")]
        # Completed manifests stay fixed until a repair. Avoid re-counting years of
        # entries every time a browser asks for the current upload speed.
        totals = {}
        for row in rows:
            key = (row["id"], row["created"], row["completed"])
            numbers = cached.get(key) if row["status"] == "complete" else None
            if numbers is None:
                numbers = tuple(db.execute("SELECT count(*), coalesce(sum(size),0) FROM entries "
                                           "WHERE snapshot=?", (row["id"],)).fetchone())
            row["files"], row["bytes"] = numbers
            if row["status"] == "complete":
                totals[key] = numbers
        return rows, meta.get("verified"), meta.get("mode") == "encrypted", totals


class Events(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = collections.deque(maxlen=150)
        self.setFormatter(logging.Formatter())

    def emit(self, record):
        # Keep tracebacks in the container log.
        self.lines.append(self.formatter.formatTime(record, "%H:%M:%S") +
                          f"  {record.levelname}  {record.getMessage()[:1500]}")


class Dashboard:
    def __init__(self, service):
        self.service = service
        self.config = service.config
        self.events = Events()
        self.previews = {}
        self.totals = {}
        self.result = ""
        self.server = None

    def __enter__(self):
        c = self.config
        if not c.web_port:
            return self
        if c.web_host != "127.0.0.1" and not c.web_password.strip():
            raise BackupError("set WEB_PASSWORD before exposing the dashboard beyond 127.0.0.1")
        if not 1 <= c.web_port <= 65535:
            raise BackupError("WEB_PORT must be 0 to 65535")
        self.loop = asyncio.get_running_loop()
        try:
            self.server = ThreadingHTTPServer((c.web_host, c.web_port), Handler)
        except OSError as e:
            raise BackupError(f"cannot start the dashboard on {c.web_host}:{c.web_port} ({e})") from e
        self.server.dashboard = self
        logging.getLogger(__package__).addHandler(self.events)
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()
        log.info("Dashboard listening on http://%s:%d", c.web_host, c.web_port)
        return self

    def __exit__(self, *exc):
        if self.server:
            logging.getLogger(__package__).removeHandler(self.events)
            self.server.shutdown()
            self.server.server_close()

    async def state(self):
        s = self.service
        rows, verified, encrypted, self.totals = await asyncio.to_thread(history, self.config, self.totals)
        status = s.status.read()
        busy = bool(s.busy())
        last = status.get("last") or {}
        summary = last.get("error", "")
        if last.get("result") == "ok" and last.get("job") == "verify":
            summary = maintenance.describe_verify(last["results"])
        return dict(snapshots=rows, verified=verified, encrypted=encrypted, busy=busy,
                    localIndex=(self.config.state / "index.db").exists(),
                    job=status.get("job") if busy else None, paused=s.status.paused,
                    progress=status.get("progress") if busy else None, queued=s.queued and s.queued[0],
                    last=summary, finished=last.get("finished"), online=s.immich_was_up,
                    connected=s.tg is not None, logs=list(reversed(self.events.lines)),
                    result=self.result, healEnabled=self.config.web_allow_heal and self.config.library_writable,
                    healToken=self.previews.get("heal", (None,))[0])

    def remember(self, kind, plan):
        token = secrets.token_hex(16)
        self.previews[kind] = (token, plan)
        return token

    def consume(self, kind, data):
        saved = self.previews.get(kind)
        if not saved or saved[0] != data.get("token"):
            raise BackupError("preview this operation again")
        return self.previews.pop(kind)[1]

    def prune_preview(self):
        with locked(self.config.state), closing(self.service._index()) as db:
            return maintenance.preview(db, maintenance.keep_policy(self.config))

    async def command(self, data):
        s, c = self.service, self.config
        action = data.get("action")
        if not s.tg:
            raise BackupError("Telegram is still connecting")
        if action in ("pause", "resume"):
            return {"message": await getattr(s, "cmd_" + action)()}
        if s.busy():
            raise BackupError("another job is running")
        if action in ("backup", "upload"):
            if s.queued:
                raise BackupError("a job is already queued")
            if action == "backup":
                c.require("immich_api_key")
            s.queued = (action, "requested from the dashboard")
            s.wakeup.set()
            return {"message": f"{action.capitalize()} queued."}
        if action == "verify":
            s.start(action, "requested from the dashboard")
        elif action == "preview":
            plan = await asyncio.to_thread(self.prune_preview)
            token = None
            if not plan["flagged"] and (plan["files"] or plan["remove"]):
                token = self.remember("prune", plan)
            return {"message": maintenance.describe_preview(plan), "token": token}
        elif action == "prune":
            s.start("prune", "requested from the dashboard", self.consume("prune", data))
        elif action == "restore_latest":
            if (c.state / "index.db").exists():
                raise BackupError("choose a snapshot from the local history")
            self.start_recovery("restore", None)
        elif action in ("restore", "confirm"):
            snap = data.get("snapshot")
            if type(snap) is not int or snap < 1:
                raise BackupError("select a snapshot")
            if action == "confirm":
                return {"message": await s.cmd_confirm(str(snap))}
            with closing(s._index()) as db:
                if not db.execute("SELECT 1 FROM snapshots WHERE id=? AND status='complete'", (snap,)).fetchone():
                    raise BackupError("select a complete snapshot")
            self.start_recovery(action, snap)
        elif action in ("scan", "heal"):
            c.require("immich_api_key")
            if action == "heal" and not (c.web_allow_heal and c.library_writable):
                raise BackupError("web repairs are disabled")
            plan = self.consume("heal", data) if action == "heal" else None
            self.start_recovery(action, plan)
        else:
            raise BackupError("unknown action")
        return {"message": "Job started."}

    def start_recovery(self, action, value):
        s, c = self.service, self.config
        self.previews.pop("heal", None)
        self.result = ""

        async def work():
            if action == "restore":
                target = Path(tempfile.mkdtemp(prefix=f"restore-{value or 'latest'}-", dir=c.state))
                log.info("Restoring to the state directory under %s", target.name)
                problems = await restore(c, s.tg, target, snapshot=value)
                return (f"Restored to STATE_DIR/{target.name} with {len(problems)} problems.\n" +
                        "\n".join(problems), bool(problems))
            with tempfile.TemporaryDirectory(dir=c.state) as tmp:
                db, key = await load_index(c, s.tg, Path(tmp))
                with closing(db):
                    if action == "scan":
                        plan = await heal.preview(c, db, s.immich)
                        if plan.repairs and c.web_allow_heal and c.library_writable:
                            self.remember("heal", plan)
                        return heal.describe(plan), bool(plan.problems)
                    for item in value.repairs:
                        if not db.execute("SELECT 1 FROM contents WHERE id=? AND sha1=? AND complete",
                                          (item.content, item.sha1)).fetchone():
                            raise BackupError("backup content changed, scan again")
                    count = await heal.apply(c, db, key, s.tg, s.immich, value)
                    return (f"Repaired {count} of {len(value.repairs)} files.\n" +
                            "\n".join(value.problems), bool(value.problems))

        async def run():
            try:
                with locked(c.state):
                    s.status.start(action, "requested from the dashboard")
                    try:
                        self.result, problems = await work()
                    except Exception as e:
                        s.status.finish("failed", error=str(e))
                        raise
                    s.status.finish("warnings" if problems else "ok")
                    log.info("%s", self.result.splitlines()[0])
            except Exception as e:
                self.result = f"Recovery failed. {e}"
                log.error("%s", self.result)
        s.job = asyncio.create_task(run())


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass

    def respond(self, code, data, mime="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Immich Backup", charset="UTF-8"')
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        dash = self.server.dashboard
        password = dash.config.web_password
        if password:
            expected = b"Basic " + base64.b64encode(("admin:" + password).encode())
            if not secrets.compare_digest(self.headers.get("Authorization", "").encode(), expected):
                return self.respond(401, {})
        else:
            port = self.server.server_port
            hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
            if port == 80:
                hosts.update(("localhost", "127.0.0.1"))
            if self.headers.get("Host") not in hosts:
                return self.respond(403, {})
        if self.command == "GET" and self.path in FILES:
            name, mime = FILES[self.path]
            return self.respond(200, (STATIC / name).read_bytes(), mime)
        if self.headers.get("X-Backup") != "dashboard":
            return self.respond(403, {})
        if self.path != "/api":
            return self.respond(404, {})
        try:
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    return self.respond(400, {})
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    return self.respond(400, {})
                task = dash.command(data)
            else:
                task = dash.state()
            result = asyncio.run_coroutine_threadsafe(task, dash.loop).result(timeout=30)
        except (ValueError, BackupError) as e:
            return self.respond(400, {"message": str(e)})
        except Exception:
            log.exception("Dashboard request failed")
            return self.respond(500, {"message": "Request failed. Check the service log."})
        self.respond(200, result)

    do_POST = do_GET
