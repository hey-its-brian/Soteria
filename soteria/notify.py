"""Optional alerts to ntfy, Discord or any webhook."""

import httpx

KINDS = ("off", "ntfy", "discord", "webhook")


def send(cfg: dict, token: str, title: str, message: str, level: str) -> None:
    """Raises on failure; the caller logs it."""
    kind, url = cfg.get("kind", "off"), cfg.get("url", "").strip()
    if kind == "off" or not url:
        return
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(timeout=20, headers=headers) as c:
        if kind == "ntfy":
            r = c.post(
                url,
                content=message.encode(),
                headers={"Title": title, "Priority": "high" if level == "warning" else "default", "Tags": "floppy_disk"},
            )
        elif kind == "discord":
            r = c.post(url, json={"content": f"**{title}**\n{message}"[:1900], "allowed_mentions": {"parse": []}})
        else:
            r = c.post(url, json={"app": "soteria", "title": title, "message": message, "level": level})
        if r.status_code >= 300:
            raise RuntimeError(f"HTTP {r.status_code}")
