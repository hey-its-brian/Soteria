"""pfSense over a real SSH server. The config is made up; the sign-in is real."""

import pytest
from conftest import docker, members, port_of, wait_for

from soteria import net

pytestmark = pytest.mark.live
PASSWORD = "firewall test pw"
XML = b"<?xml version='1.0'?>\n<pfsense><version>23.3</version><system><hostname>fw</hostname><domain>lan</domain></system></pfsense>\n"


@pytest.fixture(scope="module")
def firewall(containers):
    name = containers("pfsense", "-p", "127.0.0.1::22", image="ubuntu:24.04", cmd=("sleep", "3600"))
    docker("exec", name, "sh", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server >/dev/null", timeout=400)
    docker("exec", name, "sh", "-c", f"useradd -m -s /bin/sh admin && echo 'admin:{PASSWORD}' | chpasswd && mkdir -p /run/sshd /cf/conf /home/admin/.ssh && chown root:root /run/sshd && chmod 755 /run/sshd /home/admin/.ssh && chown -R admin /home/admin")
    docker("exec", "-i", name, "sh", "-c", "cat > /cf/conf/config.xml", input=XML)
    docker("exec", name, "/usr/sbin/sshd")
    wait_for("sshd", lambda: docker("exec", name, "cat", "/run/sshd.pid"))
    return name, port_of(name, 22)


def test_password_then_key(firewall, harness):
    name, port = firewall
    good = harness.good("pfsense", host="127.0.0.1", port=port, auth="password", password=PASSWORD)
    assert members(harness.folder(good) / "pfsense.tar.gz") == {"config.xml": XML}

    # The saved password must not be used once the key is chosen.
    refused = harness.run("pfsense", auth="key")
    assert refused["status"] == "failed" and "Soteria's public key" in refused["message"], refused["message"]

    key = net.public_key(harness.app.db, harness.app.box)
    docker("exec", "-i", name, "sh", "-c", "umask 022; cat > /home/admin/.ssh/authorized_keys", input=(key + "\n").encode())
    good = harness.good("pfsense")
    assert members(harness.folder(good) / "pfsense.tar.gz") == {"config.xml": XML}
    assert PASSWORD not in harness.log()
