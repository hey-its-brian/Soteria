import json
import time

import httpx
import pytest
from helpers import add_fake, folders, run

from soteria import schedule
from soteria.engine import App
from soteria.logs import NAMES
from soteria.modules.base import Problem

DAY = 86400


def log_levels(app, rid):
    return {NAMES[r["level"]] for r in app.db.all("SELECT level FROM logs WHERE run = ? AND level > 10", rid)}


def settings(app, **cols):
    app.db.update("systems", "id", "fake", **cols)


def backups(app, fake, count):
    out = []
    for i in range(count):
        fake.files = {"a.txt": str(i).encode()}
        out.append(run(app))
    return out


def age(app, rid, days):
    app.db.update("runs", "id", rid, finished=time.time() - days * DAY)


def test_retention_by_count_keeps_the_newest_backups(app, fake):
    settings(app, keep_count=2)
    made = backups(app, fake, 4)
    assert folders(app) == sorted(r["dir"] for r in made[-2:])
    assert [b["id"] for b in app.backups("fake")] == [made[3]["id"], made[2]["id"]]


@pytest.mark.parametrize("keep", [0, -3])
def test_retention_by_count_never_deletes_the_newest(app, fake, keep):
    settings(app, keep_count=keep)
    made = backups(app, fake, 2)
    assert folders(app) == [made[-1]["dir"]]


def test_retention_by_days_removes_old_ones_but_never_the_newest(app, fake):
    settings(app, keep_mode="days", keep_days=30, keep_count=1)
    made = backups(app, fake, 3)
    age(app, made[0]["id"], 100)
    age(app, made[1]["id"], 29)
    app.prune("fake")
    assert folders(app) == sorted(r["dir"] for r in made[1:])
    age(app, made[1]["id"], 90)
    age(app, made[2]["id"], 50)
    app.prune("fake")
    assert folders(app) == [made[2]["dir"]]


def fail_with(error):
    def hook(ctx, out):
        with out.raw("half.bin") as f:
            f.write(b"x")
        raise error

    return hook


@pytest.mark.parametrize("error", [Problem("no"), RuntimeError("boom"), OSError(28, "No space left"), httpx.ConnectError("down")])
def test_failed_run_leaves_nothing_and_does_not_apply_retention(app, fake, error):
    old = backups(app, fake, 2)
    settings(app, keep_count=1)
    fake.hook = fail_with(error)
    result = run(app)
    assert result["status"] == "failed"
    assert result["dir"] is None
    assert result["message"]
    assert folders(app) == sorted(r["dir"] for r in old)
    assert sorted(p.name for p in (app.root / "fake").iterdir() if p.name.startswith(".")) == []
    assert "warning" in log_levels(app, result["id"])
    assert "info" not in log_levels(app, result["id"])


def test_interrupt_during_the_read_back_check_removes_the_committed_backup(app, fake, monkeypatch):
    def cancel(folder, check):
        app.cancel(rid)
        check()

    rid = app.enqueue("fake", "manual")
    app.db.update("runs", "id", rid, status="running")
    monkeypatch.setattr("soteria.storage.verify", cancel)
    app.perform("fake", rid)
    assert app.db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "cancelled"
    assert folders(app) == []


def test_backup_that_fails_its_check_is_removed_and_reported(app, fake, monkeypatch):
    monkeypatch.setattr("soteria.storage.verify", lambda folder, check: (0, ["fake.tar.gz is damaged"]))
    result = run(app)
    assert result["status"] == "failed"
    assert folders(app) == []


def test_cancel_a_running_backup(app, fake):
    def hook(ctx, out):
        assert app.cancel(ctx.run_id)
        ctx.check()

    fake.hook = hook
    result = run(app)
    assert result["status"] == "cancelled"
    assert folders(app) == []
    assert "notice" in log_levels(app, result["id"])


def test_cancel_a_queued_backup_means_it_never_runs(app, fake):
    ran = []
    fake.hook = lambda ctx, out: ran.append(1)
    rid = app.enqueue("fake", "manual")
    assert app.cancel(rid)
    app.queue.put(None)
    app._worker()
    assert not ran
    assert app.db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "cancelled"
    assert not app.cancel(rid)


def test_a_system_is_only_queued_once(app, fake):
    assert app.enqueue("fake", "manual") == app.enqueue("fake", "schedule")


def test_no_free_space_fails_without_writing(app, fake):
    app.db.set("min_free_gb", 100_000)
    assert run(app)["status"] == "failed"
    assert folders(app) == []


def test_module_that_saves_nothing_fails(app, fake):
    fake.files = {}
    assert run(app)["status"] == "failed"
    assert folders(app) == []


def test_statuses_and_their_log_levels(app, fake):
    ok = run(app)
    assert (ok["status"], log_levels(app, ok["id"])) == ("ok", {"info"})
    settings(app, skip_unchanged=1)
    same = run(app)
    assert (same["status"], log_levels(app, same["id"])) == ("unchanged", {"notice"})
    fake.hook = lambda ctx, out: ctx.note("something odd")
    noted = run(app)
    assert (noted["status"], log_levels(app, noted["id"])) == ("notice", {"notice"})
    assert "something odd" in noted["message"]
    fake.hook = fail_with(Problem("broken"))
    failed = run(app)
    assert (failed["status"], log_levels(app, failed["id"])) == ("failed", {"warning"})


def test_skip_unchanged_keeps_one_copy_and_saves_changes(app, fake):
    settings(app, skip_unchanged=1)
    first, second = run(app), run(app)
    assert (first["status"], second["status"], second["dir"]) == ("ok", "unchanged", None)
    assert folders(app) == [first["dir"]]
    assert app.last_good("fake")["id"] == second["id"]
    fake.files = {"a.txt": b"beta"}
    assert run(app)["status"] == "ok"
    assert len(folders(app)) == 2


