"""Backup files on disk.

One backup is one folder:

    <backup folder>/<system>/<2026-12-23_030000>/
        manifest.json      what is inside, with SHA-256 checksums
        *.tar.gz, *.zip    the backup itself

A backup is written under a ".partial-" name and renamed when it is complete,
so a folder with a normal name is always a finished backup.
"""

import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

import zstandard

STAMP = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}(-\d+)?")
PARTIAL = re.compile(r"\.partial-\d{4}-\d{2}-\d{2}_\d{6}(-\d+)?")
CHUNK = 1024 * 1024
SUFFIX = {"gzip": ".tar.gz", "zstd": ".tar.zst", "none": ".tar"}
DATABASE_NAMES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".sqlite-wal", ".sqlite3-wal", ".mdb", ".ibd", ".couch")


class Cancelled(Exception):
    pass


def count(n: int, thing: str) -> str:
    """'1 file', '2 files'."""
    return f"{n} {thing}" if n == 1 else f"{n} {thing}s"


def own(path: Path) -> None:
    """Give a finished file or folder to PUID:PGID, readable by the group only."""
    os.chmod(path, 0o750 if path.is_dir() else 0o640)
    if os.geteuid() == 0:
        os.chown(path, int(os.environ.get("PUID", 99)), int(os.environ.get("PGID", 100)))


class _HashingWriter(io.RawIOBase):
    def __init__(self, f):
        self.f, self.sha, self.size = f, hashlib.sha256(), 0

    def writable(self):
        return True

    def write(self, data):
        self.f.write(data)
        self.sha.update(data)
        self.size += len(data)
        return len(data)


class _SteadyReader:
    """Reads exactly `size` bytes, padding if the file shrinks while it is read."""

    def __init__(self, f, size, sha, check):
        self.f, self.left, self.sha, self.check, self.short = f, size, sha, check, False

    def read(self, n=-1):
        self.check()
        n = self.left if n is None or n < 0 else min(n, self.left)
        data = self.f.read(n)
        if len(data) < n:
            self.short = True
            data += b"\0" * (n - len(data))
        self.left -= len(data)
        self.sha.update(data)
        return data


