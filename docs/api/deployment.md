# Service deployment

EdgeWARN runs as independent services sharing one complete configuration tree
and one runtime root. The Node API deploys separately from the Python
processing image.

## Python services

- **ingest**: acquires MRMS / RAP / scan-time GLM, validates and publishes
  immutable inventory + staged readiness, runs the NWS alert loop, applies
  reference-aware retention. Start ingest before Core.
- **Core (`edgewarn`)**: consumes pinned readiness, runs detection →
  tracking/lineage → enrichment → CTAM → StormProb → alerts → publication.
- **NEXRAD**: Level-II discovery/acquisition, parsing, retention, compressed
  polar serialization; supervises acquisition + render children; owns
  `gui/NEXRAD` cleanup. Under `edgewarn run`, NEXRAD is started; `edgewarn
  run core` starts ingest + Core only.

Deploy independently or together:

```bash
edgewarn run --config-path /etc/edgewarn/config
edgewarn run core --config-path /etc/edgewarn/config
edgewarn run ingest --config-path /etc/edgewarn/config
edgewarn run nexrad --config-path /etc/edgewarn/config
edgewarn run --config-path /etc/edgewarn/config --base-dir /data/runtime \
  --args core '["--lat_limits", "20", "55"]'
```

Each artifact family has one owner; **single-instance service locks** reject
competing writers; all services publish atomic heartbeats; supervisors forward
shutdown signals, bound termination time, and reap complete process groups;
service managers should allow at least the configured shutdown bound before
force-killing. Configuration is read-only during operation; **restart after
any configuration change**.

## Node API

```bash
npm run api          # port 5000
npm run debug:api    # port 3001
```

The API reads only published files; it never produces artifacts. Supported
surfaces: `/api/v3`, `/api/v3/openapi.json`, `/health/live`, `/health/ready`.
Set `PORT`, `ALLOWED_ORIGINS`, `TRUST_PROXY_IPS` explicitly. CORS has no
credentials. `TRUST_PROXY_IPS` takes plain addresses or IPv4 CIDR (e.g.
`10.0.0.0/8`); production rejects blanket `TRUST_PROXY=true`. An IPv6 trust
subnet must not mask to `::`: startup rejects `::ffff:10.0.0.0/8`; write
`::ffff:10.0.0.0/104` or plain IPv4 notation. Keep `X-Request-Id`, timeouts,
rate limits, and security middleware intact. See
[Unified API v3](unified_v3.md) and [implementation](api_implementation.md).

## Runtime root and configuration

- Runtime-root precedence: `--base-dir`, `EDGEWARN_BASE_DIR`, legacy
  `BASE_DIR`, then `filesystem.yaml`. Defaults `~/EdgeWARN_input` (POSIX) /
  `C:\EdgeWARN_input` (Windows). Python `--config-dir`, `EDGEWARN_CONFIG_DIR`
  (package command `--config-path`); Node `--config-dir`, `EDGEWARN_CONFIG_DIR`.
  Copy the **complete** `config/` tree including `schema/`.
- `api.server.enabled_services` selects readiness topology:
  `[ingest, edgewarn, nexrad]`. Set it to match deployed services; NEXRAD not
  started → `nexrad` `disabled` → not ready unless removed.
- Runtime layout under `<BASE_DIR>`:
  `data/` (weather inputs, cells, alerts, StormProb, CTAM),
  `gui/NEXRAD/`, `state/realtime/ingest/v1/` (inventory + phases),
  `state/realtime/consumers/`, `state/realtime/leases/`,
  `state/realtime/services/` (heartbeats + locks + registry agreement).
- Readiness: `/health/ready` requires `data/`, `gui/`, and all enabled
  services `active`/`degraded`. Core/ingest progress can be `stalled` despite
  live PIDs. `api.server.service_stale_after_seconds` (30),
  `api.server.service_progress_stale_after_seconds` (600).
- Core resumes from durable readiness and consumer state; dependency
  disagreement fails visibly; stale records are never converted to success.
  Staged order: detection readiness → mandatory integration readiness →
  immutable final optional-input snapshot; required missing inputs fail
  closed. Incomplete or corrupt MRMS migration journals block startup.
- Raw retention protects live worker/history pins; only unreferenced
  observations outside the rediscovery window retire. Existing retired files
  and service records are ignored by retired readers; operators may remove
  them explicitly; **no automatic retirement purge runs**. Nothing outside
  the resolved root is ever deleted.
- Ingest requires NWS zone assets (`edgewarn sync-nws-zones --apply`) unless
  NWS is disabled; `nws` loop failures never block MRMS acquisition.

## Filesystem permissions

Use a shared `umask` and group permissions so the independent Node deployment
can read atomic outputs (files are written `0o666`-masked, temp + `os.replace`
+ `fsync`). Artifacts are validated before reuse; symlinks are rejected; reads
are confined to the runtime root. Service locks are adjacent to heartbeats.

## Container operation

- Run read-only container filesystems; mount `<BASE_DIR>` writable for Python
  producers, read-only for the Node API; keep configuration read-only;
  restart after edits.
- `python -m util.runtime.healthcheck` is the read-only readiness probe
  (live PID + progress checks independent); `GET /health/live`, `/health/ready`.
- Circular log rotation budget from `runtime.logging`
  (`retention_files`, `max_file_mb`); current-log hard link; configure and
  restart. Supervisor restart/backoff/cooldown bounds in `runtime.supervisor`.
- Compose uses `restart: unless-stopped`, heartbeat health checks; service
  managers allow the configured shutdown bound before `SIGKILL`.
- **Rollback**: stop services; restore previous complete configuration tree
  and runtime snapshot; `edgewarn migrate-mrms --rollback` for MRMS migration
  (journal preserved); `python -m EdgeWARN.stormprob.migrate` does not remove
  anything (restore JSON projection + stop reading SQLite; keep DB + assets).
  Never resume or rollback with services running.

For container setup, configuration editing, upgrade and rollback see
[installation](../../INSTALLATION.md) and [the changelog](../../CHANGELOG.md).
See [service registry](../core/service_registry.md),
[MRMS migration](../core/mrms_migration.md), and
[production hardening](../core/production_hardening.md).
