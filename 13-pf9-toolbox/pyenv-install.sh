#!/usr/bin/env bash
# Installs the pf9-toolbox scripts to /opt/scripts/pf9-toolbox and builds a venv.
# Tested targets: Ubuntu 24.04, Rocky Linux 10.x. Run as root.
set -euo pipefail

# Resolve the source directory from the script location, not the caller's CWD.
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="/opt/scripts/pf9-toolbox"
VENV_DIR="${SCRIPTS_DIR}/venv"
REQ_FILE="${1:-${SCRIPTS_DIR}/requirements.txt}"
PYPI_INDEX="https://pypi.org/simple/"
TOOL_DIRS=("01-hostinfo_check" "02-trunk-port-creator")
# Entry-point scripts (relative to the install dir); must exist in the source tree.
TOOL_SCRIPTS=("01-hostinfo_check/hostinfo_check" "02-trunk-port-creator/trunk-port-create-v2")

if [ "$(id -u)" -ne 0 ]; then
  echo "This script must be run as root (use sudo)" >&2
  exit 1
fi

if [ -r /etc/os-release ]; then
  # Install the matching venv package before invoking Python 3.12 on Ubuntu 24.04.
  . /etc/os-release
  if [ "${ID:-}" = "ubuntu" ] && [ "${VERSION_ID:-}" = "24.04" ]; then
    if dpkg-query --show --showformat='${Status}' python3.12-venv 2>/dev/null \
      | grep -q '^install ok installed$'; then
      echo "python3.12-venv is already installed; skipping installation"
    else
      echo "Installing the Python virtual environment package for Ubuntu 24.04 LTS"
      apt-get install python3.12-venv -yy
    fi
  fi
fi

# Validate sources before touching the destination.
for tool_dir in "${TOOL_DIRS[@]}"; do
  if [ ! -d "${SRC_DIR}/${tool_dir}" ]; then
    echo "Source directory not found: ${SRC_DIR}/${tool_dir}" >&2
    exit 1
  fi
done
for tool_script in "${TOOL_SCRIPTS[@]}"; do
  if [ ! -f "${SRC_DIR}/${tool_script}" ]; then
    echo "Script not found: ${SRC_DIR}/${tool_script}" >&2
    exit 1
  fi
done
if [ ! -f "${SRC_DIR}/requirements.txt" ]; then
  echo "Requirements file not found: ${SRC_DIR}/requirements.txt" >&2
  exit 1
fi

echo "Creating ${SCRIPTS_DIR}"
mkdir -p "${SCRIPTS_DIR}"

# Skip all copying when the installer is re-run from the install directory itself
# (cp errors out when source and destination are the same file).
if [ "$(readlink -f "${SRC_DIR}")" != "$(readlink -f "${SCRIPTS_DIR}")" ]; then
  echo "Copying toolbox files to ${SCRIPTS_DIR}"
  for tool_dir in "${TOOL_DIRS[@]}"; do
    mkdir -p "${SCRIPTS_DIR}/${tool_dir}"
    # "src/." copies contents, so re-runs do not nest the directory inside itself.
    cp -a "${SRC_DIR}/${tool_dir}/." "${SCRIPTS_DIR}/${tool_dir}/"
    rm -rf "${SCRIPTS_DIR}/${tool_dir}/__pycache__"
  done
  cp -a "${SRC_DIR}/requirements.txt" "${SCRIPTS_DIR}/requirements.txt"
else
  echo "Running from ${SCRIPTS_DIR}; skipping file copy"
fi
# Ensure the entry-point scripts are executable (zip extraction may drop the mode).
for tool_script in "${TOOL_SCRIPTS[@]}"; do
  chmod a+x "${SCRIPTS_DIR}/${tool_script}"
done
echo " "

if [ ! -f "${REQ_FILE}" ]; then
  echo "Requirements file not found: ${REQ_FILE}" >&2
  exit 1
fi

echo "Setting up python environment in ${VENV_DIR}"
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/python" -m pip install --index-url "${PYPI_INDEX}" --upgrade pip
"${VENV_DIR}/bin/python" -m pip install --index-url "${PYPI_INDEX}" -r "${REQ_FILE}"
echo " "

echo "The toolbox is installed in ${SCRIPTS_DIR}:"
for tool_script in "${TOOL_SCRIPTS[@]}"; do
  echo "  ${SCRIPTS_DIR}/${tool_script}"
done
echo "Run source ${VENV_DIR}/bin/activate before executing the scripts"
echo "Host assessment: cd ${SCRIPTS_DIR}/01-hostinfo_check && ./hostinfo_check"
echo "Trunk port creator: cd ${SCRIPTS_DIR}/02-trunk-port-creator && ./trunk-port-create-v2 --help"
