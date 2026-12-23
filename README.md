# Soteria

One web page that backs up the settings, configs and appdata of a home server on a schedule. It runs as a single Docker container, and looks like [DECK//OS](https://github.com/hey-its-brian/tab5-cyberdeck).

![Dashboard](docs/images/dashboard.png)
![Systems](docs/images/systems.png)

## What it backs up

| System | What is saved | How it connects |
| --- | --- | --- |
| Frigate | Config file, optionally `frigate.db` | Web address, or its config folder |
| pfSense | Full `config.xml`, including the list of installed packages | SSH, with a password or Soteria's key |
| Home Assistant | A full backup made by Home Assistant | Web address and access token, or its config folder |
| Pi-hole 6 | Teleporter export, optionally Unbound's config | Web address and password, and SSH for Unbound |
| Obsidian | The Self-hosted LiveSync database, and the vault as normal files (also when encrypted) | CouchDB address |
| Unraid appdata | One archive per app folder | Mapped folder |
| Unraid config | `/boot/config`, VM definitions, and a list of which disk is in which slot | Mapped folder |
| Unraid boot | The whole boot drive | Mapped folder |
| GitHub | Every repository you own as a mirror, with issues and pull requests | Access token |
| Brave | Bookmarks from every profile, also as an importable `bookmarks.html` | SSH to the Mac, or a mapped folder |

## Install

**Unraid:** open a terminal on the server and run

```
wget -P /boot/config/plugins/dockerMan/templates-user https://raw.githubusercontent.com/hey-its-brian/soteria/main/unraid/soteria.xml
```

Then go to Docker > Add Container and pick `soteria` from the template list.

**Anywhere else:** edit the folders in [docker-compose.yml](docker-compose.yml) and run `docker compose up -d`. To build it yourself, run `docker build -t soteria .`

Open `http://your-server:8484` and choose a password. Then open SYSTEMS, pick a grey tile, fill in SETUP, press SAVE AND TEST, and turn it on.

Forgot the password? `docker exec soteria python -m soteria reset-password`

## How it works

- **Schedule and retention** are set per system. Keep a number of backups, or keep them for a number of days. The newest backup, and the newest one without problems, are never removed.
- **Backups run one at a time.** Copying appdata can stop the Pi-hole or CouchDB container that another backup needs.
- **Every backup is read back** and compared with its checksums after it is written.
- **Missed runs** are caught up when the container starts again. A system without a good backup for too long shows as OVERDUE.
- **Alerts** can go to ntfy, Discord or a webhook.
- **Restoring** is done by hand. The steps are on each system's HOW TO RESTORE tab, and in `HOW-TO-RESTORE.md` next to the backups, so you have them when Soteria itself is gone.

```
/backups
  pihole/
    HOW-TO-RESTORE.md
    2026-01-31_023000/
      manifest.json
      pihole-teleporter.zip
```

### Log levels

| Level | Meaning |
| --- | --- |
| INFO | Something worked |
| NOTICE | Anything out of the ordinary that is not a failure |
| WARNING | Every error and failure |
| DEBUG | Everything Soteria does |

## Security

- **Backups are not encrypted.** They hold passwords and keys (pfSense, Unraid, Home Assistant), so keep the backup folder off public shares.
- Logins you save are encrypted in `/config`, but the key is stored there too. Protect that folder.
- Source folders are mapped read-only.
- The Docker socket is optional. It lets Soteria stop a container while its appdata is copied, and gives it full control over Docker on that server.
- The web page is plain HTTP. Keep it on your own network or put it behind a reverse proxy.

## Adding a system

Add one file to [soteria/modules](soteria/modules). It describes its settings and has a `backup` function. The tile, forms, schedule, retention and log come with it. [base.py](soteria/modules/base.py) starts with a short example, and [pihole.py](soteria/modules/pihole.py) is a small real one.

## Development

```
pip install -r requirements.txt pytest ruff
SOTERIA_CONFIG_DIR=./config SOTERIA_BACKUP_DIR=./backups python -m soteria
pytest
```

[tests/live](tests/live) has tests that run against real CouchDB, Pi-hole, Home Assistant and SSH servers in Docker.

## Credits

Fonts: [Orbitron](https://github.com/theleagueof/orbitron) and [Share Tech Mono](https://fonts.google.com/specimen/Share+Tech+Mono), both under the SIL Open Font License. Icons: [Material Design Icons](https://pictogrammers.com/library/mdi/), Apache 2.0.
