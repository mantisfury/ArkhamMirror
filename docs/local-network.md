# Local Docker access

**Use ArkhamMirror only on a trusted computer. Remote connections are unsafe and unsupported.** Keep Docker, its host and your browser up to date. Anyone who administers the host or Docker can access stored case files and configuration.

## Start a private installation

Use a local Docker Engine version 28 or newer with the Compose plugin and Linux containers. Older Docker versions have a [documented exception to loopback port isolation](https://docs.docker.com/engine/network/port-publishing/). Run the commands from the repository folder. Use `python3` if your system calls Python 3 by that name.

1. On a **new** installation, run `python scripts/configure_local.py` once to generate the private settings file. For an upgrade, keep the existing database password and follow the [backup and upgrade guide](../STARTUP.md#upgrading-existing-docker-installations).
2. Run `python scripts/local.py build` to prepare the two images. Building downloads software and requires internet access.
3. Run `python scripts/local.py up` to start using the locally built images. The launcher uses the shipped configuration explicitly and checks the Docker host, engine version, network settings and running containers.
4. Open the local address printed by the launcher. For a new installation, run `docker compose -f docker-compose.yml exec app python -m arkham_frame.auth.bootstrap` to obtain the one-time setup token. Complete setup in the browser.

Use `python scripts/local.py status` to recheck the running setup or `python scripts/local.py stop` to stop it without deleting data. To change the local port, set `APP_PORT` to a free port in `.env` and run `python scripts/local.py up` again. Direct Compose commands bypass the launcher's checks and may load additional configuration files. Keep the launcher as your normal way to start the app.

## What the default protects

- Only the `browser` relay publishes a port, on `127.0.0.1`. It forwards traffic to the app and has no database connection, provider credentials or case volumes.
- The app and database use isolated internal Docker networks without an external gateway. The app runs with offline mode enabled. Configured provider credentials in `.env` are omitted. PostgreSQL has no host port.
- The file worker has no IP network or access to the case and database volumes. The app communicates with it through a local socket.
- Local keyword search and bundled English OCR work offline. The app mounts a dedicated [embedding model cache](airgap_deployment.md#optional-embedding-model) read-only. Missing models cannot download, and endpoints running on the host are unreachable from the app in this mode.

These controls cover the running containers. Building, updating software, your browser, other host programs and links you choose to open may still use the internet. For especially sensitive work, disconnect the computer after preparing the required software. Use encrypted backups and a separate operating system account.

## Upgrading an older shared installation

Disconnect clients and back up the database, uploads and private configuration first. Older downloads stored only inside the app container are lost on recreation. Preserve trusted models separately before replacing that container. Stop the old stack **before updating**, using its old configuration. Do not remove its volumes. If you used the bundled Traefik proxy, retire the `shattered-traefik` container and preserve any private certificate files separately. The launcher refuses to start while that container exists. The proxy configuration has been removed.

Remove any `APP_BIND_ADDRESS` override from `.env` and your shell. The shipped configuration fixes the listener to loopback even when an old override is present. Unset old `COMPOSE_FILE` overrides and check for custom Compose files, running proxies, port forwarding and tunnels. The launcher cannot detect every program that forwards connections or remote desktop sessions. An upgrade cannot disable these on your host.

## Optional outbound provider access

**Leave this off for private cases.** A local model server on the host or an external service requires explicitly allowing outgoing connections. Review existing settings, including saved provider addresses and credentials, before enabling this option.

After preparing the images, run `python scripts/local.py up --providers`. This grants the application general outbound network access, including to the host and internet. Configured provider keys become available to it. Provider requests may disclose case text or images. Models may download. This setting does not open an incoming port to other machines. The database and file worker stay isolated. Check this mode with `python scripts/local.py status --providers`.

To return to private operation, finish outstanding jobs and run `python scripts/local.py up` without the flag. Then run `python scripts/local.py status`. Changing modes recreates the app and can interrupt work. A simple restart keeps the current mode. Changing `ARKHAM_OFFLINE_MODE` in an old `.env` does not change the shipped Docker network configuration.
