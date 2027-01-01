"""Settings, read from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import BackupError

MODES = ("encrypted", "plain")


@dataclass
class Config:
    passphrase: str = ""
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    chat_id: int = 0
    proxy: dict | None = None
    immich_url: str = "http://localhost:2283"
    immich_api_key: str = ""
    mode: str = ""  # empty: whatever the index says, encrypted for a new backup
    dirs: list = field(default_factory=lambda: ["library", "upload", "profile"])
    library: Path = Path("/library")
    library_writable: bool = False
    web_host: str = "127.0.0.1"
    web_port: int = 8283
    web_password: str = field(default="", repr=False)
    web_allow_heal: bool = False
    media_location: str = "/data"  # Immich's internal path for UPLOAD_LOCATION
    state: Path = Path("/state")
    dump_timeout: int = 1800
    owner_id: int = 0             # the Telegram user the bot obeys and messages
    notify_telegram: bool = True
    notify_immich: bool = True
    auto_resume: bool = True      # service: continue unfinished uploads by itself
    backup_after_days: int = 0    # service: back up when Immich comes up and the newest snapshot is older
    daily_at: tuple | None = None  # service: (hour, minute) to back up every day while Immich runs
    stale_warn_days: int = 14     # service: warn when the newest complete snapshot is older
    parallel_uploads: int = 1     # files uploaded at once, each over its own connection
    upload_limit: int = 0         # KiB/s for all uploads together; 0: no limit
    keep_last: int = 0            # retention; all 0: keep every snapshot
    keep_daily: int = 0
    keep_weekly: int = 0
    keep_monthly: int = 0
    keep_yearly: int = 0
    auto_prune: bool = False      # service: prune after each backup
    guard_percent: int = 10       # flag a snapshot missing more than this share of files; 0: off
    verify_every_days: int = 7    # service: verify this often; 0: never
    verify_sample_mb: int = 100   # how much verify downloads and checks

    def require(self, *names):
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            env = {"passphrase": "BACKUP_PASSPHRASE", "api_id": "TG_API_ID", "api_hash": "TG_API_HASH",
                   "bot_token": "TG_BOT_TOKEN", "chat_id": "TG_CHAT_ID",
                   "immich_api_key": "IMMICH_API_KEY"}
            raise BackupError("not set: " + ", ".join(env.get(n, n) for n in missing))

    def require_telegram(self):
        self.require("passphrase", "api_id", "api_hash", "bot_token", "chat_id")


def _int(env, name, default=0):
    value = env.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise BackupError(f"{name} must be a number, not {value!r}") from None


def _bool(env, name, default):
    value = env.get(name, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise BackupError(f"{name} must be true or false, not {value!r}")


def _time(env, name):
    value = env.get(name, "").strip()
    if not value:
        return None
    try:
        hour, minute = (int(x) for x in value.split(":"))
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
    except ValueError:
        pass
    raise BackupError(f"{name} must be a time like 03:30, not {value!r}")


def load(env=None):
    env = os.environ if env is None else env
    mode = env.get("BACKUP_MODE", "").strip().lower()
    if mode and mode not in MODES:
        raise BackupError(f"BACKUP_MODE must be one of {', '.join(MODES)}")
    dirs = [d.strip().strip("/") for d in env.get("BACKUP_DIRS", "").split(",") if d.strip()]
    if not 1 <= _int(env, "PARALLEL_UPLOADS", 1) <= 4:
        raise BackupError("PARALLEL_UPLOADS must be between 1 and 4")
    return Config(
        passphrase=env.get("BACKUP_PASSPHRASE", ""),
        api_id=_int(env, "TG_API_ID"),
        api_hash=env.get("TG_API_HASH", "").strip(),
        bot_token=env.get("TG_BOT_TOKEN", "").strip(),
        chat_id=_int(env, "TG_CHAT_ID"),
        proxy=parse_proxy(env.get("TG_PROXY", "").strip()),
        immich_url=(env.get("IMMICH_URL", "").strip() or "http://localhost:2283").rstrip("/"),
        immich_api_key=env.get("IMMICH_API_KEY", "").strip(),
        mode=mode,
        dirs=dirs or ["library", "upload", "profile"],
        library=Path(env.get("LIBRARY", "/library")),
        library_writable=_bool(env, "LIBRARY_WRITABLE", False),
        web_host=env.get("WEB_HOST", "").strip() or "127.0.0.1",
        web_port=_int(env, "WEB_PORT", 8283),
        web_password=env.get("WEB_PASSWORD", ""),
        web_allow_heal=_bool(env, "WEB_ALLOW_HEAL", False),
        media_location=(env.get("IMMICH_MEDIA_LOCATION", "").strip() or "/data").rstrip("/"),
        state=Path(env.get("STATE", "/state")),
        dump_timeout=_int(env, "DUMP_TIMEOUT", 1800),
        owner_id=_int(env, "TG_OWNER_ID"),
        notify_telegram=_bool(env, "NOTIFY_TELEGRAM", True),
        notify_immich=_bool(env, "NOTIFY_IMMICH", True),
        auto_resume=_bool(env, "AUTO_RESUME", True),
        backup_after_days=_int(env, "AUTO_BACKUP_AFTER_DAYS"),
        daily_at=_time(env, "AUTO_BACKUP_DAILY"),
        stale_warn_days=_int(env, "STALE_WARN_DAYS", 14),
        parallel_uploads=_int(env, "PARALLEL_UPLOADS", 1),
        upload_limit=_int(env, "UPLOAD_LIMIT", 0),
        keep_last=_int(env, "KEEP_LAST"),
        keep_daily=_int(env, "KEEP_DAILY"),
        keep_weekly=_int(env, "KEEP_WEEKLY"),
        keep_monthly=_int(env, "KEEP_MONTHLY"),
        keep_yearly=_int(env, "KEEP_YEARLY"),
        auto_prune=_bool(env, "AUTO_PRUNE", False),
        guard_percent=_int(env, "GUARD_PERCENT", 10),
        verify_every_days=_int(env, "VERIFY_EVERY_DAYS", 7),
        verify_sample_mb=_int(env, "VERIFY_SAMPLE_MB", 100),
    )


def parse_proxy(url):
    """TG_PROXY such as socks5h://user:pass@127.0.0.1:10808 -> Telethon's proxy dict."""
    if not url:
        return None
    u = urlsplit(url)
    kinds = {"socks5": "socks5", "socks5h": "socks5", "socks4": "socks4", "socks4a": "socks4",
             "http": "http"}
    try:
        port = u.port
    except ValueError:
        port = None
    if u.scheme not in kinds or not u.hostname or not port:
        raise BackupError(f"TG_PROXY must look like socks5h://127.0.0.1:1080, not {url!r}")
    proxy = {"proxy_type": kinds[u.scheme], "addr": u.hostname, "port": port, "rdns": True}
    if u.username:
        proxy["username"] = unquote(u.username)
        proxy["password"] = unquote(u.password or "")
    return proxy
