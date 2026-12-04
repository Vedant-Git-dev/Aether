# syntax=docker/dockerfile:1

FROM node:22-trixie-slim AS panel
WORKDIR /build/webapp
COPY webapp/package.json webapp/package-lock.json ./
RUN npm ci
COPY webapp/index.html webapp/vite.config.js ./
COPY webapp/src/ ./src/
COPY webapp/public/ ./public/
RUN npm run build

FROM python:3.12-slim-trixie AS sodium
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSLo libsodium.tar.gz https://download.libsodium.org/libsodium/releases/libsodium-1.0.22.tar.gz \
    && echo 'adbdd8f16149e81ac6078a03aca6fc03b592b89ef7b5ed83841c086191be3349  libsodium.tar.gz' | sha256sum -c - \
    && tar --extract --gzip --file=libsodium.tar.gz --strip-components=1 \
    && ./configure --disable-static \
    && make -j2 \
    && make install DESTDIR=/native

FROM python:3.12-slim-trixie
RUN apt-get update \
    && apt-get install -y --no-install-recommends libssl3t64 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=sodium /native/usr/local/lib/ /usr/local/lib/
RUN ldconfig

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/aether/ ./src/aether/
COPY --from=panel /build/src/aether/web/ ./src/aether/web/
RUN pip install --no-cache-dir .

COPY --chmod=755 <<'SH' /usr/local/bin/aether-container
#!/bin/sh
set -eu
python -c 'from aether.vault.native_grant import NativeBootKey; NativeBootKey().close()'
if [ "$#" -gt 0 ]; then
    exec "$@"
fi
SH
WORKDIR /srv/aether
USER 65534:65534
RUN aether-container
ENTRYPOINT ["aether-container"]
CMD ["aether"]
