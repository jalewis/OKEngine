# okengine-reader — standalone read-only vault reader. No hermes coupling.
# Trixie base pinned by digest for reproducibility (also pins the apt snapshot);
# the weasyprint PDF stack targets trixie. To refresh: see docs/supply-chain.md.
ARG PYTHON_BASE_IMAGE=python:3.13-slim-trixie@sha256:e123d49d13f666b842ae2b925bf30703910481c67c89edc0a6b42e09d2b2168d
# Node from the official image (the same pin as okengine-cockpit): page PDF exports draw a page's
# chart server-side with ECharts (okengine-charts/render.js, okengine#1151). Only the binary is
# copied -- no npm. Its one shared-library need, libstdc++6, is already in this image through the
# weasyprint stack; measured 2026-12-17 by running this node and render.js in the v0.15.31 reader
# image as uid 10001.
ARG NODE_BASE_IMAGE=node@sha256:d20a7b8b4184bf74fe77499b5460a3d69e582bc733d50287e40c3fe791764851
FROM ${NODE_BASE_IMAGE} AS node

FROM ${PYTHON_BASE_IMAGE} AS wheel
WORKDIR /build
COPY src/ ./src/
COPY tools/schema_validator.py tools/policy_plane.py ./tools/
COPY okengine-mcp/output_contract_enforce.py okengine-mcp/converge.py ./okengine-mcp/
COPY scripts/cron/id_lib.py scripts/cron/schema_lib.py scripts/cron/id_index.py scripts/cron/okf_migrate.py ./scripts/cron/
COPY scripts/build_engine_wheel.py ./scripts/build_engine_wheel.py
COPY config/base-schema.yaml ./config/base-schema.yaml
RUN python scripts/build_engine_wheel.py --out /wheel

FROM ${PYTHON_BASE_IMAGE}

WORKDIR /app

# pandoc (md->docx); ripgrep (keyword search); curl.
# PDF engine: weasyprint (pip) — wkhtmltopdf was dropped from Debian trixie.
# libpango/harfbuzz/fonts are weasyprint's runtime deps.
RUN apt-get update && apt-get install -y --no-install-recommends \
        pandoc ripgrep curl \
        libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libffi8 \
        libjpeg62-turbo libopenjp2-7 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# NB: backlinks are built by an in-process link-scanner (okengine#179) — no iwe binary needed.

COPY okengine-reader/requirements.txt .
COPY --from=wheel /wheel/ /wheel/
RUN pip install --no-cache-dir -r requirements.txt /wheel/*.whl

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY okengine-reader/*.py ./
COPY okengine-reader/static/ ./static/
# the shared chart module (okengine#1151): the app serves its browser files at /static/charts/,
# and node runs it for PDF exports
COPY okengine-charts/ ./okengine-charts/

ENV VAULT_DIR=/vault PORT=9200
EXPOSE 9200

# Run as non-root; the vault is mounted read-only so no write access is possible.
RUN useradd -u 10001 -m reader
USER reader

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
