#!/usr/bin/env bash
# Create or update a Linux/WSL developer environment for HydroModPy.
#
#   bash install/setup_wsl_dev.sh                     # the dev environment
#   bash install/setup_wsl_dev.sh --with-petsc        # plus PETSc, petsc4py, mpi4py
#   bash install/setup_wsl_dev.sh --skip-apt          # without the apt packages
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash install/setup_wsl_dev.sh [options]

Options:
  --env-name NAME   Conda environment name (default: hydromodpy-dev)
  --with-petsc      Also install petsc, petsc4py and mpi4py from conda-forge
  --skip-apt        Do not install the Ubuntu system packages with apt
  -h, --help        Show this help and exit
EOF
}

ENV_NAME="hydromodpy-dev"
WITH_PETSC=0
USE_APT=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-name) ENV_NAME="$2"; shift 2 ;;
    --with-petsc) WITH_PETSC=1; shift ;;
    --skip-apt) USE_APT=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

if ! command -v conda >/dev/null 2>&1; then
  echo "conda not found: install Miniforge first (https://github.com/conda-forge/miniforge)" >&2
  exit 1
fi

if [[ "$USE_APT" -eq 1 ]] && command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update
  sudo apt-get install -y --no-install-recommends \
    libglu1-mesa libgl1 libxrender1 libxcursor1 libxfixes3 libxft2 \
    libfontconfig1 libxinerama1 libgomp1 libexpat1
fi

conda env create -f "$HERE/environment-dev.yml" -n "$ENV_NAME" \
  || conda env update -f "$HERE/environment-dev.yml" -n "$ENV_NAME"

# shellcheck disable=SC1091
source "$(conda info --base)/etc/profile.d/conda.sh"
conda activate "$ENV_NAME"

if [[ "$WITH_PETSC" -eq 1 ]]; then
  conda install -y -n "$ENV_NAME" -c conda-forge petsc petsc4py mpi4py
fi

cd "$REPO"
pip install -e ".[test,docs,dev,calibration,mesh,sftp]"
hmp install-binaries
python install/verify_dev_env.py --require-docs --require-tests

echo
echo "Done. Activate later with: conda activate $ENV_NAME"
echo "Run the tests with: python -m pytest tests/unit -q   (set HMP_TEST_SCRATCH_ROOT first)"