class Archive:
    """A tar archive being written."""

    def __init__(self, tar: tarfile.TarFile, writer: "Writer"):
        self.tar, self.writer = tar, writer
        self.files = 0

    def add_bytes(self, name: str, data: bytes, mtime: float | None = None, mode: int = 0o640) -> None:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = len(data), mode, int(mtime or time.time())
        self.tar.addfile(info, io.BytesIO(data))
        self.writer.count(name, hashlib.sha256(data).hexdigest())
        self.files += 1

    def add_file(self, path: Path, name: str) -> bool:
        """Add one file, link or empty folder. False if it could not be read."""
        w = self.writer
        w.check()
        f = None
        try:
            info = self.tar.gettarinfo(path, name)
            if info is None:  # a socket
                return True
            if info.isfifo() or info.ischr() or info.isblk():
                w.log.debug(f"Skipped special file {name}")
                return True
            if info.isreg():
                f = open(path, "rb")
        except OSError as e:
            self._forget_inode(path)
            w.unreadable.append(name)
            w.log.debug(f"Could not read {name}: {e.strerror}")
            return False
        if f is None:
            self.tar.addfile(info)
            w.count(name, f"{info.type!r}:{info.linkname}")
        else:
            with f:
                before = os.fstat(f.fileno())
                info.size = before.st_size
                sha = hashlib.sha256()
                reader = _SteadyReader(f, info.size, sha, w.check)
                self.tar.addfile(info, reader)
                after = os.fstat(f.fileno())
                if reader.short:
                    w.cut_short.append(name)
                    w.changed.append(name)
                    w.log.debug(f"{name} got shorter while it was being copied; the rest is filled with zeros")
                elif (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    w.changed.append(name)
                    w.log.debug(f"{name} changed while it was being copied")
            w.count(name, sha.hexdigest())
        if not info.isdir():
            self.files += 1
            if self.files % 5000 == 0:
                w.log.debug(f"{count(self.files, 'file')} added so far")
        return True

    def _forget_inode(self, path: Path) -> None:
        try:
            st = os.lstat(path)
            self.tar.inodes.pop((st.st_ino, st.st_dev), None)
        except OSError:
            pass

    def add_tree(self, root: Path, prefix: str = "", exclude=(), skip_paths=()) -> None:
        """Add everything under `root`, in a stable order.

        `exclude` holds patterns matched against the path below `root`. A
        pattern with no "/" also matches any file or folder name.
        """
        skip = {os.path.realpath(p) for p in skip_paths}
        patterns = [p.strip().strip("/") for p in exclude if p.strip().strip("/")]

        def excluded(rel: str) -> bool:
            name = rel.rsplit("/", 1)[-1]
            return any(
                fnmatch.fnmatchcase(rel, p)
                or fnmatch.fnmatchcase(rel, f"*/{p}")
                or ("/" not in p and fnmatch.fnmatchcase(name, p))
                for p in patterns
            )

        def walk(folder: Path, rel: str) -> None:
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError as e:
                self.writer.unreadable.append(f"{prefix}{rel}")
                self.writer.log.debug(f"Could not open folder {prefix}{rel}: {e.strerror}")
                return
            for e in entries:
                r = f"{rel}/{e.name}" if rel else e.name
                if excluded(r):
                    self.writer.log.debug(f"Excluded {prefix}{r}")
                    continue
                is_dir = e.is_dir(follow_symlinks=False)
                if is_dir and skip and os.path.realpath(e.path) in skip:
                    self.writer.log.debug(f"Skipped {prefix}{r}: it is the backup folder")
                    continue
                added = self.add_file(Path(e.path), f"{prefix}{r}")
                if is_dir and added:
                    walk(Path(e.path), r)

        if not root.is_dir():
            raise FileNotFoundError(f"The folder {root} does not exist in the container. Check the path mapping.")
        walk(root, "")


class Writer:
    """Collects the files of one backup."""

    def __init__(self, root: Path, system: str, compression: str, log, check=lambda: None):
        self.root, self.system, self.compression, self.log, self.check = root, system, compression, log, check
        base = time.strftime("%Y-%m-%d_%H%M%S")
        name, n = base, 1
        while (root / system / name).exists() or (root / system / f".partial-{name}").exists():
            n += 1
            name = f"{base}-{n}"
        self.name = name
        self.partial = root / system / f".partial-{name}"
        self.partial.mkdir(parents=True)
        own(self.partial.parent)
        self.artifacts: list[dict] = []
        self.unreadable: list[str] = []
        self.changed: list[str] = []
        self.cut_short: list[str] = []
        self.files = 0
        self.info: dict = {}
        self._print = hashlib.sha256()

    def count(self, name: str, digest: str) -> None:
        self.files += 1
        self._print.update(f"{name}\0{digest}\n".encode("utf-8", "surrogateescape"))

    @property
    def fingerprint(self) -> str:
        return self._print.hexdigest()

    @property
    def changed_databases(self) -> list[str]:
        return [n for n in self.changed if n not in self.cut_short and n.lower().endswith(DATABASE_NAMES)]

    def _path(self, name: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._ -]", "_", name).lstrip(".") or "backup"
        taken = {a["name"] for a in self.artifacts}
        stem, dot, ext = safe.partition(".")
        n = 1
        while safe in taken or safe == "manifest.json":
            n += 1
            safe = f"{stem}-{n}{dot}{ext}"
        return self.partial / safe

    @contextmanager
    def raw(self, name: str):
        """Store a file exactly as received (already compressed exports)."""
        path = self._path(name)
        with open(path, "wb") as f:
            out = _HashingWriter(f)
            yield out
            f.flush()
            os.fsync(f.fileno())
        self._finish(path, out, 1)
        self.count(path.name, out.sha.hexdigest())

    @contextmanager
    def archive(self, name: str):
        """Store files in a compressed tar archive."""
        path = self._path(name + SUFFIX[self.compression])
        with open(path, "wb") as f:
            out = _HashingWriter(f)
            if self.compression == "gzip":
                stream = gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=6, mtime=0)
            elif self.compression == "zstd":
                stream = zstandard.ZstdCompressor(level=6, threads=-1).stream_writer(out, closefd=False)
            else:
                stream = out
            tar = tarfile.open(fileobj=stream, mode="w|", format=tarfile.PAX_FORMAT, bufsize=CHUNK)
            arc = Archive(tar, self)
            try:
                yield arc
                tar.close()
            except BaseException:
                with suppress(Exception):
                    tar.fileobj.close()
                raise
            finally:
                if stream is not out:
                    stream.close()
            f.flush()
            os.fsync(f.fileno())
        self._finish(path, out, arc.files)

    def _finish(self, path: Path, out: _HashingWriter, files: int) -> None:
        own(path)
        self.artifacts.append({"name": path.name, "size": out.size, "sha256": out.sha.hexdigest(), "files": files})
        self.log.debug(f"Wrote {path.name}: {count(files, 'file')}, {out.size} bytes")

    @property
    def size(self) -> int:
        return sum(a["size"] for a in self.artifacts)

    @property
    def saved(self) -> int:
        return sum(a["files"] for a in self.artifacts)

    def commit(self, version: str, status: str) -> Path:
        manifest = {
            "format": 1,
            "soteria": version,
            "system": self.system,
            "created": time.time(),
            "status": status,
            "files": self.saved,
            "size": self.size,
            "fingerprint": self.fingerprint,
            "info": self.info,
            "artifacts": self.artifacts,
            "unreadable": self.unreadable[:200],
            "changed_while_copying": self.changed[:200],
        }
        path = self.partial / "manifest.json"
        path.write_text(json.dumps(manifest, indent=2, ensure_ascii=True))
        own(path)
        own(self.partial)
        final = self.root / self.system / self.name
        self.partial.rename(final)
        return final

    def discard(self) -> None:
        shutil.rmtree(self.partial, ignore_errors=True)


