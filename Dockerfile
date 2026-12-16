# Multi-stage build for HydroModPy.
# Stage 1 builds a wheel from the current source tree.
# Stage 2 is a slim runtime image that runs as a non-root user and exposes hmp.

# ---- Stage 1: build wheel ---------------------------------------------------
FROM python:3.12-slim AS builder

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
FROM python:3.12-slim AS runtime

# The tag is the only identity the image can hold. The digest cannot be inside
# the image, so the operator passes it at start: docker run -e HMP_IMAGE_DIGEST=...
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
# libgomp1 serves gmsh and the OpenMP pool of numba. libexpat1 is needed by
# rasterio's runtime libraries.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libglu1-mesa libgl1 libxrender1 libxcursor1 libxfixes3 libxft2 \
        libfontconfig1 libxinerama1 libgomp1 libexpat1 \
    && rm -rf /var/lib/apt/lists/*

# The wheel comes with every extra, so the image serves runs and calibration
# alike. It is installed by root under /usr/local, so any uid imports it. The
# solver binaries go to /opt/hmp/bin at build time, and `hmp install-binaries`
# checks each one against the sha256 it pins.
COPY --from=builder /build/dist/*.whl /tmp/
RUN mkdir -p /opt/hmp/bin \
    && pip install --no-cache-dir --root-user-action=ignore "$(ls /tmp/*.whl)[all]" \
    && rm /tmp/*.whl \
    && hmp install-binaries \
    && pip freeze > /opt/hmp/constraints.txt \
    && rm -rf /root/.cache

# The default user is uid 1000, the first user of most Linux hosts, so a
# folder of that user mounts without --user.
RUN groupadd -g 1000 hmp \
    && useradd -u 1000 -g hmp -d /home/hmp -s /usr/sbin/nologin hmp \
    && mkdir -p /home/hmp /project \
    && chmod 1777 /home/hmp /project

USER hmp
WORKDIR /project

VOLUME /project

LABEL org.opencontainers.image.title="HydroModPy" \
      org.opencontainers.image.description="Catchment-scale shallow groundwater modeling toolbox" \
      org.opencontainers.image.source="https://github.com/HydroModPy/HydroModPy" \
      org.opencontainers.image.licenses="EPL-2.0"

HEALTHCHECK --interval=5m --timeout=15s --start-period=30s \
    CMD hmp doctor >/dev/null 2>&1 || exit 1

ENTRYPOINT ["hmp"]
CMD ["--help"]
