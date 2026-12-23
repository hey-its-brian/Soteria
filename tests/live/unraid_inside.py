"""Runs INSIDE the Soteria test container (see test_unraid_appdata.py). Usage: unraid_inside.py <scenario> <container names as JSON>."""

import json
import os
import sys
import time
from pathlib import Path

from soteria import dockerctl, storage
from soteria.engine import App

scenario, names = sys.argv[1], json.loads(sys.argv[2])


def states():
    with dockerctl._client() as c:
        return {k: c.get(f"/containers/{v}/json").json()["State"] for k, v in names.items()}


app = App(Path("/config"))
app.db.set("backup_dir", "/backups")
app.db.set("compression", "zstd" if scenario == "zstd" else "gzip")
app.save_config("unraid-appdata", {"path": "/sources/appdata", "stop": True, "never_stop": names["never"].upper(), "only": "", "skip": ""})

during = {}  # folder -> which containers were running while it was copied
real_add_tree = storage.Archive.add_tree


def add_tree(self, root, prefix="", **kw):
    folder = prefix.rstrip("/")
    during[folder] = {k: s["Running"] for k, s in states().items()}
    if folder == "writer":
        if scenario == "raises-oserror":
            raise OSError(5, "simulated read failure")
        if scenario == "raises-bug":
            raise ZeroDivisionError("simulated bug")
        if scenario == "cancel":
            app._cancel.add(rid)
        if scenario == "crash":
            os._exit(17)
    return real_add_tree(self, root, prefix=prefix, **kw)


if scenario == "recover":
    left = app.db.all("SELECT name FROM stopped_containers")
    app.start()
    time.sleep(2)
    app.stop()
    print(json.dumps({"left": [r["name"] for r in left], "after": app.db.all("SELECT * FROM stopped_containers")}))
    sys.exit()

storage.Archive.add_tree = add_tree
containers = dockerctl.running()
rid = app.db.run("INSERT INTO runs (system, trigger, status, queued) VALUES ('unraid-appdata', 'test', 'queued', ?)", time.time())
before = states()
app.perform("unraid-appdata", rid)
after = states()
run = app.db.one("SELECT * FROM runs WHERE id = ?", rid)
print(json.dumps({
    "run": run,
    "during": during,
    "before": before,
    "after": after,
    "self": [c["name"] for c in containers if c["self"]],
    "host_path": dockerctl.host_path(containers, "/sources/appdata"),
    "left": app.db.all("SELECT * FROM stopped_containers"),
    "log": [r["message"] for r in app.db.all("SELECT message FROM logs WHERE run = ? ORDER BY id", rid)],
}))
