# Live tests

The backup modules against real services, including restore. Needs a local Docker daemon
(images are pulled from Docker Hub if missing), `curl`, `tar`, and the app's Python dependencies.

    python -m pytest -m live tests/live

Containers are named `soteria-test-*`, listen on random ports on 127.0.0.1 only, and are removed
when the module's tests end. The SSH test installs `openssh-server` with apt inside an `ubuntu:24.04` container.
The appdata test runs Soteria's code inside a `python:3.13-slim` container that gets the Docker
socket, the repo (read-only), this machine's site-packages (read-only) and a temporary appdata folder;
it must run on the Docker host itself, with a site-packages built for Python 3.13 on Linux.
Run the tests as root if you want file ownership checked after restore.
