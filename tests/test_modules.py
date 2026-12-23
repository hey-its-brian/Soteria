import json
import os
import subprocess

import pytest
from helpers import context, folders, run

from soteria import dockerctl, storage
from soteria.modules.base import Problem
from soteria.modules.github import GitHub

XML = b"<?xml version='1.0'?>\n<pfsense><version>23.3</version><system><hostname>fw</hostname><domain>lan</domain></system></pfsense>\n"


def contents(app, result):
    """Everything inside a finished run, as {artifact: {member: bytes}}."""
    folder = app.root / result["system"] / result["dir"]
    out = {}
    for a in storage.read_manifest(folder)["artifacts"]:
        if ".tar" in a["name"]:
            with storage.open_tar(folder / a["name"]) as tar:
                out[a["name"].split(".tar")[0]] = {m.name: tar.extractfile(m).read() if m.isreg() else None for m in tar}
        else:
            out[a["name"]] = (folder / a["name"]).read_bytes()
    return out


def setup(app, sid, **cfg):
    app.save_config(sid, cfg)


class FakePfSense:
    """Like the real one, a login lands on the user's first page, which for an admin is the dashboard."""

    def __init__(self, export=XML, may_back_up=True):
        self.export, self.may_back_up = export, may_back_up
        self.token, self.forms, self.signed_in = 0, [], False

    def __call__(self, req):
        if req.method == "POST" and req.form.get("__csrf_magic") != f"tok{self.token}":
            return 403, "CSRF check failed"
        self.token += 1
        csrf = f"<input type='hidden' name='__csrf_magic' value=\"tok{self.token}\" />"
        if req.method == "POST" and req.form.get("login"):
            self.signed_in = (req.form.get("usernamefld"), req.form.get("passwordfld")) == ("admin", "pfsense-pw")
            if self.signed_in:
                return 302, "", {"Location": "/"}
        if not self.signed_in:
            return 200, csrf + '<input name="usernamefld"><input name="passwordfld">'
        if req.method == "POST" and req.form.get("download"):
            self.forms.append(req.form)
            return 200, self.export
        if req.path != "/diag_backup.php":
            return 200, csrf + "Dashboard"
        if not self.may_back_up:
            return 302, "", {"Location": "/"}
        return 200, csrf + '<select name="backuparea"></select>'


def test_pfsense_signs_in_and_downloads_the_config(app, serve):
    fw = FakePfSense()
    setup(app, "pfsense", url=serve(fw), password="pfsense-pw", rrd=False, extra=True, ssh_keys=False)
    result = run(app, "pfsense")
    assert result["status"] == "ok", result["message"]
    assert contents(app, result)["pfsense"] == {"config.xml": XML}
    (form,) = fw.forms
    assert form["donotbackuprrd"] == "yes" and form["backupdata"] == "yes" and "backupssh" not in form


def test_pfsense_follows_a_redirect_to_another_address(app, serve):
    fw = serve(FakePfSense())
    front = serve(lambda req: (301, "", {"Location": fw + req.path}))
    setup(app, "pfsense", url=front, password="pfsense-pw")
    result = run(app, "pfsense")
    assert result["status"] == "ok", result["message"]


def test_pfsense_says_when_the_user_lacks_the_privilege(app, serve):
    setup(app, "pfsense", url=serve(FakePfSense(may_back_up=False)), password="pfsense-pw")
    result = run(app, "pfsense")
    assert result["status"] == "failed" and "privilege" in result["message"]


@pytest.mark.parametrize(
    ("password", "export"),
    [("wrong", XML), ("pfsense-pw", XML[:60]), ("pfsense-pw", b"<html>error</html>")],
    ids=["bad password", "truncated config", "not a config"],
)
def test_pfsense_problems_fail_the_run_and_save_nothing(app, serve, password, export):
    setup(app, "pfsense", url=serve(FakePfSense(export)), password=password)
    assert run(app, "pfsense")["status"] == "failed"
    assert folders(app, "pfsense") == []


def frigate(config, status=200):
    def handle(req):
        if req.path == "/api/login":
            return (200 if json.loads(req.body)["password"] == "nvr-pass" else 401), ""
        if req.path == "/api/version":
            return 200, "0.15.0\n"
        return status, config

    return handle


YAML = 'mqtt:\n  host: "broker"\ncameras:\n  door: {}\n'


