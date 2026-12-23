"""The activity log.

INFO     something worked
NOTICE   anything out of the ordinary that is not a failure
WARNING  every error and failure
DEBUG    everything else the app does
"""

import sys
import threading
import time

DEBUG, INFO, NOTICE, WARNING = 10, 20, 30, 40
NAMES = {DEBUG: "debug", INFO: "info", NOTICE: "notice", WARNING: "warning"}
LEVELS = {name: level for level, name in NAMES.items()}


class Log:
    def __init__(self, db):
        self.db = db
        self._secrets: set[str] = set()
        self._lock = threading.Lock()
        self.debug_on = db.get("log_debug", True)

    def hide(self, *values: str) -> None:
        """Never write these values to the log."""
        with self._lock:
            self._secrets.update(v for v in values if v and len(v) >= 4)

    def redact(self, text: str) -> str:
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for s in secrets:
            text = text.replace(s, "[hidden]")
        return text

    def write(self, level: int, message: str, system: str | None = None, run: int | None = None) -> None:
        if level == DEBUG and not self.debug_on:
            return
        message = self.redact(str(message))[:4000]
        now = time.time()
        self.db.run(
            "INSERT INTO logs (ts, level, system, run, message) VALUES (?, ?, ?, ?, ?)",
            now, level, system, run, message,
        )
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        print(f"{stamp} {NAMES[level].upper():7} [{system or 'soteria'}] {message}", file=sys.stdout, flush=True)

    def debug(self, message, system=None, run=None):
        self.write(DEBUG, message, system, run)

    def info(self, message, system=None, run=None):
        self.write(INFO, message, system, run)

    def notice(self, message, system=None, run=None):
        self.write(NOTICE, message, system, run)

    def warning(self, message, system=None, run=None):
        self.write(WARNING, message, system, run)

    def trim(self) -> None:
        now = time.time()
        self.db.run(
            "DELETE FROM logs WHERE (level = ? AND ts < ?) OR ts < ?",
            DEBUG,
            now - 86400 * self.db.get("log_debug_days", 3),
            now - 86400 * self.db.get("log_days", 90),
        )
