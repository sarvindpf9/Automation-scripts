#!/usr/bin/env bash
# Create a Python venv next to this script and pip install the test/runtime tools.
# Usage: ./pyenv-install.sh [requirements-file]
#   VENV_DIR=<path> overrides the default venv location (<this directory>/venv).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${VENV_DIR:-${SCRIPT_DIR}/venv}"
REQ_FILE="${1:-${SCRIPT_DIR}/requirements-test.txt}"
PYPI_INDEX="https://pypi.org/simple/"

if [ ! -f "${REQ_FILE}" ]; then
  echo "Requirements file not found: ${REQ_FILE}" >&2
  exit 1
fi

if [ -r /etc/os-release ]; then
  # Ubuntu 24.04 ships python3 without the ensurepip/venv module.
  . /etc/os-release
  if [ "${ID:-}" = "ubuntu" ] && [ "${VERSION_ID:-}" = "24.04" ]; then
    if dpkg-query --show --showformat='${Status}' python3.12-venv 2>/dev/null \
      | grep -q '^install ok installed$'; then
      echo "python3.12-venv is already installed; skipping installation"
    elif [ "$(id -u)" -eq 0 ]; then
      echo "Installing the Python virtual environment package for Ubuntu 24.04 LTS"
      apt-get install -y python3.12-venv
    else
      echo "python3.12-venv is missing; install it as root: apt-get install -y python3.12-venv" >&2
      exit 1
    fi
  fi
fi

echo "Setting up python environment in ${VENV_DIR}"
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --index-url "${PYPI_INDEX}" --upgrade pip
"${VENV_DIR}/bin/python" -m pip install --index-url "${PYPI_INDEX}" -r "${REQ_FILE}"
echo " "

echo "Virtual environment ready: ${VENV_DIR}"
echo "Run: source ${VENV_DIR}/bin/activate"
