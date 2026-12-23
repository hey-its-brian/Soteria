import io
import zipfile

import httpx
import pytest
from conftest import port_of, wait_for

pytestmark = pytest.mark.live
PASSWORD = "pihole-test-pw"
RECORD = "10.11.12.13 soteria-record.lan"


def start(containers, password):
    name = containers("pihole", "-p", "127.0.0.1::80", "-e", f"FTLCONF_webserver_api_password={password}",
                      "-e", "FTLCONF_dns_listeningMode=all", image="pihole/pihole:latest")
    url = f"http://127.0.0.1:{port_of(name, 80)}"
    wait_for("Pi-hole", lambda: httpx.get(f"{url}/api/auth", trust_env=False, timeout=5).status_code in (200, 401), 120)
    return url


@pytest.fixture(scope="module")
def secured(containers):
    return start(containers, PASSWORD)


@pytest.fixture(scope="module")
def open_pihole(containers):
    return start(containers, "")


class Api:
    def __init__(self, url, password):
        self.http = httpx.Client(base_url=url, trust_env=False, timeout=60)
        if password:
            sid = self.http.post("/api/auth", json={"password": password}).json()["session"]["sid"]
            self.http.headers["X-FTL-SID"] = sid

    def hosts(self):
        return self.http.get("/api/config/dns/hosts").json()["config"]["dns"]["hosts"]

    def sessions(self):
        return self.http.get("/api/auth/sessions").json()["sessions"]

    def close(self):
        if "X-FTL-SID" in self.http.headers:
            self.http.delete("/api/auth")
        self.http.close()


def roundtrip(harness, url, password):
    api = Api(url, password)
    api.http.put(f"/api/config/dns/hosts/{RECORD.replace(' ', '%20')}").raise_for_status()
    wait_for("the DNS record", lambda: RECORD in api.hosts())
    before = len(api.sessions()) if password else 0

    run = harness.good("pihole", url=url + "/admin/", password=password, verify=False)
    assert run["status"] == "ok"
    data = (harness.folder(run) / "pihole-teleporter.zip").read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.testzip() is None
        names = z.namelist()
        assert any(n.endswith("pihole.toml") for n in names), names
        assert any("soteria-record.lan" in z.read(n).decode(errors="replace") for n in names if n.endswith("pihole.toml"))
    if password:
        assert len(api.sessions()) == before, "Soteria left its API session open"

    api.http.delete(f"/api/config/dns/hosts/{RECORD.replace(' ', '%20')}").raise_for_status()
    wait_for("removal", lambda: RECORD not in api.hosts())
    r = api.http.post("/api/teleporter", files={"file": ("pihole-teleporter.zip", data, "application/zip")})
    assert r.status_code == 200, r.text
    api.close()

    def back():
        a = Api(url, password)
        try:
            return RECORD in a.hosts()
        finally:
            a.close()

    wait_for("the imported record", back, 90)


def test_with_password_and_reimport(secured, harness):
    roundtrip(harness, secured, PASSWORD)


def test_wrong_and_missing_password(secured, harness):
    for password in ("not-the-password", ""):
        r = harness.run("pihole", url=secured, password=password, verify=False)
        assert (r["status"], r["message"]) == ("failed", "Pi-hole refused the password")
        assert not (harness.backups / "pihole").exists() or not list((harness.backups / "pihole").glob("2*"))


def test_no_password_mode_and_reimport(open_pihole, harness):
    roundtrip(harness, open_pihole, "")


def test_password_set_in_soteria_but_not_in_pihole(open_pihole, harness):
    harness.good("pihole", url=open_pihole, password="left-over-password", verify=False)
