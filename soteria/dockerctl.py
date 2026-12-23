"""Stopping and starting containers through the Docker socket (optional)."""

import os
import re
import socket

import httpx

SOCKET = os.environ.get("SOTERIA_DOCKER_SOCKET", "/var/run/docker.sock")


def available() -> bool:
    return os.path.exists(SOCKET)


def _client(timeout=60) -> httpx.Client:
    return httpx.Client(transport=httpx.HTTPTransport(uds=SOCKET), base_url="http://docker", timeout=timeout)


def _share_path(path: str) -> str:
    """/mnt/user/appdata/x and /mnt/cache/appdata/x are the same place on Unraid."""
    return re.sub(r"^/mnt/[^/]+/", "/mnt/*/", path.rstrip("/"))


def _own_id() -> str:
    """This container's id, or its hostname if the id cannot be found."""
    try:
        with open("/proc/self/mountinfo") as f:
            m = re.search(r"/containers/([0-9a-f]{64})/hostname", f.read())
        if m:
            return m.group(1)
    except OSError:
        pass
    return socket.gethostname()


def running() -> list[dict]:
    """Running containers: id, name, bind mounts, and whether it is Soteria."""
    with _client() as c:
        r = c.get("/containers/json")
        r.raise_for_status()
        out = []
        me = _own_id()
        for item in r.json():
            d = c.get(f"/containers/{item['Id']}/json")
            if d.status_code != 200:
                continue
            d = d.json()
            out.append({
                "id": d["Id"],
                "name": d["Name"].lstrip("/"),
                "self": d["Id"].startswith(me) or (len(me) != 64 and d["Config"].get("Hostname") == me),
                "mounts": [(m["Source"], m["Destination"]) for m in d.get("Mounts", []) if m.get("Type") == "bind"],
            })
        return out


def host_path(containers: list[dict], inside: str) -> str | None:
    """Where a path in Soteria's container lives on the host."""
    mine = next((c for c in containers if c["self"]), None)
    if mine is None:
        return None
    best = max(
        (m for m in mine["mounts"] if inside == m[1] or inside.startswith(m[1].rstrip("/") + "/")),
        key=lambda m: len(m[1]),
        default=None,
    )
    return best[0].rstrip("/") + inside[len(best[1].rstrip("/")):] if best else None


def using(containers: list[dict], host_folder: str) -> list[dict]:
    """Containers with a bind mount at, or inside, `host_folder`."""
    want = _share_path(host_folder)
    return [
        c for c in containers
        if not c["self"] and any(_share_path(s) == want or _share_path(s).startswith(want + "/") for s, _ in c["mounts"])
    ]


def stop(cid: str) -> None:
    with _client(timeout=150) as c:
        r = c.post(f"/containers/{cid}/stop", params={"t": 60})
        if r.status_code not in (204, 304):
            raise RuntimeError(r.json().get("message", f"HTTP {r.status_code}"))


def start(cid: str) -> None:
    with _client(timeout=120) as c:
        r = c.post(f"/containers/{cid}/start")
        if r.status_code not in (204, 304):
            raise RuntimeError(r.json().get("message", f"HTTP {r.status_code}"))
