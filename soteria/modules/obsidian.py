import json
from urllib.parse import quote

from ..livesync import Cipher, Unreadable, is_note, read_note
from .base import Field, Module, Problem, client

PAGE = 500
BATCH_BYTES = 6 * 1024 * 1024  # CouchDB refuses request bodies over 8 MB by default


class Obsidian(Module):
    id = "obsidian"
    name = "OBSIDIAN"
    icon = "obsidian"
    hotkey = "O"
    order = 50
    about = "Your vault from Self-hosted LiveSync"
    cron = "45 2 * * *"
    fields = [
        Field("url", "CouchDB address", required=True, help="For example http://192.168.1.10:5984"),
        Field("user", "User name", required=True),
        Field("password", "Password", "password", required=True),
        Field("db", "Database", default="obsidiandb", required=True),
        Field("notes", "Also save the vault as normal files", "bool", True, help="Notes and attachments you can open without LiveSync."),
        Field("passphrase", "End-to-end encryption passphrase", "password", when={"notes": True},
              help="Only needed for the normal files, and only if encryption is on in LiveSync. The database copy never needs it."),
        Field("verify", "Check certificate", "bool", True),
    ]
    restore = """\
**Just the notes:** unpack `vault.tar.gz` and open the folder as a vault in Obsidian.

**The whole LiveSync database**, so devices carry on syncing:

1. Unpack `couchdb.tar.gz`.
2. Create the empty database: `curl -X PUT http://user:pass@server:5984/obsidiandb`
3. Load every file, in any order:

       for f in docs-*.json local.json; do
         curl -X POST -H 'Content-Type: application/json' \\
           --data-binary @"$f" http://user:pass@server:5984/obsidiandb/_bulk_docs > /dev/null
       done

4. Put back who may use the database:

       curl -X PUT -H 'Content-Type: application/json' --data-binary @security.json \\
         http://user:pass@server:5984/obsidiandb/_security

`local.json` holds LiveSync's encryption salt. Without it an encrypted vault cannot be read, so do not leave it out.
"""

    def _http(self, ctx):
        c = ctx.cfg
        return client(ctx, c["url"], c["verify"], auth=(c["user"], c["password"]))

    @staticmethod
    def _get(http, path, **params):
        r = http.get(path, params=params, timeout=300)
        if r.status_code == 401:
            raise Problem("CouchDB refused the user name or password")
        if r.status_code == 403:
            raise Problem("This CouchDB user may not read that database")
        if r.status_code == 404:
            raise Problem("CouchDB has no database with that name")
        if r.status_code != 200:
            raise Problem(f"CouchDB answered HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise Problem("The answer does not look like CouchDB. Check the address.") from None

    def _path(self, ctx):
        return "/" + quote(ctx.cfg["db"], safe="")

    def test(self, ctx):
        with self._http(ctx) as http:
            info = self._get(http, self._path(ctx))
            local = self._local(http, self._path(ctx))
        kind = "encrypted" if self._salt(local) else "not encrypted"
        if self._salt(local) and ctx.cfg["notes"] and not ctx.cfg["passphrase"]:
            kind += "; add the passphrase to also save normal files"
        return f"Connected. {info.get('doc_count', 0)} documents, {kind}."

    def _local(self, http, base):
        rows = self._get(http, f"{base}/_local_docs", include_docs="true")["rows"]
        # PouchDB replication checkpoints are noise; only LiveSync's own documents matter.
        return [r["doc"] for r in rows if r["id"].startswith("_local/obsidian") or r["id"].startswith("_local/obsydian")]

    @staticmethod
    def _salt(local) -> str:
        return next((d.get("pbkdf2salt") or "" for d in local if d["_id"] == "_local/obsidian_livesync_sync_parameters"), "")

    def _pages(self, ctx, http, base):
        """Every document with its revision history and unresolved conflicts, the way replication copies them."""
        args = {"include_docs": "true", "conflicts": "true", "limit": PAGE}
        while True:
            ctx.check()
            rows = self._get(http, f"{base}/_all_docs", **args)["rows"]
            want = [
                {"id": r["id"], "rev": rev}
                for r in rows if r.get("doc")
                for rev in [r["doc"]["_rev"], *sorted(r["doc"].get("_conflicts", []))]
            ]
            winners = {(w["id"], w["rev"]) for w in want} - {
                (r["id"], rev) for r in rows if r.get("doc") for rev in r["doc"].get("_conflicts", [])
            }
            if want:
                r = http.post(f"{base}/_bulk_get", params={"revs": "true", "attachments": "true"}, json={"docs": want}, timeout=300)
                if r.status_code != 200:
                    raise Problem(f"CouchDB answered HTTP {r.status_code} while reading documents")
                docs = [d["ok"] for item in r.json()["results"] for d in item["docs"] if "ok" in d]
                if len(docs) != len(want):
                    raise Problem(f"CouchDB returned {len(docs)} of {len(want)} documents")
                yield [(d, (d["_id"], d["_rev"]) in winners) for d in docs]
            if len(rows) < PAGE:
                return
            args |= {"startkey": json.dumps(rows[-1]["key"]), "skip": 1}

    def backup(self, ctx, out):
        base, total, notes = self._path(ctx), 0, []
        spool = out.partial / ".chunks"
        index: dict[str, tuple[int, int]] = {}  # chunk id -> place in the spool file
        try:
            with self._http(ctx) as http, open(spool, "wb") as chunks, out.archive("couchdb") as tar:
                info = self._get(http, base)
                local = self._local(http, base)
                batch, size, n = [], 0, 0

                def flush():
                    nonlocal batch, size, n
                    if batch:
                        n += 1
                        tar.add_bytes(f"docs-{n:05}.json", b'{"new_edits":false,"docs":[' + b",".join(batch) + b"]}")
                        batch, size = [], 0

                for docs in self._pages(ctx, http, base):
                    for doc, current in docs:
                        raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass")
                        if size + len(raw) > BATCH_BYTES:
                            flush()
                        batch.append(raw)
                        size += len(raw)
                        total += 1
                        if not ctx.cfg["notes"] or not current:
                            continue
                        if doc.get("type") == "leaf":
                            index[doc["_id"]] = (chunks.tell(), len(raw))
                            chunks.write(raw)
                        elif is_note(doc):
                            notes.append(doc)
                    ctx.app.progress(ctx.run_id, f"{total} of {info.get('doc_count', '?')} documents")
                flush()
                for d in local:
                    d.pop("_rev", None)
                tar.add_bytes("local.json", json.dumps({"docs": local}).encode())
                tar.add_bytes("security.json", json.dumps(self._get(http, f"{base}/_security")).encode())
            out.info["documents"] = total
            if total == 0:
                raise Problem("The database is empty")
            saved = self._vault(ctx, out, spool, index, notes, self._salt(local)) if ctx.cfg["notes"] else 0
        finally:
            spool.unlink(missing_ok=True)
        return f"Saved {total} database documents" + (f" and {saved} vault files" if saved else "")

    def _vault(self, ctx, out, spool, index, notes, salt) -> int:
        phrase = ctx.cfg["passphrase"]
        if salt and not phrase and any("%=" in str(d.get("path", "")) for d in notes):
            ctx.note("The vault is encrypted and no passphrase is set, so only the database copy was saved")
            return 0
        cipher = Cipher(phrase, salt) if phrase and salt else None
        problems: dict[str, int] = {}
        seen, saved = set(), 0
        with open(spool, "rb") as f, out.archive("vault") as tar:

            def chunk(cid):
                place = index.get(cid)
                if place is None:
                    return None
                f.seek(place[0])
                return json.loads(f.read(place[1]))

            for doc in notes:
                ctx.check()
                try:
                    path, content, mtime = read_note(doc, chunk, cipher)
                except (Unreadable, KeyError, TypeError, ValueError) as e:
                    why = str(e) if isinstance(e, Unreadable) else "its format is not known"
                    problems[why] = problems.get(why, 0) + 1
                    ctx.debug(f"Vault file {doc.get('path', doc['_id'])[:200]} was not extracted: {why}")
                    continue
                if path in seen:
                    continue
                seen.add(path)
                tar.add_bytes(path, content, mtime or None)
                saved += 1
        for why, n in problems.items():
            ctx.note(f"{n} vault file{'s' if n != 1 else ''} could not be saved as normal files because {why}. The database copy is complete.")
        return saved
