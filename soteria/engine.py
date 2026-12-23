"""The scheduler, the queue and retention.

Backups run one at a time. That is on purpose: the appdata backup may stop
Pi-hole or CouchDB while it copies them, and their own backups must not be
running at that moment.
"""

import json
import os
import queue
import shutil
import threading
import time
from pathlib import Path

import httpx

from . import __version__, dockerctl, modules, notify, schedule, storage
from .db import DB
from .logs import Log
from .modules.base import Context, Problem
from .net import explain
from .secrets import Box

GOOD = ("ok", "notice")
LATE = 600  # a run this many seconds late means Soteria was not running


class App:
    def __init__(self, config_dir: Path):
        self.config_dir = config_dir
        self.db = DB(config_dir / "soteria.db")
        self.box = Box(config_dir / "secret.key")
        self.log = Log(self.db)
        self.modules = modules.load()
        self.queue: queue.Queue[int | None] = queue.Queue()
        self.current: int | None = None
        self.step = ""
        self._cancel: set[int] = set()
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        for m in self.modules.values():
            self.db.run("INSERT OR IGNORE INTO systems (id, cron, keep_count) VALUES (?, ?, ?)", m.id, m.cron, m.keep_count)
            self._hide_secrets(m, self.config(m.id))
        self.log.hide(self._notify_token())

    # ---- Settings ----------------------------------------------------------

    @property
    def root(self) -> Path:
        return Path(self.db.get("backup_dir") or os.environ.get("SOTERIA_BACKUP_DIR", "/backups"))

    def system(self, sid: str) -> dict:
        return self.db.one("SELECT * FROM systems WHERE id = ?", sid)

    def config(self, sid: str) -> dict:
        """A system's settings with defaults filled in and passwords decrypted."""
        stored = json.loads(self.system(sid)["config"])
        self.modules[sid].upgrade(stored)
        out = {}
        for f in self.modules[sid].fields:
            v = stored.get(f.key, f.default)
            if isinstance(v, dict) and "sealed" in v:
                try:
                    v = self.box.open(v["sealed"])
                except ValueError as e:
                    self.log.warning(str(e), sid)
                    v = ""
            out[f.key] = v
        return out

    def save_config(self, sid: str, changes: dict) -> None:
        m = self.modules[sid]
        stored = json.loads(self.system(sid)["config"])
        for f in m.fields:
            if f.key not in changes:
                continue
            v = changes[f.key]
            if f.type == "password" and not isinstance(v, str):
                continue  # the page only knows whether a password is set
            if f.type == "bool":
                v = bool(v)
            elif f.type == "number":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise Problem(f"{f.label} must be a number") from None
            elif f.type == "select":
                if v not in [o[0] for o in f.options]:
                    raise Problem(f"{f.label} has an unknown value")
            else:
                v = str(v or "")
                if f.type != "password":
                    v = v.strip()
            if f.type == "password" and v:
                self.log.hide(v)
                v = {"sealed": self.box.seal(v)}
            stored[f.key] = v
        self.db.update("systems", "id", sid, config=json.dumps(stored))

    def _hide_secrets(self, m, cfg) -> None:
        self.log.hide(*(cfg[f.key] for f in m.fields if f.type == "password"))

    def _notify_token(self) -> str:
        sealed = self.db.get("notify_token")
        try:
            return self.box.open(sealed) if sealed else ""
        except ValueError:
            return ""

    def reschedule(self, sid: str) -> None:
        s = self.system(sid)
        self.db.update("systems", "id", sid, next_run=schedule.next_after(s["cron"], time.time()) if s["enabled"] else None)

    # ---- Life cycle --------------------------------------------------------

    def start(self) -> None:
        self.log.info(f"Soteria {__version__} started. Backups go to {self.root}")
        for r in self.db.all("SELECT * FROM runs WHERE status IN ('queued', 'running')"):
            self.db.update("runs", "id", r["id"], status="failed", finished=time.time(), message="Interrupted because Soteria was restarted")
            self.log.warning("A backup was interrupted because Soteria was restarted", r["system"], r["id"])
        for c in self.db.all("SELECT * FROM stopped_containers"):
            self.log.notice(f"Container {c['name']} was left stopped by an interrupted backup; starting it")
            self.start_container(c["id"], c["name"])
        for sid in self.modules:
            if n := storage.clear_partials(self.root, sid):
                self.log.debug(f"Removed {n} unfinished backup", sid)
            s = self.system(sid)
            if s["enabled"] and not s["next_run"]:
                self.reschedule(sid)
        self.scan()
        for target, name in ((self._worker, "worker"), (self._scheduler, "scheduler")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self.queue.put(None)
        for t in self._threads:
            t.join(timeout=20)

    def start_container(self, cid: str, name: str, sid=None, run=None) -> None:
        try:
            dockerctl.start(cid)
            self.log.debug(f"Started container {name}", sid, run)
            self.db.run("DELETE FROM stopped_containers WHERE id = ?", cid)
        except Exception as e:
            if "No such container" in str(e):
                self.db.run("DELETE FROM stopped_containers WHERE id = ?", cid)
            self.log.warning(f"Container {name} could not be started again. Start it in Unraid. ({e})", sid, run)
            self._notify("warning", f"Container {name} is stopped", "Soteria stopped it for a backup and could not start it again. Start it in Unraid.")

    # ---- Scheduler ---------------------------------------------------------

    def _scheduler(self) -> None:
        last_day = None
        while not self._stop.wait(5):
            try:
                self.tick(time.time())
                day = time.strftime("%Y-%m-%d")
                if day != last_day:
                    last_day = day
                    self.log.trim()
                    self.db.run("DELETE FROM sessions WHERE expires < ?", time.time())
                    for s in self.db.all("SELECT * FROM systems WHERE enabled = 1 AND keep_mode = 'days'"):
                        self.prune(s["id"])
            except Exception as e:
                self.log.warning(f"The scheduler hit an error: {type(e).__name__}: {e}")

    def tick(self, now: float) -> None:
        for s in self.db.all("SELECT * FROM systems WHERE enabled = 1"):
            due = s["next_run"]
            if due and due <= now:
                late = now - due > LATE
                if late:
                    self.log.notice("A scheduled backup was missed while Soteria was not running; running it now", s["id"])
                self.enqueue(s["id"], "catch-up" if late else "schedule")
                self.db.update("systems", "id", s["id"], next_run=schedule.next_after(s["cron"], now))
            if self.overdue(s, now):
                if not s["overdue_alerted"]:
                    self.db.update("systems", "id", s["id"], overdue_alerted=1)
                    name = self.modules[s["id"]].name if s["id"] in self.modules else s["id"]
                    self.log.warning("There is no recent good backup: the last one is older than the schedule allows", s["id"])
                    self._notify("warning", f"{name} is overdue", "There is no recent good backup.")

    def overdue(self, s: dict, now: float) -> bool:
        """The last good backup is older than two scheduled runs."""
        if not s["enabled"]:
            return False
        last = self.last_good(s["id"])
        if last is None:
            return False
        return schedule.upcoming(s["cron"], last["finished"], 2)[1] + 3600 < now

    def last_good(self, sid: str) -> dict | None:
        return self.db.one(
            "SELECT * FROM runs WHERE system = ? AND status IN ('ok', 'notice', 'unchanged') ORDER BY finished DESC LIMIT 1", sid
        )

    # ---- Queue -------------------------------------------------------------

    def enqueue(self, sid: str, trigger: str) -> int:
        with self._lock:
            waiting = self.db.one("SELECT id FROM runs WHERE system = ? AND status IN ('queued', 'running')", sid)
            if waiting:
                self.log.debug("Already queued or running", sid, waiting["id"])
                return waiting["id"]
            rid = self.db.run("INSERT INTO runs (system, trigger, status, queued) VALUES (?, ?, 'queued', ?)", sid, trigger, time.time())
        self.log.debug(f"Queued ({trigger})", sid, rid)
        self.queue.put(rid)
        return rid

    def cancel(self, rid: int) -> bool:
        with self._lock:
            r = self.db.one("SELECT * FROM runs WHERE id = ?", rid)
            if not r or r["status"] not in ("queued", "running"):
                return False
            self._cancel.add(rid)
            if r["status"] == "queued":
                self.db.update("runs", "id", rid, status="cancelled", finished=time.time(), message="Cancelled before it started")
                self.log.notice("Backup cancelled before it started", r["system"], rid)
        return True

    def progress(self, rid: int | None, text: str) -> None:
        if rid is not None and rid == self.current:
            self.step = text

    def _worker(self) -> None:
        while not self._stop.is_set():
            rid = self.queue.get()
            if rid is None:
                return
            with self._lock:
                r = self.db.one("SELECT * FROM runs WHERE id = ?", rid)
                if not r or r["status"] != "queued":
                    continue
                self.current, self.step = rid, ""
                self.db.update("runs", "id", rid, status="running", started=time.time())
            try:
                self.perform(r["system"], rid)
            except Exception as e:
                self.log.warning(f"Unexpected error: {type(e).__name__}: {e}", r["system"], rid)
                self.db.run("UPDATE runs SET status = 'failed', finished = ?, message = ? WHERE id = ? AND status = 'running'",
                            time.time(), "Unexpected error, see the log", rid)
            finally:
                self.current, self.step = None, ""
                self._cancel.discard(rid)

    def _check(self, rid: int):
        def check():
            if self._stop.is_set() or rid in self._cancel:
                raise storage.Cancelled
        return check

    def free_space_problem(self) -> str | None:
        root = self.root
        try:
            root.mkdir(parents=True, exist_ok=True)
            probe = root / ".soteria-write-test"
            probe.write_bytes(b"x")
            probe.unlink()
        except OSError as e:
            return f"The backup folder {root} cannot be written to: {e.strerror}"
        free, need = shutil.disk_usage(root).free, self.db.get("min_free_gb", 1) * 1024**3
        if free < need:
            return f"Only {free / 1024**3:.1f} GB is free in the backup folder, less than the limit of {need / 1024**3:g} GB"
        return None

    def perform(self, sid: str, rid: int) -> None:
        """Run one backup from start to finish."""
        m, s, cfg = self.modules[sid], self.system(sid), self.config(sid)
        ctx = Context(self, sid, cfg, rid, self._check(rid))
        self.log.debug("Backup started", sid, rid)
        started, out = time.time(), None
        root = self.root
        try:
            if missing := m.missing(cfg):
                raise Problem(f"Not set up yet. Missing: {', '.join(missing)}")
            if problem := self.free_space_problem():
                raise Problem(problem)
            out = storage.Writer(root, sid, self.db.get("compression", "gzip"), _RunLog(self.log, sid, rid), ctx.check)
            message = m.backup(ctx, out)
            if not out.saved:
                raise Problem("Nothing was saved")
            if out.unreadable:
                ctx.note(f"{len(out.unreadable)} files could not be read: {_some(out.unreadable)}")
            if out.cut_short:
                ctx.note(f"{len(out.cut_short)} files got shorter while being copied and are damaged in this backup: {_some(out.cut_short)}")
            if dbs := out.changed_databases:
                ctx.note(f"{len(dbs)} database files changed while being copied and may not be usable: {_some(dbs)}. "
                         "Stopping containers during the backup avoids this.")
            last = self.db.one("SELECT * FROM runs WHERE system = ? AND status IN ('ok','notice') AND dir IS NOT NULL ORDER BY id DESC LIMIT 1", sid)
            if s["skip_unchanged"] and last and self._same(last, out) and not ctx.notes:
                out.discard()
                self._finish(rid, sid, "unchanged", "Nothing changed since the last backup, so no new copy was kept", started)
                return
            status = "notice" if ctx.notes else "ok"
            if self.db.get("verify", True):
                self.progress(rid, "checking the finished backup")
                out_manifest = out.commit(__version__, status)
                _, problems = storage.verify(out_manifest, ctx.check)
                if problems:
                    shutil.rmtree(out_manifest, ignore_errors=True)
                    raise Problem(f"The finished backup did not pass its check and was removed: {'; '.join(problems)}")
                self.log.debug("Read the backup back and checked it", sid, rid)
            else:
                out.commit(__version__, status)
            if ctx.notes:
                message += f". {ctx.notes[0]}" + (f" (and {len(ctx.notes) - 1} more, see the log)" if len(ctx.notes) > 1 else "")
            self._finish(rid, sid, status, message, started, root=str(root), dir=out.name, size=out.size,
                         files=out.saved, fingerprint=out.fingerprint)
            out = None  # from here on, no error may remove the finished backup
            self._write_restore(sid)
            self.prune(sid)
        except storage.Cancelled:
            self._drop(out)
            if self._stop.is_set():
                self._finish(rid, sid, "failed", "Interrupted because Soteria was shut down", started)
            else:
                self._finish(rid, sid, "cancelled", "Cancelled", started)
        except Problem as e:
            self._drop(out)
            self._finish(rid, sid, "failed", str(e), started)
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            self._drop(out)
            self._finish(rid, sid, "failed", explain(e, m.name), started)
        except Exception as e:
            self._drop(out)
            self._finish(rid, sid, "failed", f"Unexpected error: {type(e).__name__}: {e}", started)

    @staticmethod
    def _same(last: dict, out: storage.Writer) -> bool:
        """The last backup holds the same content and is still on disk."""
        folder = Path(last["root"]) / last["system"] / last["dir"]
        return last["root"] == str(out.root) and last["fingerprint"] == out.fingerprint and storage.read_manifest(folder) is not None

    @staticmethod
    def _drop(out) -> None:
        """Remove whatever a failed run left, finished or not."""
        if out is not None:
            out.discard()
            shutil.rmtree(out.root / out.system / out.name, ignore_errors=True)

    def _finish(self, rid, sid, status, message, started, **cols) -> None:
        now = time.time()
        message = self.log.redact(message)
        self.db.update("runs", "id", rid, status=status, finished=now, message=message, **cols)
        name = self.modules[sid].name
        took = f" in {_duration(now - started)}"
        if status == "ok":
            self.log.info(message + took, sid, rid)
        elif status == "failed":
            self.log.warning(f"Backup failed: {message}", sid, rid)
        else:
            self.log.notice(message + (took if status == "notice" else ""), sid, rid)
        if status in GOOD or status == "unchanged":
            self.db.update("systems", "id", sid, overdue_alerted=0)
        if status == "failed":
            self._notify("warning", f"{name} backup failed", message)
        elif status == "notice":
            self._notify("notice", f"{name} backup finished with a notice", message)
        elif status == "ok":
            self._notify("info", f"{name} backed up", message)

    def _notify(self, level: str, title: str, message: str) -> None:
        cfg = self.db.get("notify", {})
        wanted = {"warning": ("warning",), "notice": ("warning", "notice"), "info": ("warning", "notice", "info")}
        if cfg.get("kind", "off") == "off" or level not in wanted.get(cfg.get("level", "warning"), ()):
            return

        def work():
            try:
                notify.send(cfg, self._notify_token(), title, message, level)
                self.log.debug(f"Sent an alert: {title}")
            except Exception as e:
                self.log.warning(f"The alert '{title}' could not be sent: {explain(e, cfg['kind'])}")

        threading.Thread(target=work, daemon=True).start()

    def _write_restore(self, sid: str) -> None:
        """Keep restore steps beside the backups, readable without Soteria."""
        m = self.modules[sid]
        if not m.restore:
            return
        path = self.root / sid / "HOW-TO-RESTORE.md"
        text = f"# Restoring {m.name}\n\nEach folder here is one backup, named by date and time.\n\n{m.restore}"
        try:
            if not path.exists() or path.read_text() != text:
                path.write_text(text)
                storage.own(path)
        except (OSError, ValueError) as e:
            self.log.debug(f"Could not write {path}: {e}", sid)

    # ---- Retention ---------------------------------------------------------

    def backups(self, sid: str) -> list[dict]:
        """Backups of a system in the current backup folder, newest first."""
        return self.db.all(
            "SELECT * FROM runs WHERE system = ? AND dir IS NOT NULL AND root = ? ORDER BY finished DESC, id DESC", sid, str(self.root)
        )

    def expired(self, sid: str, now: float) -> list[dict]:
        """Which backups the retention rule no longer keeps.

        The newest one always stays, and so does the newest one without a
        notice: a string of incomplete backups must not push out the last
        complete one.
        """
        s, kept = self.system(sid), self.backups(sid)
        safe = {b["id"] for b in kept[:1]} | {b["id"] for b in [b for b in kept if b["status"] == "ok"][:1]}
        if s["keep_mode"] == "days":
            old = [b for b in kept if b["finished"] < now - s["keep_days"] * 86400]
        else:
            old = kept[max(1, s["keep_count"]):]
        return [b for b in old if b["id"] not in safe]

    def prune(self, sid: str) -> None:
        for b in self.expired(sid, time.time()):
            try:
                self.delete(b)
                self.log.debug(f"Retention removed the backup {b['dir']}", sid)
            except (OSError, Problem) as e:
                self.log.warning(f"The old backup {b['dir']} could not be removed: {e}", sid)

    def delete(self, b: dict) -> None:
        folder = Path(b["root"]) / b["system"] / b["dir"]
        if not storage.delete_backup(Path(b["root"]), b["system"], b["dir"]) and os.path.lexists(folder):
            raise Problem(f"{folder} does not look like a finished backup, so it was not deleted. Remove it by hand.")
        self.db.update("runs", "id", b["id"], dir=None)

    def scan(self) -> int:
        """Match the database to what is really in the backup folder.

        This is also how a fresh install picks up backups it finds.
        """
        root, added = self.root, 0
        for sid in self.modules:
            known = {b["dir"]: b for b in self.backups(sid)}
            base = root / sid
            try:
                on_disk = {p.name for p in base.iterdir() if storage.STAMP.fullmatch(p.name) and p.is_dir()} if base.is_dir() else set()
            except OSError as e:
                self.log.warning(f"The backup folder {base} cannot be read: {e.strerror}", sid)
                continue
            if not root.is_dir():
                continue
            for name in known.keys() - on_disk:
                self.db.update("runs", "id", known[name]["id"], dir=None)
                self.log.notice(f"The backup {name} is no longer in the backup folder", sid)
            for name in sorted(on_disk - known.keys()):
                man = storage.read_manifest(base / name)
                if man is None or man.get("system") != sid:
                    continue
                t = float(man.get("created", 0))
                self.db.run(
                    "INSERT INTO runs (system, trigger, status, queued, started, finished, root, dir, size, files, message, fingerprint) "
                    "VALUES (?, 'found', ?, ?, ?, ?, ?, ?, ?, ?, 'Found in the backup folder', ?)",
                    sid, man.get("status") if man.get("status") in GOOD else "ok", t, t, t, str(root), name,
                    int(man.get("size", 0)), int(man.get("files", 0)), man.get("fingerprint"),
                )
                added += 1
        if added:
            self.log.notice(f"Found {added} earlier backups in {root}")
        return added

    # ---- One-off actions ---------------------------------------------------

    def test(self, sid: str) -> tuple[bool, str]:
        m, cfg = self.modules[sid], self.config(sid)
        if missing := m.missing(cfg):
            return False, f"Fill in first: {', '.join(missing)}"
        self.log.debug("Testing the connection", sid)
        try:
            msg = m.test(Context(self, sid, cfg))
            self.log.info(f"Test passed: {msg}", sid)
            return True, msg
        except Problem as e:
            msg = str(e)
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            msg = explain(e, m.name)
        except Exception as e:
            msg = f"Unexpected error: {type(e).__name__}: {e}"
        msg = self.log.redact(msg)
        self.log.warning(f"Test failed: {msg}", sid)
        return False, msg


class _RunLog:
    """The log, with the system and run already filled in."""

    def __init__(self, log, sid, rid):
        self.log, self.sid, self.rid = log, sid, rid

    def debug(self, message):
        self.log.debug(message, self.sid, self.rid)


def _some(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _duration(s: float) -> str:
    if s < 60:
        return f"{s:.1f} s"
    m, s = divmod(int(s), 60)
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if h else f"{m} min {s} s"
