import io
import posixpath
import stat
import zipfile
from urllib.parse import urlsplit

from ..storage import count
from .base import Field, Module, Problem, client, ssh

UNBOUND = {"unbound": True}
# Made on the machine itself, and usually only readable by root.
CONTROL_KEYS = ("unbound_control.key", "unbound_control.pem", "unbound_server.key", "unbound_server.pem")


class PiHole(Module):
    id = "pihole"
    name = "PI-HOLE"
    icon = "pihole"
    hotkey = "I"
    order = 40
    about = "Teleporter export: lists, clients, DNS and DHCP"
    cron = "30 2 * * *"
    fields = [
        Field("url", "Pi-hole address", required=True, help="For example http://192.168.1.2 (without /admin). Pi-hole 6 or newer."),
        Field("password", "Web password", "password",
              help="Use the normal web password. An app password only works if webserver.api.app_sudo is on in Pi-hole."),
        Field("verify", "Check certificate", "bool", False),
        Field("unbound", "Also back up Unbound", "bool", False, help="Copies Unbound's config folder over SSH. Pi-hole's own export does not include it."),
        Field("ssh_host", "SSH address", when=UNBOUND, help="Leave this empty if Unbound runs on the same machine as Pi-hole."),
        Field("ssh_port", "SSH port", "number", 22, when=UNBOUND),
        Field("ssh_user", "SSH user name", required=True, when=UNBOUND, help="A normal user is enough."),
        Field("ssh_auth", "Sign in with", "select", "password", options=[["password", "Password"], ["key", "Soteria's SSH key"]], when=UNBOUND),
        Field("ssh_password", "SSH password", "password", required=True, when=UNBOUND | {"ssh_auth": "password"}),
        Field("public_key", "Soteria's key", "key", when=UNBOUND | {"ssh_auth": "key"},
              help="Add this line to ~/.ssh/authorized_keys of that user on the Pi-hole machine."),
        Field("unbound_path", "Unbound config folder", default="/etc/unbound", required=True, when=UNBOUND),
    ]
    restore = """\
In Pi-hole open **Settings > Teleporter**, choose the `.zip` file from this backup, and import it.
It brings back lists, groups, clients, local DNS records, DHCP leases and `pihole.toml`.

**Unbound**, if this backup has an `unbound` archive. On the Pi-hole machine:

1. Install it: `sudo apt install unbound`
2. Unpack the archive and copy what is in it to `/etc/unbound`.
3. If your config has a `root-hints` line, download that file again:
   `sudo wget -O /var/lib/unbound/root.hints https://www.internic.net/domain/named.root`
4. Check the config with `sudo unbound-checkconf`, then run `sudo systemctl restart unbound`.
   If it says `root.key` is missing, start Unbound once first. That makes the file.

Pi-hole's own import brings back the setting that points it at Unbound.
"""

    def _export(self, ctx):
        c = ctx.cfg
        base = c["url"].strip().rstrip("/").removesuffix("/admin")
        with client(ctx, base, c["verify"], follow_redirects=True) as http:
            if c["password"]:
                r = http.post("/api/auth", json={"password": c["password"]})
            else:
                r = http.get("/api/auth")
            if r.status_code == 404:
                raise Problem("This Pi-hole has no version 6 API. Update Pi-hole, or check the address.")
            if r.status_code == 429:
                raise Problem("Pi-hole has too many open sessions. Wait a few minutes and try again.")
            try:
                session = r.json()["session"]
            except (ValueError, KeyError):
                raise Problem(f"The answer does not look like Pi-hole (HTTP {r.status_code}). Check the address.") from None
            if not session["valid"]:
                if session.get("totp") and c["password"]:
                    raise Problem("Pi-hole wants a 2FA code. Create an app password and turn on webserver.api.app_sudo.")
                raise Problem("Pi-hole refused the password")
            headers = {"X-FTL-SID": session["sid"]} if session.get("sid") else {}
            try:
                r = http.get("/api/teleporter", headers=headers)
            finally:
                if headers:
                    http.delete("/api/auth", headers=headers)
        if r.status_code == 403:
            raise Problem("Pi-hole does not allow this app password to export. Use the web password, or turn on webserver.api.app_sudo.")
        if r.status_code != 200:
            raise Problem(f"Pi-hole did not return its export (HTTP {r.status_code})")
        try:
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                bad, names = z.testzip(), z.namelist()
        except zipfile.BadZipFile:
            raise Problem("The export from Pi-hole is damaged") from None
        if bad or not any(n.endswith("pihole.toml") for n in names):
            raise Problem("The export from Pi-hole is incomplete")
        return r.content, names

    def _unbound(self, ctx) -> dict[str, tuple[bytes, int, int]]:
        """Unbound's config folder: file name -> (content, modified time, permissions)."""
        c = ctx.cfg
        host = c["ssh_host"] or urlsplit(c["url"].strip()).hostname
        if not host:
            raise Problem("Fill in the SSH address for Unbound")
        root = c["unbound_path"].rstrip("/") or "/"
        found, size = {}, 0
        with ssh(ctx, host, int(c["ssh_port"]), c["ssh_user"], c["ssh_password"] if c["ssh_auth"] == "password" else "") as s, s.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            folders = [""]
            while folders:
                folder = folders.pop()
                ctx.check()
                try:
                    entries = sftp.listdir_attr(posixpath.join(root, folder))
                except FileNotFoundError:
                    raise Problem(f"There is no folder {root} on {host}. Is Unbound installed there?") from None
                except PermissionError:
                    raise Problem(f"The user {c['ssh_user']} may not open {posixpath.join(root, folder)}") from None
                for e in entries:
                    name = posixpath.join(folder, e.filename)
                    if stat.S_ISDIR(e.st_mode or 0):
                        folders.append(name)
                        continue
                    if name.endswith(".log"):
                        continue
                    try:
                        real = sftp.stat(posixpath.join(root, name))  # follows links
                        if not stat.S_ISREG(real.st_mode or 0):
                            continue
                        size += real.st_size or 0
                        if size > 200 * 1024 * 1024:
                            raise Problem(f"{root} holds more than 200 MB. Check the Unbound config folder.")
                        with sftp.open(posixpath.join(root, name), "rb") as f:
                            f.prefetch(real.st_size)
                            found[name] = (f.read(), real.st_mtime, stat.S_IMODE(real.st_mode))
                    except FileNotFoundError:
                        ctx.debug(f"Skipped {name}: a link to nothing")
                    except PermissionError:
                        if e.filename not in CONTROL_KEYS:
                            raise Problem(f"The user {c['ssh_user']} may not read {posixpath.join(root, name)}") from None
                        ctx.debug(f"Skipped {name}: only root may read it, and installing Unbound makes a new one")
        if not any(n.endswith(".conf") for n in found):
            raise Problem(f"There is no Unbound config in {root} on {host}")
        return found

    def test(self, ctx):
        _, names = self._export(ctx)
        text = f"Connected. The export holds {len(names)} files."
        if ctx.cfg["unbound"]:
            text += f" Found {count(len(self._unbound(ctx)), 'Unbound file')}."
        return text

    def backup(self, ctx, out):
        data, names = self._export(ctx)
        files = self._unbound(ctx) if ctx.cfg["unbound"] else {}
        with out.raw("pihole-teleporter.zip") as f:
            f.write(data)
        text = f"Saved the Teleporter export ({len(names)} files)"
        if files:
            with out.archive("unbound") as tar:
                for name in sorted(files):
                    tar.add_bytes(name, *files[name])
            text += f" and Unbound's config ({count(len(files), 'file')})"
        return text
