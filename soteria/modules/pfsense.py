import xml.etree.ElementTree as ET

from .base import Field, Module, Problem, ssh, ssh_run


class PfSense(Module):
    id = "pfsense"
    name = "PFSENSE"
    icon = "firewall"
    hotkey = "P"
    order = 20
    about = "Full firewall config"
    cron = "10 2 * * *"
    keep_count = 30
    fields = [
        Field("host", "pfSense address", required=True,
              help="For example 192.168.1.1. Turn on SSH in pfSense under System > Advanced > Admin Access > Secure Shell."),
        Field("port", "Port", "number", 22),
        Field("user", "User name", default="admin", required=True),
        Field("auth", "Sign in with", "select", "password", options=[["password", "Password"], ["key", "Soteria's SSH key"]]),
        Field("password", "Password", "password", required=True, when={"auth": "password"}),
        Field("public_key", "Soteria's key", "key", when={"auth": "key"},
              help="In pfSense, open System > User Manager, edit the user, add this line to Authorized SSH Keys, and save."),
    ]
    restore = """\
1. Unpack the archive. It holds `config.xml`.
2. In pfSense open **Diagnostics > Backup & Restore**, choose `config.xml` under **Restore Backup**, and restore.
3. pfSense restarts and reinstalls its packages by itself.

On a new firewall, check the interface assignments first: network card names may differ.
"""

    def upgrade(self, stored):
        # Before "Sign in with" existed, an empty password meant the key.
        if "auth" not in stored and stored.get("method") == "ssh":
            stored["auth"] = "password" if stored.get("password") else "key"

    def _config(self, ctx) -> bytes:
        c = ctx.cfg
        with ssh(ctx, c["host"], int(c["port"]), c["user"], c["password"] if c["auth"] == "password" else "") as s:
            return ssh_run(ctx, s, "cat /cf/conf/config.xml")

    @staticmethod
    def _check(data: bytes) -> dict:
        if b"<pfsense>" not in data[:2000]:
            raise Problem("The answer from pfSense is not a config file. Use the admin user.")
        try:
            root = ET.fromstring(data)
        except ET.ParseError as e:
            raise Problem(f"The config file is incomplete or damaged: {e}") from None
        packages = [p.findtext("name") or "?" for p in root.findall("./installedpackages/package")]
        host = ".".join(filter(None, [root.findtext("./system/hostname"), root.findtext("./system/domain")]))
        return {"hostname": host, "config_version": root.findtext("version") or "", "packages": packages}

    def test(self, ctx):
        return f"Connected to {self._check(self._config(ctx))['hostname']}"

    def backup(self, ctx, out):
        data = self._config(ctx)
        info = self._check(data)
        out.info.update(info)
        with out.archive("pfsense") as tar:
            tar.add_bytes("config.xml", data)
        return f"Saved the full config of {info['hostname'] or 'pfSense'} with {len(info['packages'])} packages"
