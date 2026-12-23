import json
import os
import re
import shutil
import subprocess
import threading

from .base import Field, Module, Problem, basic, client


class GitHub(Module):
    id = "github"
    name = "GITHUB"
    icon = "github"
    hotkey = "G"
    order = 90
    about = "Every branch and tag of your own repositories"
    cron = "0 4 * * 0"
    keep_count = 4
    fields = [
        Field("token", "Access token", "password", required=True,
              help="github.com > Settings > Developer settings > Fine-grained tokens. "
                   "Give it all repositories, with read-only Contents, Issues, Pull requests and Metadata."),
        Field("forks", "Include forks", "bool", False),
        Field("archived", "Include archived repositories", "bool", True),
        Field("issues", "Include issues and pull requests", "bool", True),
        Field("wikis", "Include wikis", "bool", False),
        Field("skip", "Skip these repositories", "lines", help="One name per line, * works."),
    ]
    restore = """\
Each repository is one `.bundle` file, which Git can clone from directly:

    git clone soteria.bundle soteria
    cd soteria
    git remote set-url origin git@github.com:you/soteria.git
    git push --mirror

Issues and pull requests are in the `.json` files, for reading. GitHub cannot import them.
"""

    API = os.environ.get("SOTERIA_GITHUB_API", "https://api.github.com")

    def _http(self, ctx):
        return client(ctx, self.API, headers={
            "Authorization": f"Bearer {ctx.cfg['token'].strip()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "soteria",
        })

    @staticmethod
    def _get(http, path, **params):
        r = http.get(path, params=params)
        if r.status_code == 401:
            raise Problem("GitHub refused the access token. It may have expired.")
        if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
            raise Problem("GitHub's hourly request limit is used up. The next run should work.")
        if r.status_code != 200:
            raise Problem(f"GitHub answered HTTP {r.status_code} for {path}")
        return r.json()

    def _pages(self, ctx, http, path, **params):
        page = 1
        while True:
            ctx.check()
            items = self._get(http, path, per_page=100, page=page, **params)
            yield from items
            if len(items) < 100:
                return
            page += 1

    def _repos(self, ctx, http):
        from fnmatch import fnmatchcase

        c = ctx.cfg
        skip = [s.strip().lower() for s in c["skip"].splitlines() if s.strip()]
        return [
            r for r in self._pages(ctx, http, "/user/repos", affiliation="owner", sort="full_name")
            if (c["forks"] or not r["fork"]) and (c["archived"] or not r["archived"])
            and not any(fnmatchcase(r["name"].lower(), s) for s in skip)
        ]

    def test(self, ctx):
        with self._http(ctx) as http:
            me = self._get(http, "/user")["login"]
            repos = self._repos(ctx, http)
        private = sum(r["private"] for r in repos)
        return f"Signed in as {me}. {len(repos)} repositories to back up, {private} of them private."

    def _git(self, ctx, *args, cwd=None):
        """Run git with the token in its environment, never on its command line or on disk."""
        ctx.debug("git " + " ".join(map(str, args)))
        env = os.environ | {
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(ctx.cache), "LC_ALL": "C",
            "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": "Authorization: " + basic("x-access-token", ctx.cfg["token"].strip()),
            "GIT_CONFIG_KEY_1": "http.lowSpeedLimit", "GIT_CONFIG_VALUE_1": "1000",
            "GIT_CONFIG_KEY_2": "http.lowSpeedTime", "GIT_CONFIG_VALUE_2": "60",
        }
        p = subprocess.Popen(["git", *map(str, args)], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
        done = []
        reader = threading.Thread(target=lambda: done.append(p.communicate()), daemon=True)
        reader.start()
        while reader.is_alive():
            reader.join(0.5)
            try:
                ctx.check()
            except BaseException:
                p.kill()
                raise
        out, err = done[0]
        if p.returncode:
            raise Problem((err or out).strip().splitlines()[-1] if (err or out).strip() else f"git failed with code {p.returncode}")
        return out

    def _mirror(self, ctx, url, folder):
        """A local mirror is kept, so later runs only fetch what changed."""
        if (folder / "HEAD").is_file():
            try:
                self._git(ctx, "-C", folder, "fetch", "--prune", "--quiet", "origin", "+refs/*:refs/*")
                return
            except Problem as e:
                ctx.debug(f"Updating {folder.name} failed ({e}); cloning it again")
        shutil.rmtree(folder, ignore_errors=True)
        self._git(ctx, "clone", "--mirror", "--quiet", url, folder)

    def _bundle(self, ctx, out, url, name) -> bool:
        folder = ctx.cache / f"{name}.git"
        self._mirror(ctx, url, folder)
        if not self._git(ctx, "-C", folder, "for-each-ref", "--count=1").strip():
            ctx.debug(f"{name} is empty, nothing to save")
            return False
        tmp = ctx.cache / "tmp.bundle"
        tmp.unlink(missing_ok=True)
        # One thread keeps the file identical while the repository is unchanged.
        self._git(ctx, "-C", folder, "-c", "pack.threads=1", "bundle", "create", "--quiet", tmp, "--all")
        with out.raw(f"{name}.bundle") as f, open(tmp, "rb") as src:
            shutil.copyfileobj(src, f, 1024 * 1024)
        tmp.unlink()
        return True

    def backup(self, ctx, out):
        c = ctx.cfg
        failed, saved, empty = [], 0, 0
        with self._http(ctx) as http:
            repos = self._repos(ctx, http)
            if not repos:
                raise Problem("The token does not give access to any of your repositories")
            meta = []
            for i, r in enumerate(repos, 1):
                name = r["name"]
                ctx.app.progress(ctx.run_id, f"{name} ({i} of {len(repos)})")
                if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
                    continue
                entry = {k: r.get(k) for k in ("full_name", "description", "private", "fork", "archived", "default_branch", "homepage", "topics")}
                try:
                    if self._bundle(ctx, out, r["clone_url"], name):
                        saved += 1
                    else:
                        empty += 1
                    if c["issues"] and r.get("has_issues") and not r["fork"]:
                        entry["issues"] = list(self._pages(ctx, http, f"/repos/{r['full_name']}/issues", state="all"))
                        entry["comments"] = list(self._pages(ctx, http, f"/repos/{r['full_name']}/issues/comments")) if entry["issues"] else []
                except Problem as e:
                    failed.append(name)
                    ctx.note(f"{name} was not fully saved: {e}")
                if c["wikis"] and r.get("has_wiki"):
                    try:
                        self._bundle(ctx, out, r["clone_url"].removesuffix(".git") + ".wiki.git", f"{name}.wiki")
                    except Problem as e:
                        ctx.debug(f"{name} has no wiki to save: {e}")
                meta.append(entry)
        if not saved and failed:
            raise Problem("None of the repositories could be saved")
        with out.archive("details") as tar:
            for entry in meta:
                tar.add_bytes(entry["full_name"].split("/")[1] + ".json", json.dumps(entry, indent=1).encode())
        out.info["repositories"] = saved
        msg = f"Saved {saved} repositories"
        if empty:
            msg += f", {empty} empty"
        return msg
