"""The web server: JSON API and the page itself."""

import hashlib
import os
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, dockerctl, notify, schedule, storage
from .engine import App
from .logs import LEVELS, NAMES
from .modules.base import Problem
from .net import explain, public_key
from .secrets import check_password, hash_password

WEB = Path(__file__).parent / "web"
COOKIE = "soteria"
SESSION_DAYS = 30
MIN_PASSWORD = 8
SYSTEM_FOLDERS = set("app bin boot dev etc home lib lib64 media opt proc root run sbin srv sys tmp usr var".split())


def create(app_: App) -> FastAPI:
    core, db, log = app_, app_.db, app_.log

    @asynccontextmanager
    async def lifespan(_):
        core.start()
        yield
        core.stop()

    api = FastAPI(title="Soteria", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @api.middleware("http")
    async def guard(request: Request, call_next):
        # A page on another site can submit a form here, but cannot add this header.
        if request.method not in ("GET", "HEAD") and request.headers.get("x-soteria") != "1":
            return JSONResponse({"detail": "Missing X-Soteria header"}, 403)
        r = await call_next(request)
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["X-Frame-Options"] = "SAMEORIGIN"
        r.headers["Referrer-Policy"] = "no-referrer"
        r.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'self'"
        )
        r.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
        return r

    @api.exception_handler(Problem)
    async def problem(_, e: Problem):
        return JSONResponse({"detail": str(e)}, 400)

    # ---- Signing in --------------------------------------------------------

    failures: dict[str, list[float]] = {}

    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def signed_in(request: Request) -> bool:
        token = request.cookies.get(COOKIE)
        return bool(token and db.one("SELECT 1 FROM sessions WHERE token = ? AND expires > ?", token_hash(token), time.time()))

    def need_login(request: Request) -> None:
        if not signed_in(request):
            raise HTTPException(401, "Sign in first")

    def begin(request: Request, response: Response) -> None:
        token = secrets.token_urlsafe(32)
        db.run("INSERT INTO sessions VALUES (?, ?)", token_hash(token), time.time() + SESSION_DAYS * 86400)
        response.set_cookie(
            COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict", secure=request.url.scheme == "https"
        )

    def new_password(password) -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise Problem(f"Use at least {MIN_PASSWORD} characters")
        return hash_password(password)

    @api.get("/api/health")
    def health():
        return {"status": "ok"}

    @api.get("/api/session")
    def session(request: Request):
        return {"setup": not db.get("password"), "signed_in": signed_in(request), "version": __version__,
                "accent": db.get("accent", 0), "effects": db.get("effects", True)}

    @api.post("/api/setup")
    def setup(request: Request, response: Response, password: str = Body(embed=True)):
        if db.get("password"):
            raise HTTPException(409, "A password is already set")
        db.set("password", new_password(password))
        begin(request, response)
        log.info("The Soteria password was set")
        return {"ok": True}

    @api.post("/api/login")
    def login(request: Request, response: Response, password: str = Body(embed=True)):
        who, now = request.client.host if request.client else "?", time.time()
        recent = [t for t in failures.get(who, []) if t > now - 300]
        if len(recent) >= 5:
            raise HTTPException(429, "Too many wrong passwords. Wait five minutes.")
        stored = db.get("password")
        if not stored or not check_password(password, stored):
            failures[who] = recent + [now]
            log.warning(f"Wrong Soteria password from {who}")
            raise HTTPException(401, "That password is not right")
        failures.pop(who, None)
        begin(request, response)
        log.debug(f"Signed in from {who}")
        return {"ok": True}

    @api.post("/api/logout")
    def logout(request: Request, response: Response):
        if token := request.cookies.get(COOKIE):
            db.run("DELETE FROM sessions WHERE token = ?", token_hash(token))
        response.delete_cookie(COOKIE)
        return {"ok": True}

    auth = [Depends(need_login)]

    # ---- Overview ----------------------------------------------------------

    def module(sid: str):
        if sid not in core.modules:
            raise HTTPException(404, "There is no such system")
        return core.modules[sid]

    def view_run(r: dict | None) -> dict | None:
        if r is None:
            return None
        return {k: r[k] for k in ("id", "system", "trigger", "status", "queued", "started", "finished", "size", "files", "message", "dir")}

    def view_system(sid: str) -> dict:
        m, s, now = core.modules[sid], core.system(sid), time.time()
        kept = core.backups(sid)
        last = db.one("SELECT * FROM runs WHERE system = ? AND status NOT IN ('queued','running','cancelled') AND trigger != 'found' "
                      "ORDER BY id DESC LIMIT 1", sid)
        active = db.one("SELECT * FROM runs WHERE system = ? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", sid)
        good = core.last_good(sid)
        missing = m.missing(core.config(sid))
        if not s["enabled"]:
            state = "off"
        elif active:
            state = active["status"]
        elif missing:
            state = "setup"
        elif last and last["status"] == "failed":
            state = "failed"
        elif core.overdue(s, now):
            state = "overdue"
        elif not kept:
            state = "waiting"
        else:
            state = "notice" if last and last["status"] == "notice" else "ok"
        return {
            "id": sid, "name": m.name, "icon": m.icon, "hotkey": m.hotkey, "about": m.about,
            "enabled": bool(s["enabled"]), "state": state, "missing": missing, "cron": s["cron"], "next_run": s["next_run"],
            "last_good": good["finished"] if good and kept else None, "last": view_run(last), "active": view_run(active),
            "step": core.step if active and active["id"] == core.current else "",
            "backups": len(kept), "size": sum(b["size"] for b in kept), "last_size": kept[0]["size"] if kept else 0,
        }

    def history(days: int = 14) -> dict:
        """The worst result of each day, per system, oldest first."""
        tz, now = schedule.timezone(), time.time()
        from datetime import datetime, timedelta

        today = datetime.fromtimestamp(now, tz).date()
        dates = [(today - timedelta(days=d)).isoformat() for d in range(days - 1, -1, -1)]
        rank = {"ok": 1, "unchanged": 1, "notice": 2, "cancelled": 2, "failed": 3}
        out = {sid: dict.fromkeys(dates) for sid in core.modules}
        for r in db.all("SELECT system, status, finished FROM runs WHERE finished > ?", now - (days + 1) * 86400):
            day = datetime.fromtimestamp(r["finished"], tz).date().isoformat()
            cell = out.get(r["system"])
            if cell is not None and day in cell and rank.get(r["status"], 0) > rank.get(cell[day], 0):
                cell[day] = r["status"]
        return {"dates": dates, "systems": {k: list(v.values()) for k, v in out.items()}}

    def disk() -> dict:
        root = core.root
        try:
            u = shutil.disk_usage(root)
            return {"path": str(root), "ok": core.free_space_problem() is None, "problem": core.free_space_problem(),
                    "total": u.total, "free": u.free, "mounted": storage.is_mounted(root)}
        except OSError as e:
            return {"path": str(root), "ok": False, "problem": f"The backup folder {root} is not available: {e.strerror}",
                    "total": 0, "free": 0, "mounted": False}

    @api.get("/api/overview", dependencies=auth)
    def overview():
        now = time.time()
        systems = [view_system(sid) for sid in core.modules]
        day = db.all("SELECT status, COUNT(*) AS n FROM runs WHERE finished > ? AND trigger != 'found' GROUP BY status", now - 86400)
        seen = db.get("seen_log", 0)
        return {
            "now": now, "tz": str(schedule.timezone()), "version": __version__,
            "systems": systems, "history": history(), "disk": disk(),
            "used": sum(s["size"] for s in systems), "backups": sum(s["backups"] for s in systems),
            "day": {r["status"]: r["n"] for r in day},
            "recent": [view_log(r) for r in db.all("SELECT * FROM logs WHERE level >= ? ORDER BY id DESC LIMIT 6", LEVELS["notice"])],
            "warnings": db.one("SELECT COUNT(*) AS n FROM logs WHERE level = ? AND id > ?", LEVELS["warning"], seen)["n"],
            "accent": db.get("accent", 0), "effects": db.get("effects", True),
        }

    # ---- Systems -----------------------------------------------------------

    @api.get("/api/systems/{sid}", dependencies=auth)
    def system(sid: str):
        m, s, cfg = module(sid), core.system(sid), core.config(sid)
        for f in m.fields:
            if f.type == "password":  # passwords go in, and never come out
                cfg[f.key] = bool(cfg[f.key])
            elif f.type == "key":
                cfg[f.key] = public_key(db, core.box)
        return view_system(sid) | {
            "fields": [f.as_dict() for f in m.fields], "config": cfg, "restore": m.restore,
            "keep_mode": s["keep_mode"], "keep_count": s["keep_count"], "keep_days": s["keep_days"],
            "skip_unchanged": bool(s["skip_unchanged"]), "folder": str(core.root / sid),
            "expired": len(core.expired(sid, time.time())),
            "runs": [view_run(r) for r in db.all("SELECT * FROM runs WHERE system = ? ORDER BY COALESCE(finished, queued) DESC, id DESC LIMIT 60", sid)],
        }

    @api.put("/api/systems/{sid}", dependencies=auth)
    def save_system(sid: str, body: dict = Body()):
        m = module(sid)
        cols = {}
        if "cron" in body:
            if not isinstance(body["cron"], str) or not schedule.valid(body["cron"]):
                raise Problem("That schedule is not a valid cron expression")
            cols["cron"] = " ".join(body["cron"].split())
        if "keep_mode" in body:
            if body["keep_mode"] not in ("count", "days"):
                raise Problem("Retention is by count or by days")
            cols["keep_mode"] = body["keep_mode"]
        for key, label in (("keep_count", "Backups to keep"), ("keep_days", "Days to keep")):
            if key in body:
                try:
                    cols[key] = int(body[key])
                except (TypeError, ValueError):
                    raise Problem(f"{label} must be a number") from None
                if not 1 <= cols[key] <= 3650:
                    raise Problem(f"{label} must be between 1 and 3650")
        if "skip_unchanged" in body:
            cols["skip_unchanged"] = int(bool(body["skip_unchanged"]))
        if isinstance(body.get("config"), dict):
            core.save_config(sid, body["config"])
        if "enabled" in body:
            if body["enabled"] and (missing := m.missing(core.config(sid))):
                raise Problem(f"Fill in first: {', '.join(missing)}")
            cols["enabled"] = int(bool(body["enabled"]))
        was = core.system(sid)
        if cols:
            db.update("systems", "id", sid, **cols)
        if "enabled" in cols and cols["enabled"] != was["enabled"]:
            log.notice(f"Backups turned {'on' if cols['enabled'] else 'off'}", sid)
            db.update("systems", "id", sid, overdue_alerted=0)
        if ("cron" in cols and cols["cron"] != was["cron"]) or "enabled" in cols:
            core.reschedule(sid)
        if set(body) - {"enabled"}:
            log.debug(f"Settings changed: {', '.join(sorted(body))}", sid)
        return system(sid)

    @api.post("/api/systems/{sid}/test", dependencies=auth)
    def test(sid: str):
        module(sid)
        ok, message = core.test(sid)
        return {"ok": ok, "message": message}

    @api.post("/api/systems/{sid}/run", dependencies=auth)
    def run(sid: str):
        if missing := module(sid).missing(core.config(sid)):
            raise Problem(f"Fill in first: {', '.join(missing)}")
        return {"run": core.enqueue(sid, "manual")}

    @api.post("/api/run-all", dependencies=auth)
    def run_all():
        ids = [s["id"] for s in db.all("SELECT id FROM systems WHERE enabled = 1") if s["id"] in core.modules]
        for sid in [m for m in core.modules if m in ids]:
            core.enqueue(sid, "manual")
        return {"queued": len(ids)}

    @api.get("/api/schedule", dependencies=auth)
    def preview(cron: str):
        if not schedule.valid(cron):
            return {"ok": False, "next": []}
        return {"ok": True, "next": schedule.upcoming(cron, time.time())}

    # ---- Backups -----------------------------------------------------------

    def backup(rid: int) -> dict:
        r = db.one("SELECT * FROM runs WHERE id = ? AND dir IS NOT NULL", rid)
        if not r or r["system"] not in core.modules:
            raise HTTPException(404, "That backup no longer exists")
        return r

    @api.post("/api/runs/{rid}/cancel", dependencies=auth)
    def cancel(rid: int):
        return {"ok": core.cancel(rid)}

    @api.get("/api/runs/{rid}", dependencies=auth)
    def details(rid: int):
        r = backup(rid)
        man = storage.read_manifest(Path(r["root"]) / r["system"] / r["dir"])
        if man is None:
            raise HTTPException(404, "The files of this backup are not in the backup folder")
        return {"run": view_run(r), "artifacts": man["artifacts"], "info": man.get("info", {}),
                "path": str(Path(r["root"]) / r["system"] / r["dir"])}

    @api.get("/api/runs/{rid}/files/{name}", dependencies=auth)
    def fetch(rid: int, name: str):
        r = backup(rid)
        folder = Path(r["root"]) / r["system"] / r["dir"]
        man = storage.read_manifest(folder)
        if man is None or name not in [a["name"] for a in man["artifacts"]] or not (folder / name).is_file():
            raise HTTPException(404, "That file is not in this backup")
        log.debug(f"Downloaded {name} from {r['dir']}", r["system"], rid)
        return FileResponse(folder / name, filename=f"{r['system']}_{r['dir']}_{name}", media_type="application/octet-stream")

    @api.post("/api/runs/{rid}/verify", dependencies=auth)
    def check(rid: int):
        r = backup(rid)
        _, problems = storage.verify(Path(r["root"]) / r["system"] / r["dir"])
        if problems:
            log.warning(f"The backup {r['dir']} is damaged: {'; '.join(problems)}", r["system"], rid)
            return {"ok": False, "message": "; ".join(problems)}
        log.info(f"Checked the backup {r['dir']}: every file is intact", r["system"], rid)
        return {"ok": True, "message": "Intact. All checksums match."}

    @api.delete("/api/runs/{rid}", dependencies=auth)
    def remove(rid: int):
        r = backup(rid)
        core.delete(r)
        log.notice(f"The backup {r['dir']} was deleted by hand", r["system"])
        return {"ok": True}

    # ---- Log ---------------------------------------------------------------

    def view_log(r: dict) -> dict:
        return {"id": r["id"], "ts": r["ts"], "level": NAMES[r["level"]], "system": r["system"], "run": r["run"], "message": r["message"]}

    def find_logs(level, system, q, before, after, run, only, limit):
        where, args = ["level = ?" if only else "level >= ?"], [LEVELS.get(level, 20)]
        for sql, v in (("system = ?", system), ("run = ?", run), ("id < ?", before), ("id > ?", after)):
            if v:
                where.append(sql if v != "soteria" else "system IS NULL")
                if v != "soteria":
                    args.append(v)
        if q:
            where.append("message LIKE ? ESCAPE '\\'")
            args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        return db.all(f"SELECT * FROM logs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?", *args, limit)

    @api.get("/api/logs", dependencies=auth)
    def logs(level: str = "info", system: str = "", q: str = "", before: int = 0, after: int = 0, run: int = 0, only: bool = False, limit: int = 200):
        return [view_log(r) for r in find_logs(level, system, q, before, after, run, only, min(max(limit, 1), 1000))]

    @api.get("/api/logs/download", dependencies=auth)
    def download_logs(level: str = "debug", system: str = "", q: str = "", run: int = 0, only: bool = False):
        rows = find_logs(level, system, q, 0, 0, run, only, 200_000)

        def lines():
            for r in reversed(rows):
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"]))
                yield f"{stamp}\t{NAMES[r['level']].upper()}\t{r['system'] or 'soteria'}\t{r['message']}\n"

        return StreamingResponse(lines(), media_type="text/plain", headers={"Content-Disposition": "attachment; filename=soteria-log.txt"})

    @api.post("/api/logs/seen", dependencies=auth)
    def seen():
        last = db.one("SELECT MAX(id) AS n FROM logs")
        db.set("seen_log", last["n"] or 0)
        return {"ok": True}

    # ---- Settings ----------------------------------------------------------

    @api.get("/api/settings", dependencies=auth)
    def settings():
        return {
            "backup_dir": str(core.root), "disk": disk(), "compression": db.get("compression", "gzip"), "verify": db.get("verify", True),
            "min_free_gb": db.get("min_free_gb", 1), "log_debug": db.get("log_debug", True), "log_days": db.get("log_days", 90),
            "log_debug_days": db.get("log_debug_days", 3), "accent": db.get("accent", 0), "effects": db.get("effects", True),
            "notify": {"kind": "off", "url": "", "level": "warning"} | db.get("notify", {}), "notify_token": bool(db.get("notify_token")),
            "ssh_key": public_key(db, core.box), "ssh_hosts": [h["host"] for h in db.all("SELECT host FROM ssh_hosts ORDER BY host")],
            "docker": dockerctl.available(), "tz": str(schedule.timezone()), "version": __version__,
        }

    @api.put("/api/settings", dependencies=auth)
    def save_settings(body: dict = Body()):
        if "backup_dir" in body:
            path = Path(str(body["backup_dir"]).strip())
            if not path.is_absolute() or ".." in path.parts or path == Path("/"):
                raise Problem("The backup folder must be a full path, such as /backups")
            if any(path.is_relative_to(p) for p in ("/sources", "/proc", "/sys", "/dev", "/app")):
                raise Problem(f"Backups cannot be stored in {path}")
            old = core.root
            if path != old:
                before = db.get("backup_dir")
                db.set("backup_dir", str(path))
                if problem := core.free_space_problem():
                    db.set("backup_dir", before)
                    raise Problem(problem)
                log.notice(f"The backup folder changed from {old} to {path}. Earlier backups were left where they are.")
                core.scan()
        checks = {
            "compression": lambda v: v in storage.SUFFIX, "verify": lambda v: isinstance(v, bool),
            "min_free_gb": lambda v: isinstance(v, int | float) and 0 <= v <= 100_000,
            "log_debug": lambda v: isinstance(v, bool), "effects": lambda v: isinstance(v, bool),
            "log_days": lambda v: isinstance(v, int) and 1 <= v <= 3650, "log_debug_days": lambda v: isinstance(v, int) and 1 <= v <= 365,
            "accent": lambda v: v in (0, 1, 2, 3),
        }
        for key, ok in checks.items():
            if key in body:
                if not ok(body[key]):
                    raise Problem(f"The value for {key.replace('_', ' ')} is not valid")
                db.set(key, body[key])
        log.debug_on = db.get("log_debug", True)
        if isinstance(n := body.get("notify"), dict):
            if n.get("kind") not in notify.KINDS or n.get("level") not in ("warning", "notice", "info"):
                raise Problem("The alert settings are not valid")
            if n["kind"] != "off" and not str(n.get("url", "")).startswith(("http://", "https://")):
                raise Problem("The alert address should start with http:// or https://")
            db.set("notify", {"kind": n["kind"], "url": str(n.get("url", "")).strip(), "level": n["level"]})
        if "notify_token" in body:
            token = str(body["notify_token"] or "")
            log.hide(token)
            db.set("notify_token", core.box.seal(token) if token else None)
        log.debug(f"Soteria settings changed: {', '.join(sorted(body))}")
        return settings()

    @api.post("/api/notify/test", dependencies=auth)
    def notify_test():
        cfg = db.get("notify", {})
        if cfg.get("kind", "off") == "off":
            raise Problem("Choose where to send alerts first")
        try:
            notify.send(cfg, core._notify_token(), "Soteria test", "Alerts are working.", "info")
        except Exception as e:
            message = log.redact(explain(e, "The alert address"))
            log.warning(f"The test alert failed: {message}")
            return {"ok": False, "message": message}
        log.info("Test alert sent")
        return {"ok": True, "message": "Sent. Check that it arrived."}

    @api.post("/api/password", dependencies=auth)
    def change_password(request: Request, response: Response, current: str = Body(), new: str = Body()):
        if not check_password(current, db.get("password")):
            raise Problem("The current password is not right")
        db.set("password", new_password(new))
        db.run("DELETE FROM sessions")
        begin(request, response)
        log.notice("The Soteria password was changed. Other devices were signed out.")
        return {"ok": True}

    @api.delete("/api/ssh-hosts/{host}", dependencies=auth)
    def forget_host(host: str):
        db.run("DELETE FROM ssh_hosts WHERE host = ?", host)
        log.notice(f"Forgot the SSH host key of {host}")
        return {"ok": True}

    @api.post("/api/scan", dependencies=auth)
    def scan():
        return {"added": core.scan()}

    @api.get("/api/browse", dependencies=auth)
    def browse(path: str = "/"):
        p = Path(os.path.normpath("/" + path))
        try:
            names = sorted(e.name for e in os.scandir(p) if e.is_dir(follow_symlinks=False) and not e.name.startswith("."))
        except OSError as e:
            raise Problem(f"{p} cannot be opened: {e.strerror}") from None
        if p == Path("/"):
            names = [n for n in names if n not in SYSTEM_FOLDERS]
        return {"path": str(p), "parent": str(p.parent), "folders": names[:500], "writable": os.access(p, os.W_OK), "mounted": storage.is_mounted(p)}

    api.mount("/", StaticFiles(directory=WEB, html=True))
    return api
