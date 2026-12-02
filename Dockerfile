# =============================================================================
# SHATTERED KANDOR: Multi-Stage Dockerfile
# Builds Frame + All Shards into a single deployable container
#
# Usage:
#   docker build -t shattered .
#   docker compose up -d
# =============================================================================

# -----------------------------------------------------------------------------
# Stage 1: Frontend Build (React Shell)
# -----------------------------------------------------------------------------
FROM node:22-alpine AS frontend-builder

WORKDIR /build

# Copy package files first for layer caching
COPY packages/arkham-shard-shell/package*.json ./

# Install dependencies (--legacy-peer-deps for react-leaflet@5 / React 18 compat)
RUN npm ci --silent --legacy-peer-deps

# Copy source and build
COPY packages/arkham-shard-shell/ ./
RUN npm run build

# -----------------------------------------------------------------------------
# Stage 2: Python Backend Build
# -----------------------------------------------------------------------------
FROM python:3.11-slim AS backend-builder

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    g++ \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Create virtual environment
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build

# Upgrade pip
RUN --mount=type=cache,target=/root/.cache/pip pip install --upgrade pip wheel setuptools

# Resolve Frame against the CPU build from the start.
RUN --mount=type=cache,target=/root/.cache/pip pip install torch --index-url https://download.pytorch.org/whl/cpu

# Install Frame first (core dependency)
COPY packages/arkham-frame/ ./packages/arkham-frame/
RUN --mount=type=cache,target=/root/.cache/pip pip install ./packages/arkham-frame

# Install all Shards
# Copy each shard directory
COPY packages/arkham-shard-ach/ ./packages/arkham-shard-ach/
COPY packages/arkham-shard-anomalies/ ./packages/arkham-shard-anomalies/
COPY packages/arkham-shard-claims/ ./packages/arkham-shard-claims/
COPY packages/arkham-shard-contradictions/ ./packages/arkham-shard-contradictions/
COPY packages/arkham-shard-credibility/ ./packages/arkham-shard-credibility/
COPY packages/arkham-shard-dashboard/ ./packages/arkham-shard-dashboard/
COPY packages/arkham-shard-documents/ ./packages/arkham-shard-documents/
COPY packages/arkham-shard-embed/ ./packages/arkham-shard-embed/
COPY packages/arkham-shard-entities/ ./packages/arkham-shard-entities/
COPY packages/arkham-shard-export/ ./packages/arkham-shard-export/
COPY packages/arkham-shard-graph/ ./packages/arkham-shard-graph/
COPY packages/arkham-shard-ingest/ ./packages/arkham-shard-ingest/
COPY packages/arkham-shard-letters/ ./packages/arkham-shard-letters/
COPY packages/arkham-shard-ocr/ ./packages/arkham-shard-ocr/
COPY packages/arkham-shard-packets/ ./packages/arkham-shard-packets/
COPY packages/arkham-shard-parse/ ./packages/arkham-shard-parse/
COPY packages/arkham-shard-patterns/ ./packages/arkham-shard-patterns/
COPY packages/arkham-shard-projects/ ./packages/arkham-shard-projects/
COPY packages/arkham-shard-provenance/ ./packages/arkham-shard-provenance/
COPY packages/arkham-shard-reports/ ./packages/arkham-shard-reports/
COPY packages/arkham-shard-search/ ./packages/arkham-shard-search/
COPY packages/arkham-shard-settings/ ./packages/arkham-shard-settings/
COPY packages/arkham-shard-summary/ ./packages/arkham-shard-summary/
COPY packages/arkham-shard-templates/ ./packages/arkham-shard-templates/
COPY packages/arkham-shard-timeline/ ./packages/arkham-shard-timeline/
COPY packages/arkham-shard-media-forensics/ ./packages/arkham-shard-media-forensics/

# Install CPU-only PyTorch BEFORE shards to avoid downloading ~3GB of CUDA libraries
# This must come before sentence-transformers (used by arkham-shard-embed)

# Install every shipped shard; an installation failure must fail the build.
RUN --mount=type=cache,target=/root/.cache/pip for shard_dir in ./packages/arkham-shard-*/; do \
      if [ -f "$shard_dir/pyproject.toml" ]; then \
        echo "Installing $shard_dir..." && \
        pip install "$shard_dir" || exit 1; \
      fi \
    done

# Download spaCy model for NER
RUN python -m spacy download en_core_web_sm || echo "spaCy model download skipped"

