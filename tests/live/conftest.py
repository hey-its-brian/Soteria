"""Helpers for the tests against real services. Every container is named soteria-test-*."""

import io
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

import pytest

from soteria import storage
from soteria.engine import App

REPO = Path(__file__).resolve().parents[2]
PREFIX = "soteria-test-"


def docker(*args, check=True, timeout=300, input=None) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=input)
    if check and r.returncode:
        raise AssertionError(f"docker {' '.join(args[:4])}... failed: {r.stderr.decode(errors='replace')[-2000:]}")
    return r.stdout.decode(errors="replace").strip()


def wait_for(what, probe, timeout=90, pause=1.0):
    end, last = time.monotonic() + timeout, None
    while time.monotonic() < end:
        try:
            if value := probe():
                return value
        except Exception as e:  # not up yet
            last = e
        time.sleep(pause)
    raise AssertionError(f"Timed out waiting for {what}: {last}")


@pytest.fixture(scope="module")
def containers():
    """Start containers; remove exactly those afterwards."""
    made = []

    def run(kind, *args, image, cmd=()):
        name = f"{PREFIX}{kind}-{uuid.uuid4().hex[:6]}"
        made.append(name)
        docker("run", "-d", "--name", name, *args, image, *cmd)
        return name

    yield run
    for name in made:
        docker("rm", "-f", "-v", name, check=False)


def port_of(name: str, inside: int) -> int:
    return int(docker("port", name, f"{inside}/tcp").splitlines()[0].rsplit(":", 1)[1])


class Harness:
    def __init__(self, base: Path):
        self.app = App(base / "config")
        self.backups = base / "backups"
        self.app.db.set("backup_dir", str(self.backups))

    def run(self, sid: str, **config) -> dict:
        if config:
            self.app.save_config(sid, config)
        rid = self.app.db.run("INSERT INTO runs (system, trigger, status, queued) VALUES (?, 'test', 'queued', ?)", sid, time.time())
        self.app.perform(sid, rid)
        return self.app.db.one("SELECT * FROM runs WHERE id = ?", rid)

    def good(self, sid: str, **config) -> dict:
        r = self.run(sid, **config)
        assert r["status"] in ("ok", "notice"), f"{r['status']}: {r['message']}\n{self.log()}"
        return r

    def folder(self, run: dict) -> Path:
        return self.backups / run["system"] / run["dir"]

    def log(self) -> str:
        return "\n".join(f"{r['level']} {r['message']}" for r in self.app.db.all("SELECT * FROM logs ORDER BY id"))


@pytest.fixture
def harness(tmp_path):
    h = Harness(tmp_path)
    yield h
    h.app.db.close()


def members(path: Path) -> dict[str, bytes]:
    """Regular files in a backup archive."""
    out = {}
    with storage.open_tar(path) as tar:
        for m in tar:
            if m.isreg():
                out[m.name] = tar.extractfile(m).read()
    return out


def inner_members(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        return {m.name.removeprefix("./"): tar.extractfile(m).read() for m in tar if m.isreg()}
