import json

from ..storage import count
from .base import Field, Module, Problem, client, folder

API = {"source": "api"}
FOLDER = {"source": "folder"}


class Frigate(Module):
    id = "frigate"
    name = "FRIGATE"
    icon = "cctv"
    hotkey = "F"
    order = 10
    about = "Camera and detector config"
    cron = "0 2 * * *"
    fields = [
        Field("source", "Get it from", "select", "api", options=[["api", "Frigate's web address"], ["folder", "Its config folder"]]),
        Field("url", "Frigate address", default="", required=True, when=API,
              help="http://server:5000 needs no login. https://server:8971 does."),
        Field("user", "User name", when=API, help="Only for port 8971. The account must be an admin."),
        Field("password", "Password", "password", when=API),
        Field("verify", "Check certificate", "bool", False, when=API, help="Frigate's own certificate is self-signed, so this is off by default."),
        Field("path", "Config folder", default="/sources/appdata/frigate", required=True, when=FOLDER),
        Field("database", "Include frigate.db", "bool", False, when=FOLDER,
              help="Event history and users. It can be large, and recordings are never included."),
    ]
    restore = """\
1. Unpack the archive. It holds `config.yml`.
2. Stop Frigate, copy `config.yml` into its config folder, and start Frigate.

Values written as `{FRIGATE_...}` come from the container's environment, not from this file.
"""

    def _fetch(self, ctx):
        c = ctx.cfg
        with client(ctx, c["url"], c["verify"]) as http:
            if c["user"]:
                r = http.post("/api/login", json={"user": c["user"], "password": c["password"]})
                if r.status_code == 404:
                    ctx.debug("Frigate says its login is turned off; carrying on without it")
                elif r.status_code != 200:
                    raise Problem(f"Frigate refused the login (HTTP {r.status_code}). Check the user name and password.")
            version = http.get("/api/version")
            r = http.get("/api/config/raw")
        if r.status_code in (401, 403):
            raise Problem("Frigate wants an admin login. Fill in the user name and password, or use port 5000.")
        if r.status_code != 200:
            raise Problem(f"Frigate did not return its config (HTTP {r.status_code})")
        text = r.text
        if text[:1] == '"':  # newer versions send the file as a JSON string
            text = json.loads(text)
        if "cameras:" not in text:
            raise Problem("The answer from Frigate does not look like its config file. Check the address.")
        return text, version.text.strip() if version.status_code == 200 else "unknown"

    def test(self, ctx):
        if ctx.cfg["source"] == "folder":
            return f"Found {self._config(folder(ctx.cfg['path'])).name}"
        text, version = self._fetch(ctx)
        return f"Connected to Frigate {version}. Its config has {len(text.splitlines())} lines."

    @staticmethod
    def _config(root):
        for name in ("config.yml", "config.yaml"):
            if (root / name).is_file():
                return root / name
        raise Problem(f"There is no config.yml in {root}")

    def backup(self, ctx, out):
        if ctx.cfg["source"] == "folder":
            root = folder(ctx.cfg["path"])
            self._config(root)
            exclude = ["model_cache", "clips", "recordings", "exports", "*.log", "backup.db"]
            if not ctx.cfg["database"]:
                exclude += ["frigate.db*"]
            with out.archive("frigate") as tar:
                tar.add_tree(root, exclude=exclude)
            return f"Saved {count(tar.files, 'config file')}"
        text, version = self._fetch(ctx)
        out.info["frigate_version"] = version
        with out.archive("frigate") as tar:
            tar.add_bytes("config.yml", text.encode())
        return f"Saved the config of Frigate {version}"
