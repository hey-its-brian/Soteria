"""The Unbound option of Pi-hole, with a real Pi-hole, a real SSH server and a real Unbound."""

import httpx
import pytest
from conftest import docker, members, port_of, wait_for

from soteria import net

pytestmark = pytest.mark.live
PASSWORD, SSH_PASSWORD = "pihole-test-pw", "unbound ssh pw"
CONF = b"server:\n    interface: 127.0.0.1\n    port: 5335\n    # soteria was here\n"


@pytest.fixture(scope="module")
def pihole(containers):
    name = containers("pihole", "-p", "127.0.0.1::80", "-e", f"FTLCONF_webserver_api_password={PASSWORD}", image="pihole/pihole:latest")
    url = f"http://127.0.0.1:{port_of(name, 80)}"
    wait_for("Pi-hole", lambda: httpx.get(f"{url}/api/auth", trust_env=False, timeout=5).status_code in (200, 401), 120)
    return url


@pytest.fixture(scope="module")
def unbound(containers):
    name = containers("unbound", "-p", "127.0.0.1::22", image="ubuntu:24.04", cmd=("sleep", "3600"))
    sh = lambda script, **kw: docker("exec", "-i", name, "sh", "-c", f"umask 022; {script}", **kw)  # noqa: E731
    sh("apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server unbound >/dev/null", timeout=400)
    sh(f"useradd -m -s /bin/sh pi && echo 'pi:{SSH_PASSWORD}' | chpasswd && mkdir -p /run/sshd /home/pi/.ssh && chmod 755 /run/sshd")
    sh("cat > /etc/unbound/unbound.conf.d/pi-hole.conf", input=CONF)
    sh("cd /etc/unbound; touch noise.log; ln -sf nowhere broken; touch unbound_server.key; chown root:root unbound_server.key; chmod 600 unbound_server.key")
    sh("/usr/sbin/sshd")
    wait_for("sshd", lambda: sh("cat /run/sshd.pid"))
    return sh, port_of(name, 22)


def config(url, port, **kw):
    return {"url": url, "password": PASSWORD, "unbound": True, "ssh_port": port, "ssh_user": "pi", "ssh_password": SSH_PASSWORD, **kw}


def test_unbound_is_saved_beside_the_export_and_can_be_put_back(pihole, unbound, harness):
    sh, port = unbound
    harness.app.save_config("pihole", config(pihole, port))
    ok, message = harness.app.test("pihole")
    assert ok and "Unbound file" in message, message

    run = harness.good("pihole")
    folder = harness.folder(run)
    assert (folder / "pihole-teleporter.zip").is_file()
    saved = members(folder / "unbound.tar.gz")
    assert saved["unbound.conf.d/pi-hole.conf"] == CONF and "unbound.conf" in saved
    assert not {"noise.log", "broken", "unbound_server.key"} & set(saved)
    assert SSH_PASSWORD not in harness.log()

    sh("rm -rf /etc/unbound/unbound.conf /etc/unbound/unbound.conf.d")
    sh("tar xzf - -C /etc/unbound --no-same-owner", input=(folder / "unbound.tar.gz").read_bytes())
    sh("/usr/libexec/unbound-helper root_trust_anchor_update")  # what the service does when it starts
    assert "no errors" in sh("unbound-checkconf")
    assert sh("unbound-checkconf -o port") == "5335"


def test_unbound_with_the_key(pihole, unbound, harness):
    sh, port = unbound
    sh("cat > /home/pi/.ssh/authorized_keys", input=(net.public_key(harness.app.db, harness.app.box) + "\n").encode())
    run = harness.good("pihole", **config(pihole, port, ssh_auth="key", ssh_password="not used"))
    assert "Unbound's config" in run["message"]


def test_unbound_problems_fail_the_run(pihole, unbound, harness):
    sh, port = unbound
    assert "no folder /etc/nope" in harness.run("pihole", **config(pihole, port, unbound_path="/etc/nope"))["message"]
    assert "no Unbound config" in harness.run("pihole", unbound_path="/etc/ssh/ssh_config.d")["message"]
    sh("chmod 600 /etc/unbound/unbound.conf.d/pi-hole.conf")
    run = harness.run("pihole", unbound_path="/etc/unbound")
    sh("chmod 644 /etc/unbound/unbound.conf.d/pi-hole.conf")
    assert run["status"] == "failed" and "may not read /etc/unbound/unbound.conf.d/pi-hole.conf" in run["message"]
    assert not list((harness.backups / "pihole").glob("2*"))