# -----------------------------------------------------------------------------
# Stage 3: Runtime
# -----------------------------------------------------------------------------
FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.source="https://github.com/mantisfury/ArkhamMirror"
LABEL org.opencontainers.image.description="SHATTERED - Modular Document Analysis Platform"
LABEL org.opencontainers.image.licenses="MIT"
LABEL org.opencontainers.image.title="Shattered KANDOR"

# Install runtime dependencies
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    libpq5 \
    libgomp1 \
    tesseract-ocr \
    poppler-utils \
    postgresql-client \
    && rm -rf /var/lib/apt/lists/*

RUN /usr/local/bin/python -m pip uninstall -y setuptools pip

# Copy virtual environment from builder
COPY --from=backend-builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Copy built frontend
COPY --from=frontend-builder /build/dist /app/frontend/dist

# Copy shard manifests (needed for navigation discovery)
# Each manifest is renamed to {shard-name}.yaml to avoid overwrites
COPY packages/arkham-shard-ach/shard.yaml /app/manifests/ach.yaml
COPY packages/arkham-shard-anomalies/shard.yaml /app/manifests/anomalies.yaml
COPY packages/arkham-shard-claims/shard.yaml /app/manifests/claims.yaml
COPY packages/arkham-shard-contradictions/shard.yaml /app/manifests/contradictions.yaml
COPY packages/arkham-shard-credibility/shard.yaml /app/manifests/credibility.yaml
COPY packages/arkham-shard-dashboard/shard.yaml /app/manifests/dashboard.yaml
COPY packages/arkham-shard-documents/shard.yaml /app/manifests/documents.yaml
COPY packages/arkham-shard-embed/shard.yaml /app/manifests/embed.yaml
COPY packages/arkham-shard-entities/shard.yaml /app/manifests/entities.yaml
COPY packages/arkham-shard-export/shard.yaml /app/manifests/export.yaml
COPY packages/arkham-shard-graph/shard.yaml /app/manifests/graph.yaml
COPY packages/arkham-shard-ingest/shard.yaml /app/manifests/ingest.yaml
COPY packages/arkham-shard-letters/shard.yaml /app/manifests/letters.yaml
COPY packages/arkham-shard-ocr/shard.yaml /app/manifests/ocr.yaml
COPY packages/arkham-shard-packets/shard.yaml /app/manifests/packets.yaml
COPY packages/arkham-shard-parse/shard.yaml /app/manifests/parse.yaml
COPY packages/arkham-shard-patterns/shard.yaml /app/manifests/patterns.yaml
COPY packages/arkham-shard-projects/shard.yaml /app/manifests/projects.yaml
COPY packages/arkham-shard-provenance/shard.yaml /app/manifests/provenance.yaml
COPY packages/arkham-shard-reports/shard.yaml /app/manifests/reports.yaml
COPY packages/arkham-shard-search/shard.yaml /app/manifests/search.yaml
COPY packages/arkham-shard-settings/shard.yaml /app/manifests/settings.yaml
COPY packages/arkham-shard-summary/shard.yaml /app/manifests/summary.yaml
COPY packages/arkham-shard-templates/shard.yaml /app/manifests/templates.yaml
COPY packages/arkham-shard-timeline/shard.yaml /app/manifests/timeline.yaml
COPY packages/arkham-shard-media-forensics/shard.yaml /app/manifests/media-forensics.yaml

WORKDIR /app

# Create directories for data persistence
RUN mkdir -p /app/data_silo/documents \
             /app/data_silo/exports \
             /app/data_silo/temp \
             /app/data_silo/models \
             /app/config \
             /app/migrations

# Copy database migrations
COPY migrations/*.sql /app/migrations/

# Copy entrypoint script and fix line endings (Windows CRLF -> Unix LF)
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/loopback.py /app/loopback.py
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

RUN groupadd --gid 10001 arkham && useradd --uid 10001 --gid 10001 --create-home arkham \
    && install -d -m 0700 -o arkham -g arkham /run/arkham-worker /app/embedding_cache \
    && chown -R arkham:arkham /app/data_silo
ENV HOME=/home/arkham DATA_SILO_PATH=/app/data_silo ARKHAM_FILE_WORKER=required
USER 10001:10001

# Environment configuration
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ARKHAM_SERVE_SHELL=true

# Expose API port (Shell is served from same port via static files)
EXPOSE 8100

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import http.client; c = http.client.HTTPConnection('127.0.0.1', 8100, timeout=5); c.request('GET', '/health'); raise SystemExit(c.getresponse().status != 200)"]

ENTRYPOINT ["/entrypoint.sh"]