@pytest.mark.parametrize("body", [YAML, json.dumps(YAML)], ids=["plain text", "JSON string"])
def test_frigate_saves_the_config_however_it_is_sent(app, serve, body):
    setup(app, "frigate", url=serve(frigate(body)), user="admin", password="nvr-pass")
    result = run(app, "frigate")
    assert result["status"] == "ok", result["message"]
    assert contents(app, result)["frigate"] == {"config.yml": YAML.encode()}


@pytest.mark.parametrize(
    "handler", [frigate("<html>Not Frigate</html>"), frigate(YAML, status=401), frigate(YAML, status=500)], ids=["web page", "401", "500"]
)
def test_frigate_bad_answers_fail(app, serve, handler):
    setup(app, "frigate", url=serve(handler))
    assert run(app, "frigate")["status"] == "failed"
    assert folders(app, "frigate") == []


BOOKMARKS = {
    "roots": {
        "bookmark_bar": {"type": "folder", "name": "Bar", "children": [
            {"type": "url", "name": 'A <b> & "q"', "url": "https://e.test/?a=1&b=2", "date_added": "13300000000000000"},
            {"type": "folder", "name": "Inner", "children": [{"type": "url", "name": "B", "url": "https://b.test/"}]},
        ]},
        "other": {"type": "folder", "name": "Other", "children": []},
    }
}


def brave_folder(tmp_path):
    root = tmp_path / "brave"
    (root / "Default").mkdir(parents=True)
    (root / "Default" / "Bookmarks").write_text(json.dumps(BOOKMARKS))
    (root / "Local State").write_text(json.dumps({"profile": {"info_cache": {"Default": {"name": "Me"}}}}))
    return root


def test_brave_folder_mode_exports_importable_html_and_the_original(app, tmp_path):
    root = brave_folder(tmp_path)
    setup(app, "brave", source="folder", path=str(root))
    result = run(app, "brave")
    assert result["status"] == "ok", result["message"]
    files = contents(app, result)["brave-bookmarks"]
    assert files["Default/Bookmarks"] == (root / "Default" / "Bookmarks").read_bytes()
    page = files["Default/bookmarks.html"].decode()
    assert page.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>")
    assert '<A HREF="https://e.test/?a=1&amp;b=2" ADD_DATE="1655526400">A &lt;b&gt; &amp; &quot;q&quot;</A>' in page
    assert 'PERSONAL_TOOLBAR_FOLDER="true">Bar' in page
    assert page.count("<DT><A ") == 2 and page.count("<DL><p>") == page.count("</DL><p>") == 3


@pytest.mark.parametrize("text", ['{"roots": {', "{}"])
def test_brave_half_written_bookmarks_fail(app, tmp_path, text):
    root = brave_folder(tmp_path)
    (root / "Default" / "Bookmarks").write_text(text)
    setup(app, "brave", source="folder", path=str(root))
    assert run(app, "brave")["status"] == "failed"


def tree(base, files):
    for rel, text in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    return base


def test_unraid_config_writes_the_disk_layout(app, tmp_path):
    boot = tree(tmp_path / "config", {"ident.cfg": "NAME=tower", "shares/media.cfg": "x"})
    state = tree(tmp_path / "emhttp", {
        "var.ini": 'NAME="tower"\nversion="7.0.0"\n',
        "disks.ini": '["parity"]\nid="WDC_PARITY"\nsize="100"\nfsType="auto"\nstatus="DISK_OK"\n["disk1"]\nid=""\n',
        "monitor.sock": "x",
    })
    setup(app, "unraid-config", path=str(boot), state=str(state), libvirt=str(tmp_path / "none"))
    result = run(app, "unraid-config")
    assert result["status"] == "ok", result["message"]
    files = contents(app, result)["unraid-config"]
    summary = files["SYSTEM.md"].decode()
    assert "- Server: tower" in summary and "7.0.0" in summary
    assert "| parity | WDC_PARITY | 100 | auto | DISK_OK |" in summary
    assert "disk1" not in summary
    assert files["config/shares/media.cfg"] == b"x"
    assert "emhttp/monitor.sock" not in files


def test_unraid_config_refuses_a_wrong_folder(app, tmp_path):
    setup(app, "unraid-config", path=str(tree(tmp_path / "wrong", {"a": "b"})), state="", libvirt="")
    assert run(app, "unraid-config")["status"] == "failed"


