# syntax=docker/dockerfile:1.7

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DISPLAY=:99 \
    X_BASE_URL=https://x.com \
    X_BROWSER_PROFILES_DIR=/app/.browser-profiles

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fluxbox \
        fonts-liberation \
        fonts-noto-color-emoji \
        novnc \
        procps \
        websockify \
        x11vnc \
        xvfb && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt && \
    playwright install chromium --with-deps && \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

RUN groupadd --gid 10001 softugc && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin softugc && \
    mkdir -p /app/.browser-profiles && \
    chown -R 10001:10001 /app /ms-playwright

COPY --chown=softugc:softugc app /app/app
COPY --chown=softugc:softugc start.sh /app/start.sh
RUN chmod 0755 /app/start.sh

USER softugc

EXPOSE 8821

HEALTHCHECK --interval=20s --timeout=5s --start-period=25s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8821/healthz', timeout=3).read()"]

ENTRYPOINT ["/app/start.sh"]
