"""Opt-in Antigravity transport. Trust the administrator's isolated allowlisting proxy."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
from urllib.parse import urlsplit

from forgecruise.errors import InfraError

PURPOSE = "net.forgecruise.purpose"


def inspect_resource(kind: str, name: str, env: dict[str, str]) -> dict:
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}", name):
        raise InfraError(
            "Missing or invalid FORGECRUISE_AGY_AUTH_VOLUME or FORGECRUISE_AGY_NETWORK"
        )
    try:
        return json.loads(
            subprocess.check_output(
                ["docker", kind, "inspect", "--", name],
                env=env,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        )[0]
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise InfraError(f"Unable to inspect dedicated agy {kind}") from exc


def configuration(env: dict[str, str]) -> tuple[str, str, str]:
    auth = os.getenv("FORGECRUISE_AGY_AUTH_VOLUME", "")
    network = os.getenv("FORGECRUISE_AGY_NETWORK", "")
    proxy = os.getenv("FORGECRUISE_AGY_PROXY", "")
    volume = inspect_resource("volume", auth, env)
    if (
        volume.get("Name") != auth
        or volume.get("Driver") != "local"
        or volume.get("Options")
        or (volume.get("Labels") or {}).get(PURPOSE) != "agy-auth"
    ):
        raise InfraError("Expected labelled local agy authentication volume without bind options")
    bridge = inspect_resource("network", network, env)
    peers = bridge.get("Containers") or {}
    if (
        bridge.get("Name") != network
        or bridge.get("Driver") != "bridge"
        or not bridge.get("Internal")
        or bridge.get("EnableIPv6")
        or (bridge.get("Options") or {}).get("com.docker.network.bridge.gateway_mode_ipv4")
        != "isolated"
        or (bridge.get("Labels") or {}).get(PURPOSE) != "agy-egress"
        or len(peers) != 1
    ):
        raise InfraError("Expected dedicated isolated internal bridge with one agy proxy")
    peer = next(iter(peers.values()))
    try:
        host = ipaddress.IPv4Interface(peer["IPv4Address"]).ip
        url = urlsplit(proxy)
        if not url.port or proxy != f"http://{host}:{url.port}":
            raise ValueError("Invalid proxy")
    except (KeyError, ValueError) as exc:
        raise InfraError("FORGECRUISE_AGY_PROXY must address the sole proxy IP and port") from exc
    return auth, bridge["Id"], proxy


def configure(args: list[str], env: dict[str, str]) -> list[str]:
    auth, network, proxy = configuration(env)
    position = args.index("--network=none")
    args[position : position + 1] = [
        "--network=" + network,
        "--mount",
        f"type=volume,src={auth},dst=/run/agy-auth,readonly,volume-nocopy",
        "--env",
        "FORGECRUISE_AGY_AUTH_DIR=/run/agy-auth",
        "--env",
        "XDG_DATA_HOME=/run/agy-auth",
        "--env",
        "HTTPS_PROXY=" + proxy,
        "--env",
        "HTTP_PROXY=" + proxy,
        "--env",
        "https_proxy=" + proxy,
        "--env",
        "http_proxy=" + proxy,
        "--env",
        "NO_PROXY=localhost,127.0.0.1",
        "--env",
        "no_proxy=localhost,127.0.0.1",
    ]
    return args
