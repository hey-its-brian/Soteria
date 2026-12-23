"""HTTP and SSH clients whose activity lands in the debug log."""

import base64
import io
import time

import httpx
import paramiko


class Problem(Exception):
    """A failure with a message written for the person reading the log."""


def explain(e: Exception, what: str) -> str:
    """Turn a network exception into a sentence."""
    text = str(e)
    if isinstance(e, (httpx.UnsupportedProtocol, httpx.InvalidURL)):
        return f"The address for {what} is not valid. It should start with http:// or https://"
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return f"{what} uses a certificate that is not trusted. If it is self-signed, turn off 'Check certificate'."
    if isinstance(e, (httpx.TimeoutException, TimeoutError)):
        return f"{what} did not answer in time"
    if "Connection refused" in text:
        return f"{what} refused the connection. Check the address and port, and that it is running."
    if any(s in text for s in ("Name or service not known", "No address associated", "name resolution")):
        return f"The name in the address for {what} was not found. Try its IP address."
    if isinstance(e, (httpx.ConnectError, OSError)):
        return f"Could not connect to {what}: {text or type(e).__name__}"
    return f"{what}: {text or type(e).__name__}"


def client(ctx, base_url: str = "", verify: bool = True, **kw) -> httpx.Client:
    started = {}

    def on_request(r):
        started[id(r)] = time.monotonic()

    def on_response(r):
        ms = (time.monotonic() - started.pop(id(r.request), time.monotonic())) * 1000
        ctx.debug(f"{r.request.method} {r.request.url.copy_with(query=None)} -> {r.status_code} ({ms:.0f} ms)")

    return httpx.Client(
        base_url=base_url.strip().rstrip("/"),
        verify=verify,
        timeout=httpx.Timeout(60, connect=15),
        event_hooks={"request": [on_request], "response": [on_response]},
        **kw,
    )


def download(ctx, http: httpx.Client, url: str, out, **kw) -> int:
    size = 0
    with http.stream("GET", url, **kw) as r:
        if r.status_code != 200:
            raise Problem(f"The download was refused (HTTP {r.status_code})")
        for chunk in r.iter_bytes(1024 * 1024):
            ctx.check()
            out.write(chunk)
            size += len(chunk)
        expected = r.headers.get("content-length")
        if expected and "content-encoding" not in r.headers and int(expected) != size:
            raise Problem(f"The download stopped early: {size} of {expected} bytes")
    return size


# ---- SSH -------------------------------------------------------------------


def public_key(db, box) -> str:
    """Soteria's own SSH key, made on first use. Returns the public half."""
    sealed = db.get("ssh_key")
    if not sealed:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
        sealed = box.seal(pem.decode())
        db.set("ssh_key", sealed)
    key = paramiko.Ed25519Key.from_private_key(io.StringIO(box.open(sealed)))
    return f"{key.get_name()} {key.get_base64()} soteria"


class _RememberHost(paramiko.MissingHostKeyPolicy):
    """Trust a server the first time, then insist on the same key."""

    def __init__(self, ctx, name):
        self.ctx, self.name = ctx, name

    def missing_host_key(self, _client, _hostname, key):
        db = self.ctx.db
        known = db.one("SELECT * FROM ssh_hosts WHERE host = ?", self.name)
        if known is None:
            db.run("INSERT INTO ssh_hosts VALUES (?, ?, ?)", self.name, key.get_name(), key.get_base64())
            self.ctx.notice(f"First connection to {self.name}: its SSH host key is now remembered")
        elif known["key"] != key.get_base64():
            raise Problem(
                f"The SSH host key of {self.name} has changed. If you reinstalled that machine, "
                "forget the old key in SETTINGS > SSH and try again."
            )


def ssh(ctx, host: str, port: int, user: str, password: str = "") -> paramiko.SSHClient:
    name = f"{host}:{port}"
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(_RememberHost(ctx, name))
    known = ctx.db.one("SELECT * FROM ssh_hosts WHERE host = ?", name)
    kw = {}
    if known:
        # Ask the server for the kind of key we already know.
        kw["disabled_algorithms"] = {"keys": [k for k in paramiko.Transport._preferred_keys if not _same_kind(k, known["keytype"])]}
    if password:
        kw["password"] = password
    else:
        public_key(ctx.db, ctx.box)
        kw["pkey"] = paramiko.Ed25519Key.from_private_key(io.StringIO(ctx.box.open(ctx.db.get("ssh_key"))))
    ctx.debug(f"SSH to {user}@{name} using {'a password' if password else 'the Soteria key'}")
    try:
        c.connect(
            host, port=port, username=user, timeout=15, banner_timeout=15, auth_timeout=20,
            allow_agent=False, look_for_keys=False, **kw,
        )
    except paramiko.AuthenticationException:
        c.close()
        hint = "Check the user name and password." if password else "Add Soteria's public key (SETTINGS > SSH) to that account."
        raise Problem(f"{host} refused the SSH login for {user}. {hint}") from None
    except (paramiko.SSHException, OSError) as e:
        c.close()
        raise Problem(explain(e, f"{host} over SSH")) from None
    except Problem:
        c.close()
        raise
    c.get_transport().set_keepalive(20)
    return c


def _same_kind(offered: str, known: str) -> bool:
    rsa = ("ssh-rsa", "rsa-sha2-256", "rsa-sha2-512")
    return offered == known or (offered in rsa and known in rsa)


def ssh_run(ctx, c: paramiko.SSHClient, command: str, timeout: int = 60) -> bytes:
    ctx.debug(f"SSH command: {command}")
    _, out, err = c.exec_command(command, timeout=timeout)
    data = out.read()
    code = out.channel.recv_exit_status()
    if code != 0:
        raise Problem(f"The command '{command}' failed: {err.read().decode(errors='replace').strip() or f'exit code {code}'}")
    return data


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
