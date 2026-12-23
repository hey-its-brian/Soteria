from urllib.parse import parse_qs, urlsplit

from soteria.modules.base import Context, Field, Module


class Fake(Module):
    id = "fake"
    name = "FAKE"
    order = 999
    fields = [
        Field("url", "Address", default="x", required=True),
        Field("password", "Password", "password"),
    ]
    restore = "Put it back."

    def __init__(self):
        self.files = {"a.txt": b"alpha"}
        self.hook = None

    def test(self, ctx):
        if self.hook:
            self.hook(ctx, None)
        return "fine"

    def backup(self, ctx, out):
        with out.archive("fake") as tar:
            for name, data in self.files.items():
                tar.add_bytes(name, data)
            if self.hook:
                self.hook(ctx, out)
        return "Saved"


def add_fake(app):
    fake = Fake()
    app.modules["fake"] = fake
    app.db.run("INSERT OR IGNORE INTO systems (id, cron, keep_count) VALUES ('fake', '0 3 * * *', 14)")
    return fake


def run(app, sid="fake"):
    rid = app.enqueue(sid, "manual")
    app.db.update("runs", "id", rid, status="running")
    app.perform(sid, rid)
    return app.db.one("SELECT * FROM runs WHERE id = ?", rid)


def context(app, sid, **cfg):
    values = {f.key: f.default for f in app.modules[sid].fields} | cfg
    return Context(app, sid, values)


def folders(app, sid="fake"):
    base = app.root / sid
    return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []


class Request:
    def __init__(self, handler):
        url = urlsplit(handler.path)
        self.method, self.path, self.headers = handler.command, url.path, handler.headers
        self.query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.body = handler.rfile.read(int(handler.headers.get("content-length") or 0))

    @property
    def form(self):
        return {k: v[0] for k, v in parse_qs(self.body.decode()).items()}