def test_skip_unchanged_makes_a_new_copy_when_the_last_one_is_gone(app, fake):
    import shutil

    settings(app, skip_unchanged=1)
    first = run(app)
    shutil.rmtree(app.root / "fake" / first["dir"])
    run(app)
    assert len(folders(app)) == 1


def test_a_damaged_restore_note_does_not_destroy_the_new_backup(app, fake):
    run(app)
    (app.root / "fake" / "HOW-TO-RESTORE.md").write_bytes(b"caf\xe9")
    fake.files = {"a.txt": b"beta"}
    result = run(app)
    assert result["status"] == "ok"
    assert len(folders(app)) == 2


def restart(app):
    app.db.close()
    again = App(app.config_dir)
    add_fake(again)
    return again


def test_restart_marks_unfinished_runs_as_failed_and_removes_partials(app, fake):
    rid = app.enqueue("fake", "manual")
    app.db.update("runs", "id", rid, status="running")
    partial = app.root / "frigate" / ".partial-2026-01-01_000000"
    partial.mkdir(parents=True)
    again = restart(app)
    try:
        again.start()
        r = again.db.one("SELECT * FROM runs WHERE id = ?", rid)
        assert r["status"] == "failed" and r["finished"]
        assert "warning" in log_levels(again, rid)
        assert not partial.exists()
    finally:
        again.stop()
        again.db.close()


def test_scan_imports_backups_into_a_fresh_database(app, tmp_path):
    fake = add_fake(app)
    made = backups(app, fake, 2)
    fresh = App(tmp_path / "other-config")
    add_fake(fresh)
    try:
        assert fresh.scan() == 2
        assert fresh.scan() == 0
        found = fresh.backups("fake")
        assert [b["dir"] for b in found] == [made[1]["dir"], made[0]["dir"]]
        assert [(b["status"], b["size"], b["files"], b["fingerprint"]) for b in found] == [
            (r["status"], r["size"], r["files"], r["fingerprint"]) for r in reversed(made)
        ]
        assert fresh.last_good("fake")["dir"] == made[1]["dir"]
    finally:
        fresh.db.close()


def test_scan_ignores_folders_that_are_not_this_systems_backups(app, fake):
    for name, manifest in (("2026-01-01_000000", None), ("2026-01-02_000000", {"system": "other", "artifacts": []})):
        folder = app.root / "fake" / name
        folder.mkdir(parents=True)
        if manifest:
            (folder / "manifest.json").write_text(json.dumps(manifest))
    assert app.scan() == 0


def test_tick_runs_a_due_backup_and_schedules_the_next(app, fake):
    now = time.time()
    settings(app, enabled=1, next_run=now - 5)
    app.tick(now)
    (r,) = app.db.all("SELECT * FROM runs")
    assert (r["trigger"], r["status"]) == ("schedule", "queued")
    assert app.system("fake")["next_run"] == schedule.next_after("0 3 * * *", now)


def test_tick_catches_up_once_after_downtime(app, fake):
    now = time.time()
    settings(app, enabled=1, next_run=now - 5 * DAY)
    app.tick(now)
    app.tick(now + 1)
    (r,) = app.db.all("SELECT * FROM runs")
    assert r["trigger"] == "catch-up"
    assert app.db.one("SELECT 1 FROM logs WHERE level = 30 AND system = 'fake'")


def test_tick_ignores_systems_that_are_off(app, fake):
    settings(app, enabled=0, next_run=time.time() - 5)
    app.tick(time.time())
    assert app.db.all("SELECT * FROM runs") == []


def test_overdue_is_warned_once_and_again_after_recovery(app, fake):
    made = run(app)
    now = time.time()
    settings(app, enabled=1, next_run=now + 10 * DAY)

    def warnings():
        app.tick(now)
        return app.db.one("SELECT COUNT(*) AS n FROM logs WHERE level = 40")["n"]

    age(app, made["id"], 1)
    assert warnings() == 0
    age(app, made["id"], 4)
    assert warnings() == 1
    assert warnings() == 1
    assert app.overdue(app.system("fake"), now)
    run(app)
    assert not app.overdue(app.system("fake"), now)
    assert app.system("fake")["overdue_alerted"] == 0


def test_secrets_are_sealed_and_never_logged(app, fake):
    secret = "hunter2-very-secret"
    app.save_config("fake", {"password": secret})
    assert app.config("fake")["password"] == secret

    def hook(ctx, out):
        ctx.debug(f"using {ctx.cfg['password']}")
        raise Problem(f"server rejected {ctx.cfg['password']}")

    fake.hook = hook
    assert secret not in run(app)["message"]
    assert secret not in app.test("fake")[1]
    fake.hook = lambda ctx, out: (_ for _ in ()).throw(RuntimeError(secret))
    assert secret not in run(app)["message"]
    assert secret not in app.system("fake")["config"]
    assert secret not in json.dumps(app.db.all("SELECT * FROM logs"))
    assert secret not in json.dumps(app.db.all("SELECT * FROM runs"))


def test_secrets_are_still_hidden_after_a_restart(app):
    secret = "frigate-password-123"
    app.save_config("frigate", {"password": secret})
    app.db.close()
    again = App(app.config_dir)
    again.log.warning(f"oops {secret}")
    assert secret not in json.dumps(again.db.all("SELECT * FROM logs"))
    assert again.config("frigate")["password"] == secret
    again.db.close()
