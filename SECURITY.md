# SHATTERED Security Guide

**Current support scope.** This release targets one operator on a trusted local Docker host. Shared hosting and the Traefik configuration below remain experimental. [Known limitations, account restrictions and test results](docs/known-limitations.md) · [Installation and upgrade guidance](STARTUP.md#upgrading-existing-docker-installations)


This document covers security best practices for deploying and operating SHATTERED.

## Table of Contents

- [Quick Security Checklist](#quick-security-checklist)
- [Authentication](#authentication)
- [Authorization & Roles](#authorization--roles)
- [Multi-Tenancy](#multi-tenancy)
- [Network Security](#network-security)
- [Rate Limiting](#rate-limiting)
- [Audit Logging](#audit-logging)
- [Experimental reverse proxy](#production-deployment-unqualified)
- [Security Headers](#security-headers)
- [Data Protection](#data-protection)
- [Reporting Vulnerabilities](#reporting-vulnerabilities)

---

## Quick Security Checklist

For a local installation, generate unique secrets, keep port 8100 on loopback, and back up the database, document volume and private configuration together. The setup token is available to the Docker operator through `docker compose exec app python -m arkham_frame.auth.bootstrap`. The installation owner chooses the first password in the browser.

---

## Authentication

### JWT-Based Authentication

SHATTERED uses JWT (JSON Web Tokens) for stateless authentication:

- Tokens are signed with `AUTH_SECRET_KEY`
- Default expiration: 1 hour (configurable via `JWT_LIFETIME_SECONDS`)
- Tokens are stored in browser localStorage

### Secret Key Requirements

```bash
# Generate a secure key (minimum 32 bytes)
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

**Important**:
- Never use the default key in production
- Rotate keys periodically (existing sessions will be invalidated)
- An unset key or a shipped example value gets a random process-local key. Set a
  unique, persistent key for multi-worker deployments and to keep sessions after restarts.
- Keep the key secret - do not commit to version control

### Initial Setup

On first access, SHATTERED prompts for initial configuration:

1. **Tenant Creation**: Organization name and settings
2. **Admin Account**: Email, password, and display name

This is a one-time setup. After completion, the setup endpoint is disabled.

### Password Requirements

- Minimum 8 characters
- No complexity requirements enforced (users should choose strong passwords)
- Passwords are stored using FastAPI Users’ configured password hasher

---

## Authorization & Roles

### Role Hierarchy

The table below describes the default with teams off. With [project teams](docs/project-teams.md) enabled, the owner retains account administration. Other administrators can see all active projects. Analysts and supervised viewers must have explicit grants. The server restricts non-owner accounts to team casework and personal account functions.

| Role | Description | Capabilities |
|------|-------------|--------------|
| **Admin** | Organization administrator | Organization account management and the reviewed shared features |
| **Analyst** | Standard user | Create and edit within supported organization-scoped features |
| **Viewer** | Read-only access | Read supported organization-scoped records |

### Role-Based Access Control

Endpoints are protected by role requirements:

```python
# Admin-only endpoints
@router.get("/users", dependencies=[Depends(require_admin)])

# Any authenticated user
@router.get("/documents", dependencies=[Depends(require_auth)])
```

### Frontend Route Protection

- `ProtectedRoute`: Requires authentication
- `AdminRoute`: Requires admin role

Unauthorized access redirects to login.

---

## Multi-Tenancy

### Tenant Isolation

Templates, Letters, Reports and Packets scope their reviewed operations to the authenticated organization and role. Several older investigation services use installation-wide storage. A central route check reserves those services for the installation owner on the original single-organization database. Existing multi-organization installations retain account access and those four reviewed shards. The server denies access to legacy services when ownership is ambiguous. See the [upgrade instructions](STARTUP.md#upgrading-existing-docker-installations) for the effect on historical records.

---

## Network Security

### Development vs Production

| Mode | Ports Exposed | Use Case |
|------|---------------|----------|
| Local Docker | 8100 on IPv4 loopback. PostgreSQL has no host port | Single-machine use |
| Experimental proxy | 80, 443 only | Shared hosting is unqualified |

### Experimental proxy network isolation

Use Docker Engine 28 or newer for loopback port isolation. For shared LAN access,
bind the app to the server's LAN address with `APP_BIND_ADDRESS`. The database
stays inside the Docker network. The HTTPS overlay requires Compose 2.24.4 or newer.
Restrict remote deployments to trusted clients with a VPN or enforce independent
authentication at the proxy for the entire app. The Templates role checks cover
template operations and shared-template generation. Other shard routes have
their own access controls.

Using `docker-compose.traefik.yml`:

- Only Traefik exposes ports 80/443
- PostgreSQL is internal only
- Application communicates via Docker network

### Firewall Recommendations

```bash
# Allow only HTTP/HTTPS
ufw allow 80/tcp
ufw allow 443/tcp
ufw deny 5432/tcp   # Block external PostgreSQL
```

---

## Rate Limiting

### Configuration

```env
RATE_LIMIT_DEFAULT=100/minute    # General API endpoints
RATE_LIMIT_UPLOAD=20/minute      # File upload endpoints
RATE_LIMIT_AUTH=10/minute        # Login/authentication endpoints
```

Throttled API requests receive HTTP 429 with a `Retry-After` header in seconds. Each client IP has separate budgets for sign-in and setup, multipart uploads, and general API traffic.

---

## Audit Logging

### Events Logged

| Event Type | Trigger |
|------------|---------|
| `tenant.created` | Initial setup completed |
| `user.created` | New user created by admin |
| `user.updated` | User profile modified |
| `user.deleted` | User removed from system |
| `user.deactivated` | User account disabled |
| `user.reactivated` | User account re-enabled |
| `user.role.changed` | User role modified |

### Audit Log Contents

Each entry includes:
- Timestamp (UTC)
- Event type
- Actor (user who performed action)
- Target (affected resource)
- IP address
- User agent
- Additional metadata

### Retention

Audit logs are stored indefinitely. Consider implementing log rotation for long-running deployments.

### Accessing Logs

- **UI**: Settings → Audit Log (admin only)
- **API**: `GET /api/auth/audit`
- **Export**: CSV or JSON via API

---

## Production Deployment (unqualified)

### Traefik Configuration

The repository includes an experimental Traefik configuration:

```bash
docker compose -f docker-compose.yml -f docker-compose.traefik.yml up -d
```

### Let's Encrypt Certificates

- Automatic certificate provisioning
- Automatic renewal (30 days before expiry)
- HTTP-01 challenge (requires port 80 access)

### Certificate Storage

```bash
# Create with correct permissions
touch traefik/acme.json
chmod 600 traefik/acme.json
```

**Important**: `acme.json` must have 600 permissions or Traefik will refuse to start.

### TLS Configuration

- TLS 1.2 and 1.3 only (older versions disabled)
- Strong cipher suites
- HSTS enabled with 1-year max-age

---

## Security Headers

### Headers Applied

| Header | Value | Purpose |
|--------|-------|---------|
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains; preload` | Force HTTPS |
| `X-Content-Type-Options` | `nosniff` | Prevent MIME sniffing |
| `X-Frame-Options` | `DENY` | Prevent clickjacking |
| `X-XSS-Protection` | `1; mode=block` | XSS filter (legacy) |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Limit referrer info |
| `Content-Security-Policy` | See below | Control resource loading |

### Content Security Policy

```
default-src 'self';
script-src 'self' 'unsafe-inline' 'unsafe-eval';
style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:;
font-src 'self' data:;
connect-src 'self' ws: wss:;
frame-ancestors 'none';
```

**Note**: `unsafe-inline` and `unsafe-eval` are required for React development builds. Consider removing for production builds with pre-built assets.

---

## Data Protection

### Data at Rest

- Database files stored on Docker volumes
- Consider full-disk encryption for sensitive deployments
- Regular backups recommended

### Data in Transit

- HTTPS enforced via Traefik in production
- Internal Docker network for service-to-service communication
- No sensitive data in URLs or query parameters

### Sensitive Data Handling

- Passwords stored as one-way hashes
- JWT secrets never logged
- API keys stored in environment variables (not in database)

### File Upload Security

- Filename sanitization (special characters removed)
- Path traversal prevention
- File type validation
- Configurable allowed directories

---

## CORS Configuration

### Development (Default)

```env
# Allows localhost variants
CORS_ORIGINS=http://localhost:3100,http://127.0.0.1:3100
```

### Production

```env
# Restrict to your domain only
CORS_ORIGINS=https://your-domain.com
```

### With Traefik

The `docker-compose.traefik.yml` automatically sets:

```env
CORS_ORIGINS=https://${DOMAIN}
```

---

## Environment Security

### Required Variables

| Variable | Description |
|----------|-------------|
| `AUTH_SECRET_KEY` | JWT signing key (generate securely) |
| `POSTGRES_PASSWORD` | Database password |

### Production Variables

| Variable | Description |
|----------|-------------|
| `DOMAIN` | Your domain name |
| `ACME_EMAIL` | Let's Encrypt notification email |
| `CORS_ORIGINS` | Allowed CORS origins |

### Secrets Management

For production:
- Use Docker secrets or environment files
- Never commit `.env` to version control
- Consider HashiCorp Vault or similar for enterprise

---

## Reporting Vulnerabilities

If you discover a security vulnerability:

1. **Do not** open a public GitHub issue
2. Email security concerns to the maintainer
3. Include:
   - Description of the vulnerability
   - Steps to reproduce
   - Potential impact
   - Suggested fix (if any)

We aim to respond within 48 hours and provide a fix within 7 days for critical issues.

---

## Security Roadmap

### Implemented

- [x] JWT authentication
- [x] Role-based access control
- [x] Multi-tenant data isolation
- [x] Rate limiting
- [x] CORS configuration
- [x] Security headers
- [x] XSS prevention (DOMPurify)
- [x] Path traversal protection
- [x] Audit logging
- [x] HTTPS via Traefik

### Planned

- [ ] Login attempt logging
- [ ] Session management (logout all devices)
- [ ] Two-factor authentication (2FA)
- [ ] API key authentication
- [ ] IP allowlisting
- [ ] Automated security scanning

---

*Last updated: January 2026*