def appdata(tmp_path):
    return tree(tmp_path / "appdata", {
        "plex/settings.xml": "s", "plex/Plex Media Server/Cache/big": "c", "sonarr/config.xml": "x", "skipme/f": "f", "loose.txt": "l",
    })


def test_appdata_without_docker_makes_one_archive_per_app(app, tmp_path):
    setup(app, "unraid-appdata", path=str(appdata(tmp_path)), skip="SkipMe", exclude="plex/Plex Media Server/Cache")
    result = run(app, "unraid-appdata")
    assert result["status"] == "ok", result["message"]
    archives = contents(app, result)
    assert set(archives) == {"plex", "sonarr", "_loose-files"}
    assert archives["plex"]["plex/settings.xml"] == b"s"
    assert not any("Cache/big" in n for n in archives["plex"])
    assert archives["_loose-files"] == {"loose.txt": b"l"}


def test_appdata_missing_listed_folder_is_a_notice(app, tmp_path):
    setup(app, "unraid-appdata", path=str(appdata(tmp_path)), only="sonarr\ngone")
    result = run(app, "unraid-appdata")
    assert result["status"] == "notice"
    assert set(contents(app, result)) == {"sonarr"}


def test_appdata_does_not_copy_the_backup_folder_into_itself(app, tmp_path):
    root = appdata(tmp_path)
    app.db.set("backup_dir", str(root / "soteria-backups"))
    setup(app, "unraid-appdata", path=str(root), only="soteria-backups\nsonarr")
    run(app, "unraid-appdata")
    result = run(app, "unraid-appdata")
    assert not any(n.startswith("soteria-backups/") for n in contents(app, result).get("soteria-backups", {}))


def test_appdata_asked_to_stop_containers_without_docker_fails(app, tmp_path):
    setup(app, "unraid-appdata", path=str(appdata(tmp_path)), stop=True)
    result = run(app, "unraid-appdata")
    assert result["status"] == "failed" and "Docker socket" in result["message"]
    assert folders(app, "unraid-appdata") == []


def test_appdata_restarts_the_container_when_copying_fails(app, tmp_path, monkeypatch):
    root = appdata(tmp_path)
    actions = []
    monkeypatch.setattr(dockerctl, "available", lambda: True)
    monkeypatch.setattr(dockerctl, "running", lambda: [
        {"id": "me", "name": "soteria", "self": True, "mounts": [("/mnt/user/appdata", str(root))]},
        {"id": "p", "name": "plex", "self": False, "mounts": [("/mnt/cache/appdata/plex", "/config")]},
    ])
    monkeypatch.setattr(dockerctl, "stop", lambda cid: actions.append(("stop", cid)))
    monkeypatch.setattr(dockerctl, "start", lambda cid: actions.append(("start", cid)))

    def disk_full(*args, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage.Archive, "add_tree", disk_full)
    setup(app, "unraid-appdata", path=str(root), only="plex", stop=True)
    assert run(app, "unraid-appdata")["status"] == "failed"
    assert actions == [("stop", "p"), ("start", "p")]
    assert app.db.all("SELECT * FROM stopped_containers") == []


def test_backup_with_no_readable_file_does_not_replace_the_good_one(app, tmp_path, monkeypatch):
    root = appdata(tmp_path)
    setup(app, "unraid-appdata", path=str(root), only="sonarr")
    app.db.update("systems", "id", "unraid-appdata", keep_count=1)
    good = run(app, "unraid-appdata")

    def refuse(path, mode="r", *args, **kw):
        if str(path).startswith(str(root)):
            raise PermissionError(13, "Permission denied")
        return open(path, mode, *args, **kw)

    monkeypatch.setattr(storage, "open", refuse, raising=False)
    result = run(app, "unraid-appdata")
    assert result["status"] == "failed"
    assert good["dir"] in folders(app, "unraid-appdata")


def test_file_truncated_while_copied_is_not_reported_as_ok(app, tmp_path, monkeypatch):
    root = tree(tmp_path / "appdata", {"app/settings.json": "A" * 100})
    real = storage._SteadyReader.read

    def read(self, n=-1):
        os.truncate(root / "app" / "settings.json", 10)
        return real(self, n)

    monkeypatch.setattr(storage._SteadyReader, "read", read)
    setup(app, "unraid-appdata", path=str(root))
    assert run(app, "unraid-appdata")["status"] != "ok"


def git(*args, cwd):
    env = os.environ | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout


def repository(path, text="hello"):
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    (path / "README").write_text(text)
    git("add", ".", cwd=path)
    git("commit", "-qm", "one", cwd=path)
    git("tag", "v1", cwd=path)
    git("branch", "side", cwd=path)
    return path


def github_api(repos, issues=()):
    def handle(req):
        if req.headers["authorization"] != "Bearer ghp_testtoken":
            return 401, {}
        if req.path == "/user":
            return 200, {"login": "me"}
        if req.path == "/user/repos":
            page = int(req.query["page"])
            return 200, repos[(page - 1) * 100 : page * 100]
        if req.path.endswith("/issues"):
            return 200, list(issues)
        return 200, []

    return handle


def repo(name, url, **kw):
    return {"name": name, "full_name": f"me/{name}", "clone_url": str(url), "private": True, "fork": False, "archived": False,
            "has_issues": True, "has_wiki": False} | kw


def github(app, serve, monkeypatch, repos, token="ghp_testtoken", **kw):
    monkeypatch.setattr(GitHub, "API", serve(github_api(repos, **kw)))
    setup(app, "github", token=token)


def test_github_bundles_every_branch_and_tag_and_restores(app, serve, monkeypatch, tmp_path):
    source = repository(tmp_path / "src")
    empty = tmp_path / "empty"
    empty.mkdir()
    git("init", "-q", "--bare", cwd=empty)
    repos = [repo("tool", source), repo("blank", empty), repo("forked", "/nope", fork=True)]
    github(app, serve, monkeypatch, repos, issues=[{"number": 1, "title": "bug"}])
    result = run(app, "github")
    assert result["status"] == "ok", result["message"]
    assert "Saved 1 repositories, 1 empty" in result["message"]
    bundle = app.root / "github" / result["dir"] / "tool.bundle"
    git("clone", "-q", "--mirror", str(bundle), str(tmp_path / "restored"), cwd=tmp_path)
    refs = git("for-each-ref", "--format=%(refname)", cwd=tmp_path / "restored").split()
    assert {"refs/heads/main", "refs/heads/side", "refs/tags/v1"} <= set(refs)
    assert json.loads(contents(app, result)["details"]["tool.json"])["issues"] == [{"number": 1, "title": "bug"}]
    stored = json.dumps(app.db.all("SELECT * FROM logs"))
    assert "ghp_testtoken" not in stored
    for path in (app.config_dir / "cache").rglob("*"):
        if path.is_file():
            assert b"ghp_testtoken" not in path.read_bytes()

    (source / "new").write_text("n")
    git("add", ".", cwd=source)
    git("commit", "-qm", "two", cwd=source)
    second = run(app, "github")
    git("clone", "-q", str(app.root / "github" / second["dir"] / "tool.bundle"), str(tmp_path / "again"), cwd=tmp_path)
    assert (tmp_path / "again" / "new").read_text() == "n"


def test_github_one_broken_repository_is_a_notice(app, serve, monkeypatch, tmp_path):
    github(app, serve, monkeypatch, [repo("good", repository(tmp_path / "src")), repo("bad", tmp_path / "gone")])
    result = run(app, "github")
    assert result["status"] == "notice" and "bad" in result["message"]
    assert "good.bundle" in contents(app, result)


def test_github_all_repositories_broken_is_a_failure(app, serve, monkeypatch, tmp_path):
    github(app, serve, monkeypatch, [repo("bad", tmp_path / "gone")])
    assert run(app, "github")["status"] == "failed"
    assert folders(app, "github") == []


@pytest.mark.parametrize(("repos", "token"), [([], "ghp_testtoken"), ([], "expired-token")])
def test_github_without_repositories_or_with_a_bad_token_fails(app, serve, monkeypatch, repos, token):
    github(app, serve, monkeypatch, repos, token=token)
    assert run(app, "github")["status"] == "failed"


def test_every_module_reports_missing_settings_and_has_a_usable_schedule(app):
    from soteria import schedule

    for sid, module in app.modules.items():
        assert schedule.valid(module.cron), sid
        assert module.keep_count >= 1
        ctx = context(app, sid)
        assert module.missing(ctx.cfg) == module.missing(app.config(sid))


def test_missing_source_folder_is_a_clear_problem(app, tmp_path):
    with pytest.raises(Problem, match="does not exist"):
        app.modules["unraid-boot"].test(context(app, "unraid-boot", path=str(tmp_path / "no")))


