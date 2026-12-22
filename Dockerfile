# syntax=docker/dockerfile:1

FROM continuumio/miniconda3:25.3.1-1 AS runtime-build

WORKDIR /tmp/edgewarn-build

# environment.yml remains the only runtime dependency authority.  The wheel is
# built and installed without dependency resolution so pip cannot create a
# second, divergent runtime environment.
COPY environment.yml pyproject.toml README.md package.json package-lock.json ./
COPY src ./src
COPY config ./config
COPY models ./models
COPY scripts/validate-config.js ./scripts/validate-config.js
RUN conda env create --file environment.yml \
    && /opt/conda/envs/EdgeWARN/bin/python -m pip wheel \
        --no-deps --no-build-isolation --wheel-dir /tmp/edgewarn-wheel . \
    && /opt/conda/envs/EdgeWARN/bin/python -m pip install \
        --no-deps /tmp/edgewarn-wheel/edgewarn_core-*.whl \
    && mkdir -p /etc/edgewarn \
    && cp -a config /etc/edgewarn/config \
    && conda clean --all --yes \
    && rm -rf /tmp/edgewarn-build /tmp/edgewarn-wheel

# NWS zone geometry is a hard requirement for alert processing: the build fails
# when no zones are produced, and ingest refuses to start without them
# (run_ingest.py). A pre-synchronized snapshot can be supplied as the optional
# `nws_zones_seed` named build context (see INSTALLATION.md) so a build does not
# depend on weather.gov. The default seed is a placeholder, so a normal build
# still syncs from NWS. Built beside the other stages from the installed package
# so the sync uses the same code and catalog as the running service.
FROM scratch AS nws_zones_seed
COPY docker/nws-zones-seed/README.md /README.md

FROM runtime-build AS nws-zones
COPY --from=nws_zones_seed / /opt/edgewarn/nws-zones/
RUN if [ -n "$(find /opt/edgewarn/nws-zones -name zones.json -print -quit)" ]; then \
        echo "Bundling pre-synchronized NWS zones"; \
    else \
        /opt/conda/envs/EdgeWARN/bin/edgewarn sync-nws-zones --apply --no-progress \
            --config-path /etc/edgewarn/config --assets-dir /opt/edgewarn/nws-zones; \
    fi \
    && test -n "$(find /opt/edgewarn/nws-zones -name zones.json -print -quit)"

# The population grid is advisory (alerts report `population: null` without it)
# but static, so it is built into the image instead of fetched on first run. A
# grid built earlier by scripts/download_population.py can be supplied as the
# optional `population_seed` named build context (the directory holding
# manifest.json); otherwise the script downloads and samples WorldPop here.
FROM scratch AS population_seed
COPY docker/population-seed/README.md /README.md

FROM runtime-build AS population
COPY --from=population_seed / /opt/edgewarn/population/
COPY scripts/download_population.py /tmp/download_population.py
RUN if [ -f /opt/edgewarn/population/manifest.json ]; then \
        echo "Bundling pre-built population grid"; \
    else \
        /opt/conda/envs/EdgeWARN/bin/python /tmp/download_population.py --dir /tmp/population \
        && mkdir -p /opt/edgewarn/population \
        && cp -a /tmp/population/grid/. /opt/edgewarn/population/; \
    fi \
    && rm -f /opt/edgewarn/population/README.md \
    && test -f /opt/edgewarn/population/manifest.json

# The Node API shares the processing image but is started as its own service
# (see compose.yaml); only production dependencies and API sources are bundled.
FROM node:22-bookworm-slim AS api-build

WORKDIR /opt/edgewarn/api
COPY package.json package-lock.json ./
RUN npm ci --omit=dev
COPY src/api ./src/api
COPY src/config ./src/config
COPY src/common/ingest/mrms/core-contract.json ./src/common/ingest/mrms/core-contract.json

FROM continuumio/miniconda3:25.3.1-1

COPY --from=runtime-build /opt/conda/envs/EdgeWARN /opt/conda/envs/EdgeWARN
COPY --from=runtime-build /etc/edgewarn/config /etc/edgewarn/config
COPY --from=nws-zones /opt/edgewarn/nws-zones /opt/edgewarn/nws-zones
COPY --from=population /opt/edgewarn/population /opt/edgewarn/population
COPY --from=api-build /usr/local/bin/node /usr/local/bin/node
COPY --from=api-build /opt/edgewarn/api /opt/edgewarn/api

RUN apt-get update \
    && apt-get install -y --no-install-recommends apache2-utils tini \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/log/edgewarn

COPY --chmod=0755 docker/edgewarn-entrypoint.sh /usr/local/bin/edgewarn-entrypoint

ENV PATH="/opt/conda/envs/EdgeWARN/bin:${PATH}" \
    EDGEWARN_BASE_DIR="/var/lib/edgewarn" \
    EDGEWARN_CONFIG_DIR="/etc/edgewarn/config" \
    EDGEWARN_BUNDLED_NWS_ZONES_DIR="/opt/edgewarn/nws-zones" \
    EDGEWARN_BUNDLED_POPULATION_DIR="/opt/edgewarn/population" \
    EDGEWARN_WITH_API=1 \
    PYTHONUNBUFFERED=1 \
    EDGEWARN_LOG_DIR="/var/log/edgewarn"

# Verify bundled configuration without host mounts.
RUN python -c "from common.config.loader import validate_all_configs; validate_all_configs()"

WORKDIR /opt/edgewarn
EXPOSE 5000
VOLUME ["/var/lib/edgewarn", "/var/log/edgewarn"]
STOPSIGNAL SIGTERM

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/edgewarn-entrypoint"]
CMD ["edgewarn", "run", "--config-path", "/etc/edgewarn/config"]
