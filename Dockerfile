# syntax=docker/dockerfile:1
FROM python:3.12-slim

# WITH_WHISPER=false -> image lebih kecil (~400 MB lebih ringan), subtitle hanya dari caption YouTube
ARG WITH_WHISPER=true
# INSTALL_CJK_FONTS=true -> subtitle Mandarin/Jepang/Korea tertanam dengan benar (+ ~100 MB)
ARG INSTALL_CJK_FONTS=false

# cron untuk container (binari statis, berjalan sebagai non-root); versi dan checksum dipin
ARG SUPERCRONIC_VERSION=v0.2.51
ARG SUPERCRONIC_SHA256_AMD64=cc232108374e8e2b537045f2d5eaa1229f619db314c3ba6a14d38b35dc0aa123
ARG SUPERCRONIC_SHA256_ARM64=4ae22576a78223d8ccdf5f3b3660a5cbb5288416bf0ca96afc4a36d195932b94
ARG TARGETARCH

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CLIPPER_HOST=0.0.0.0 \
    CLIPPER_PORT=5000 \
    CLIPPER_OUTPUT_DIR=/data/output \
    CLIPPER_WHISPER_DIR=/data/models \
    CLIPPER_INTERNAL_CLEANUP=false \
    CLIPPER_CLEANUP_CRON="*/15 * * * *" \
    HF_HOME=/data/models/hf \
    XDG_CACHE_HOME=/tmp/.cache

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fontconfig fonts-dejavu-core fonts-noto-core \
       curl ca-certificates tini unzip \
    && if [ "$INSTALL_CJK_FONTS" = "true" ]; then apt-get install -y --no-install-recommends fonts-noto-cjk; fi \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

RUN set -eux; \
    ARCH="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$ARCH" in \
      amd64) SHA="$SUPERCRONIC_SHA256_AMD64" ;; \
      arm64) SHA="$SUPERCRONIC_SHA256_ARM64" ;; \
      *) echo "arsitektur tidak didukung: $ARCH" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /usr/local/bin/supercronic "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${ARCH}"; \
    echo "${SHA}  /usr/local/bin/supercronic" | sha256sum -c -; \
    chmod +x /usr/local/bin/supercronic

WORKDIR /app
COPY requirements.txt requirements-server.txt requirements-whisper.txt ./
RUN pip install -r requirements.txt -r requirements-server.txt \
    && if [ "$WITH_WHISPER" = "true" ]; then pip install -r requirements-whisper.txt; fi

COPY . .
RUN chmod +x /app/docker/entrypoint.sh

RUN useradd --create-home --uid 10001 clipper \
    && mkdir -p /data/output /data/models \
    && chown -R clipper:clipper /data /app
USER clipper

VOLUME ["/data"]
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${CLIPPER_PORT}/healthz" || exit 1

# Satu proses gunicorn (status job berjalan ada di memori; antrean diatur CLIPPER_MAX_JOBS) + cron pembersihan.
ENTRYPOINT ["tini", "--", "/app/docker/entrypoint.sh"]
