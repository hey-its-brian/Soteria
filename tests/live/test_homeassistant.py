import json

import httpx
import pytest
from conftest import docker, inner_members, members, port_of, wait_for
from websockets.sync.client import connect

pytestmark = pytest.mark.live
CLIENT = "http://soteria.test/"


def start(containers):
    name = containers("ha", "-p", "127.0.0.1::8123", image="homeassistant/home-assistant:stable")
    url = f"http://127.0.0.1:{port_of(name, 8123)}"
    wait_for("Home Assistant", lambda: httpx.get(f"{url}/api/onboarding", trust_env=False, timeout=5).status_code == 200, 240, 2)
    return name, url


def ws_call(url, token, kind, **kw):
    with connect("ws" + url[4:] + "/api/websocket", proxy=None, max_size=None) as ws:
        ws.recv(timeout=15)
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        assert json.loads(ws.recv(timeout=15))["type"] == "auth_ok"
        ws.send(json.dumps({"id": 1, "type": kind, **kw}))
        while True:
            m = json.loads(ws.recv(timeout=60))
            if m.get("id") == 1 and m["type"] == "result":
                assert m["success"], m
                return m["result"]


@pytest.fixture(scope="module")
def ha(containers):
    name, url = start(containers)
    with httpx.Client(base_url=url, trust_env=False, timeout=60) as http:
        r = http.post("/api/onboarding/users", json={"client_id": CLIENT, "name": "Test", "username": "test",
                                                      "password": "ha-test-pw-123", "language": "en"})
        r.raise_for_status()
        r = http.post("/auth/token", data={"grant_type": "authorization_code", "code": r.json()["auth_code"], "client_id": CLIENT})
        r.raise_for_status()
        short = r.json()["access_token"]
    token = ws_call(url, short, "auth/long_lived_access_token", client_name="soteria", lifespan=30)
    docker("exec", name, "sh", "-c", "echo '# soteria-marker' >> /config/configuration.yaml")
    wait_for("the backup integration", lambda: ws_call(url, token, "backup/info")["state"] == "idle", 120, 2)
    return name, url, token


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def config(url, token, **kw):
    return {"source": "api", "url": url, "token": token, "verify": True, "database": True, "addons": True, "keep": False, **kw}


@pytest.fixture(scope="module")
def saved(ha):
    """Bytes of one backup made by Soteria, for the restore test."""
    return {}


def test_api_backup(ha, harness, saved):
    _, url, token = ha
    harness.app.save_config("homeassistant", config(url, token))
    ok, message = harness.app.test("homeassistant")
    assert ok and "without add-ons" in message, message
    before = {b["backup_id"] for b in ws_call(url, token, "backup/info")["backups"]}
    run = harness.good("homeassistant")
    assert run["status"] == "ok", harness.log()
    archive = harness.folder(run) / "homeassistant.tar"
    outer = members(archive)
    outer = {n.removeprefix("./"): b for n, b in outer.items()}
    assert "backup.json" in outer and "homeassistant.tar.gz" in outer, list(outer)
    inner = inner_members(outer["homeassistant.tar.gz"])
    assert b"# soteria-marker" in inner["data/configuration.yaml"], list(inner)[:30]
    assert "data/home-assistant_v2.db" in inner
    assert {b["backup_id"] for b in ws_call(url, token, "backup/info")["backups"]} == before
    saved["tar"] = archive.read_bytes()
    assert token not in harness.log()


def test_without_database_and_keep(ha, harness):
    _, url, token = ha
    run = harness.good("homeassistant", **config(url, token, database=False, keep=True))
    outer = {n.removeprefix("./"): b for n, b in members(harness.folder(run) / "homeassistant.tar").items()}
    inner = inner_members(outer["homeassistant.tar.gz"])
    assert "data/configuration.yaml" in inner and "data/home-assistant_v2.db" not in inner
    kept = [b for b in ws_call(url, token, "backup/info")["backups"] if b["name"] == f"Soteria {run['dir']}"]
    assert len(kept) == 1
    ws_call(url, token, "backup/delete", backup_id=kept[0]["backup_id"])


def test_bad_token(ha, harness):
    _, url, _ = ha
    harness.app.save_config("homeassistant", config(url, "not-a-real-token"))
    assert harness.app.test("homeassistant") == (False, "Home Assistant refused the access token")
    run = harness.run("homeassistant")
    assert (run["status"], run["message"]) == ("failed", "Home Assistant refused the access token")


def test_restore_on_a_new_install(containers, saved):
    """The documented restore: upload the file on the first screen of a new install."""
    assert saved.get("tar"), "needs test_api_backup"
    name, url = start(containers)
    with httpx.Client(base_url=url, trust_env=False, timeout=120) as http:
        wait_for("the upload view", lambda: http.get("/api/onboarding/backup/info").status_code == 200, 60)
        def upload():  # a new install blocks its backup manager for a moment while it starts
            r = http.post("/api/onboarding/backup/upload", params={"agent_id": "backup.local"},
                          files={"file": ("homeassistant.tar", saved["tar"], "application/x-tar")})
            return None if "Backup manager busy" in r.text else r

        r = wait_for("the upload", upload, 120, 2)
        assert r.status_code == 201, f"{r.status_code} {r.text}"
        backup_id = http.get("/api/onboarding/backup/info").json()["backups"][0]["backup_id"]
        r = http.post("/api/onboarding/backup/restore", json={"backup_id": backup_id, "agent_id": "backup.local",
                                                              "restore_database": True, "restore_folders": []})
        assert r.status_code == 200, f"{r.status_code} {r.text}"
    wait_for("the restored configuration",
             lambda: "soteria-marker" in docker("exec", name, "cat", "/config/configuration.yaml", check=False), 240, 3)


def test_cancel_leaves_nothing_on_home_assistant(ha, harness):
    """Cancel pressed while Home Assistant is still making the backup."""
    _, url, token = ha
    wait_for("idle", lambda: ws_call(url, token, "backup/info")["state"] == "idle", 120, 2)
    harness.app.save_config("homeassistant", config(url, token))
    before = {b["backup_id"] for b in ws_call(url, token, "backup/info")["backups"]}
    rid = harness.app.db.run("INSERT INTO runs (system, trigger, status, queued) VALUES ('homeassistant', 'test', 'queued', 0)")
    harness.app._cancel.add(rid)
    harness.app.perform("homeassistant", rid)
    assert harness.app.db.one("SELECT status FROM runs WHERE id = ?", rid)["status"] == "cancelled"
    wait_for("idle", lambda: ws_call(url, token, "backup/info")["state"] == "idle", 120, 2)
    left = [b for b in ws_call(url, token, "backup/info")["backups"] if b["backup_id"] not in before]
    for b in left:
        ws_call(url, token, "backup/delete", backup_id=b["backup_id"])
    assert not left, f"left on Home Assistant: {[b['name'] for b in left]}"
