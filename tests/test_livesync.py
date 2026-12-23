import base64
import json
import os

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from soteria.livesync import EDEN_KEY, META_PREFIX, Cipher, Unreadable, is_note, read_note, safe_path

# Produced by the LiveSync plugin's own code (tab5-cyberdeck/sim/ls_vectors.h).
PASS = "correct horse battery staple"
SALT_B64 = "AAcOFRwjKjE4P0ZNVFtiaXB3foWMk5qhqK+2vcTL0tk="
ENCRYPTED = "%=q++bOAKEcdNzknxhbtPm99nHzkxr2dutVJWcw4IGAPM2/+j+Jr3rsdY/Gw/cu3YwASd3JoRsYIB/7+E4HA6O2uih7OFHIpxB8SWCYzC47QlhVtIr"
ROUNDTRIP = "The quick brown fox \U0001f600"


@pytest.fixture(scope="module")
def cipher():
    return Cipher(PASS, SALT_B64)


def seal(cipher, text):
    iv, salt = os.urandom(12), os.urandom(32)
    key = HKDF(hashes.SHA256(), 32, salt=salt, info=b"").derive(cipher._master)
    return "%=" + base64.b64encode(iv + salt + AESGCM(key).encrypt(iv, text.encode(), None)).decode()


def note(**kw):
    return {"_id": "n", "type": "plain", "path": "a.md", "children": ["h:1"], "mtime": 5000} | kw


def chunks(**kw):
    return {f"h:{k[1:]}": {"data": v} for k, v in kw.items()}.get


def test_decrypts_what_the_plugin_encrypted(cipher):
    assert cipher.decrypt(ENCRYPTED) == ROUNDTRIP


def test_wrong_passphrase_is_reported_not_garbled():
    with pytest.raises(Unreadable, match="passphrase"):
        Cipher("wrong horse", SALT_B64).decrypt(ENCRYPTED)


@pytest.mark.parametrize("text", ["%=", "%=AAAA", "%=not base64!", "%~old", ENCRYPTED[:-8]])
def test_damaged_or_old_ciphertext_is_unreadable(cipher, text):
    with pytest.raises(Unreadable):
        cipher.decrypt(text)


def test_chunks_are_joined_in_order():
    path, content, mtime = read_note(note(children=["h:2", "h:1"]), chunks(c1="world", c2="hello "), None)
    assert (path, content, mtime) == ("a.md", b"hello world", 5.0)


def test_newnote_chunks_are_base64_decoded_one_by_one():
    parts = [base64.b64encode(p).decode() for p in (b"\x00\x01", b"\xff\xfe\xfd")]
    doc = note(type="newnote", children=["h:1", "h:2"])
    assert read_note(doc, chunks(c1=parts[0], c2=parts[1]), None)[1] == b"\x00\x01\xff\xfe\xfd"
    with pytest.raises(Unreadable):
        read_note(doc, chunks(c1=parts[0], c2="abc"), None)


def test_missing_chunk_is_an_error_not_a_shortened_note():
    with pytest.raises(Unreadable, match="missing"):
        read_note(note(children=["h:1", "h:2"]), chunks(c1="only half"), None)


def test_encrypted_chunks_and_path_metadata(cipher):
    meta = {"path": "folder/secret.md", "children": ["h:1"], "mtime": 7000}
    doc = {"_id": "f:abc", "type": "plain", "path": META_PREFIX + seal(cipher, json.dumps(meta)), "children": [], "mtime": 0}
    path, content, mtime = read_note(doc, chunks(c1=ENCRYPTED), cipher)
    assert (path, content.decode(), mtime) == ("folder/secret.md", ROUNDTRIP, 7.0)
    with pytest.raises(Unreadable):
        read_note(doc, chunks(c1=ENCRYPTED), None)


def test_chunks_kept_inside_the_note_are_used(cipher):
    inline = {EDEN_KEY: {"data": seal(cipher, json.dumps({"h:1": {"data": "young"}}))}}
    assert read_note(note(eden=inline), lambda _: None, cipher)[1] == b"young"


@pytest.mark.parametrize("path", ["../x", "a/../../x", "/etc/passwd", "a\\..\\..\\x", "a//b", "a/./b", "", "a\0b", "a/"])
def test_paths_outside_the_vault_are_refused(path):
    assert safe_path(path) is None


@pytest.mark.parametrize("path", ["../x", "/etc/cron.d/x"])
def test_traversal_in_plain_and_encrypted_paths_is_refused(cipher, path):
    with pytest.raises(Unreadable):
        read_note(note(path=path), chunks(c1="x"), None)
    hidden = META_PREFIX + seal(cipher, json.dumps({"path": path, "children": ["h:1"]}))
    with pytest.raises(Unreadable):
        read_note(note(path=hidden), chunks(c1="x"), cipher)


def test_only_live_notes_count():
    assert is_note(note())
    for doc in (note(deleted=True), note(_deleted=True), note(type="leaf"), note(_id="h:abc"), note(_id="i:.obsidian/x"), note(_id="_design/x")):
        assert not is_note(doc)
