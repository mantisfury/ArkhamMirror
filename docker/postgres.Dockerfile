# Use the upstream gosu 1.20 source with a maintained Go runtime.
FROM golang:1.27.4-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS gosu
RUN CGO_ENABLED=0 GOTOOLCHAIN=local go install -trimpath github.com/tianon/gosu@v0.0.0-20261025094355-29b939aa5bd4

# Keep the existing PostgreSQL major, pgvector extension, entrypoint and PGDATA layout.
FROM pgvector/pgvector:0.8.7-pg15-bookworm@sha256:e0b617fffc06dd37323ee99873c7a8683f19f1dce34633670262b0113ce32638 AS database
# GPG brings in SQLite but is not needed by the server or pgcrypto. Keep
# gpgv for APT. dpkg refuses broken dependencies and only purges named packages.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --only-upgrade --no-remove \
        libpam-modules libpam-modules-bin libpam-runtime libpam0g zlib1g libxml2 \
    && dpkg --purge gnupg gpg-wks-client gpg-wks-server gpg libsqlite3-0 \
    && apt-get check \
    && gpgv --version \
    && test -z "$(find /usr/lib -name 'libsqlite3.so*' -print -quit)" \
    && rm -rf /var/lib/apt/lists/*
COPY --from=gosu /go/bin/gosu /usr/local/bin/gosu
RUN gosu --version && gosu postgres postgres --version
