"""Appdata with containers stopped, using the real Docker socket. Nothing in Soteria is patched to fake Docker."""

import json
import os
import shutil
import site
import stat
import subprocess
import time
from pathlib import Path

import pytest
from conftest import REPO, docker, wait_for

pytestmark = pytest.mark.live
SOCKET = "/var/run/docker.sock"
HEARTBEAT = (
    "import signal,sys,time,itertools; signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
    "for i in itertools.count():\n open('/data/heartbeat','w').write(str(i)); time.sleep(0.05)"
)
LOOP = "trap 'exit 0' TERM; while :; do sleep 0.1; done"


@pytest.fixture(scope="module")
def world(containers, tmp_path_factory):
    base = tmp_path_factory.mktemp("unraid")
    appdata, backups, elsewhere = base / "appdata", base / "backups", base / "elsewhere"
    for d in (appdata / "writer" / "data" / "empty", appdata / "writer-two", appdata / "soteria", appdata / "keepalive",
              appdata / "My App (v2)", backups, elsewhere):
        d.mkdir(parents=True)
    w = appdata / "writer"
    (w / "config file.ini").write_text("a = 1\n")
    (w / "data" / "blob.bin").write_bytes(os.urandom(200_000))
    os.link(w / "data" / "blob.bin", w / "data" / "hardlink.bin")
    os.symlink("data/blob.bin", w / "link")
    os.chmod(w / "config file.ini", 0o600)
    if os.geteuid() == 0:
        os.chown(w / "config file.ini", 1234, 4321)
    (appdata / "My App (v2)" / "x.txt").write_text("x")
    (appdata / "writer-two" / "y.txt").write_text("y")
    (appdata / "keepalive" / "z.txt").write_text("z")
    (appdata / "loose.cfg").write_text("loose")

    def app(kind, host, cmd):
        return containers(kind, "-v", f"{host}:/data", image="python:3.13-slim", cmd=cmd)

    names = {
        "writer": app("writer", w / "data", ("python", "-c", HEARTBEAT)),
        "two": app("two", appdata / "writer-two", ("sh", "-c", LOOP)),
        "never": app("never", appdata / "keepalive", ("sh", "-c", LOOP)),
        "unrelated": app("unrelated", elsewhere, ("sh", "-c", LOOP)),
    }
    deps = site.getsitepackages()[0]
    names["soteria"] = containers(
        "self",
        "-v", f"{SOCKET}:{SOCKET}",
        "-v", f"{REPO}:/repo:ro",
        "-v", f"{deps}:/deps:ro",
        "-v", f"{appdata}:/sources/appdata",
        "-v", f"{appdata / 'soteria'}:/config",
        "-v", f"{backups}:/backups",
        "-e", "PYTHONPATH=/repo:/deps", "-e", "PYTHONDONTWRITEBYTECODE=1",
        image="python:3.13-slim", cmd=("sleep", "3600"),
    )
    wait_for("the heartbeat", lambda: (w / "data" / "heartbeat").exists(), 30)
    return names, appdata, backups


def inside(names, scenario, check=True):
    r = subprocess.run(["docker", "exec", names["soteria"], "python", "/repo/tests/live/unraid_inside.py", scenario, json.dumps(names)],
                       capture_output=True, timeout=240)
    if not check:
        return r
    assert r.returncode == 0, r.stderr.decode()[-4000:]
    return json.loads(r.stdout.decode().splitlines()[-1])


def assert_all_back(out, names):
    assert all(s["Running"] for s in out["after"].values()), out["log"]
    assert not out["left"]
    for untouched in ("soteria", "never", "unrelated"):
        assert out["after"][untouched]["StartedAt"] == out["before"][untouched]["StartedAt"], f"{untouched} was restarted"


def assert_stopped_only_for_its_folder(out):
    during = out["during"]
    assert during["writer"]["writer"] is False, "the container was running while its folder was copied"
    assert during["writer"]["two"] is True
    for state in during.values():
        assert state["soteria"] and state["unrelated"] and state["never"]


