import builtins
import hashlib
import json
import logging
import os
import stat
import tarfile

import pytest

from soteria import storage

LOG = logging.getLogger("test")


def writer(root, compression="gzip", check=lambda: None):
    return storage.Writer(root, "sys", compression, LOG, check)


def backup(root, source, compression="gzip", **kw):
    w = writer(root, compression)
    with w.archive("data") as tar:
        tar.add_tree(source, **kw)
    return w.commit("0", "ok"), w


def extract(folder, dest):
    (artifact,) = storage.read_manifest(folder)["artifacts"]
    with storage.open_tar(folder / artifact["name"]) as tar:
        tar.extractall(dest, filter="fully_trusted")
    return dest


def names(folder):
    (artifact,) = storage.read_manifest(folder)["artifacts"]
    with storage.open_tar(folder / artifact["name"]) as tar:
        return [m.name for m in tar]


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "source"
    (src / "sub" / "empty").mkdir(parents=True)
    (src / "plain.txt").write_bytes(b"hello\x00world" * 1000)
    (src / "sub" / "secret").write_bytes(b"s")
    os.chmod(src / "sub" / "secret", 0o600)
    (src / "run.sh").write_bytes(b"#!/bin/sh\n")
    os.chmod(src / "run.sh", 0o755)
    os.symlink("plain.txt", src / "link")
    os.symlink("/nowhere/at/all", src / "dangling")
    os.link(src / "plain.txt", src / "sub" / "hard")
    return src


@pytest.mark.parametrize("compression", ["gzip", "zstd", "none"])
def test_round_trip_keeps_contents_links_empty_folders_and_modes(tmp_path, source, compression):
    folder, w = backup(tmp_path / "root", source, compression)
    assert storage.verify(folder)[1] == []
    out = extract(folder, tmp_path / "restored")
    assert (out / "plain.txt").read_bytes() == (source / "plain.txt").read_bytes()
    assert (out / "sub" / "secret").read_bytes() == b"s"
    assert os.readlink(out / "link") == "plain.txt"
    assert os.readlink(out / "dangling") == "/nowhere/at/all"
    assert (out / "sub" / "empty").is_dir()
    assert stat.S_IMODE((out / "sub" / "secret").stat().st_mode) == 0o600
    assert stat.S_IMODE((out / "run.sh").stat().st_mode) == 0o755
    assert (out / "sub" / "hard").stat().st_ino == (out / "plain.txt").stat().st_ino


def test_same_tree_has_the_same_fingerprint_and_a_change_alters_it(tmp_path, source):
    first = backup(tmp_path / "root", source)[1].fingerprint
    assert backup(tmp_path / "root", source)[1].fingerprint == first
    (source / "sub" / "secret").write_bytes(b"t")
    assert backup(tmp_path / "root", source)[1].fingerprint != first


def test_exclude_patterns_and_skip_paths(tmp_path):
    src = tmp_path / "src"
    for rel in ("keep.txt", "a.log", "deep/b.log", "cache/x", "deep/cache/y", "deep/Plex/Cache/z", "Plex/Cache/z", "Plex/Database/db", "backups/old"):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(rel)
    folder, _ = backup(tmp_path / "root", src, exclude=["*.log", "cache", " Plex/Cache/ ", ""], skip_paths=[src / "backups"])
    assert set(names(folder)) == {"keep.txt", "deep", "deep/Plex", "Plex", "Plex/Database", "Plex/Database/db"}


def test_a_missing_source_folder_is_an_error_not_an_empty_backup(tmp_path):
    with pytest.raises(FileNotFoundError):
        backup(tmp_path / "root", tmp_path / "nope")


def test_unreadable_file_is_reported_and_its_hardlink_twin_still_holds_the_data(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a").write_bytes(b"data")
    os.link(src / "a", src / "b")
    (src / "c").write_bytes(b"other")

    def refuse(path, *args, **kw):
        if str(path) == str(src / "a"):
            raise PermissionError(13, "Permission denied")
        return builtins.open(path, *args, **kw)

    monkeypatch.setattr(storage, "open", refuse, raising=False)
    folder, w = backup(tmp_path / "root", src)
    monkeypatch.undo()
    assert w.unreadable == ["a"]
    assert storage.read_manifest(folder)["unreadable"] == ["a"]
    out = extract(folder, tmp_path / "restored")
    assert not (out / "a").exists()
    assert (out / "b").read_bytes() == b"data"
    assert (out / "c").read_bytes() == b"other"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda p: os.truncate(p, 10), b"A" * 10 + b"\0" * 90),
        (lambda p: p.open("ab").write(b"more"), b"A" * 100),
    ],
    ids=["shrinks", "grows"],
)
def test_file_changing_while_copied_is_recorded_and_leaves_a_readable_archive(tmp_path, change, expected):
    src = tmp_path / "src"
    src.mkdir()
    target = src / "app.db"
    target.write_bytes(b"A" * 100)
    (src / "z.txt").write_bytes(b"after")
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 2:  # first read of app.db, after its size was taken
            change(target)

    w = writer(tmp_path / "root", check=check)
    with w.archive("data") as tar:
        tar.add_tree(src)
    folder = w.commit("0", "ok")
    assert w.changed == ["app.db"]
    assert w.changed_databases + w.cut_short == ["app.db"]
    assert storage.verify(folder)[1] == []
    out = extract(folder, tmp_path / "restored")
    assert (out / "app.db").read_bytes() == expected
    assert (out / "z.txt").read_bytes() == b"after"


