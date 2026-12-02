# SHATTERED Startup Guide

Remote access is unsafe and unsupported. Use the local Docker setup for real casework.

## Quick Start (Docker - Recommended)

Use Docker Engine 28 or newer with Linux containers, Docker Compose v2 and Python 3.10 or newer on the same trusted computer. For a fresh installation, run these commands in the repository.

```sh
python scripts/configure_local.py
python scripts/local.py build
python scripts/local.py up
docker exec shattered-app python -m arkham_frame.auth.bootstrap
```

Open [ArkhamMirror](http://127.0.0.1:8100) on that computer. Enter the one-time setup token and choose your owner password. Run `python scripts/local.py status` to check the running configuration. Use `python scripts/local.py stop` to stop without removing data.

## Install the published images

For Linux x86-64 containers (including Docker Desktop), use the [v2.3.0 release](https://github.com/mantisfury/ArkhamMirror/releases/tag/v2.3.0) and its matching source checkout. Existing users should follow the backup and shutdown steps below first. For a fresh installation, run `python scripts/configure_local.py` first.

Replace the build step with these commands. Stop if either pull fails or if a printed digest differs from the release notes.

```sh
docker pull ghcr.io/mantisfury/arkhammirror:2.3.0
docker pull ghcr.io/mantisfury/arkhammirror:2.3.0-postgres
```

After verifying both images, give them the names that the launcher expects.

```sh
docker tag ghcr.io/mantisfury/arkhammirror:2.3.0 shattered:local
docker tag ghcr.io/mantisfury/arkhammirror:2.3.0-postgres shattered-postgres:local
```

Continue with the remaining startup or upgrade steps only after both tags succeed. The launcher does not pull updates on startup. An older Compose file may lack the separate file worker.

## Upgrading existing Docker installations

Upgrading leaves [project teams](docs/project-teams.md) off unless already enabled. Read the access changes and backup requirements before activating that pilot.

Review the access changes before scheduling an upgrade, especially if multiple people use the installation. [Known limitations for existing accounts and case files](docs/known-limitations.md#existing-accounts-and-case-files)

Disable external tunnels, proxies and forwarding before upgrading. Review [local network changes](docs/local-network.md). The launcher expects the standard named volumes and Compose project. If you customized the names or paths, verify them before startup and never start a second copy against the same data.

Preserve the original Compose project and its database and document volumes. Save a copy of your .env. A populated database needs its original PostgreSQL password. If an old installation relied on the documented default, set its actual current password in .env before starting this version. The configuration generator is for fresh installations only. Changing the environment variable alone does not rotate a password in an existing database.

1. Before replacing the running release, stop the app's writes, take a PostgreSQL logical backup and a backup of the complete document volume, and verify you can read both. Keep the previous image reference so both volumes can be restored together if required.
2. Keep the database and uploads in place. Use the [published pair](#install-the-published-images) or build the updated application and companion PostgreSQL 15 images with `python scripts/local.py build`. The companion keeps the existing PGDATA layout and pgvector extension. The app now runs as UID/GID 10001. For an older root-owned named volume, perform this one-time ownership migration while the app is stopped. A working 2.2.0 volume already owned by UID/GID 10001 can skip this step. For custom bind mounts, adjust only the intended directory on the host.

   ```sh
   docker run --rm --network none --user 0 -v shattered_datasilo:/app/data_silo --entrypoint sh shattered:local -c 'find /app/data_silo -xdev -exec chown -h 10001:10001 {} +'
   ```

3. Run `python scripts/local.py up` and log in with the existing account. Existing installations do not need a setup token. Check an existing case and create a small export before resuming casework. The [ownership recovery script](scripts/recover_document_owner.sql) covers letters, reports, packets, and their supported companion records. Historical canonical uploads whose organization cannot be established remain hidden, with the database row and file preserved. After inspecting the backup and establishing ownership, the operator can re-import those files under the intended account. Re-import creates new document IDs.

4. If old projects are missing, [verify ownership and recover one project at a time](docs/document-security-upgrade.md#projects-created-before-organization-ownership-was-recorded). The standard Docker installation includes the required PostgreSQL tools. Check the document list after recovery. Uploads made on older versions can still be unassigned.

5. Inspect older scanned PDFs, including documents marked processed. Some earlier jobs finished without recording any pages. Select **Global** in the header, open **OCR → Existing Document**, and search by filename or title. Select a scan, choose **Tesseract** and click **Run OCR**. Check the recovered text against the original and search for a known phrase. Upgrading alone does not reprocess scans.
6. Keep the default loopback binding. Multi-organization databases retain the authenticated account and isolated Templates, Letters, Reports, and Packets operations. Other casework and installation-wide functions are restricted. The Docker host and anyone with access to its volumes remain trusted.

---

## Manual Setup (Development)

Use disposable data only. These commands omit the Docker file worker and network restrictions. Install Node.js 22+, npm and PostgreSQL 15 with pgvector.

### 1. Start PostgreSQL with pgvector

Start PostgreSQL with the pgvector extension:

```bash
# For native development only, expose the disposable database on host loopback.
docker compose -f docker-compose.yml -f .github/tests/compose.local-db.yml up -d postgres
```

Or use a local PostgreSQL instance with pgvector installed:
```bash
# Use your database credentials. URL-encode special characters in the password.
export DATABASE_URL='postgresql://USER:PASSWORD@localhost:5432/DATABASE'
```

The migration script (`migrations/001_consolidation.sql`) creates required extensions and schemas automatically.

### 2. Install Python Packages

```bash
# Install the Frame (required)
cd packages/arkham-frame && pip install -e .

# Install all shards
for dir in packages/arkham-shard-*/; do pip install -e "$dir"; done

# Or install specific shards
pip install -e packages/arkham-shard-dashboard
pip install -e packages/arkham-shard-ach
pip install -e packages/arkham-shard-ingest
# ... etc
```

### 3. Install spaCy Model (for entity extraction)

```bash
python -m spacy download en_core_web_sm
```

### 4. Install Node Dependencies

```bash
cd packages/arkham-shard-shell && npm install
```

### 5. Start Backend

```bash
python -m uvicorn arkham_frame.main:app --host 127.0.0.1 --port 8100
```

With auto-reload for development:
```bash
python -m uvicorn arkham_frame.main:app --host 127.0.0.1 --port 8100 --reload
```

### 6. Start UI Shell

In a new terminal:
```bash
cd packages/arkham-shard-shell
npm run dev
```

---

## Access Points

| Service | URL | Description |
|---------|-----|-------------|
| UI Shell | http://localhost:5173 | Development UI (Vite) |
| Backend API | http://localhost:8100 | FastAPI backend |
| Health Check | http://localhost:8100/health | Service status |
| API Docs | http://localhost:8100/docs | Swagger UI |
| OpenAPI Spec | http://localhost:8100/openapi.json | API specification |

When using Docker Compose, both UI and API are served from port 8100.

---

## Architecture

SHATTERED uses a **PostgreSQL-only** architecture:

| Component | Technology | Purpose |
|-----------|------------|---------|
| **Database** | PostgreSQL 15+ | Relational data, schema per shard |
| **Vectors** | pgvector extension | Semantic search, embeddings |
| **Job Queue** | PostgreSQL (SKIP LOCKED) | Background task processing |
| **Events** | PostgreSQL LISTEN/NOTIFY | Real-time event distribution |

This consolidation (replacing Redis + Qdrant) provides:
- Single dependency for deployment
- Air-gap compatible operation
- ACID transactions across vectors and data
- Simplified operations

---

## Available Shards (25)

All shards auto-register when installed:

| Category | Shards |
|----------|--------|
| **System** | dashboard, projects, settings |
| **Data** | ingest, documents, parse, embed, ocr, entities |
| **Search** | search |
| **Analysis** | ach, claims, credibility, contradictions, anomalies, patterns, provenance, summary |
| **Visualize** | graph, timeline |
| **Export** | export, reports, letters, packets, templates |

---

## Configuration

For a fresh Docker installation, generate per-installation secrets:

```bash
python scripts/configure_local.py
```

### Required Settings
| Variable | Default | Description |
|----------|---------|-------------|
| `DATABASE_URL` | Set for native development. Compose uses the configured PostgreSQL credentials. | PostgreSQL connection |
| `AUTH_SECRET_KEY` | Generated by configure_local.py | JWT signing key - use `openssl rand -hex 32` |

### Optional LLM Settings
| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_ENDPOINT` | `http://localhost:1234/v1` | LLM API endpoint (LM Studio, OpenAI, etc.) |
| `LM_STUDIO_URL` | - | Convenience variable for LM Studio |
| `VLM_ENDPOINT` | - | Vision model for OCR (Qwen-VL, GPT-4o) |
| `EMBED_MODEL` | `all-MiniLM-L6-v2` | Embedding model name |

### API Keys (environment only, never in config files)
- `LLM_API_KEY` - Generic LLM API key
- `OPENAI_API_KEY` - OpenAI
- `OPENROUTER_API_KEY` - OpenRouter
- `ANTHROPIC_API_KEY` - Anthropic
- `TOGETHER_API_KEY` - Together AI
- `GROQ_API_KEY` - Groq

### Other Settings
| Variable | Default | Description |
|----------|---------|-------------|
| `CORS_ORIGINS` | `localhost:5173,localhost:8100` | Allowed CORS origins |
| `ARKHAM_OFFLINE_MODE` | `false` | Air-gap mode (no model downloads) |
| `ARKHAM_SERVE_SHELL` | `false` | Serve static UI from backend |

---

## Worker Pools

Workers auto-spawn when jobs are submitted. Available pools:

| Pool | Type | Workers | Purpose |
|------|------|---------|---------|
| `io-file` | IO | 20 | File operations |
| `io-db` | IO | 10 | Database operations |
| `cpu-light` | CPU | 50 | Light processing |
| `cpu-heavy` | CPU | 6 | Heavy computations |
| `cpu-ner` | CPU | 8 | Named Entity Recognition |
| `cpu-extract` | CPU | 4 | Data extraction |
| `cpu-image` | CPU | 4 | Image processing |
| `cpu-archive` | CPU | 2 | Archive processing |
| `gpu-paddle` | GPU | 1 | OCR (2GB VRAM) |
| `gpu-qwen` | GPU | 1 | Vision tasks (8GB VRAM) |
| `gpu-whisper` | GPU | 1 | Audio transcription (4GB VRAM) |
| `gpu-embed` | GPU | 1 | Embedding generation (2GB VRAM) |
| `llm-enrich` | LLM | 4 | Data enrichment |
| `llm-analysis` | LLM | 2 | Analysis tasks |

Workers are managed via the Dashboard shard's Workers tab.

---

## Troubleshooting

### Backend won't start
1. Check Python version: `python --version` (need 3.10+)
2. Verify packages installed: `pip list | grep arkham`
3. Check port availability: `netstat -an | grep 8100`
4. Verify PostgreSQL is running and accessible

### UI won't start
1. Check Node version: `node --version` (need 18+)
2. Delete node_modules and reinstall: `rm -rf node_modules && npm install`
3. Check for port conflicts on 5173

### Database connection errors
1. Verify PostgreSQL is running
2. Check DATABASE_URL in .env
3. Ensure database exists with pgvector extension

### Vector search not working
1. Check pgvector extension is installed: `SELECT * FROM pg_extension WHERE extname = 'vector';`
2. Verify embedding model is downloaded (check logs for download progress)
3. For air-gap mode, ensure models are pre-cached in `ARKHAM_MODEL_CACHE`

### Shards not discovered
1. Verify shard package installed: `pip show arkham-shard-ach`
2. Check entry_points in shard's pyproject.toml
3. Look for import errors in backend logs
4. Restart the backend after installing new shards

### LLM features not working
1. LLM is optional - app works without it
2. Check LLM_ENDPOINT in .env
3. Verify LLM service is running (LM Studio, Ollama, etc.)
4. Check API key is set in environment (not config file)

---

## Development Tips

### Adding a new shard
1. Create package in `packages/arkham-shard-{name}/`
2. Use `arkham-shard-ach` as reference implementation
3. Add `pyproject.toml` with entry_points
4. Create `shard.yaml` manifest (v5 format)
5. Install with `pip install -e .`
6. Restart backend to discover

### Hot reload
- **Backend**: Use `--reload` flag with uvicorn
- **Frontend**: Vite HMR is automatic

### Checking shard registration
```bash
curl http://localhost:8100/api/shards | jq
```

### Checking service health
```bash
curl http://localhost:8100/health | jq
```

---

## Stop Services

```bash
# Docker
docker compose down

# Manual
# Ctrl+C in each terminal, or:

# Windows
netstat -ano | findstr :8100
taskkill /PID <pid> /F

# Linux/Mac
lsof -i :8100
kill -9 <pid>
```
