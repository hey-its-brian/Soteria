"""Reading notes out of an Obsidian Self-hosted LiveSync database.

Port of the read path in DECK//OS (components/deck_sync). A note is a document
that lists chunk ids; the chunks hold the text. With end-to-end encryption
("v2"), every chunk is

    "%=" + base64(iv 12 | salt 32 | AES-256-GCM ciphertext and tag)

under HKDF-SHA256(master, salt), where the master key is PBKDF2-SHA256 of the
passphrase and a salt kept in _local/obsidian_livesync_sync_parameters. With
path obfuscation the path, times and chunk list are one encrypted JSON string
after the prefix "/\\:".
"""

import base64
import binascii
import json

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

NOTE_TYPES = ("plain", "newnote", "notes")
META_PREFIX = "/\\:"
EDEN_KEY = "h:++encrypted-hkdf"
COMPRESSED = "\x0eLZ\x1d"
INTERNAL = ("h:", "i:", "ix:", "ps:", "_")


class Unreadable(Exception):
    pass


class Cipher:
    def __init__(self, passphrase: str, salt_b64: str):
        kdf = PBKDF2HMAC(hashes.SHA256(), 32, base64.b64decode(salt_b64), 310_000)
        self._master = kdf.derive(passphrase.encode())

    def decrypt(self, text: str) -> str:
        if not text.startswith("%="):
            raise Unreadable("it uses an older encryption format")
        try:
            raw = base64.b64decode(text[2:])
            key = HKDF(hashes.SHA256(), 32, salt=raw[12:44], info=b"").derive(self._master)
            return AESGCM(key).decrypt(raw[:12], raw[44:], None).decode()
        except (InvalidTag, ValueError):
            raise Unreadable("the passphrase does not fit") from None


def is_note(doc: dict) -> bool:
    if str(doc.get("_id", "")).startswith(INTERNAL) or doc.get("type") not in NOTE_TYPES:
        return False
    return not (doc.get("deleted") or doc.get("_deleted"))


def safe_path(path: str) -> str | None:
    """A path inside the vault, or None if it points anywhere else."""
    path = path.replace("\\", "/")
    parts = path.split("/")
    if not path or path.startswith("/") or "\0" in path or any(p in ("", ".", "..") for p in parts):
        return None
    return path


def read_note(doc: dict, chunk, cipher: Cipher | None) -> tuple[str, bytes, float]:
    """Rebuild one note. `chunk(id)` returns a chunk document or None.

    Returns (path, content, modified time in seconds).
    """

    def opened(text: str) -> str:
        if text.startswith("%"):
            if cipher is None:
                raise Unreadable("it is encrypted and no passphrase is set")
            text = cipher.decrypt(text)
        if text.startswith(COMPRESSED):
            raise Unreadable("it uses LiveSync's data compression")
        return text

    path, children, mtime = doc.get("path") or doc["_id"], doc.get("children"), doc.get("mtime") or 0
    if path.startswith(META_PREFIX):
        meta = json.loads(opened(path[len(META_PREFIX):]))
        path, children, mtime = meta["path"], meta.get("children") or children, meta.get("mtime") or 0
    clean = safe_path(path)
    if clean is None:
        raise Unreadable("its path is not a normal vault path")

    if not isinstance(children, list):  # the oldest format keeps the text in the note itself
        data = doc.get("data", "")
        pieces = [opened(p) for p in (data if isinstance(data, list) else [data])]
    else:
        eden = doc.get("eden") or {}
        if EDEN_KEY in eden:
            eden = json.loads(opened(eden[EDEN_KEY]["data"]))
        pieces = []
        for cid in children:
            c = chunk(cid) or eden.get(cid)
            if c is None:
                raise Unreadable("part of it is missing from the database")
            pieces.append(opened(c["data"]))

    if doc.get("type") == "newnote":
        try:
            content = b"".join(base64.b64decode(p) for p in pieces)
        except binascii.Error:
            raise Unreadable("its content is damaged") from None
    else:
        content = "".join(pieces).encode("utf-8", "surrogatepass")
    return clean, content, mtime / 1000