@pytest.mark.parametrize("compression", ["gzip", "zstd", "none"])
@pytest.mark.parametrize("damage", ["corrupted", "truncated", "missing"])
def test_verify_catches_damage(tmp_path, source, compression, damage):
    folder, w = backup(tmp_path / "root", source, compression)
    path = folder / w.artifacts[0]["name"]
    data = bytearray(path.read_bytes())
    if damage == "corrupted":
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(data)
    elif damage == "truncated":
        path.write_bytes(data[: len(data) // 2])
    else:
        path.unlink()
    assert storage.verify(folder)[1]


@pytest.mark.parametrize("compression", ["gzip", "zstd"])
def test_verify_reads_the_archive_and_not_only_the_checksum(tmp_path, compression):
    src = tmp_path / "src"
    src.mkdir()
    (src / "big").write_bytes(os.urandom(200_000))
    folder, w = backup(tmp_path / "root", src, compression)
    path = folder / w.artifacts[0]["name"]
    path.write_bytes(path.read_bytes()[:1000])
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["artifacts"][0]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (folder / "manifest.json").write_text(json.dumps(manifest))
    assert storage.verify(folder)[1]


def test_verify_reports_a_damaged_manifest(tmp_path, source):
    folder, _ = backup(tmp_path / "root", source)
    (folder / "manifest.json").write_text("{")
    assert storage.verify(folder)[1]


def test_raw_and_archive_names_cannot_escape_or_overwrite_each_other(tmp_path):
    w = writer(tmp_path / "root")
    for name, data in (("../../evil", b"1"), ("manifest.json", b"2"), ("same.zip", b"3"), ("same.zip", b"4")):
        with w.raw(name) as f:
            f.write(data)
    folder = w.commit("0", "ok")
    listed = [a["name"] for a in storage.read_manifest(folder)["artifacts"]]
    assert len(set(listed)) == 4
    assert all("/" not in n and n != "manifest.json" for n in listed)
    assert [(folder / n).read_bytes() for n in listed] == [b"1", b"2", b"3", b"4"]
    assert storage.verify(folder)[1] == []


def test_two_backups_in_the_same_second_do_not_collide(tmp_path, source, monkeypatch):
    monkeypatch.setattr(storage.time, "strftime", lambda *_: "2026-01-01_000000")
    first, _ = backup(tmp_path / "root", source)
    second, _ = backup(tmp_path / "root", source)
    assert first != second
    assert storage.STAMP.fullmatch(second.name)
    assert storage.verify(first)[1] == []


def make(folder, manifest=True):
    folder.mkdir(parents=True)
    if manifest:
        (folder / "manifest.json").write_text("{}")
    (folder / "file").write_text("precious")
    return folder


def test_delete_backup_removes_a_real_backup(tmp_path):
    folder = make(tmp_path / "sys" / "2026-01-01_000000-2")
    assert storage.delete_backup(tmp_path, "sys", folder.name)
    assert not folder.exists()


@pytest.mark.parametrize("name", ["..", ".", "", "photos", ".partial-2026-01-01_000000", "2026-01-01_000000/..", "2026-01-01"])
def test_delete_backup_refuses_other_names(tmp_path, name):
    make(tmp_path / "sys" / "photos")
    make(tmp_path / "sys" / ".partial-2026-01-01_000000")
    make(tmp_path / "sys" / "2026-01-01_000000")
    (tmp_path / "manifest.json").write_text("{}")
    (tmp_path / "sys" / "manifest.json").write_text("{}")
    assert not storage.delete_backup(tmp_path, "sys", name)
    assert len(list(tmp_path.rglob("file"))) == 3


def test_delete_backup_refuses_a_folder_without_a_manifest(tmp_path):
    folder = make(tmp_path / "sys" / "2026-01-01_000000", manifest=False)
    assert not storage.delete_backup(tmp_path, "sys", folder.name)
    assert (folder / "file").exists()


def test_delete_backup_refuses_a_symlink(tmp_path):
    elsewhere = make(tmp_path / "elsewhere")
    (tmp_path / "sys").mkdir()
    (tmp_path / "sys" / "2026-01-01_000000").symlink_to(elsewhere)
    assert not storage.delete_backup(tmp_path, "sys", "2026-01-01_000000")
    assert (elsewhere / "file").exists()


def test_clear_partials_only_removes_unfinished_backups(tmp_path):
    keep = make(tmp_path / "sys" / "2026-01-01_000000")
    other = make(tmp_path / "sys" / ".partial-mine")
    elsewhere = make(tmp_path / "elsewhere")
    (tmp_path / "sys" / ".partial-2026-01-02_000000").symlink_to(elsewhere)
    partial = make(tmp_path / "sys" / ".partial-2026-01-01_000000")
    assert storage.clear_partials(tmp_path, "sys") == 1
    assert not partial.exists()
    assert all((p / "file").exists() for p in (keep, other, elsewhere))


def test_special_files_do_not_hang_the_backup(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    os.mkfifo(src / "pipe")
    (src / "file").write_text("x")
    folder, _ = backup(tmp_path / "root", src)
    assert names(folder) == ["file"]
    with storage.open_tar(folder / "data.tar.gz") as tar:
        assert all(isinstance(m, tarfile.TarInfo) and m.isreg() for m in tar)
