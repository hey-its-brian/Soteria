import re
import xml.etree.ElementTree as ET

from .base import Field, Module, Problem, client, ssh, ssh_run

WEB = {"method": "web"}
SSH = {"method": "ssh"}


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
        Field("method", "Connect by", "select", "web", options=[["web", "The web page (recommended)"], ["ssh", "SSH"]]),
        Field("url", "pfSense address", required=True, when=WEB, help="For example https://192.168.1.1"),
        Field("host", "Host", required=True, when=SSH),
        Field("port", "Port", "number", 22, when=SSH),
        Field("user", "User name", default="admin", required=True,
              help="For the web page, a user with only the 'Diagnostics: Backup & Restore' privilege is enough."),
        Field("password", "Password", "password", help="With SSH, leave this empty to use Soteria's key (SETTINGS > SSH)."),
        Field("verify", "Check certificate", "bool", False, when=WEB, help="pfSense's own certificate is self-signed, so this is off by default."),
        Field("extra", "Include DHCP leases and captive portal data", "bool", True, when=WEB),
        Field("ssh_keys", "Include the firewall's SSH host keys", "bool", True, when=WEB),
        Field("rrd", "Include graph history (RRD)", "bool", False, when=WEB, help="Makes every backup larger, and different from the last one."),
    ]
    restore = """\
1. Unpack the archive. It holds `config.xml`.
2. In pfSense open **Diagnostics > Backup & Restore**, choose `config.xml` under **Restore Backup**, and restore.
3. pfSense restarts and reinstalls its packages by itself.

On a new firewall, check the interface assignments first: network card names may differ.
"""

    @staticmethod
    def _csrf(html: str) -> str:
        m = re.search(r"""name=['"]__csrf_magic['"]\s+value=['"]([^'"]+)""", html)
        if "DNS Rebind" in html:
            raise Problem("pfSense does not accept this name. Use its IP address instead.")
        if not m:
            raise Problem("This does not look like a pfSense web page. Check the address.")
        return m.group(1)

    def _login(self, ctx, http) -> tuple[str, str]:
        """Sign in. Returns the address of the backup page and its CSRF token."""
        c = ctx.cfg
        r = http.get("/diag_backup.php")
        page = r.url  # not always the address we asked for: http:// is sent on to https://
        # A good login answers with a redirect to the user's first page, which for
        # an admin is the dashboard. So don't follow it, and open the backup page.
        r = http.post(page, follow_redirects=False, data={
            "login": "Login", "usernamefld": c["user"], "passwordfld": c["password"], "__csrf_magic": self._csrf(r.text),
        })
        if not r.is_redirect:
            if "usernamefld" in r.text:
                raise Problem("pfSense refused the login. Check the user name and password.")
            raise Problem(f"pfSense gave an unexpected answer to the login (HTTP {r.status_code})")
        r = http.get(page)
        if "backuparea" not in r.text:
            raise Problem("Signed in, but the backup page did not open. The user needs the 'Diagnostics: Backup & Restore' privilege.")
        return str(page), self._csrf(r.text)

    def _http(self, ctx):
        return client(ctx, ctx.cfg["url"], ctx.cfg["verify"], follow_redirects=True)

    def _ssh_config(self, ctx) -> bytes:
        c = ctx.cfg
        with ssh(ctx, c["host"], int(c["port"]), c["user"], c["password"]) as s:
            return ssh_run(ctx, s, "cat /cf/conf/config.xml")

    @staticmethod
    def _check(data: bytes) -> dict:
        if b"<pfsense>" not in data[:2000]:
            raise Problem("The answer from pfSense is not a config file. The user may lack the backup privilege.")
        try:
            root = ET.fromstring(data)
        except ET.ParseError as e:
            raise Problem(f"The config file is incomplete or damaged: {e}") from None
        packages = [p.findtext("name") or "?" for p in root.findall("./installedpackages/package")]
        host = ".".join(filter(None, [root.findtext("./system/hostname"), root.findtext("./system/domain")]))
        return {"hostname": host, "config_version": root.findtext("version") or "", "packages": packages}

    def test(self, ctx):
        if ctx.cfg["method"] == "ssh":
            info = self._check(self._ssh_config(ctx))
            return f"Connected to {info['hostname']}"
        with self._http(ctx) as http:
            self._login(ctx, http)
        return "Signed in, and the backup page is available"

    def backup(self, ctx, out):
        c = ctx.cfg
        if c["method"] == "ssh":
            data = self._ssh_config(ctx)
        else:
            with self._http(ctx) as http:
                page, token = self._login(ctx, http)
                form = {"download": "download", "__csrf_magic": token}
                if not c["rrd"]:
                    form["donotbackuprrd"] = "yes"
                if c["extra"]:
                    form["backupdata"] = "yes"
                if c["ssh_keys"]:
                    form["backupssh"] = "yes"
                r = http.post(page, data=form, timeout=180)
                if r.status_code != 200:
                    raise Problem(f"pfSense did not return the config (HTTP {r.status_code})")
                data = r.content
        info = self._check(data)
        out.info.update(info)
        with out.archive("pfsense") as tar:
            tar.add_bytes("config.xml", data)
        return f"Saved the full config of {info['hostname'] or 'pfSense'} with {len(info['packages'])} packages"
