# Core runtime overview

EdgeWARN Core turns validated MRMS/RAP/GLM inputs into storm-cell detection,
tracking/lineage, multi-source enrichment, CTAM modules, StormProb forecasts,
alerts, and filesystem-published API artifacts. Independent services separate
acquisition from latency-sensitive analysis; the supervisor performs no
scientific work.

```text
MRMS / RAP / GLM -> ingest -> validated inventory + pinned readiness -> Core
NOAA Level-II -> NEXRAD acquisition -> staged elevations -> NEXRAD polar products
Core snapshots / cells / alerts / modules + NEXRAD products -> separate API v3
```

## Services

- `edgewarn run` starts **ingest + Core (`edgewarn`) + NEXRAD**.
- `edgewarn run core` starts **ingest + Core**.
- `edgewarn run ingest` / `edgewarn run nexrad` start single workers.
- `edgewarn run --mrms-core-only` disables RAP, GLM, and NEXRAD; `--disable-nexrad`;
  `--disable-glm`, `--disable-nws`, `--disable-tracking`, `--disable-polygon-expansion`,
  `--disable-ctam`, `--disable-ctam-modules`, `--disable-stormprob`; `--no-*` forms.
- All workers share one configuration tree and runtime root; single-instance
  locks; atomic cross-process publication; supervisors bound shutdown.
- **Core**: detection → optional tracking/lineage → enrichment (MRMS stats,
  ProbSevere, GLM, RAP, optional AzShear) → StormProb inputs/commit → CTAM
  (built-in StormProb + external modules) → alerts → atomic publication →
  API indexes + StormProb SQLite + swept fields. No scientific work in the
  supervisor.
- **Historical processing** reuses the same pipeline through the staged
  coordinator with an isolated runtime root and bounded timestamp selection;
  `historical` catalog; not the realtime consumer.
- **NEXRAD**: own acquisition + render children; `gui/NEXRAD` products.

## Storage and readiness

Base-directory precedence: CLI `--base-dir`, `EDGEWARN_BASE_DIR`, legacy
`BASE_DIR`, then `filesystem.yaml`. Defaults `~/EdgeWARN_input` (POSIX),
`C:\EdgeWARN_input` (Windows). Runtime layout:

```text
<BASE_DIR>/data/                          weather inputs, analysis, alerts, StormProb, CTAM
<BASE_DIR>/gui/NEXRAD/                    compressed polar fields + manifests
<BASE_DIR>/state/realtime/ingest/v1/      input inventory + Core phase records
<BASE_DIR>/state/realtime/consumers/      Core consumer state
<BASE_DIR>/state/realtime/leases/         activity + input leases + pins
<BASE_DIR>/state/realtime/services/       heartbeats, registry agreement, locks
<BASE_DIR>/state/mrms/                    acquisition staging + quarantine
<BASE_DIR>/state/ingest-staging/          scan-time GLM staging
```

**Staged readiness** (immutable, fingerprinted): ingest publishes
`core-start-ready` (detection check + protected inputs + previous history) →
`core-integration-ready` (mandatory integration: enabled StormProb products +
RAP + GLM) → `core-final-ready` (pinned selections + successful aligned
optional inputs + history; bounded optional deadline; cannot be revised
later). `terminal` records explain skipped/expired/abandoned scans. Required
missing sources fail closed; producer/consumer dependency fingerprints must
match. **Reference-aware retention** preserves live selections, worker pins,
and previous-history. Heartbeats describe availability/progress; exact
records + fingerprints establish correctness. **Publication is atomic across
processes.**

## Detail references

- [Acquisition and readiness](ingestion.md)
- [Configuration ownership](configuration.md)
- [Service registry and heartbeats](service_registry.md)
- [Detection pipeline](detection.md)
- [Integration pipeline](integration.md)
- [StormProb database](stormprob_database.md)
- [Production failure recovery](production_hardening.md)
- [Execution-time profiler](profiling.md)
- [MRMS v1→v2 migration](mrms_migration.md)
- [CTAM](../ctam/README.md)
- [API v3](../api/unified_v3.md)
