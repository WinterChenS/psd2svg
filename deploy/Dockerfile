# psd2svg + a minimal FastAPI web UI.
#
# Build context is the repository root:
#   docker build -f deploy/Dockerfile -t psd2svg-web .
#
# Build-time proxy (optional). Note: during `docker build`, 127.0.0.1 is the
# build container itself, so either build with `--network host` (what the
# compose file does) or pass a proxy reachable from the container.
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""

FROM python:3.12-slim

ARG HTTP_PROXY
ARG HTTPS_PROXY

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PSD2SVG_DATA_DIR=/data

# System fonts for text-layer conversion / font embedding.
# Trim this list if you don't need broad font coverage (fonts-noto-cjk is big).
RUN set -eux; \
    if [ -n "${HTTP_PROXY}" ]; then export http_proxy="${HTTP_PROXY}" https_proxy="${HTTPS_PROXY}"; fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        fontconfig \
        fonts-dejavu-core \
        fonts-liberation \
        fonts-noto-core \
        fonts-noto-cjk; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN set -eux; \
    if [ -n "${HTTP_PROXY}" ]; then export http_proxy="${HTTP_PROXY}" https_proxy="${HTTPS_PROXY}"; fi; \
    pip install .; \
    pip install "fastapi>=0.115,<1" "uvicorn>=0.30,<1" "python-multipart>=0.0.9"

# Headless Chromium for rasterizing SVG to PNG. resvg is kept as a fallback
# (PSD2SVG_RASTERIZER=resvg) but has a pathological case with big bitmaps drawn
# through <mask>: it rasterizes each bitmap at its natural size per masked
# element, which turns a 3-second render into minutes.
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN set -eux; \
    if [ -n "${HTTP_PROXY}" ]; then export http_proxy="${HTTP_PROXY}" https_proxy="${HTTPS_PROXY}"; fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends libatomic1; \
    rm -rf /var/lib/apt/lists/*; \
    pip install "playwright>=1.49,<2"; \
    PLAYWRIGHT_DOWNLOAD_HOST="${PLAYWRIGHT_DOWNLOAD_HOST}" playwright install --with-deps chromium; \
    rm -rf /var/lib/apt/lists/*; \
    chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}"

COPY deploy/app.py ./app.py
COPY deploy/worker.py ./worker.py
COPY deploy/textpatch.py ./textpatch.py
COPY deploy/fonts.py ./fonts.py
COPY deploy/static ./static

# Fonts uploaded through the web UI land here: it is already a fontconfig
# system directory, so `fc-cache` makes them visible to Chrome and to
# psd2svg's font resolution without a rebuild. Mount a volume here to keep the
# uploaded fonts across container recreations.
RUN mkdir -p /usr/local/share/fonts

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/jobs \
    && chown -R app:app /data \
    && chown -R app:app /usr/local/share/fonts

USER app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
