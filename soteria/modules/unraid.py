import configparser
import contextlib

from .. import dockerctl
from ..storage import count
from .base import Field, Module, Problem, folder


class Appdata(Module):
    id = "unraid-appdata"
    name = "APPDATA"
    icon = "docker"
    hotkey = "A"
    order = 60
    about = "Docker container data on Unraid"
    cron = "0 3 * * 0"
    keep_count = 4
    fields = [
        Field("path", "Appdata folder", default="/sources/appdata", required=True),
        Field("only", "Only these folders", "lines", help="One per line. Leave empty for all of them."),
        Field("skip", "Skip these folders", "lines", help="One per line, for example plex"),
        Field("exclude", "Leave out files and folders matching", "lines",
              default="Plex Media Server/Cache\nPlex Media Server/Media\nPlex Media Server/Metadata\nPlex Media Server/Codecs\n"
                      ".cache\nsoteria/cache",
              help="One per line, * works. These defaults are caches and thumbnails that apps rebuild by themselves."),
        Field("stop", "Stop each container while its folder is copied", "bool", False,
              help="The safe way to copy databases. Needs the Docker socket mapped into Soteria. Each container is only down while its own folder is copied."),
        Field("never_stop", "Never stop these containers", "lines", when={"stop": True}, help="One name per line."),
    ]
    restore = """\
There is one archive per folder in appdata, so you can put back a single app.

1. Stop the container.
2. Unpack its archive as root into the appdata folder, which keeps owners and permissions:
   `tar -xzpf plex.tar.gz -C /mnt/user/appdata`
   (for a `.tar.zst` file: `tar --zstd -xpf plex.tar.zst -C /mnt/user/appdata`)
3. Start the container.

The container settings themselves (ports, paths, variables) are in the **Unraid config** backup.
"""

    @staticmethod
    def _lines(text) -> list[str]:
        return [x.strip().strip("/") for x in (text or "").splitlines() if x.strip()]

    def _folders(self, ctx):
        root = folder(ctx.cfg["path"])
        only, skip = self._lines(ctx.cfg["only"]), {s.lower() for s in self._lines(ctx.cfg["skip"])}
        names = sorted(p.name for p in root.iterdir() if p.is_dir())
        lost = [n for n in only if n not in names]
        picked = [n for n in (only or names) if n not in lost and n.lower() not in skip]
        loose = [] if only else sorted(p.name for p in root.iterdir() if not p.is_dir() or p.is_symlink())
        if not picked:
            raise Problem("There is no folder left to back up. Check the 'Only' and 'Skip' lists.")
        return root, picked, lost, loose

    def test(self, ctx):
        _, names, lost, _ = self._folders(ctx)
        msg = f"Found {len(names)} folders: {', '.join(names[:12])}{'...' if len(names) > 12 else ''}"
        if lost:
            msg += f". Not found: {', '.join(lost)}"
        if ctx.cfg["stop"]:
            containers = self._containers()
            if dockerctl.host_path(containers, ctx.cfg["path"]) is None:
                raise Problem("Soteria could not work out where the appdata folder is on the host, so it cannot match containers to folders.")
            msg += f". Docker is reachable, {len(containers)} containers running"
        return msg

    @staticmethod
    def _containers():
        if not dockerctl.available():
            raise Problem("The Docker socket is not mapped into Soteria. Map /var/run/docker.sock, or turn off stopping containers.")
        return dockerctl.running()

    @contextlib.contextmanager
    def _paused(self, ctx, containers, base, name):
        """Stop the containers that use a folder, and always start them again."""
        never = {n.lower() for n in self._lines(ctx.cfg["never_stop"])}
        stopped = []
        try:
            for c in dockerctl.using(containers, f"{base}/{name}") if base else []:
                if c["name"].lower() in never:
                    ctx.debug(f"{c['name']} keeps running, as asked")
                    continue
                ctx.check()
                ctx.app.db.run("INSERT OR REPLACE INTO stopped_containers VALUES (?, ?)", c["id"], c["name"])
                stopped.append(c)
                ctx.debug(f"Stopping container {c['name']}")
                try:
                    dockerctl.stop(c["id"])
                except Exception as e:
                    ctx.note(f"Container {c['name']} could not be stopped, so its files were copied while in use: {e}")
            yield
        finally:
            for c in reversed(stopped):
                ctx.app.start_container(c["id"], c["name"], self.id, ctx.run_id)

    def backup(self, ctx, out):
        root, names, lost, loose = self._folders(ctx)
        for n in lost:
            ctx.note(f"The folder {n} is on the 'Only' list but does not exist")
        containers, base = [], None
        if ctx.cfg["stop"]:
            containers = self._containers()
            base = dockerctl.host_path(containers, ctx.cfg["path"])
            if base is None:
                raise Problem("Soteria could not work out where the appdata folder is on the host. Nothing was stopped or copied.")
        exclude = self._lines(ctx.cfg["exclude"])
        names = [n for n in names if (root / n).resolve() != out.root.resolve()]
        for i, name in enumerate(names, 1):
            ctx.check()
            ctx.app.progress(ctx.run_id, f"{name} ({i} of {len(names)})")
            with self._paused(ctx, containers, base, name):
                with out.archive(name) as tar:
                    tar.add_file(root / name, name)
                    tar.add_tree(root / name, prefix=f"{name}/", exclude=_below(exclude, name), skip_paths=[out.root])
            ctx.debug(f"{name}: {count(tar.files, 'file')}")
        if loose:
            with out.archive("_loose-files") as tar:
                for n in loose:
                    tar.add_file(root / n, n)
        return f"Saved {len(names)} app folders"


