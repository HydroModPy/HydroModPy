# Multi-stage build for HydroModPy.
# Stage 1 builds a wheel from the current source tree.
# Stage 2 is a slim runtime image: it installs the wheel with every functional
# extra and the USGS solver executables, and runs under any uid.

# ---- Stage 1: build wheel ---------------------------------------------------
FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# The wheel is pure Python, so the stage needs no compiler.
WORKDIR /build
COPY pyproject.toml MANIFEST.in README.md LICENSE NOTICE ./
COPY hydromodpy ./hydromodpy
RUN pip install --no-cache-dir build \
    && python -m build --wheel --outdir /build/dist

# ---- Stage 2: runtime -------------------------------------------------------
FROM python:3.13-slim AS runtime

# The tag is the only identity the image can hold. The digest cannot be inside
# the image, so the operator passes it at start: docker run -e HMP_IMAGE_DIGEST=...
# A run started in the image seals both in its provenance.json.
ARG HMP_IMAGE_TAG=dev

# HOME is open to every uid: a container started with --user or with podman
# --userns=keep-id writes its caches there under the uid of the host.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/hmp \
    HMP_BIN=/opt/hmp/bin \
    HMP_IMAGE_TAG=${HMP_IMAGE_TAG}

# gmsh loads the GL, X and fontconfig libraries below at import time, and
# libgomp1 serves gmsh and the OpenMP pool. libexpat1 is needed by rasterio's
# runtime libraries.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libglu1-mesa libgl1 libxrender1 libxcursor1 libxfixes3 libxft2 \
        libfontconfig1 libxinerama1 libgomp1 libexpat1 \
    && rm -rf /var/lib/apt/lists/*

# The wheel comes with every functional extra, so the image serves runs,
# calibration, meshes and sftp delivery alike. It is installed by root under
# /usr/local, so any uid imports it. The solver executables (release 30.0,
# which holds MODFLOW 6.8.2) go to /opt/hmp/bin at build time; `hmp doctor`
# checks each one against the sha256 pinned in hydromodpy/api/binaries.py.
COPY --from=builder /build/dist/*.whl /tmp/
RUN mkdir -p /opt/hmp/bin \
    && pip install --no-cache-dir --root-user-action=ignore "$(ls /tmp/*.whl)[all]" \
    && rm /tmp/*.whl \
    && hmp install-binaries \
    && pip freeze > /opt/hmp/constraints.txt \
    && rm -rf /root/.cache

# No USER line: the image runs as root by default and under any --user, because
# /home/hmp (HOME, the caches) and /project (the mounted project) are open to
# every uid.
RUN mkdir -p /home/hmp /project \
    && chmod 1777 /home/hmp /project

WORKDIR /project
VOLUME /project

LABEL org.opencontainers.image.title="HydroModPy" \
      org.opencontainers.image.description="Catchment-scale shallow groundwater models" \
      org.opencontainers.image.version="${HMP_IMAGE_TAG}" \
      org.opencontainers.image.source="https://github.com/HydroModPy/HydroModPy" \
      org.opencontainers.image.licenses="EPL-2.0"

HEALTHCHECK --interval=5m --timeout=15s --start-period=30s \
    CMD hmp doctor -o json > /tmp/doctor.json && ! grep -q '"state": "ko"' /tmp/doctor.json

ENTRYPOINT ["hmp"]
CMD ["--help"]