def read_manifest(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / "manifest.json").read_text())
        return data if isinstance(data, dict) and isinstance(data.get("artifacts"), list) else None
    except (OSError, ValueError):
        return None


def verify(folder: Path, check=lambda: None) -> tuple[int, list[str]]:
    """Re-read a backup. Returns the entries read and a list of problems."""
    manifest = read_manifest(folder)
    if manifest is None:
        return 0, ["manifest.json is missing or damaged"]
    entries, problems = 0, []
    for a in manifest["artifacts"]:
        path = folder / Path(a["name"]).name
        try:
            sha = hashlib.sha256()
            with open(path, "rb") as f:
                while data := f.read(CHUNK):
                    check()
                    sha.update(data)
            if sha.hexdigest() != a["sha256"]:
                problems.append(f"{a['name']} does not match its checksum")
                continue
            if ".tar" in a["name"]:
                with open_tar(path) as tar:
                    for _ in tar:
                        check()
                        entries += 1
            else:
                entries += 1
        except (OSError, EOFError, tarfile.TarError, zstandard.ZstdError) as e:
            problems.append(f"{a['name']}: {e}")
    return entries, problems


@contextmanager
def open_tar(path: Path):
    with open(path, "rb") as f:
        if path.name.endswith(".zst"):
            stream = zstandard.ZstdDecompressor().stream_reader(f, read_across_frames=True)
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                yield tar
        else:
            with tarfile.open(fileobj=f, mode="r|*") as tar:
                yield tar


def delete_backup(root: Path, system: str, name: str) -> bool:
    """Delete one backup folder, and nothing that is not one."""
    folder = root / system / name
    if not STAMP.fullmatch(name) or folder.is_symlink() or not folder.is_dir():
        return False
    if not (folder / "manifest.json").is_file():
        return False
    shutil.rmtree(folder)
    return True


def clear_partials(root: Path, system: str) -> int:
    n = 0
    base = root / system
    if base.is_dir():
        for p in base.iterdir():
            if PARTIAL.fullmatch(p.name) and p.is_dir() and not p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)
                n += 1
    return n


def is_mounted(path: Path) -> bool:
    """True if `path` lives on something other than the container's own disk."""
    if not os.path.exists("/.dockerenv"):
        return True
    p = path.resolve()
    while not p.exists():
        p = p.parent
    return p.stat().st_dev != os.stat("/").st_dev
