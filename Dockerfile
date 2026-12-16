# Relay between CESNET STAC asset links and CESNET S3 storage.
#
# Note: configuration is expected from the environment (K8s env / docker-compose
# env_file). The local .env is excluded by .dockerignore and must never be baked in.
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first so that code changes do not invalidate the pip layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

# Run unprivileged; /app/log stays writable for the opt-in LOGGER__LOG_TO_FILE.
RUN useradd --create-home --uid 10001 relay \
    && mkdir -p /app/log \
    && chown -R relay:relay /app
USER relay

EXPOSE 8080

ARG VERSION=unknown
ARG REVISION=unknown
ARG BUILD_SOURCE=unknown
LABEL org.opencontainers.image.title="dhr-download-stac-relay" \
      org.opencontainers.image.description="HTTP relay from CESNET STAC assets to CESNET S3 storage" \
      org.opencontainers.image.source="${BUILD_SOURCE}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="MIT"

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).status == 200 else 1)"]

CMD ["sanic", "main:app", "--host=0.0.0.0", "--port=8080"]
