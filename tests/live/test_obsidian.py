import base64
import hashlib
import json
import os
import subprocess
import tarfile

import httpx
import pytest
from conftest import members, port_of, wait_for
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

pytestmark = pytest.mark.live
USER, PASSWORD = "admin", "couch-test-pw"
PHRASE = "correct horse battery staple ✓"


@pytest.fixture(scope="module")
def couch(containers):
    name = containers("couch", "-e", f"COUCHDB_USER={USER}", "-e", f"COUCHDB_PASSWORD={PASSWORD}", "-p", "127.0.0.1::5984",
                      image="couchdb:3.3.3")
    url = f"http://127.0.0.1:{port_of(name, 5984)}"
    http = httpx.Client(base_url=url, auth=(USER, PASSWORD), timeout=60, trust_env=False)
    wait_for("CouchDB", lambda: http.get("/_up").status_code == 200)
    yield url, http
    http.close()


def bulk(http, db, docs):
    r = http.post(f"/{db}/_bulk_docs", json={"docs": docs})
    r.raise_for_status()
    assert all("error" not in x for x in r.json()), [x for x in r.json() if "error" in x][:3]


def leaf(cid, data):
    return {"_id": cid, "type": "leaf", "data": data}


def note(path, kind, children, **kw):
    return {"_id": path.lower(), "path": path, "type": kind, "children": children, "ctime": 1700000000000, "mtime": 1700000123000,
            "size": 1, "eden": {}, **kw}


class Encrypt:
    """The write side of the v2 ("%=") scheme."""

    def __init__(self, phrase):
        self.salt = os.urandom(32)
        self.master = PBKDF2HMAC(hashes.SHA256(), 32, self.salt, 310_000).derive(phrase.encode())

    def __call__(self, text):
        iv, salt = os.urandom(12), os.urandom(32)
        key = HKDF(hashes.SHA256(), 32, salt=salt, info=b"").derive(self.master)
        return "%=" + base64.b64encode(iv + salt + AESGCM(key).encrypt(iv, text.encode(), None)).decode()


def sync_params(salt):
    return {"_id": "_local/obsidian_livesync_sync_parameters", "type": "sync-parameters", "protocolVersion": 2,
            "pbkdf2salt": base64.b64encode(salt).decode()}


def make_db(http, name):
    http.delete(f"/{name}")
    http.put(f"/{name}").raise_for_status()


def seed_plain(http, name):
    make_db(http, name)
    binary = os.urandom(150_000)
    docs, files = [], {}
    docs += [leaf("h:a1", "# Hello\n"), leaf("h:a2", "second chunk, ünïcode 🎉\n")]
    docs.append(note("Daily Notes/2026 Hello World.md", "plain", ["h:a1", "h:a2"]))
    files["Daily Notes/2026 Hello World.md"] = "# Hello\nsecond chunk, ünïcode 🎉\n".encode()
    parts = [binary[:100_000], binary[100_000:]]
    docs += [leaf(f"h:b{i}", base64.b64encode(p).decode()) for i, p in enumerate(parts)]
    docs.append(note("attachments/photo.png", "newnote", ["h:b0", "h:b1"]))
    files["attachments/photo.png"] = binary
    docs.append(leaf("h:gone", "deleted text"))
    docs.append(note("trash/old.md", "plain", ["h:gone"], deleted=True))
    for i in range(600):
        docs += [leaf(f"h:n{i:04}", f"note number {i}\n"), note(f"Bulk/note {i:04}.md", "plain", [f"h:n{i:04}"])]
        files[f"Bulk/note {i:04}.md"] = f"note number {i}\n".encode()
    bulk(http, name, docs)
    # a second revision, a CouchDB tombstone, and the local documents
    edited = http.get(f"/{name}/{'bulk%2Fnote%200001.md'}").json()
    edited["mtime"] += 5000
    bulk(http, name, [edited])
    bulk(http, name, [{"_id": "tombstone", "type": "plain", "path": "tombstone"}])
    t = http.get(f"/{name}/tombstone").json()
    http.delete(f"/{name}/tombstone", params={"rev": t["_rev"]}).raise_for_status()
    http.put(f"/{name}/_local/obsidian_livesync_sync_parameters", json=sync_params(os.urandom(32))).raise_for_status()
    http.put(f"/{name}/_local/obsidian_livesync_milestone", json={"type": "milestoneinfo", "locked": False}).raise_for_status()
    http.put(f"/{name}/_local/pouchdb-checkpoint", json={"noise": True}).raise_for_status()
    return files


def all_docs(http, name):
    rows = http.get(f"/{name}/_all_docs", params={"include_docs": "true", "attachments": "true"},
                    headers={"Accept": "application/json"}).json()["rows"]
    return {r["id"]: r["doc"] for r in rows}


def local_docs(http, name):
    rows = http.get(f"/{name}/_local_docs", params={"include_docs": "true"}).json()["rows"]
    out = {}
    for r in rows:
        if r["id"].startswith("_local/obsidian"):
            out[r["id"]] = {k: v for k, v in r["doc"].items() if k != "_rev"}
    return out


