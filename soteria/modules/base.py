"""What a system module looks like.

To add a system, drop a file in this folder with a `Module` subclass. It is
found by itself: the tile, the settings form, the schedule, retention and the
log all come from what the class declares.

    class Example(Module):
        id = "example"                 # also the folder name in the backups
        name = "EXAMPLE"
        icon = "server"                # a key in web/icons.js
        hotkey = "X"
        order = 110
        about = "Settings of Example"
        cron = "0 3 * * *"
        fields = [Field("url", "Address", required=True)]
        restore = "How to put it back, in Markdown."

        def test(self, ctx):
            return "Connected"         # or raise Problem("why not")

        def backup(self, ctx, out):
            with out.archive("example") as tar:
                tar.add_bytes("settings.json", b"{}")
            return "Saved 1 setting"
"""

from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..net import Problem, basic, client, download, explain, ssh, ssh_run

__all__ = [
    "Context", "Field", "Module", "Path", "Problem", "basic", "client", "download", "explain", "ssh", "ssh_run",
]


@dataclass
class Field:
    key: str
    label: str
    type: str = "text"  # text, password, number, bool, select, lines, key (shows Soteria's SSH key)
    default: object = ""
    help: str = ""
    required: bool = False
    options: list = field(default_factory=list)  # select: [value, label] pairs
    when: dict = field(default_factory=dict)  # only shown when these other fields match

    def as_dict(self) -> dict:
        return asdict(self)


class Context:
    """What a module gets to work with during a test or a backup."""

    def __init__(self, app, system: str, cfg: dict, run: int | None = None, check=lambda: None):
        self.app, self.system, self.cfg, self.run_id, self.check = app, system, cfg, run, check
        self.db, self.box = app.db, app.box
        self.notes: list[str] = []

    def debug(self, message):
        self.app.log.debug(message, self.system, self.run_id)

    def notice(self, message):
        self.app.log.notice(message, self.system, self.run_id)

    def note(self, message):
        """Something the person should know. The backup still counts, marked NOTICE."""
        self.notes.append(message)
        self.notice(message)

    @property
    def cache(self) -> Path:
        p = self.app.config_dir / "cache" / self.system
        p.mkdir(parents=True, exist_ok=True)
        return p


class Module:
    id = ""
    name = ""
    icon = "server"
    hotkey = ""
    order = 100
    about = ""
    cron = "0 3 * * *"
    keep_count = 14
    fields: list[Field] = []
    restore = ""

    def active_fields(self, cfg: dict) -> list[Field]:
        return [f for f in self.fields if all(cfg.get(k) == v for k, v in f.when.items())]

    def missing(self, cfg: dict) -> list[str]:
        return [f.label for f in self.active_fields(cfg) if f.required and cfg.get(f.key) in ("", None, [])]

    def upgrade(self, stored: dict) -> None:
        """Adjust settings that an older version of this module saved."""

    def test(self, ctx: Context) -> str:
        raise NotImplementedError

    def backup(self, ctx: Context, out) -> str:
        raise NotImplementedError


def folder(path: str) -> Path:
    p = Path(path)
    if not p.is_dir():
        raise Problem(f"The folder {path} does not exist in the container. Check the path mapping.")
    try:
        if not any(p.iterdir()):
            raise Problem(f"The folder {path} is empty. The path mapping probably points at the wrong place.")
    except PermissionError:
        raise Problem(f"The folder {path} cannot be read by Soteria.") from None
    return p
