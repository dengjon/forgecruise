import pytest

from forgecruise.errors import InfraError
from forgecruise.execution import antigravity as agy
from forgecruise.execution import model_command


def test_antigravity_isolation_and_denials(monkeypatch):
    volume = {"Name": "auth-only", "Driver": "local", "Labels": {agy.PURPOSE: "agy-auth"}}
    network = {
        "Name": "restricted",
        "Id": "network-id",
        "Internal": True,
        "Driver": "bridge",
        "Labels": {agy.PURPOSE: "agy-egress"},
        "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
        "Containers": {"proxy": {"IPv4Address": "192.0.2.9/24"}},
    }
    monkeypatch.setenv("FORGECRUISE_AGY_NETWORK", "restricted")
    monkeypatch.setenv("FORGECRUISE_AGY_AUTH_VOLUME", "auth-only")
    monkeypatch.setenv("FORGECRUISE_AGY_PROXY", "http://192.0.2.9:3128")
    monkeypatch.setattr(
        agy, "inspect_resource", lambda kind, name, env: network if kind == "network" else volume
    )
    args = agy.configure(["--network=none"], {})
    assert "--network=network-id" in args
    assert any("dst=/run/agy-auth,readonly" in s for s in args)
    assert model_command("antigravity", "task", False)[0] == "agy"
    assert "accept-edits" in model_command("antigravity", "task", False)
    for obj, key, value in [
        (volume, "Options", {"type": "bind"}),
        (network, "Internal", False),
        (network, "EnableIPv6", True),
        (network, "Containers", {}),
        (network, "Options", {}),
        (network, "Driver", "host"),
    ]:
        with monkeypatch.context() as ctx:
            ctx.setitem(obj, key, value)
            with pytest.raises(InfraError):
                agy.configure(["--network=none"], {})
    monkeypatch.setenv("FORGECRUISE_AGY_PROXY", "http://other.invalid")
    with pytest.raises(InfraError):
        agy.configuration({})