def restore_as_documented(harness, run, url, target, tmp_path):
    """The steps of Obsidian.restore, run literally."""
    module = harness.app.modules["obsidian"]
    loop = "for f in docs-*.json local.json; do"
    assert loop in module.restore
    assert "--data-binary @security.json" in module.restore
    server = url.replace("http://", f"http://{USER}:{PASSWORD}@")
    work = tmp_path / "restore"
    work.mkdir()
    with tarfile.open(harness.folder(run) / "couchdb.tar.gz") as tar:
        tar.extractall(work, filter="data")
    script = f"""set -e
curl --noproxy '*' -sS -X PUT {server}/{target}
for f in docs-*.json local.json; do
  curl --noproxy '*' -sS -X POST -H 'Content-Type: application/json' \\
    --data-binary @"$f" {server}/{target}/_bulk_docs > /dev/null
done
curl --noproxy '*' -sS -X PUT -H 'Content-Type: application/json' --data-binary @security.json {server}/{target}/_security
"""
    subprocess.run(["bash", "-c", script], cwd=work, check=True, timeout=180, capture_output=True)


def config(url, db, **kw):
    return {"url": url, "user": USER, "password": PASSWORD, "db": db, "notes": True, "passphrase": "", "verify": True, **kw}


def test_backup_and_documented_restore(couch, harness, tmp_path):
    url, http = couch
    files = seed_plain(http, "vault-plain")
    source = all_docs(http, "vault-plain")
    assert len(source) > 1100
    run = harness.good("obsidian", **config(url, "vault-plain"))
    assert run["status"] == "ok", harness.log()

    vault = members(harness.folder(run) / "vault.tar.gz")
    assert sorted(vault) == sorted(files)
    wrong = [p for p in files if hashlib.sha256(vault[p]).digest() != hashlib.sha256(files[p]).digest()]
    assert not wrong

    saved = members(harness.folder(run) / "couchdb.tar.gz")
    ids = [d["_id"] for n, b in saved.items() if n.startswith("docs-") for d in json.loads(b)["docs"]]
    assert len(ids) == len(set(ids)), "paging repeated documents"
    assert set(ids) == set(source)

    restore_as_documented(harness, run, url, "vault-plain-restored", tmp_path)
    back = all_docs(http, "vault-plain-restored")
    assert back.keys() == source.keys()
    assert [i for i in source if source[i] != back[i]] == []
    assert local_docs(http, "vault-plain-restored") == local_docs(http, "vault-plain")
    assert local_docs(http, "vault-plain-restored")["_local/obsidian_livesync_sync_parameters"]["pbkdf2salt"]


def test_large_database_is_split_and_restores(couch, harness, tmp_path):
    """More than BATCH_BYTES (and CouchDB's request limit) of chunks."""
    url, http = couch
    make_db(http, "vault-big")
    for i in range(12):
        bulk(http, "vault-big", [leaf(f"h:big{i:02}", base64.b64encode(os.urandom(750_000)).decode())])
    bulk(http, "vault-big", [note("big.bin", "newnote", [f"h:big{i:02}" for i in range(12)])])
    run = harness.good("obsidian", **config(url, "vault-big"))
    assert len([n for n in members(harness.folder(run) / "couchdb.tar.gz") if n.startswith("docs-")]) > 1
    restore_as_documented(harness, run, url, "vault-big-restored", tmp_path)
    assert all_docs(http, "vault-big-restored").keys() == all_docs(http, "vault-big").keys()


def seed_encrypted(http, name):
    make_db(http, name)
    enc = Encrypt(PHRASE)
    binary = os.urandom(5000)
    docs = [
        leaf("h:+e1", enc("secret ")), leaf("h:+e2", enc("text 🔐\n")),
        note("Plain Path.md", "plain", ["h:+e1", "h:+e2"]),
        leaf("h:+e3", enc(base64.b64encode(binary).decode())),
    ]
    meta = {"path": "Private/Hidden Name ü.bin", "mtime": 1700000999000, "ctime": 1700000000000, "size": len(binary), "children": ["h:+e3"]}
    hidden = note("x", "newnote", [], _id="f:0123456789abcdef", mtime=0, ctime=0, size=0)
    docs.append(hidden | {"path": "/\\:" + enc(json.dumps(meta))})
    # chunks kept inside the note ("eden"), themselves encrypted as one string
    eden = {"h:+eden1": {"data": enc("from eden\n"), "epoch": 1}}
    docs.append(note("Eden.md", "plain", ["h:+eden1"], eden={"h:++encrypted-hkdf": {"data": enc(json.dumps(eden)), "epoch": 999999}}))
    bulk(http, name, docs)
    http.put(f"/{name}/_local/obsidian_livesync_sync_parameters", json=sync_params(enc.salt)).raise_for_status()
    files = {"Plain Path.md": "secret text 🔐\n".encode(), "Private/Hidden Name ü.bin": binary, "Eden.md": b"from eden\n"}
    return files


