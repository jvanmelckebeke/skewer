"""Runs `.orch/iac/db-healthcheck.sh` against a real TimescaleDB. Needs Docker, so it skips without it,
unless REQUIRE_DOCKER is set.

The pinned image also ships older versions of the extension, so one container is enough: a database
created on an older one stands for a data folder that an older image initialised.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".orch/iac/db-healthcheck.sh"
IMAGES = ROOT / ".orch/iac/images.yaml"


def _has_docker() -> bool:
    return (
        shutil.which("docker") is not None and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
    )


pytestmark = pytest.mark.skipif(
    not os.getenv("REQUIRE_DOCKER") and (not SCRIPT.exists() or not _has_docker()),
    reason="needs the full checkout and Docker",
)


def _exec(container: DockerContainer, *args: str) -> str:
    code, output = container.exec(list(args))
    assert code == 0, output.decode()
    return output.decode().strip()


def _psql(container: DockerContainer, db: str, sql: str) -> str:
    args = ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", "skewer", "-d", db, "-c", sql]
    return _exec(container, *args)


@pytest.fixture
def container():
    image = yaml.safe_load(IMAGES.read_text())["timescale"]
    # A copy, not a bind mount, so this also works against a daemon that can't see the checkout.
    # Ready over TCP, as the script connects: the server that initialises the data folder has no TCP listener.
    db = (
        DockerContainer(image)
        .with_envs(POSTGRES_USER="skewer", POSTGRES_PASSWORD="skewer", POSTGRES_DB="skewer")
        .with_copy_into_container(SCRIPT, "/db-healthcheck.sh")
        .waiting_for(ExecWaitStrategy(["pg_isready", "-q", "-h", "127.0.0.1", "-U", "skewer"]))
    )
    with db:
        yield db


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

    _exec(container, "sh", "/db-healthcheck.sh")

    assert _psql(container, "old", installed) == current
