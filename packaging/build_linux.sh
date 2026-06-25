#!/usr/bin/env bash
# Compile BreakQ into a single standalone Linux binary with Nuitka.
#
# Produces build/dist/breakq - one self-contained executable with no Python
# install required on the target VPS and the source compiled to machine code
# (the .py sources are NOT shipped).
#
# Intended to run inside WSL (Ubuntu/Debian). Requires a C toolchain + patchelf:
#     sudo apt-get update && sudo apt-get install -y build-essential patchelf
#
# Usage:
#     packaging/build_linux.sh [OUTPUT_DIR] [PYTHON]
#
set -euo pipefail

# --- resolve paths -----------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
OUTPUT_DIR="${1:-$REPO_ROOT/build/dist}"
PYTHON="${2:-$REPO_ROOT/.venv-linux/bin/python}"

if [[ ! -x "$PYTHON" ]]; then
    echo "ERROR: Python interpreter not found at '$PYTHON'." >&2
    echo "Create a Linux venv first, e.g.:" >&2
    echo "    python3 -m venv $REPO_ROOT/.venv-linux" >&2
    echo "    $REPO_ROOT/.venv-linux/bin/python -m pip install -r $REPO_ROOT/requirements.txt nuitka" >&2
    exit 1
fi
mkdir -p "$OUTPUT_DIR"

ENTRY="$REPO_ROOT/breakq_main.py"

echo "==> BreakQ Linux build"
echo "    python : $PYTHON"
echo "    entry  : $ENTRY"
echo "    output : $OUTPUT_DIR/breakq"

# Ensure Nuitka + patchelf are present.
if ! "$PYTHON" -c "import nuitka" 2>/dev/null; then
    echo "==> Nuitka not found; installing..."
    "$PYTHON" -m pip install nuitka
fi
if ! command -v patchelf >/dev/null 2>&1; then
    echo "WARNING: 'patchelf' not on PATH. Nuitka onefile needs it; install with:" >&2
    echo "    sudo apt-get install -y patchelf" >&2
fi

# --- Nuitka flags (keep in sync with packaging/build_windows.ps1) ------------
NUITKA_ARGS=(
    --standalone                      # bundle all dependencies
    --onefile                         # collapse into a single executable
    --assume-yes-for-downloads        # auto-fetch helper deps, no prompt
    --lto=no                          # faster, reliable C link
    --python-flag=no_docstrings       # strip docstrings (smaller, less to recover)
    --nofollow-import-to=yfinance     # optional yahoo dep, lazy-imported, not shipped
    --nofollow-import-to=pytest       # dev-only
    --nofollow-import-to=tkinter      # pandas/numpy never need it here
    --company-name=BreakQ
    --product-name=BreakQ
    --product-version=0.1.0
    "--output-dir=$OUTPUT_DIR"
    --output-filename=breakq
    --remove-output                   # delete intermediate .build/.dist dirs
    "--report=$OUTPUT_DIR/nuitka-report-linux.xml"
    "$ENTRY"
)

echo "==> Running Nuitka (this is slow on the first run)..."
"$PYTHON" -m nuitka "${NUITKA_ARGS[@]}"

BIN="$OUTPUT_DIR/breakq"
if [[ ! -f "$BIN" ]]; then
    echo "ERROR: build reported success but $BIN is missing." >&2
    exit 1
fi
chmod +x "$BIN"
SIZE_MB="$(du -m "$BIN" | cut -f1)"
echo "==> Done: $BIN (${SIZE_MB} MB)"
echo "    Smoke test: $BIN --help"
