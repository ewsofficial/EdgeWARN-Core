# Production failure recovery

EdgeWARN preserves source timestamps, binary payload formats, readiness
ordering, and atomic publication while bounding failure recovery. Nothing is
converted to silent success; disagreement fails visibly; corrupt state is
quarantined or isolated, never overwritten. See [ingestion](ingestion.md),
[service registry](service_registry.md), [StormProb](stormprob_database.md),
[API v3](../api/unified_v3.md).

## Service and worker recovery

- **Supervisor**: restarts individual failed services with `runtime.supervisor`
  backoff + restart limits; siblings keep running; exhausted restarts enter
  **cooldown** while siblings stay alive; **if every service stops, launcher
  exits nonzero**. **Accessory children** (NEXRAD `NEXRAD Ingest`,
  `NEXRAD Render`) enter cooldown `restart_window_seconds` after crash burst
  then become eligible again; crash-loop-disabled children listed in
  `degraded_children`. **Shutdown stops all owned process groups**; signals
  forwarded; bounded termination; complete process groups reaped; service
  managers allow shutdown bound. Compose `restart: unless-stopped` +
  read-only heartbeat healthcheck. **Container logs** circular rotation
  `runtime.logging` `retention_files` × `max_file_mb` MiB; current-log hard
  link; restart after edit.
- **Core retry**: transient cycle failures recorded; retried under
  `runtime.cycle.retry`; bounded cycle waits; `core-state` `retry_at`;
  ingest timer errors retry next scheduled poll; deferred cleanup flushed;
  `terminal` records. **Ingest timer errors retry.**
- **Heartbeat**: a fresh heartbeat never proves progress; `stalled` vs
  `stale`; `degraded_children`; `unsupported-schema`; `disabled`; restart
  clears nothing but re-publishes; service lock crash-releases; readiness
  independent. See [service registry](service_registry.md).
- **NEXRAD**: per-site serialization; runtime cleanup yields to site lock;
  parsers consume separate snapshots; timed-out pool generation retired +
  terminated; retried downloads truncate to last committed byte count before
  appending; volume boundaries only at S-chunk headers; elevation AR2V
  atomic; pool recycling drains outside event loop + lifecycle lock; stale
  workers recovered; `nexrad.timeouts.*`. `nexrad` gated.
- **Station catalog**: transient failures reuse last-known-good radar
  stations. **Station feed failure doesn't kill run.**

## Feed and scientific quality

- **Cell matching on externally published official alerts**: rejects snapshots
  older than `detection.alert_matching.snapshot_max_age_seconds` (600);
  filters expired warnings incl. cached; only allowlisted events; safe
  snapshots. **Official-alert acquisition outside runtime**; NWS loop
  isolated + backoff; NWS can't delay acquisition; blocked events dropped;
  registry reconciled; TTL; `nws.*`.
- **Kalman**: eastward velocity → longitude, northward → latitude; acceleration
  + process-noise axes same ordering; infeasible gated Hungarian keeps finite
  partial matches; predicted-only tracks terminate (confidence 0.4 / 6 min);
  tracking starts fresh when previous cycle exceeds inactive-cell retention;
  predicted-only tracks explicitly skipped StormProb; reacquisition strict.
- **Scientific validation**: non-finite rejected; detection skips cells
  without finite radar centroids; **atomic JSON writers reject nonfinite
  before replacing**; raster errors `PROCESSING_ERROR` not numeric;
  `-999` missing; `partial`; `geometry-failed`; `no-polygon`; invalid
  artifacts → `INVALID_ARTIFACT`/`IN_PROGRESS`, not silent success; unknown
  scientific values not invented.
- **StormProb preflight**: `StormProbDependencyError`, `InputNotReady`;
  `validate_stormprob_cycle`; rejected scan no forecasts/alerts; `partial`;
  pending not predictions; **no forecast silently reused**; `invalidate`.
- **CTAM**: transactional writes, manifest validation, resource limits,
  loopback internal API; external modules isolated; `required` failure →
  error; corrupt journal isolated; sealed transactions; recovery.

## Storage and publication

- **Atomic cross-process publication**: unique temp + `os.replace` + `fsync` +
  directory fsync; temp+rename; `os.link` no-overwrite; symlink rejection;
  path containment; **existing valid artifacts never overwritten with
  conflicting bytes; invalid existing fail explicitly + preserved**; quarantine;
  no partial artifacts; no-op identical.
- **Ordered staged readiness**: `core-start-ready` → `core-integration-ready`
  → `core-final-ready`; `terminal`; **immutable fingerprints; disagreement
  fails closed; required missing inputs fail; no stale→success conversion;
  no arbitrary latest**; consumer state durable; restart resume; reconcile;
  retention reconciliation.
- **Input leases**: bounded cross-process `input_lock`; pins; retention
  yields; active refs; tombstones; `input_lock_timeout_seconds`; cleanup
  non-blocking defer + flush; `PrimaryActivityLease`. **Nothing outside
  resolved root deleted; no automatic retirement purge.**
- **Cell history + indexes**: orphaned cell-history files participate in
  inactive-cell cleanup even after SQLite pruning; non-numeric ids skipped;
  unreadable history preserved; duplicate timestamp replace; `unreadable`;
  indexes published once per cycle; `mtime` preserved for untouched.
- **StormProb**: committed CTAM journals age out using inactive-cell
  retention; **corrupt journal isolated; transient SQLite lock leaves prepared
  work; separate transaction boundaries; `recover_projections`; recover
  prepared journals first at start of valid detection cycle; verify committed
  cycle in SQLite; pending → published; no resurrection; `projection_hash`;
  scrub pruned ids.** **Per-cycle pruning reuses freed SQLite pages;
  `StormProbRepository.vacuum()` explicit maintenance.** Indexes once.
- **CTAM journal recovery** `schema_version=1`, `prepared`→`committed`,
  verify sha256, `recover()`, quarantine, no double-apply; read-only
  inference.
- **Retention**: reference-aware; protects live Core phases + worker pins +
  previous history + rediscovery window; tombstones; `retention` safe;
  `remove_old_cells`; `inactive_cell_max_age_minutes` **360**;
  `stormprob_inactive_cell_max_age_minutes` **20**; `stormcell_cleanup...`
  **360**; `nws.*` **360/6**; `nexrad.gui`; `synoptic_rap`; `api_index`;
  historical retention off. **Existing retired files + service records
  ignored; operator-owned; no automatic retirement purge.**
- **Pagination**: unknown/pruned cursor → 400 `INVALID_PATH`; restart
  collection explicitly. **`no-store` errors; `IN_PROGRESS`**.
- **Corrupt publication state**: isolated; preserved; not adopted; restart
  reconciliation; `unsupported-schema`; `INVALID_ARTIFACT`; `IN_PROGRESS`.
- **Dependency disagreement**: fingerprint mismatch / producer mismatch /
  contract version mismatch / schema version / `unsupported-schema` →
  `MrmsProducerUnavailable`, `PublicationError`, `InputLockTimeout`, etc;
  **visible failure; no silent repair**; `quarantine_stale`.
- **Logging/redaction**: secrets never logged; redacted diagnostics; request
  ids; `api_error`; `api_access`; JSON logs.
- **Container**: read-only config; read-only API mount; shared umask/group;
  atomic outputs readable; incomplete/corrupt MRMS migration journal blocks
  startup; `python -m util.runtime.healthcheck`. **Resume or rollback with
  services stopped; preserve journal; validate both runtimes.**

See [migration](mrms_migration.md), [configuration](configuration.md),
[deployment](../api/deployment.md).
