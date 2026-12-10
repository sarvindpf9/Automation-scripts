# pf9-toolbox

Operational helper scripts for Platform9 Private Cloud Director hosts. One installer places every tool under `/opt/scripts/pf9-toolbox/` and builds a shared Python virtual environment.

## Tools

| Tool | Directory | Purpose | Details |
| ---- | --------- | ------- | ------- |
| Host info check | `01-hostinfo_check/` | Read-only host health and readiness assessment (OS, network, storage, PF9 services, passthrough resources). Writes text, PDF and JSON reports. | [01-hostinfo_check/README.md](01-hostinfo_check/README.md) |
| Trunk port creator | `02-trunk-port-creator/` | Creates VLAN provider networks, sub-ports and Neutron trunks through the `openstack` CLI, and inspects existing trunks. | [02-trunk-port-creator/README.md](02-trunk-port-creator/README.md) |

## First-time installation

Supported hosts: Ubuntu 24.04 and Rocky Linux 10.x. Python 3.9 or newer is required. The installer needs root and outbound access to PyPI (`https://pypi.org/simple/`).

### Ubuntu setup

Use Python 3.9 or newer. Ubuntu releases whose default `python3` is older than 3.9 require an organization-approved Python 3.9+ installation before running the installer.

```bash
# Install the Python virtual environment package (Ubuntu 24.04)
sudo apt-get install -y python3.12-venv

# Confirm that the selected interpreter is Python 3.9 or newer
python3 --version
```

### PF9OS Linux setup

It comes with Python `3.12.13` preinstalled by default. No extra package needs to be installed.

### Extract the installation bundle

Install the `unzip` tool if it is not already present (`unzip -v` prints its version when it is installed):

```bash
# Ubuntu
sudo apt-get update
sudo apt-get install -y unzip

# Rocky Linux / PF9OS (RPM-based)
sudo dnf install -y unzip
```

Extract the toolbox bundle into a dedicated directory and run the installer from that directory. The extracted files must include `pyenv-install.sh`, `requirements.txt`, `01-hostinfo_check/` and `02-trunk-port-creator/`.

```bash
# Extract the toolbox installation bundle
unzip pf9-toolbox.zip -d pf9-toolbox-install
cd pf9-toolbox-install

# Confirm that all required files are present
ls -ld pyenv-install.sh requirements.txt 01-hostinfo_check 02-trunk-port-creator
```

### Install the Python environment

After extracting the bundle, set execute permission on `pyenv-install.sh` and run it as root:

```bash
chmod a+x pyenv-install.sh
sudo ./pyenv-install.sh
```

`pyenv-install.sh` creates `/opt/scripts/pf9-toolbox/` and `/opt/scripts/pf9-toolbox/venv`, copies the tool directories and `requirements.txt` into it, upgrades `pip` from `https://pypi.org/simple/`, and installs the packages listed in `requirements.txt`.

On Ubuntu 24.04 LTS, the installer runs `apt-get install python3.12-venv -yy` before creating the virtual environment if the package is not already installed. Other operating systems, including Rocky Linux, continue directly to the remaining steps and use the host's existing `python3`.

After installation:

- The tools are in `/opt/scripts/pf9-toolbox/01-hostinfo_check/` and `/opt/scripts/pf9-toolbox/02-trunk-port-creator/`.
- The copied dependency file is `/opt/scripts/pf9-toolbox/requirements.txt`.
- The virtual environment is `/opt/scripts/pf9-toolbox/venv`.
- Re-running the installer reuses the same environment path and refreshes the Python packages. When the source and destination `requirements.txt` are the same file, the copy is skipped so the installation can complete and print the final usage instructions.
- The installer uses `set -euo pipefail` and stops immediately when a required file, copy operation, virtual-environment creation, or package installation fails.

### Usage

Activate the virtual environment, then run a tool from its directory. See each tool's README for the full option list.

```bash
# Activate the toolbox Python environment
source /opt/scripts/pf9-toolbox/venv/bin/activate

# Host assessment
cd /opt/scripts/pf9-toolbox/01-hostinfo_check
./hostinfo_check

# Trunk port creator (show options)
cd /opt/scripts/pf9-toolbox/02-trunk-port-creator
./trunk-port-create-v2 --help
```

## Sensitive output

Reports and command output can contain hostnames, IP addresses, MAC addresses, UUIDs and configuration details. Review and redact them before sharing. Examples in the tool READMEs use placeholder values only.
