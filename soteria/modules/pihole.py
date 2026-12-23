import io
import zipfile

from .base import Field, Module, Problem, client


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
    ]
    restore = """\
In Pi-hole open **Settings > Teleporter**, choose the `.zip` file from this backup, and import it.
It brings back lists, groups, clients, local DNS records, DHCP leases and `pihole.toml`.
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

    def test(self, ctx):
        _, names = self._export(ctx)
        return f"Connected. The export holds {len(names)} files."

    def backup(self, ctx, out):
        data, names = self._export(ctx)
        with out.raw("pihole-teleporter.zip") as f:
            f.write(data)
        return f"Saved the Teleporter export ({len(names)} files)"
