#!/usr/bin/env bash
# One-time provisioning of a WSL (Ubuntu/Debian) build environment for BreakQ.
#
# Installs the C toolchain Nuitka needs, then creates an isolated Python venv
# with the runtime deps + Nuitka. Idempotent: safe to re-run.
#
# Run as root inside the distro, e.g. from a Windows terminal:
#     wsl -d Ubuntu-22.04 -u root -- bash /mnt/d/projects/BreakQ/packaging/wsl_provision.sh
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
VENV="$REPO_ROOT/.venv-linux"

echo "==> Provisioning WSL build env for repo at: $REPO_ROOT"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-dev python3-pip \
    build-essential patchelf ccache

# --copies avoids symlink issues when the venv lives on the Windows drvfs mount.
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "==> Creating venv at $VENV"
    python3 -m venv --copies "$VENV"
fi

echo "==> Installing runtime deps + Nuitka into the venv"
"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install -r "$REPO_ROOT/requirements.txt" nuitka

echo "==> Versions:"
"$VENV/bin/python" --version
"$VENV/bin/python" -c "import numpy, pandas, nuitka; print('numpy', numpy.__version__, '| pandas', pandas.__version__, '| nuitka', nuitka.__version__)"

echo "==> Provisioning complete. Build with:"
echo "    wsl -d Ubuntu-22.04 -u root -- bash $REPO_ROOT/packaging/build_linux.sh"
