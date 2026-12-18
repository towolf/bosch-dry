FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BOSCH_DRY_HOST=0.0.0.0 \
    BOSCH_DRY_PORT=8765 \
    BOSCH_DRY_CONFIG=/data/config.json \
    BOSCH_DRY_CACHE=/data/state.json

WORKDIR /app

COPY pyproject.toml README.md ./
COPY bosch_dry ./bosch_dry

RUN pip install --no-cache-dir . \
    && groupadd --gid 1000 bosch \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin bosch \
    && mkdir -p /data \
    && chown -R bosch:bosch /data /app

LABEL org.opencontainers.image.source="https://github.com/towolf/bosch-dry"
LABEL org.opencontainers.image.description="Standalone CLI, local HTTP/JSON API, and Prometheus exporter for Bosch Dry 4000i/6000i/8000i dehumidifiers"

USER bosch
VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python3 -c "import urllib.request, sys; r = urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4); sys.exit(0 if r.status == 200 else 1)"

ENTRYPOINT ["bosch-dry-daemon"]
