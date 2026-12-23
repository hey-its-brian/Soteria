import json

import pytest
from conftest import docker, members, port_of, wait_for

from soteria import net

pytestmark = pytest.mark.live
BASE = "Library/Application Support/BraveSoftware/Brave-Browser"
PASSWORD = "mac test pw"


def bookmarks(*titles):
    kids = [{"type": "url", "name": t, "url": f"https://example.com/?q={i}&x=1", "date_added": "13340000000000000"} for i, t in enumerate(titles)]
    folder = {"type": "folder", "name": "Sub & folder", "children": kids[1:]}
    return json.dumps({"roots": {"bookmark_bar": {"type": "folder", "name": "Bookmarks bar", "children": [kids[0], folder]},
                                 "other": {"type": "folder", "name": "Other", "children": []}}, "version": 1}).encode()


FILES = {
    "Local State": json.dumps({"profile": {"info_cache": {"Default": {"name": "Me"}, "Profile 1": {"name": "Wörk"}}}}).encode(),
    "Default/Bookmarks": bookmarks("One <1>", "Two", "Drei ü"),
    "Profile 1/Bookmarks": bookmarks("Work", "Tickets"),
}


def put(name, path, data, user="mac"):
    docker("exec", "-i", "-u", user, name, "sh", "-c", 'umask 022; mkdir -p "$(dirname "$1")" && cat > "$1"', "sh", path, input=data)


def start_sshd(name):
    docker("exec", name, "/usr/sbin/sshd")


@pytest.fixture(scope="module")
def mac(containers):
    name = containers("ssh", "-p", "127.0.0.1::22", image="ubuntu:24.04", cmd=("sleep", "3600"))
    docker("exec", name, "sh", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server >/dev/null", timeout=400)
    docker("exec", name, "sh", "-c", f"useradd -m -s /bin/sh mac && echo 'mac:{PASSWORD}' | chpasswd && mkdir -p /run/sshd && chown root:root /run/sshd && chmod 755 /run/sshd && ssh-keygen -A")
    for rel, data in FILES.items():
        put(name, f"/home/mac/{BASE}/{rel}", data)
    start_sshd(name)
    port = port_of(name, 22)
    return name, port


def authorise(mac_name, harness):
    key = net.public_key(harness.app.db, harness.app.box)
    put(mac_name, "/home/mac/.ssh/authorized_keys", (key + "\n").encode())


def config(port, **kw):
    return {"source": "ssh", "host": "127.0.0.1", "port": port, "user": "mac", "password": "", "remote": BASE, **kw}


def check(harness, run):
    saved = members(harness.folder(run) / "brave-bookmarks.tar.gz")
    for profile in ("Default", "Profile 1"):
        assert saved[f"{profile}/Bookmarks"] == FILES[f"{profile}/Bookmarks"]  # putting it back is a plain copy
    page = saved["Default/bookmarks.html"].decode()
    assert page.count("<DT><A ") == 3 and "One &lt;1&gt;" in page and "PERSONAL_TOOLBAR_FOLDER" in page
    assert "Saved 5 bookmarks from 2 profiles" in run["message"]


def test_key_login(mac, harness):
    name, port = mac
    wait_for("sshd", lambda: docker("exec", name, "cat", "/run/sshd.pid"))
    harness.app.save_config("brave", config(port))
    run = harness.run("brave")
    assert run["status"] == "failed" and "Add Soteria's public key" in run["message"], run["message"]
    authorise(name, harness)
    ok, message = harness.app.test("brave")
    assert ok and message == "Found Me (3 bookmarks), Wörk (2 bookmarks)", message
    check(harness, harness.good("brave"))


def test_tilde_and_trailing_slash(mac, harness):
    name, port = mac
    authorise(name, harness)
    check(harness, harness.good("brave", **config(port, remote=f"~/{BASE}/")))


def test_password_login(mac, harness):
    _, port = mac
    check(harness, harness.good("brave", **config(port, password=PASSWORD)))
    assert PASSWORD not in harness.log()
    run = harness.run("brave", password="wrong one")
    assert run["status"] == "failed" and "refused the SSH login" in run["message"]


def test_missing_and_blocked_folder(mac, harness):
    name, port = mac
    harness.app.save_config("brave", config(port, password=PASSWORD, remote="Library/Nope"))
    assert harness.run("brave")["message"] == "There is no folder 'Library/Nope' in that account on the Mac"
    harness.app.save_config("brave", config(port, password=PASSWORD))
    for target in (f"/home/mac/{BASE}/Default/Bookmarks", f"/home/mac/{BASE}"):
        docker("exec", name, "chmod", "000", target)
        try:
            run = harness.run("brave")
            assert run["status"] == "failed" and run["message"].startswith("macOS blocked access"), run["message"]
        finally:
            docker("exec", name, "chmod", "755", target)


def test_host_key_remembered_then_changed_is_refused(mac, harness):
    name, port = mac
    authorise(name, harness)
    harness.good("brave", **config(port))
    first = harness.app.db.one("SELECT * FROM ssh_hosts WHERE host = ?", f"127.0.0.1:{port}")
    assert first
    harness.good("brave")  # same key: accepted
    assert harness.app.db.one("SELECT * FROM ssh_hosts WHERE host = ?", f"127.0.0.1:{port}") == first
    docker("exec", name, "sh", "-c", "kill $(cat /run/sshd.pid); rm -f /etc/ssh/ssh_host_*; ssh-keygen -A; sleep 1")
    start_sshd(name)
    wait_for("sshd", lambda: docker("exec", name, "cat", "/run/sshd.pid"))
    for password in ("", PASSWORD):
        run = harness.run("brave", password=password)
        assert run["status"] == "failed" and "SSH host key" in run["message"] and "has changed" in run["message"], run["message"]
    assert harness.app.db.one("SELECT * FROM ssh_hosts WHERE host = ?", f"127.0.0.1:{port}") == first
