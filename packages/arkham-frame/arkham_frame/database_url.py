"""Resolve a PostgreSQL URL consistently for the web process and operator tools."""

import os
from urllib.parse import quote


def database_url(default: str) -> str:
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    if not os.environ.get("PGHOST"):
        return default
    user = quote(os.environ["PGUSER"], safe="")
    password = quote(os.environ["PGPASSWORD"], safe="")
    database = quote(os.environ["PGDATABASE"], safe="")
    host = os.environ["PGHOST"]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"postgresql://{user}:{password}@{host}:{int(os.getenv('PGPORT', '5432'))}/{database}"
