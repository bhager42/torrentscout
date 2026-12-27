# syntax=docker/dockerfile:1
FROM python:3.14-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.14-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    # 568 = TrueNAS "apps" user. /data is pre-owned so a fresh named volume is writable.
    && groupadd -g 568 apps && useradd -u 568 -g 568 -M -d /data -s /usr/sbin/nologin apps \
    && mkdir -p /data /watch && chown 568:568 /data /watch
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 DATA_DIR=/data WATCH_DIR=/watch
USER 568:568
VOLUME ["/data"]
EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8585/healthz', timeout=4)"
# Files written to the watch folder get group write, so Deluge can delete them after import.
# X-Forwarded-For is only believed from FORWARDED_ALLOW_IPS (uvicorn's default: 127.0.0.1). Never use '*':
# anyone could then fake their address and get around the login lockout.
CMD ["sh", "-c", "umask 002 && exec uvicorn torrent_scout.main:create_app --factory --host 0.0.0.0 --port 8585 --no-server-header"]
