import json
import ssl
import time

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from ..net import explain
from ..storage import count
from .base import Field, Module, Problem, client, download, folder

API = {"source": "api"}
FOLDER = {"source": "folder"}
LOCAL_AGENTS = ("hassio.local", "backup.local")


class _Socket:
    """Home Assistant's WebSocket API."""

    def __init__(self, ctx):
        c = ctx.cfg
        url = c["url"].strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise Problem("The Home Assistant address should start with http:// or https://")
        tls = None
        if url.startswith("https://"):
            tls = ssl.create_default_context()
            if not c["verify"]:
                tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE
        self.ctx, self.n = ctx, 0
        try:
            self.ws = connect("ws" + url[4:] + "/api/websocket", ssl=tls, open_timeout=15, max_size=64 * 1024 * 1024, legacy=True)
        except (OSError, WebSocketException) as e:
            raise Problem(explain(e, "Home Assistant")) from None
        self.version = json.loads(self.ws.recv(timeout=15)).get("ha_version", "?")
        self.ws.send(json.dumps({"type": "auth", "access_token": c["token"].strip()}))
        if json.loads(self.ws.recv(timeout=15)).get("type") != "auth_ok":
            self.ws.close()
            raise Problem("Home Assistant refused the access token")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.ws.close()

    def call(self, kind: str, timeout=60, **kw):
        self.n += 1
        self.ctx.debug(f"Home Assistant command {kind}")
        self.ws.send(json.dumps({"id": self.n, "type": kind, **kw}))
        while True:
            m = json.loads(self.ws.recv(timeout=timeout))
            if m.get("id") == self.n and m.get("type") == "result":
                if not m["success"]:
                    err = m["error"]
                    if err.get("code") == "unauthorized":
                        raise Problem("The access token must belong to a Home Assistant administrator")
                    if err.get("code") == "unknown_command":
                        raise Problem(f"Home Assistant {self.version} is too old for backups over its API. Use the config folder.")
                    raise Problem(f"Home Assistant: {err.get('message')}")
                return m["result"]


class HomeAssistant(Module):
    id = "homeassistant"
    name = "HOME ASSISTANT"
    icon = "homeassistant"
    hotkey = "H"
    order = 30
    about = "Native backup of config, automations and history"
    cron = "20 2 * * *"
    keep_count = 7
    fields = [
        Field("source", "Get it from", "select", "api", options=[["api", "Home Assistant's own backup (recommended)"], ["folder", "Its config folder"]]),
        Field("url", "Home Assistant address", required=True, when=API, help="For example http://homeassistant.local:8123"),
        Field("token", "Long-lived access token", "password", required=True, when=API,
              help="In Home Assistant, click your name, open Security, and create one at the bottom. Use an administrator account."),
        Field("verify", "Check certificate", "bool", True, when=API),
        Field("database", "Include history database", "bool", True,
              help="Without it you keep every setting but lose graphs and history. It is usually most of the size."),
        Field("addons", "Include add-ons", "bool", True, when=API, help="Only applies to Home Assistant OS, which has add-ons."),
        Field("keep", "Also keep the copy on Home Assistant", "bool", False, when=API),
        Field("path", "Config folder", default="/sources/appdata/homeassistant", required=True, when=FOLDER),
    ]
    restore = """\
**`homeassistant.tar` (made by Home Assistant itself):** on a new install, choose **Restore from backup** on the first
screen and upload the file. On a running one, use **Settings > System > Backups > Upload backup**.

**`homeassistant-config.tar.gz` (copied from the folder):** stop Home Assistant, unpack the archive into its config
folder, and start it.
"""

    def _agent(self, ha) -> str:
        agents = {a["agent_id"] for a in ha.call("backup/agents/info")["agents"]}
        for a in LOCAL_AGENTS:
            if a in agents:
                return a
        raise Problem("Home Assistant has no local backup location")

    def test(self, ctx):
        if ctx.cfg["source"] == "folder":
            root = folder(ctx.cfg["path"])
            if not (root / "configuration.yaml").is_file():
                raise Problem(f"There is no configuration.yaml in {root}")
            return "Found configuration.yaml"
        with _Socket(ctx) as ha:
            agent = self._agent(ha)
            kind = "with add-ons" if agent == "hassio.local" else "without add-ons"
            return f"Connected to Home Assistant {ha.version} ({kind})"

    def backup(self, ctx, out):
        c = ctx.cfg
        if c["source"] == "folder":
            self.test(ctx)
            exclude = ["home-assistant.log*", "tts", "deps", "__pycache__", "backups"]
            if not c["database"]:
                exclude += ["home-assistant_v2.db*"]
            with out.archive("homeassistant-config") as tar:
                tar.add_tree(folder(c["path"]), exclude=exclude)
            return f"Saved {count(tar.files, 'config file')}"

        with _Socket(ctx) as ha:
            agent = self._agent(ha)
            state = ha.call("backup/info")
            if state["state"] != "idle":
                raise Problem("Home Assistant is busy with another backup. Try again later.")
            before = {b["backup_id"] for b in state["backups"]}
            name = f"Soteria {out.name}"
            args = {"agent_ids": [agent], "include_database": c["database"], "include_homeassistant": True, "name": name}
            if agent == "hassio.local" and c["addons"]:
                args |= {"include_all_addons": True, "include_folders": ["ssl", "addons/local"]}
            ha.call("backup/generate", timeout=300, **args)
            made = self._wait(ha, name, before)
        backup_id = made["backup_id"]
        try:
            with client(ctx, c["url"], c["verify"], headers={"Authorization": f"Bearer {c['token'].strip()}"}) as http:
                with out.raw("homeassistant.tar") as f:
                    size = download(ctx, http, f"/api/backup/download/{backup_id}", f, params={"agent_id": agent}, timeout=300)
        finally:
            if not c["keep"]:
                self._remove(ctx, backup_id)
        out.info["homeassistant_version"] = made.get("homeassistant_version")
        if not size:
            raise Problem("Home Assistant sent an empty backup")
        return f"Saved a full backup of Home Assistant {made.get('homeassistant_version') or ha.version}"

    @staticmethod
    def _wait(ha, name, before, limit=3 * 3600):
        # Not cancellable: Home Assistant finishes the backup anyway, and it has to be removed there afterwards.
        end = time.monotonic() + limit
        while time.monotonic() < end:
            time.sleep(2)
            info = ha.call("backup/info")
            if info["state"] != "idle":
                continue
            made = next((b for b in info["backups"] if b["name"] == name and b["backup_id"] not in before), None)
            if made:
                return made
            event = info.get("last_action_event") or {}
            raise Problem(f"Home Assistant could not make the backup ({event.get('reason') or 'no reason given'}). See its log.")
        raise Problem("Home Assistant did not finish its backup within 3 hours")

    @staticmethod
    def _remove(ctx, backup_id):
        try:
            with _Socket(ctx) as ha:
                ha.call("backup/delete", backup_id=backup_id)
            ctx.debug("Removed the temporary copy from Home Assistant")
        except (Problem, OSError, WebSocketException) as e:
            ctx.note(f"The temporary copy could not be removed from Home Assistant: {e}")
