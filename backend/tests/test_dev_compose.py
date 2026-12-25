from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yaml"


# The dev backend container holds only backend/, so the compose file is out of reach there.
@pytest.mark.skipif(not COMPOSE.exists(), reason="needs the full checkout")
def test_dev_db_updates_the_timescaledb_extension():
    db = yaml.safe_load(COMPOSE.read_text())["services"]["db"]

    script = "./.orch/iac/db-healthcheck.sh"
    assert f"{script}:/db-healthcheck.sh:ro" in db["volumes"]
    assert db["healthcheck"]["test"] == ["CMD", "sh", "/db-healthcheck.sh"]
    assert "ALTER EXTENSION timescaledb UPDATE" in (ROOT / script).read_text()
