"""Check shipped Compose settings. --running also tests a private stack."""

import argparse
import copy
import http.client
import json
from unittest.mock import patch

import local


def refused(fn, *args):
    try:
        fn(*args)
    except local.UnsafeSetup:
        return
    raise AssertionError("Unsafe setup was accepted")


def settings():
    # Synthetic legacy .env values must never publish publicly or turn off
    # private mode, even when the launcher is bypassed.
    with patch.dict("os.environ", {
        "APP_BIND_ADDRESS": "0.0.0.0", "APP_PORT": "8111", "ARKHAM_OFFLINE_MODE": "false",
        "POSTGRES_PASSWORD": "synthetic", "OPENAI_API_KEY": "synthetic",
    }):
        for providers in (False, True):
            config = json.loads(local.docker(*local.compose(providers), "config", "--format", "json"))
            assert local.validate(config, providers) == "8111"
            services = config["services"]
            cache = [v for v in services["app"]["volumes"] if v["target"] == "/app/embedding_cache"]
            assert len(cache) == 1 and cache[0]["source"] == "model_cache"
            assert bool(cache[0].get("read_only")) == (not providers)
            assert services["app"]["environment"]["HF_HUB_CACHE"] == "/app/embedding_cache"
            if providers:
                assert services["app"]["environment"]["OPENAI_API_KEY"] == "synthetic"
            else:
                assert "OPENAI_API_KEY" not in services["app"]["environment"]
            for name in ("file-worker", "browser"):
                helper = services[name]
                assert helper["user"] == "10001:10001" and helper["read_only"]
                assert helper["cap_drop"] == ["ALL"] and not helper.get("environment")
                assert "no-new-privileges:true" in helper["security_opt"]
            assert not services["browser"].get("volumes")
            worker = services["file-worker"]
            assert len(worker["volumes"]) == 1 and worker["volumes"][0]["source"] == "worker_socket"
            assert worker["network_mode"] == "none"
            for target in ("app", "postgres", "file-worker"):
                unsafe = copy.deepcopy(config)
                unsafe["services"][target]["ports"] = [1234]
                refused(local.validate, unsafe, providers)
            config["services"]["browser"]["ports"][0]["host_ip"] = "0.0.0.0"
            refused(local.validate, config, providers)
    for responses in (["27.5.1"], ["28.1.1", "old-proxy"], ["28.1.1", "", "APP_BIND_ADDRESS=0.0.0.0"]):
        with patch.object(local, "docker", side_effect=responses):
            refused(local.preflight, local.compose())
    with patch.object(local, "docker", return_value="ssh://example.invalid"):
        refused(local.docker_host)
    print("Private, provider and legacy configuration checks passed.")


def running(args):
    config = json.loads(local.docker(*args, "config", "--format", "json"))
    port = local.validate(config, False)
    local.status(args, config, False, port)
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=15)
    try:
        connection.request("GET", "/health")
        assert connection.getresponse().status == 200
    finally:
        connection.close()

    # UDP connect selects a route without sending a datagram. Use a reserved
    # documentation address. Both processes must have no route.
    no_route = """
import errno, socket
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
    assert peer.connect_ex(("192.0.2.1", 443)) == errno.ENETUNREACH
"""
    for name in ("app", "file-worker"):
        local.docker(*args, "exec", "-T", name, "python", "-IS", "-c", no_route)
    print("Loopback requests work. App and file worker have no external IPv4 route.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--running", action="store_true")
    options = parser.parse_args()
    settings()
    if options.running:
        running(local.compose())
