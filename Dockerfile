ARG BASE=python:3.13-slim
FROM ${BASE}

# git makes the GitHub backups. Everything else is Python.
RUN command -v git >/dev/null || (apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*)

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY soteria soteria

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC PUID=99 PGID=100
VOLUME ["/config", "/backups"]
EXPOSE 8484
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s \
  CMD python -c "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('SOTERIA_PORT', '8484') + '/api/health', timeout=8)"

CMD ["python", "-m", "soteria"]
