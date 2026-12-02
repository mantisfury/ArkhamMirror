"""Create a new Docker installation's .env without overwriting existing settings."""

import os
import secrets
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    target = root / ".env"
    settings = (root / ".env.example").read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(settings):
        if line in {"AUTH_SECRET_KEY=", "POSTGRES_PASSWORD="}:
            settings[i] = line + secrets.token_urlsafe(48)
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit("An .env file already exists. Keep the existing database credentials.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write("\n".join(settings) + "\n")
    print("Created .env for a new installation. Keep a private backup with the database backups.")


if __name__ == "__main__":
    main()