def test_encrypted_vault_and_restore(couch, harness, tmp_path):
    url, http = couch
    files = seed_encrypted(http, "vault-enc")
    run = harness.good("obsidian", **config(url, "vault-enc", passphrase=PHRASE))
    assert run["status"] == "ok", harness.log()
    assert members(harness.folder(run) / "vault.tar.gz") == files
    restore_as_documented(harness, run, url, "vault-enc-restored", tmp_path)
    assert all_docs(http, "vault-enc-restored") == all_docs(http, "vault-enc")
    assert local_docs(http, "vault-enc-restored") == local_docs(http, "vault-enc")


@pytest.mark.parametrize("phrase", ["", "wrong passphrase"])
def test_encrypted_vault_without_the_right_passphrase(couch, harness, phrase):
    url, http = couch
    seed_encrypted(http, "vault-enc2")
    run = harness.good("obsidian", **config(url, "vault-enc2", passphrase=phrase))
    assert run["status"] == "notice"
    assert "passphrase" in run["message"]
    assert PHRASE not in harness.log()
    ok, message = harness.app.test("obsidian")
    assert ok and "encrypted" in message


def test_wrong_password_and_missing_database(couch, harness):
    url, _ = couch
    r = harness.run("obsidian", **config(url, "nope"))
    assert (r["status"], r["message"]) == ("failed", "CouchDB has no database with that name")
    r = harness.run("obsidian", password="bad-password")
    assert (r["status"], r["message"]) == ("failed", "CouchDB refused the user name or password")


def replicate(http, source, target):
    """Real CouchDB replication, as a device syncing would do."""
    auth = {"Authorization": "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()}
    inside = "http://127.0.0.1:5984"  # as CouchDB sees itself
    r = http.post("/_replicate", json={"source": {"url": f"{inside}/{source}", "headers": auth},
                                       "target": {"url": f"{inside}/{target}", "headers": auth}})
    r.raise_for_status()
    assert r.json()["ok"]


def test_device_that_was_behind_can_carry_on_syncing(couch, harness, tmp_path):
    """A phone synced, the note was edited twice, then the server was lost and restored."""
    url, http = couch
    make_db(http, "vault-hist")
    make_db(http, "device")
    bulk(http, "vault-hist", [leaf("h:v1", "one"), note("a.md", "plain", ["h:v1"])])
    replicate(http, "vault-hist", "device")
    for i in (2, 3):
        doc = http.get("/vault-hist/a.md").json()
        bulk(http, "vault-hist", [leaf(f"h:v{i}", str(i)), doc | {"children": [f"h:v{i}"]}])
    run = harness.good("obsidian", **config(url, "vault-hist"))
    restore_as_documented(harness, run, url, "vault-hist-restored", tmp_path)
    replicate(http, "vault-hist-restored", "device")
    seen = http.get("/device/a.md", params={"conflicts": "true"}).json()
    assert "_conflicts" not in seen, f"the restored history does not join up: {seen['_rev']} conflicts with {seen['_conflicts']}"


def test_unresolved_conflicts_survive(couch, harness, tmp_path):
    url, http = couch
    make_db(http, "vault-conflict")
    versions = [note("a.md", "plain", [f"h:{x}"], _rev=f"1-{x * 32}") for x in ("a", "b")]
    http.post("/vault-conflict/_bulk_docs", json={"new_edits": False, "docs": versions}).raise_for_status()
    bulk(http, "vault-conflict", [leaf("h:a", "mine"), leaf("h:b", "theirs")])
    run = harness.good("obsidian", **config(url, "vault-conflict"))
    restore_as_documented(harness, run, url, "vault-conflict-restored", tmp_path)
    want = http.get("/vault-conflict/a.md", params={"conflicts": "true"}).json()
    got = http.get("/vault-conflict-restored/a.md", params={"conflicts": "true"}).json()
    assert got.get("_conflicts") == want["_conflicts"]


def test_attachments_and_design_documents(couch, harness, tmp_path):
    url, http = couch
    make_db(http, "vault-att")
    old = {"_id": "old.md", "type": "notes", "_attachments": {"data": {"content_type": "text/plain", "data": base64.b64encode(b"old").decode()}}}
    bulk(http, "vault-att", [old, {"_id": "_design/x", "views": {}}])
    run = harness.good("obsidian", **config(url, "vault-att", notes=False))
    restore_as_documented(harness, run, url, "vault-att-restored", tmp_path)
    assert all_docs(http, "vault-att-restored") == all_docs(http, "vault-att")


def test_database_members_after_restore(couch, harness, tmp_path):
    """A non-admin sync user keeps access: security.json is saved, so the steps should load it."""
    url, http = couch
    make_db(http, "vault-sec")
    security = {"members": {"names": ["phone"], "roles": []}, "admins": {"names": [], "roles": []}}
    http.put("/vault-sec/_security", json=security).raise_for_status()
    bulk(http, "vault-sec", [leaf("h:x", "x"), note("a.md", "plain", ["h:x"])])
    run = harness.good("obsidian", **config(url, "vault-sec"))
    assert json.loads(members(harness.folder(run) / "couchdb.tar.gz")["security.json"]) == security
    restore_as_documented(harness, run, url, "vault-sec-restored", tmp_path)
    assert http.get("/vault-sec-restored/_security").json() == security, "the documented steps never load security.json"
