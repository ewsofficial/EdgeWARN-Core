# Example CTAM grid module

Publishes one signed grid per scan: the change in MRMS composite reflectivity
since the last scan, with missing data where there is no echo or no coverage.
Clients draw it from the module's `ui` description, with a diverging colormap.

Copy this directory to the configured external module root as
`ctam_modules/reflectivity_change`, and validate it with `--check-ctam-modules`.
The module imports the SDK, NumPy and ecCodes, so it needs an environment where
EdgeWARN-Core is installed (`python -m pip install --no-deps -e .`).

It needs the previous scan too. Until Core has one, the module is skipped and that
scan has no grid. The same happens when the previous scan is more than 10 minutes
older. A scan without echo gets an empty grid instead.

See [Grids](../../docs/ctam/grids.md) for the file format and limits.
