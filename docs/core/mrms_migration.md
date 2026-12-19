# MRMS coordinated release: v1-to-v2 migration

`edgewarn migrate-mrms` performs an offline migration of a version-1
configuration tree to the schema-version-2 ingest catalog, including raw data
directory renames, with apply/resume/rollback. It never contacts upstream
services. The shipped catalog is already version 2; this command exists for
operators upgrading an existing version-1 deployment. Stop all workers before
migrating.

## Usage

```bash
edgewarn migrate-mrms --config-path /etc/edgewarn/config --base-dir /runtime
edgewarn migrate-mrms --config-path /etc/edgewarn/config --base-dir /runtime --apply
# After interruption, with services still stopped:
edgewarn migrate-mrms --config-path /etc/edgewarn/config --base-dir /runtime --resume
# Restore original configuration and directory names:
edgewarn migrate-mrms --config-path /etc/edgewarn/config --base-dir /runtime --rollback
```

- `--config-path` selects the configuration tree root; `--base-dir` selects the
  runtime root whose `data/` raw directories may be renamed.
- `--dry-run` is optional and equivalent to the default report-only mode. The
  dry run performs no writes, creates no runtime directories, renames nothing,
  and contacts no upstream services.
- The dry run prints JSON: candidate converted documents, restored protected
  products, all 21 raw-path mappings (ten renames, eleven unchanged),
  custom-setting conflicts, and existing runtime records (cycle, checkpoint,
  lease, service records) requiring backlog/pin review. Conflict-free input
  exits 0; invalid input or any reported conflict exits 2. Candidate documents
  with conflicts must not be applied. Custom source/directory/membership
  mappings are reported as conflicts and require review; a frozen packaged
  baseline (not the operator's own tree) is used to detect old customizations.
- Conversion adds the three protected products and `schema_version: 2`, moves
  `integration.stats_datasets` entries from raw `filepath` aliases to full
  upstream `product` identities, and preserves all other settings.
  Settings owned by retired products are discarded: GOES ABI channels,
  GOES/METAR/WPC switches and coordination, retired API render/product-catalog
  sections, and the retired renderer's service entry. `disable_goes` becomes
  `disable_glm`. `runtime.run.disable_stormprob` is added as `false`. NEXRAD
  render cadence is carried over from the retired rendering catalog when
  present, otherwise release defaults apply. `MRMS_*_DIR` Python aliases remain
  supported through the 3.x series and resolve to canonical generated paths
  only while their products are enabled; collisions, including Windows case
  collisions, are configuration errors. Unchanged catalog documents retain
  their original bytes.

## Apply, resume, rollback

- `--apply` stores the original configuration bytes and per-step progress in
  `<config-root>/.mrms-migration/journal.json`, writes config atomically, and
  records each raw directory rename for resume and inverse rollback. Existing
  committed cycle records and unrelated data directories remain intact.
- `--resume` rechecks completed steps for conflicts and continues an
  interrupted apply; an interrupted rollback must continue with `--rollback`.
- `--rollback` restores original configuration bytes and directory names.
- Preserve the journal until the upgrade is accepted.
- Python workers and the Node API refuse startup when this journal is
  incomplete or corrupt, including after an interrupted rollback. Resume or
  rollback with services stopped before restarting.
- Final completion requires validation by both the Python and Node catalog
  validators (`PYTHONPATH=src python -m common.config.validate`,
  `npm run validate-config`). Missing Node or its dependencies leaves the
  journal applying; restore the packaged validator dependencies or a complete
  release checkout and run `--resume`. The packaged validator does not start
  or install the Node API service.

Restart only after complete validation. Deployment acceptance still requires
verifying stopped services, inactive input pins, reviewed custom mappings,
filesystem permissions, and representative acquisition throughput and recovery
before restarting production. Before cutover, review the exact protected-input
identities in `src/common/ingest/mrms/core-contract.json`; hyphenated product
names require `fs.MRMS_PATHS['...']` or `getattr`, not dotted Python syntax.
Adding a raw product does not add an API or render product. See
[ingestion](ingestion.md) and [configuration](configuration.md).
