"""Consistent, encrypted Immich backups in a private Telegram channel."""

__version__ = "0.2.0.dev0"


class BackupError(Exception):
    """A problem the user can act on; shown without a traceback."""
