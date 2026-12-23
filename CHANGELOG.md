# Changelog

## [3.2.1]

### Fixed
- Official NWS alert snapshots no longer fail with 503 `INVALID_ARTIFACT` when
  many alerts are active. Indented JSON had pushed them past the API's 8 MiB
  JSON artifact limit: 603 alerts took 10.9 MB and now take 2.6 MB.

### Changed
- Official and EdgeWARN alert files (`ids/` and `timestamps/`) are written as
  compact JSON. Content and API responses are unchanged.
- `api.artifacts.size_limits_bytes.json` rises from 8 MiB to 32 MiB, so
  oversized snapshots already on disk are readable again. A deployment that
  mounts its own `config/` keeps its old value until that file is updated.
- Package, image, and API v3 contract versions advance to 3.2.1.
