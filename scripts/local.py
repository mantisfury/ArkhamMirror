"""Supported Docker startup and network checks. Requires only Python and Docker."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INTERNAL = {"database", "frontend"}
ISOLATED = "com.docker.network.bridge.gateway_mode_ipv4"


class UnsafeSetup(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise UnsafeSetup(reason)


def docker(*args, capture=True):
    # Rendered Compose settings and Docker inspect output can contain secrets.
    result = subprocess.run(
        ["docker", *args], cwd=ROOT, check=True, encoding="utf-8",
        capture_output=capture,
    )
    return result.stdout


def compose(providers=False):
    args = ["compose", "-p", "shattered", "-f", "docker-compose.yml"]
    if providers:
        args += ["-f", "docker-compose.providers.yml"]
    return args


def docker_host():
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").strip()
    for address in (endpoint, os.environ.get("DOCKER_HOST") or endpoint):
        require(address.startswith(("unix:///", "npipe:////./pipe/")),
                "Select a Docker context on this computer. Remote engines are unsupported.")


def preflight(args):
    version = docker("version", "--format", "{{.Server.Version}}").strip()
    major = re.match(r"^v?(\d+)\.", version)
    require(major and int(major[1]) >= 28, "Update Docker Engine to version 28 or newer.")
    proxies = docker("container", "ls", "-aq", "--filter", "name=^/shattered-traefik$")
    require(not proxies.strip(),
            "Retire the old shattered-traefik container before starting. See docs/local-network.md.")
    environment = docker(*args, "config", "--environment")
    for line in environment.splitlines():
        key, _, value = line.partition("=")
        if key == "APP_BIND_ADDRESS":
            require(value in {"", "127.0.0.1"},
                    "Remove APP_BIND_ADDRESS from .env and your shell. Only loopback is supported.")


def expected(providers):
    return {
        "app": INTERNAL | ({"providers"} if providers else set()),
        "browser": {"loopback", "frontend"},
        "file-worker": set(),
        "postgres": {"database"},
    }


def validate(config, providers):
    """Check the effective Compose configuration before starting any service."""
    services = config["services"]
    topology = expected(providers)
    require(set(services) == set(topology), "Unexpected Docker services.")
    for name, networks in topology.items():
        service = services[name]
        mode = "none" if name == "file-worker" else None
        require(set(service.get("networks", {})) == networks and service.get("network_mode") == mode,
                f"Unexpected networks for {name}.")
        require(name == "browser" or not service.get("ports"), f"Unexpected published port on {name}.")
    ports = services["browser"].get("ports", [])
    require(len(ports) == 1, "Expected one browser port.")
    port = ports[0]
    number = str(port.get("published", ""))
    require(port.get("host_ip") == "127.0.0.1" and port["target"] == 8100
            and port.get("protocol") == "tcp" and number.isdigit() and 0 < int(number) <= 65535,
            "Expected one TCP port on 127.0.0.1. Check APP_PORT.")
    for name, network in config["networks"].items():
        require(not network.get("external") and network.get("driver") == "bridge",
                "Unsupported Docker network driver.")
        if name in INTERNAL:
            require(network.get("internal") and not network.get("enable_ipv6")
                    and network.get("driver_opts", {}).get(ISOLATED) == "isolated",
                    f"Missing network isolation on {name}.")
    env = services["app"]["environment"]
    require(env.get("ARKHAM_OFFLINE_MODE") == ("false" if providers else "true"),
            "Unexpected offline mode.")
    if not providers:
        require(not services["app"].get("extra_hosts")
                and env.get("HF_HUB_OFFLINE") == "1"
                and not any(k.endswith("_API_KEY") for k in env),
                "Unexpected provider settings in private mode.")
    return str(int(number))


def status(args, config, providers, port):
    """Check the running services, not just the configuration on disk."""
    ids = docker(*args, "ps", "-q").split()
    require(ids, "The installation is stopped.")
    containers = json.loads(docker("inspect", *ids))
    topology = expected(providers)
    require(len(containers) == len(topology), "Missing or unexpected containers.")
    for c in containers:
        name = c["Config"]["Labels"]["com.docker.compose.service"]
        require(name in topology, "Unexpected service.")
        links = topology.pop(name)
        host = c["HostConfig"]
        require(not host["Privileged"], f"Unexpected privileges on {name}.")
        if name != "postgres":
            require(c["Config"]["User"] == "10001:10001" and host["CapDrop"] == ["ALL"]
                    and not host.get("CapAdd"), f"Unexpected user or capabilities on {name}.")
        if name in {"browser", "file-worker"}:
            require(host["ReadonlyRootfs"], f"Missing read-only filesystem on {name}.")
        if name == "file-worker":
            volumes = [m for m in c["Mounts"] if m["Type"] != "tmpfs"]
            require(len(volumes) == 1 and volumes[0]["Destination"] == "/run/arkham-worker"
                    and volumes[0].get("Name") == config["volumes"]["worker_socket"]["name"],
                    "Unexpected file worker mounts.")
        if name == "browser":
            require(not c["Mounts"] and host["Sysctls"].get("net.ipv4.ip_forward") == "0",
                    "Unexpected browser mounts or forwarding.")
        if name == "app":
            env = dict(item.split("=", 1) for item in c["Config"]["Env"] if "=" in item)
            require(env.get("ARKHAM_FILE_WORKER") == "required"
                    and env.get("ARKHAM_SERVE_SHELL") == "true",
                    "The app must use the isolated file worker and local browser.")
            for key, target, writable in (
                ("worker_socket", "/run/arkham-worker", False),
                ("model_cache", "/app/embedding_cache", providers),
            ):
                mounts = [m for m in c["Mounts"] if m["Destination"] == target]
                require(len(mounts) == 1 and mounts[0].get("Name") == config["volumes"][key]["name"]
                        and mounts[0]["RW"] == writable, f"Unexpected app mount for {key}.")
            require(env.get("ARKHAM_OFFLINE_MODE") == ("false" if providers else "true"),
                    "Unexpected running app mode.")
            if not providers:
                require(not any(k.endswith("_API_KEY") for k in env)
                        and host["Dns"] == ["127.0.0.1"], "Unexpected app DNS or keys.")
        require(c["State"]["Health"]["Status"] == "healthy", f"{name} is not healthy.")
        settings = c["NetworkSettings"]
        bindings = {k: v for k, v in (settings["Ports"] or {}).items() if v}
        published = {"8100/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]}
        require(bindings == (published if name == "browser" else {}),
                f"Unexpected running port on {name}.")
        network_names = {config["networks"][net]["name"] for net in links}
        require(set(settings["Networks"]) == (network_names or {"none"}),
                f"Unexpected running networks on {name}. Check the provider mode.")
        if links <= INTERNAL:
            for network in settings["Networks"].values():
                require(not network.get("Gateway") and not network.get("IPv6Gateway"),
                        f"Unexpected network gateway on {name}.")
    for name in config["networks"]:
        info = json.loads(docker("network", "inspect", config["networks"][name]["name"]))[0]
        if name in INTERNAL:
            require(info["Internal"] and not info["EnableIPv6"]
                    and info["Options"].get(ISOLATED) == "isolated",
                    f"Missing running network isolation on {name}.")
        require(set(info.get("Containers", {})) <= {c["Id"] for c in containers},
                f"Unexpected container attached to {name}.")
    print(f"Healthy local installation at http://127.0.0.1:{port}")
    print("App outbound connections are enabled." if providers else "App outbound connections are disabled.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "up", "status", "stop"))
    parser.add_argument("--providers", action="store_true",
                        help="Allow outbound connections from the app, including to cloud services.")
    opts = parser.parse_args()
    docker_host()
    args = compose(opts.providers)
    if opts.action == "stop":
        docker(*args, "stop", capture=False)
        return
    preflight(args)
    config = json.loads(docker(*args, "config", "--format", "json"))
    port = validate(config, opts.providers)
    if opts.action == "build":
        docker(*args, "build", "--pull", "app", "postgres", capture=False)
        return
    if opts.action == "up":
        if opts.providers:
            print("WARNING: Enabling outbound connections. Case data may leave this computer.", flush=True)
        docker(*args, "up", "-d", "--no-build", "--pull", "never", "--wait",
               "--wait-timeout", "300", capture=False)
    try:
        status(args, config, opts.providers, port)
    except (UnsafeSetup, KeyError, ValueError, subprocess.CalledProcessError):
        if opts.action == "up":
            docker(*args, "stop", "browser", "app", capture=False)
        raise


if __name__ == "__main__":
    try:
        main()
    except UnsafeSetup as exc:
        sys.exit(str(exc))
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError):
        sys.exit("Could not verify the local stack. Check Docker, your .env and docs/local-network.md.")
