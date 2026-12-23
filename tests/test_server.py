import re
import shutil

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from helpers import run

from soteria.server import create

HEADERS = {"X-Soteria": "1"}
PASSWORD = "correct-horse-battery"
OPEN = {"/api/health", "/api/session", "/api/setup", "/api/login", "/api/logout"}


@pytest.fixture
def api(app, fake):
    return create(app)


@pytest.fixture
def anonymous(api):
    return TestClient(api, headers=HEADERS)


@pytest.fixture
def client(anonymous):
    assert anonymous.post("/api/setup", json={"password": PASSWORD}).status_code == 200
    return anonymous


def calls(api):
    for route in api.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api"):
            path = re.sub(r"\{rid\}", "1", re.sub(r"\{(sid|name|host)\}", "fake", route.path))
            for method in route.methods:
                yield route.path, method, path


def test_every_private_route_needs_a_login(api, client):
    stranger = TestClient(api, headers=HEADERS)
    private = [c for c in calls(api) if c[0] not in OPEN]
    assert len(private) >= 20
    wrong = [(method, path) for _, method, path in private if stranger.request(method, path, json={}).status_code != 401]
    assert wrong == []


def test_forged_session_cookie_is_refused(api, client):
    stranger = TestClient(api, headers=HEADERS, cookies={"soteria": "made-up"})
    assert stranger.get("/api/overview").status_code == 401


def test_every_write_needs_the_custom_header(api, client):
    bare = TestClient(api, cookies=dict(client.cookies))
    writes = [(m, p) for _, m, p in calls(api) if m != "GET"]
    assert len(writes) >= 10
    assert [(m, p) for m, p in writes if bare.request(m, p, json={}).status_code != 403] == []
    assert client.get("/api/overview").status_code == 200


def test_password_can_only_be_set_once_and_must_be_long_enough(anonymous):
    assert anonymous.post("/api/setup", json={"password": "short"}).status_code == 400
    assert anonymous.post("/api/setup", json={"password": PASSWORD}).status_code == 200
    assert anonymous.post("/api/setup", json={"password": "another-password"}).status_code == 409


def test_logout_ends_the_session(api, client):
    cookie = dict(client.cookies)
    client.post("/api/logout")
    assert TestClient(api, cookies=cookie).get("/api/overview").status_code == 401


def test_login_is_throttled_after_five_wrong_passwords(api, client):
    stranger = TestClient(api, headers=HEADERS)
    codes = [stranger.post("/api/login", json={"password": "wrong-password"}).status_code for _ in range(5)]
    assert codes == [401] * 5
    assert stranger.post("/api/login", json={"password": PASSWORD}).status_code == 429


def test_passwords_go_in_and_never_come_out(client, app):
    secret = "s3cret-token-value"
    saved = client.put("/api/systems/fake", json={"config": {"password": secret}})
    fetched = client.get("/api/systems/fake")
    assert fetched.json()["config"]["password"] is True
    for r in (saved, fetched, client.get("/api/overview"), client.get("/api/logs", params={"level": "debug"}), client.get("/api/logs/download")):
        assert r.status_code == 200
        assert secret not in r.text
    assert app.config("fake")["password"] == secret


def test_enabling_with_missing_fields_is_refused(client, app):
    r = client.put("/api/systems/frigate", json={"enabled": True})
    assert r.status_code == 400 and "Frigate address" in r.json()["detail"]
    assert not app.system("frigate")["enabled"]
    assert client.post("/api/systems/frigate/run").status_code == 400
    assert app.db.all("SELECT * FROM runs") == []
    assert client.put("/api/systems/frigate", json={"enabled": True, "config": {"url": "http://nvr:5000"}}).status_code == 200
    assert app.system("frigate")["next_run"]


@pytest.mark.parametrize("body", [{"cron": "nonsense"}, {"keep_mode": "forever"}, {"keep_count": 0}, {"keep_days": 0}, {"keep_count": "many"}])
def test_bad_system_settings_are_refused(client, app, body):
    before = app.system("fake")
    assert client.put("/api/systems/fake", json=body).status_code == 400
    assert app.system("fake") == before


def test_download_only_serves_files_in_the_manifest(client, app):
    made = run(app)
    folder = app.root / "fake" / made["dir"]
    (folder / "extra.txt").write_text("not part of the backup")
    base = f"/api/runs/{made['id']}/files/"
    r = client.get(base + "fake.tar.gz")
    assert r.status_code == 200 and r.content == (folder / "fake.tar.gz").read_bytes()
    for name in ("extra.txt", "manifest.json", "%2e%2e", "..%2f..%2f..%2fconfig%2fsecret.key", "%2fetc%2fpasswd"):
        assert client.get(base + name).status_code == 404, name


def test_verify_endpoint_reports_damage(client, app):
    made = run(app)
    url = f"/api/runs/{made['id']}/verify"
    assert client.post(url).json()["ok"] is True
    (app.root / "fake" / made["dir"] / "fake.tar.gz").write_bytes(b"junk")
    assert client.post(url).json()["ok"] is False


def test_delete_removes_the_files(client, app):
    made = run(app)
    assert client.delete(f"/api/runs/{made['id']}").status_code == 200
    assert not (app.root / "fake" / made["dir"]).exists()
    assert client.get(f"/api/runs/{made['id']}").status_code == 404


def test_delete_does_not_claim_success_when_nothing_was_deleted(client, app):
    made = run(app)
    (app.root / "fake" / made["dir"] / "manifest.json").unlink()
    r = client.delete(f"/api/runs/{made['id']}")
    assert r.status_code != 200 or r.json()["ok"] is False


def state(client):
    return client.get("/api/systems/fake").json()["state"]


def test_dashboard_state_follows_the_last_run(client, app, fake):
    client.put("/api/systems/fake", json={"enabled": True})
    assert state(client) == "waiting"
    run(app)
    assert state(client) == "ok"
    fake.files = {}
    run(app)
    assert state(client) == "failed"


def test_cancelled_run_does_not_hide_an_earlier_failure(client, app, fake):
    client.put("/api/systems/fake", json={"enabled": True})
    run(app)
    fake.files = {}
    run(app)
    app.cancel(app.enqueue("fake", "manual"))
    assert state(client) == "failed"


def test_state_is_not_ok_when_no_backup_exists(client, app):
    client.put("/api/systems/fake", json={"enabled": True})
    made = run(app)
    shutil.rmtree(app.root / "fake" / made["dir"])
    app.scan()
    assert client.get("/api/systems/fake").json()["backups"] == 0
    assert state(client) != "ok"


@pytest.mark.parametrize("path", ["backups", "/", "", "/a/../b", "/sources", "/sources/appdata/x", "/proc/1", "/sys/x", "/dev/shm", "/app/data"])
def test_bad_backup_folders_are_refused(client, app, path):
    before = app.root
    assert client.put("/api/settings", json={"backup_dir": path}).status_code == 400
    assert app.root == before


def test_unwritable_backup_folder_is_refused_and_the_old_one_kept(client, app, tmp_path):
    before = app.root
    (tmp_path / "file").write_text("x")
    assert client.put("/api/settings", json={"backup_dir": str(tmp_path / "file" / "sub")}).status_code == 400
    assert app.root == before
    assert client.put("/api/settings", json={"backup_dir": str(tmp_path / "new")}).status_code == 200
    assert app.root == tmp_path / "new"
