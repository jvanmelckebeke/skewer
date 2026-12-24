import { readFileSync } from "node:fs";
import { RepoSecret, secretTemplate } from "@iac/components/secrets";
import { WebService } from "@iac/components/webservice";

// The database was initialised with this password, so it is taken over, not generated.
const password = new RepoSecret("db", { adopt: { path: "wstation/finance", field: "skewer_postgres_password" } });

// Compose reads a lone $ in a healthcheck as its own variable.
const dbHealthcheck = readFileSync("db-healthcheck.sh", "utf8").replace(/\$/g, "$$$$");

new WebService("skewer", {
  image: { build: "lab/skewer" },
  machine: "wstation",
  host: "skewer.wstation.jarivm.be",
  port: 8000,
  // No login: only the tailnet and LAN reach it.
  auth: false,
  user: "appuser",
  // ibkr-svc's own network. skewer never joins ib-gateway itself.
  networks: ["ibkr-svc"],
  resources: { limits: { cpus: "1.0", memory: "1.5G" }, reservations: { memory: "128M" } },
  healthcheck: ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health')\""],
  healthTiming: { interval: "30s", timeout: "10s", retries: 3, startPeriod: "15s" },
  env: {
    DATABASE_URL: secretTemplate`postgresql+asyncpg://skewer:${password}@skewer-db:5432/skewer`,
    IBKR_SVC_URL: "http://ibkr-svc:8000",
  },
  sidecars: {
    db: {
      // A newer image leaves the TimescaleDB extension as it was, so the healthcheck updates it. A dump restores only
      // into the same extension version.
      image: { pin: "timescale" },
      env: { POSTGRES_USER: "skewer", POSTGRES_DB: "skewer", POSTGRES_PASSWORD: password },
      // 70 is postgres in the alpine image. The folder's group on the host is root.
      volumes: [{ host: "/mnt/disks/nvme0/static/skewer-postgres", path: "/var/lib/postgresql/data", owner: "70:0" }],
      healthcheck: ["CMD-SHELL", dbHealthcheck],
      resources: { limits: { cpus: "1.0", memory: "2G" }, reservations: { memory: "128M" } },
      backup: {
        postgres: { database: "skewer", user: "skewer" },
        "/var/lib/postgresql/data": { skip: "backed up as the dump of the database skewer" },
      },
    },
  },
}, { dependsOn: [password] });