def _below(patterns, name):
    """Patterns that start with this app's folder also apply below it."""
    return patterns + [p[len(name) + 1:] for p in patterns if p.lower().startswith(name.lower() + "/")]


class UnraidConfig(Module):
    id = "unraid-config"
    name = "UNRAID CONFIG"
    icon = "server"
    hotkey = "U"
    order = 70
    about = "Array, shares, users, plugins and Docker templates"
    cron = "40 2 * * *"
    keep_count = 30
    fields = [
        Field("path", "Config folder", default="/sources/boot/config", required=True, help="/boot/config on the server."),
        Field("state", "Live system information", default="/sources/emhttp",
              help="/var/local/emhttp on the server. Used to write down which disk is in which slot. Leave empty to skip."),
        Field("libvirt", "VM definitions", default="/sources/libvirt", help="/etc/libvirt on the server. Skipped if it is not mapped."),
    ]
    restore = """\
1. Put a fresh Unraid on a flash drive, then copy the `config` folder from this archive over the one on the drive.
2. Start the server. Before starting the array, compare the disk assignments with `SYSTEM.md` in this archive.
3. **Docker > Add Container** lists your old containers under *User templates*.

The licence key is tied to the flash drive. On a new drive, Unraid walks you through transferring it.
VM definitions are in `libvirt/qemu`; copy one back with `virsh define name.xml`.
"""

    def test(self, ctx):
        root = folder(ctx.cfg["path"])
        if not (root / "ident.cfg").is_file() and not (root / "disk.cfg").is_file():
            raise Problem(f"{root} does not look like Unraid's config folder: it has no ident.cfg or disk.cfg")
        extra = [n for n, k in (("disk information", "state"), ("VM definitions", "libvirt")) if self._dir(ctx.cfg[k])]
        return "Found Unraid's config" + (f", plus {' and '.join(extra)}" if extra else "")

    @staticmethod
    def _dir(path):
        from pathlib import Path

        p = Path(path) if path else None
        with contextlib.suppress(OSError):
            if p and p.is_dir() and any(p.iterdir()):
                return p
        return None

    def backup(self, ctx, out):
        self.test(ctx)
        parts = ["config"]
        with out.archive("unraid-config") as tar:
            tar.add_tree(folder(ctx.cfg["path"]), prefix="config/")
            state = self._dir(ctx.cfg["state"])
            if state:
                tar.add_tree(state, prefix="emhttp/", exclude=["*.sock", "nchan*"])
                tar.add_bytes("SYSTEM.md", self._summary(state).encode())
                parts.append("disk layout")
            else:
                ctx.debug("No live system information is mapped, so SYSTEM.md was not written")
            vms = self._dir(ctx.cfg["libvirt"])
            if vms:
                tar.add_tree(vms, prefix="libvirt/")
                parts.append("VM definitions")
        return f"Saved {', '.join(parts)} ({count(tar.files, 'file')})"

    @staticmethod
    def _summary(state) -> str:
        """Which disk sits in which slot, readable without Unraid."""

        def ini(name):
            p = configparser.ConfigParser(interpolation=None, strict=False, delimiters=("=",))
            with contextlib.suppress(OSError, configparser.Error, UnicodeDecodeError):
                text = (state / name).read_text()
                p.read_string(text if text.lstrip().startswith("[") else "[top]\n" + text)
            return p

        def get(section, key):
            return section.get(key, "").strip('"')

        var = ini("var.ini")
        top = var["top"] if var.has_section("top") else {}
        lines = ["# Unraid system", "", f"- Server: {get(top, 'NAME') or 'unknown'}", f"- Unraid version: {get(top, 'version') or 'unknown'}",
                 "", "## Disk assignments", "", "| Slot | Disk ID | Size (KB) | File system | Status |", "|---|---|---|---|---|"]
        disks = ini("disks.ini")
        for s in disks.sections():
            d = disks[s]
            if get(d, "id"):
                lines.append(f"| {s.strip(chr(34))} | {get(d, 'id')} | {get(d, 'size')} | {get(d, 'fsType')} | {get(d, 'status')} |")
        return "\n".join(lines) + "\n"


class UnraidBoot(Module):
    id = "unraid-boot"
    name = "UNRAID BOOT"
    icon = "usb"
    hotkey = "B"
    order = 80
    about = "The whole boot drive"
    cron = "50 2 * * 0"
    keep_count = 4
    fields = [
        Field("path", "Boot folder", default="/sources/boot", required=True, help="/boot on the server."),
        Field("exclude", "Leave out", "lines", default="previous\nSystem Volume Information\n.Trashes\n.Spotlight-V100\n.fseventsd",
              help="'previous' is the Unraid version from before the last update."),
    ]
    restore = """\
1. Format a flash drive as FAT32 with the volume name `UNRAID` (all capitals).
2. Unpack this archive onto it.
3. Run `make_bootable` for your computer from the drive: `make_bootable_mac`, `make_bootable_linux` or `make_bootable.bat`.
4. Start the server from it. The licence key is tied to the old drive, and Unraid walks you through transferring it.
"""

    def test(self, ctx):
        root = folder(ctx.cfg["path"])
        if not (root / "config").is_dir() or not any((root / n).exists() for n in ("bzimage", "bzroot", "license.txt", "changes.txt")):
            raise Problem(f"{root} does not look like the Unraid boot drive")
        return "Found the Unraid boot drive"

    def backup(self, ctx, out):
        self.test(ctx)
        with out.archive("unraid-boot") as tar:
            tar.add_tree(folder(ctx.cfg["path"]), exclude=ctx.cfg["exclude"].splitlines())
        return f"Saved the boot drive ({count(tar.files, 'file')})"
