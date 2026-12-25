"""Runs `.orch/iac/db-healthcheck.sh` against a real TimescaleDB. Needs Docker, so it skips without it.

The pinned image also ships older versions of the extension, so one container is enough: a database
created on an older one stands for a data folder that an older image initialised.
"""

import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".orch/iac/db-healthcheck.sh"
IMAGES = ROOT / ".orch/iac/images.yaml"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True, timeout=600)


def _has_docker() -> bool:
    return shutil.which("docker") is not None and _docker("info", check=False).returncode == 0


pytestmark = pytest.mark.skipif(not SCRIPT.exists() or not _has_docker(), reason="needs the full checkout and Docker")


def _psql(container: str, db: str, sql: str) -> str:
    args = ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", "skewer", "-d", db, "-c", sql]
    return _docker("exec", container, *args).stdout.strip()


@pytest.fixture
def container():
    name = f"skewer-healthcheck-test-{uuid.uuid4().hex[:8]}"
    image = yaml.safe_load(IMAGES.read_text())["timescale"]
    env = ["-e", "POSTGRES_USER=skewer", "-e", "POSTGRES_PASSWORD=skewer", "-e", "POSTGRES_DB=skewer"]
    # docker cp, not a bind mount, so this also works against a daemon that can't see the checkout.
    _docker("create", "--name", name, *env, image)
    try:
        _docker("cp", str(SCRIPT), f"{name}:/db-healthcheck.sh")
        _docker("start", name)
        _wait_until_ready(name)
        yield name
    finally:
        _docker("rm", "--force", "--volumes", name, check=False)


def _wait_until_ready(container: str) -> None:
    # Over TCP, as the script does: the server that initialises the data folder has no TCP listener.
    deadline = time.monotonic() + 120
    while _docker("exec", container, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "skewer", check=False).returncode:
        assert time.monotonic() < deadline, _docker("logs", container).stderr
        time.sleep(1)


def test_updates_an_older_extension(container):
    current = _psql(container, "skewer", "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    older = _psql(
        container,
        "skewer",
        "SELECT version FROM pg_available_extension_versions WHERE name = 'timescaledb' "
        f"AND string_to_array(split_part(version, '-', 1), '.')::int[] < string_to_array('{current}', '.')::int[] "
        "AND version ~ '^[0-9.]+$' ORDER BY string_to_array(version, '.')::int[] DESC LIMIT 1",
    )
    assert older, f"the image ships no version older than {current}"

    # template0, since template1 and the image's own databases already have the current version.
    _psql(container, "skewer", "CREATE DATABASE old TEMPLATE template0")
    _psql(container, "old", f"CREATE EXTENSION timescaledb VERSION '{older}'")
    installed = "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'"
    assert _psql(container, "old", installed) == older

    run = _docker("exec", container, "sh", "/db-healthcheck.sh", check=False)

    assert run.returncode == 0, run.stderr
    assert _psql(container, "old", installed) == current