@pytest.mark.parametrize("compression", ["gzip", "zstd"])
def test_stop_copy_start_and_documented_restore(world, compression, tmp_path):
    names, appdata, backups = world
    out = inside(names, compression)
    assert out["run"]["status"] == "ok", out["log"]
    assert out["self"] == [names["soteria"]]
    assert out["host_path"] == str(appdata)
    assert_stopped_only_for_its_folder(out)
    assert out["during"]["writer-two"] == {"writer": True, "two": False, "never": True, "unrelated": True, "soteria": True}
    assert_all_back(out, names)
    for stopped in ("writer", "two"):
        assert out["after"][stopped]["StartedAt"] != out["before"][stopped]["StartedAt"]

    made = backups / "unraid-appdata" / out["run"]["dir"]
    target = tmp_path / "appdata"
    target.mkdir()
    # The commands from Appdata.restore
    if compression == "gzip":
        subprocess.run(["tar", "-xzpf", str(made / "writer.tar.gz"), "-C", str(target)], check=True)
    else:
        if not shutil.which("zstd"):
            pytest.skip("zstd is not installed here")
        subprocess.run(["tar", "--zstd", "-xpf", str(made / "writer.tar.zst"), "-C", str(target)], check=True)
    assert_same_tree(appdata / "writer", target / "writer", ignore={"data/heartbeat"})
    assert (target / "writer" / "data" / "heartbeat").read_text().isdigit()
    assert (target / "writer/data/blob.bin").stat().st_ino == (target / "writer/data/hardlink.bin").stat().st_ino
    assert {p.name.split(".tar")[0] for p in made.glob("*.tar*")} == {
        "writer", "writer-two", "soteria", "keepalive", "My App _v2_", "_loose-files"}


def assert_same_tree(a: Path, b: Path, ignore=()):
    def tree(root):
        out = {}
        for p in [root, *sorted(root.rglob("*"))]:
            rel = str(p.relative_to(root))
            if rel in ignore:
                continue
            st = p.lstat()
            body = os.readlink(p) if stat.S_ISLNK(st.st_mode) else p.read_bytes() if stat.S_ISREG(st.st_mode) else None
            out[rel] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, body)
        return out

    assert tree(a) == tree(b)


@pytest.mark.parametrize("scenario,status", [("raises-oserror", "failed"), ("raises-bug", "failed"), ("cancel", "cancelled")])
def test_started_again_when_the_backup_does_not_finish(world, scenario, status):
    names, _, backups = world
    before = set((backups / "unraid-appdata").glob("*"))
    out = inside(names, scenario)
    assert out["run"]["status"] == status, out["run"]["message"]
    assert_stopped_only_for_its_folder(out)
    assert_all_back(out, names)
    assert out["after"]["writer"]["StartedAt"] != out["before"]["writer"]["StartedAt"]
    assert {p for p in (backups / "unraid-appdata").glob("*") if p.is_dir()} == {p for p in before if p.is_dir()}


def test_started_again_after_soteria_dies_mid_backup(world):
    names, _, _ = world
    assert inside(names, "crash", check=False).returncode == 17
    running = lambda: docker("inspect", "-f", "{{.State.Running}}", names["writer"])  # noqa: E731
    assert running() == "false"
    time.sleep(0.5)
    out = inside(names, "recover")
    assert out == {"left": [names["writer"]], "after": []}
    assert running() == "true"


def test_host_network_neighbours_are_still_stopped(containers, tmp_path):
    """Soteria and an app both on host networking share the host's hostname."""
    appdata, config, backups = tmp_path / "appdata", tmp_path / "config", tmp_path / "backups"
    for d in (appdata / "ha", config, backups):
        d.mkdir(parents=True)
    (appdata / "ha" / "a.txt").write_text("a")
    names = {"never": "x"}
    names["ha"] = containers("hostapp", "--network", "host", "-v", f"{appdata / 'ha'}:/data", image="python:3.13-slim", cmd=("sh", "-c", LOOP))
    names["soteria"] = containers(
        "hostself", "--network", "host", "-v", f"{SOCKET}:{SOCKET}", "-v", f"{REPO}:/repo:ro", "-v", f"{site.getsitepackages()[0]}:/deps:ro",
        "-v", f"{appdata}:/sources/appdata", "-v", f"{config}:/config", "-v", f"{backups}:/backups",
        "-e", "PYTHONPATH=/repo:/deps", "-e", "PYTHONDONTWRITEBYTECODE=1", image="python:3.13-slim", cmd=("sleep", "600"),
    )
    names["never"] = containers("hostnever", image="python:3.13-slim", cmd=("sh", "-c", LOOP))
    out = inside(names, "gzip")
    assert out["run"]["status"] == "ok", out["run"]["message"]
    assert out["self"] == [names["soteria"]], f"taken to be Soteria itself: {out['self']}"
    assert out["during"]["ha"]["ha"] is False, "copied while running"
