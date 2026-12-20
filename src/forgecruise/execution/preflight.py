"""Validate runtime isolation and recover only a single daemon's workers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from forgecruise.errors import InfraError
from forgecruise.models import Run

from .antigravity import configuration
from .docker import ENV, Docker, image_id

PROBE = """
import json,os,pathlib,platform,socket,sys
def check(value):
    if not value:
        raise SystemExit(1)

check(os.getuid()!=0)
check(socket.if_nameindex()==[(1,'lo')])
check(not os.path.exists('/var/run/docker.sock'))
check(not os.path.exists('.git'))
check(pathlib.Path('probe').read_text()==sys.argv[1])
check(os.statvfs('/').f_flag & os.ST_RDONLY)
check(os.statvfs('/work').f_flag & os.ST_RDONLY)
pathlib.Path('/tmp/fc-probe').write_text('ok')
print(json.dumps({"python":platform.python_version(),"uid":str(os.getuid())}))
"""


def label(state: Path) -> str:
    value = hashlib.sha256(os.fsencode(state.resolve())).hexdigest()
    return f"net.forgecruise.worker={value}"


def cleanup(state: Path) -> int:
    """Caller must own the daemon lock. Never enumerate unrelated containers."""
    try:
        listing = subprocess.check_output(
            [
                "docker",
                "ps",
                "--all",
                "--filter",
                "label=" + label(state),
                "--format",
                "{{.Names}}",
            ],
            env=ENV,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        names = [n for n in listing.decode().splitlines() if re.fullmatch(r"fc-[0-9a-f]{32}", n)]
        if names:
            subprocess.run(
                ["docker", "rm", "--force", *names],
                env=ENV,
                timeout=30,
                capture_output=True,
                check=True,
            )
        return len(names)
    except (OSError, subprocess.SubprocessError) as exc:
        raise InfraError("Unable to reconcile ForgeCruise Docker workers") from exc


def probe(docker: Docker, state: Path, provider: str) -> dict[str, str]:
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = {"docker_image": image_id(docker.image)}
    run = Run(
        run_id="probe",
        project_id="probe",
        plan_id="probe",
        revision_id="probe",
        revision_digest="probe",
    )
    run.budget_limits.max_attempt_wall_ms = 15000
    with tempfile.TemporaryDirectory(dir=state) as temp:
        root = Path(temp).resolve()
        marker = os.urandom(8).hex()
        (root / "probe").write_text(marker)
        result = docker.run(
            "probe", info["docker_image"], root, ["python3", "-I", "-c", PROBE, marker], True, run
        )
        if result.code or result.error:
            raise InfraError("Docker isolation probe failed")
        try:
            info.update(json.loads(result.log))
        except ValueError as exc:
            raise InfraError("Invalid Docker probe response") from exc
        if provider != "offline":
            info["agent_image"] = image_id(docker.agent_image)
            version = docker.run(
                "probe",
                info["agent_image"],
                root,
                ["agy" if provider == "antigravity" else provider, "--version"],
                True,
                run,
            )
            if version.code or version.error:
                raise InfraError(f"Failed to probe {provider} CLI")
            info["agent_version"] = version.log.decode("utf8", "replace").strip()[:200]
            if provider == "antigravity":
                configuration(ENV)
                info["transport"] = "isolated agy proxy and dedicated auth volume; login untested"
    return info
