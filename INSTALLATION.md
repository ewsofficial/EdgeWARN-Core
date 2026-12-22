# Installation and deployment

Create the Conda environment, install the package without dependency resolution,
and install the Node dependencies from the repository root:

```bash
conda env create -f environment.yml
conda activate EdgeWARN
python -m pip install --no-deps -e .
npm install
edgewarn --version
```

`environment.yml` owns Python dependencies; `package.json` and the lockfile own
Node dependencies. Deploy the entire 14-file `config/` tree with its schemas.
The wheel also includes a configuration snapshot under `share/edgewarn`.
For operator settings, copy the tree to `/etc/edgewarn/config` and use
`--config-path` with the package command, or `--config-dir` with direct services.
`EDGEWARN_CONFIG_DIR` selects the tree when no CLI override is given.

```bash
npm run validate-config
PYTHONPATH=src python -m common.config.validate
edgewarn configure --config-path /etc/edgewarn/config
```

Configuration writes are validated and atomic. Restart processes after changes.

## Running real-time services

| Command | Services |
| --- | --- |
| `edgewarn run` | Ingest, Core, NEXRAD |
| `edgewarn run core` | Ingest, Core |
| `edgewarn run ingest` | Ingest |
| `edgewarn run nexrad` | NEXRAD ingest and rendering |

```bash
edgewarn run core --config-path /etc/edgewarn/config \
  --args core '["--lat_limits", "20", "55"]'
edgewarn run nexrad --args nexrad '["--profile"]'
```

`--args` accepts one JSON string array per selected worker: `ingest`, `core`, or
`nexrad`. The wrapper owns topology and configuration-root flags. Shared
CTAM/StormProb/GLM settings must agree between ingest and Core; contradictory
worker settings fail preflight before spawning.

Run direct source commands from `src/`, starting ingest before Core:

```bash
python run_ingest.py
python run_edgewarn.py --lat_limits 20 55 --lon_limits 230 300
python run_nexrad.py
python run_all.py --services ingest,edgewarn,nexrad
```

These are separate processes. The supervisor forwards shutdown signals and
reaps complete process groups. Core consumes immutable local readiness;
NEXRAD runs acquisition and rendering children independently.
`--disable-glm` disables Core lightning acquisition. `--disable-nws` disables the
background NWS alert loop in ingest. `--mrms-core-only` selects
MRMS detection/integration and CTAM while disabling RAP, GLM, and NEXRAD.
`--disable-stormprob` leaves external CTAM available; `--disable-ctam` disables
all CTAM execution. Boolean switches support their `--no-*` forms.

## Runtime base directory

Precedence: CLI `--base-dir`/`--base_dir`, `EDGEWARN_BASE_DIR`, legacy `BASE_DIR`,
then `filesystem.yaml` (POSIX `~/EdgeWARN_input`, Windows `C:\EdgeWARN_input`).
All generated artifacts live beneath this root. Core writes `data/`, NEXRAD
writes `data/NEXRAD_Level2` and `gui/NEXRAD`, and durable handoff/heartbeats live
under `state/realtime`. Use a shared root and a umask that allows the API to read
published artifacts. No retirement cleanup runs automatically; see
[the changelog](CHANGELOG.md) for optional operator cleanup and rollback.

## Containers

```bash
docker compose up -d --build edgewarn
docker compose run --rm edgewarn-configure
```

Compose starts ingest, Core, and NEXRAD. Mount configuration read-only for the
processing service; the administrative configure profile mounts it writable.
Persist the runtime root and circular logs. Operator CTAM modules are mounted
read-only at `/opt/edgewarn/ctam_modules`. The image bundles dependencies,
configuration, models, and the Node API. The container entrypoint starts the
API (port 5000; `EDGEWARN_API_PORT` changes the host port) beside `edgewarn run`
when `EDGEWARN_WITH_API=1`, which the image and compose set by default. If either
process exits the container stops. Set `EDGEWARN_WITH_API=0` for processing only.

NWS zone geometry is a hard requirement of the image. The build runs
`edgewarn sync-nws-zones --apply` into `/opt/edgewarn/nws-zones`
(`EDGEWARN_BUNDLED_NWS_ZONES_DIR`) and fails if weather.gov is unreachable or no
zones are produced, so building needs network access. At start, ingest
exits 1 unless zone assets are found, either bundled or under the configured
`nws.zone_sync.assets_dir`; `--disable-nws` and `--mrms-core-only` skip the check. Rebuild the image to
refresh the snapshot.

To build from a pre-synchronized snapshot instead, pass its directory as the
optional `nws_zones_seed` build context. The image copies it into
`/opt/edgewarn/nws-zones` and skips the network sync:

```bash
docker buildx build --load --build-context nws_zones_seed=assets/nws_zones \
  -t edgewarn:3.2.0 .
```

Without that context the build still syncs from weather.gov and fails when no
zones are produced.

### Population grid

Alerts and StormProb leads report people covered by their polygon from a grid
sampled onto the 0.01 degree MRMS grid. Build it once from the repository root:

```bash
python scripts/download_population.py
```

The script downloads about 600 MB of WorldPop Global2 R2025A rasters (2025, USA,
1 km, constrained, UN-adjusted) into a temporary directory, verifies their sha256,
crops them to the MRMS domain, and writes the resampled grids as uncompressed
`.npy` files plus `manifest.json` into `assets/population/grid` so processes can
memory-map them. The location
is fixed at `assets/population/grid`; `EDGEWARN_BUNDLED_POPULATION_DIR` is the
image fallback. Without the asset, `population` is `null` and nothing else changes.

Data: WorldPop (www.worldpop.org), University of Southampton, CC BY 4.0. Values
are top-down model estimates, not a census; a polygon counts the cells whose
centre it contains.

The Docker image bundles the grid in `/opt/edgewarn/population` and sets
`EDGEWARN_BUNDLED_POPULATION_DIR`. To reuse a grid already built in
`assets/population/grid` instead of downloading about 600 MB during the build,
pass it as the optional `population_seed` build context:

```bash
docker buildx build --load \
  --build-context nws_zones_seed=assets/nws_zones \
  --build-context population_seed=assets/population/grid \
  -t edgewarn:3.2.0 .
```

The grid stays uncompressed on disk so it can be memory-mapped (about 320 MB);
image layers are compressed in transit (about 70 MB with gzip).

## API deployment

Run `npm run api` independently (port 5000), or `npm run debug:api` (port 3001).
Set `EDGEWARN_BASE_DIR` and `EDGEWARN_CONFIG_DIR` consistently with producers.
Set `api.server.enabled_services` to the deployed Python topology. Readiness
requires `data/`, `gui/`, and healthy enabled services. See
[deployment](docs/api/deployment.md) and [API v3](docs/api/unified_v3.md).

## Historical processing and verification

Run `process_historical.py` from `src/` with `--start`, `--end`, `--lat`, and
`--lon`; it uses an isolated historical runtime root. Activate EdgeWARN before
`python -m pytest`. Use temporary base directories in tests. Run `npm test`
and `npm run test:coverage` for API contracts.
