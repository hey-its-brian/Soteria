import html
import json
import posixpath
import stat

from .base import Field, Module, Path, Problem, ssh

SSH = {"source": "ssh"}
FOLDER = {"source": "folder"}


class Brave(Module):
    id = "brave"
    name = "BRAVE"
    icon = "bookmarks"
    hotkey = "R"
    order = 100
    about = "Bookmarks from the Mac's Brave browser"
    cron = "0 12 * * *"
    keep_count = 30
    fields = [
        Field("source", "Get it from", "select", "ssh", options=[["ssh", "The Mac, over SSH"], ["folder", "A mapped folder"]]),
        Field("host", "Mac's address", required=True, when=SSH,
              help="On the Mac, turn on System Settings > General > Sharing > Remote Login."),
        Field("port", "Port", "number", 22, when=SSH),
        Field("user", "Mac user name", required=True, when=SSH),
        Field("password", "Password", "password", when=SSH, help="Leave this empty to use Soteria's key, which is safer (SETTINGS > SSH)."),
        Field("remote", "Browser folder on the Mac", default="Library/Application Support/BraveSoftware/Brave-Browser", required=True, when=SSH,
              help="Relative to the home folder. Chrome is Library/Application Support/Google/Chrome."),
        Field("path", "Browser folder", default="/sources/brave", required=True, when=FOLDER),
    ]
    restore = """\
Each browser profile has two files:

- `bookmarks.html` imports into any browser. In Brave: **Settings > Get started > Import bookmarks and settings**, then
  choose **Bookmarks HTML file**. This is the easy way.
- `Bookmarks` is Brave's own file. Quit Brave and copy it into the profile folder to put everything back exactly.
  If Brave Sync is on, turn it off first, or Sync may undo the restore.
"""

    def _read(self, ctx) -> dict[str, tuple[bytes, str]]:
        """Profile folder -> (Bookmarks file, profile name)."""
        c = ctx.cfg
        if c["source"] == "folder":
            root = Path(c["path"])
            names = [p.parent.name for p in root.glob("*/Bookmarks")]
            read = lambda rel: (root / rel).read_bytes()  # noqa: E731
            return self._collect(ctx, names, read, str(root))
        with ssh(ctx, c["host"], int(c["port"]), c["user"], c["password"]) as s, s.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            base = c["remote"].strip().removeprefix("~/").rstrip("/")

            def read(rel):
                with sftp.open(posixpath.join(base, rel), "rb") as f:
                    return f.read()

            try:
                names = [e.filename for e in sftp.listdir_attr(base) if stat.S_ISDIR(e.st_mode or 0)]
            except FileNotFoundError:
                raise Problem(f"There is no folder '{base}' in that account on the Mac") from None
            except PermissionError:
                raise Problem(self.BLOCKED) from None
            return self._collect(ctx, names, read, base)

    BLOCKED = (
        "macOS blocked access to the browser folder. On the Mac, open System Settings > General > Sharing, click the (i) "
        "next to Remote Login, and turn on 'Allow full disk access for remote users'."
    )

    def _collect(self, ctx, names, read, where):
        titles = {}
        try:
            titles = json.loads(read("Local State"))["profile"]["info_cache"]
        except (OSError, ValueError, KeyError):
            ctx.debug("Profile names are not available; using folder names")
        found = {}
        for n in sorted(names):
            if n in ("System Profile", "Guest Profile"):
                continue
            try:
                data = read(f"{n}/Bookmarks")
            except FileNotFoundError:
                continue
            except PermissionError:
                raise Problem(self.BLOCKED) from None
            try:
                if "roots" not in json.loads(data):
                    raise ValueError
            except ValueError:
                raise Problem(f"The bookmarks file of profile {n} is damaged or was being written. Try again.") from None
            found[n] = (data, (titles.get(n) or {}).get("name") or n)
        if not found:
            raise Problem(f"No bookmarks were found in {where}")
        return found

    @staticmethod
    def _to_html(data: bytes) -> tuple[str, int]:
        """The bookmarks file every browser can import."""
        count = 0
        lines = [
            "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
            '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
            "<TITLE>Bookmarks</TITLE>", "<H1>Bookmarks</H1>", "<DL><p>",
        ]

        def when(v):
            try:  # microseconds since 1601
                return max(0, int(v) // 1_000_000 - 11644473600)
            except (TypeError, ValueError):
                return 0

        def walk(node, depth):
            nonlocal count
            pad, title = "    " * depth, html.escape(node.get("name", ""))
            if node.get("type") == "url":
                count += 1
                lines.append(f'{pad}<DT><A HREF="{html.escape(node.get("url", ""))}" ADD_DATE="{when(node.get("date_added"))}">{title}</A>')
            else:
                bar = ' PERSONAL_TOOLBAR_FOLDER="true"' if node.get("_bar") else ""
                lines.append(f"{pad}<DT><H3{bar}>{title}</H3>")
                lines.append(f"{pad}<DL><p>")
                for child in node.get("children", []):
                    walk(child, depth + 1)
                lines.append(f"{pad}</DL><p>")

        for key, root in json.loads(data)["roots"].items():
            if isinstance(root, dict) and root.get("children"):
                walk(root | {"_bar": key == "bookmark_bar"}, 1)
        lines.append("</DL><p>")
        return "\n".join(lines) + "\n", count

    def test(self, ctx):
        found = self._read(ctx)
        return "Found " + ", ".join(f"{t} ({self._to_html(d)[1]} bookmarks)" for d, t in found.values())

    def backup(self, ctx, out):
        found, total = self._read(ctx), 0
        with out.archive("brave-bookmarks") as tar:
            for name, (data, title) in found.items():
                page, n = self._to_html(data)
                total += n
                tar.add_bytes(f"{name}/Bookmarks", data)
                tar.add_bytes(f"{name}/bookmarks.html", page.encode())
        out.info["profiles"] = {n: t for n, (_, t) in found.items()}
        return f"Saved {total} bookmarks from {len(found)} profile{'s' if len(found) != 1 else ''}"
