# =============================================================
#   Dockerfile for ncbi_blast_proxy (compatible with Galaxy)
#
#   One image, two uses:
#     * the proxy service:   docker run ... quay.io/galaxytrakr/ncbi_blast_proxy blast-proxy serve
#       (see docker-compose.yml for a complete deployment)
#     * the Galaxy tool's container: Galaxy runs blast_proxy_client.py from
#       the tool directory with this image's python3.
#
#   The default target runs the test suite during the build: an image whose
#   tests fail is never produced.
# =============================================================

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---------- Build Stage ----------
FROM ${PYTHON_IMAGE} AS build

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

# Dependencies first, so code changes do not reinstall them.
COPY proxy/requirements.txt /src/proxy/requirements.txt
RUN pip install -r /src/proxy/requirements.txt

COPY proxy/ /src/proxy/
RUN pip install --no-deps /src/proxy


# ---------- Test Stage ----------
FROM build AS test

RUN pip install pytest==9.2.0
COPY blast_proxy_client.py /src/blast_proxy_client.py
WORKDIR /src/proxy
RUN python -m pytest -q -p no:cacheprovider && touch /opt/tests-passed


# ---------- Runtime Stage ----------
FROM ${PYTHON_IMAGE} AS runtime

# Copying this marker makes the default build depend on the test stage.
COPY --from=test /opt/tests-passed /opt/tests-passed
COPY --from=build /opt/venv /opt/venv
COPY blast_proxy_client.py /opt/blast_proxy/blast_proxy_client.py

# Proxy state lives in /data (SQLite). Owned by the uid docker-compose.yml runs
# the proxy as; Galaxy runs the client as its own uid and never touches /data.
RUN useradd --system --uid 10001 --no-create-home blastproxy && \
    mkdir -p /data && chown 10001:10001 /data && \
    chmod -R a+rX /opt/venv /opt/blast_proxy

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    BLAST_PROXY_DB_PATH=/data/blast_proxy.sqlite3

EXPOSE 8080

LABEL org.opencontainers.image.title="ncbi_blast_proxy" \
      org.opencontainers.image.description="Queueing, batching proxy for the NCBI BLAST URL API, and its Galaxy client" \
      org.opencontainers.image.source="https://github.com/CFSAN-Biostatistics/galaxytrakr-tools-docker" \
      org.opencontainers.image.version="0.1.0" \
      org.opencontainers.image.licenses="MIT"

# IMPORTANT: No ENTRYPOINT for Galaxy. Neutral CMD.
CMD ["/bin/bash"]
