# Packaging BreakQ into a standalone binary

These scripts compile the **entire BreakQ application** into a single, self-contained
native executable with [Nuitka](https://nuitka.net). Nuitka translates the Python
source to C and compiles it to machine code, so the resulting binary:

- runs on a machine with **no Python installed** (everything is bundled), and
- ships **no readable `.py` source** — the strategy logic and tuned defaults baked
  into `breakq/shared/config.py` are compiled away (this is the IP-protection goal).

The compile entry point is [`../breakq_main.py`](../breakq_main.py), a thin shim around
`breakq.interface.cli:main` (identical to `python -m breakq`).

## Outputs

Both scripts write to `build/dist/` (git-ignored):

| Platform | Binary                  | Build host       |
|----------|-------------------------|------------------|
| Windows  | `build/dist/breakq.exe` | Windows + Nuitka |
| Linux    | `build/dist/breakq`     | WSL + Nuitka     |

A `nuitka-report-<platform>.xml` is written next to each binary listing exactly
which modules/data were bundled (useful if something is missing at runtime).

## Windows build

```powershell
.\packaging\build_windows.ps1
```

The first run auto-downloads the MinGW-w64 C toolchain + ccache (no prompt). No
Visual Studio required. Subsequent builds reuse the cached toolchain and are faster.

## Linux build (via WSL)

A real Linux distro is required — the `docker-desktop` WSL distro is not a build
environment. One-time setup inside WSL:

```bash
# from a Windows terminal: open the Ubuntu distro
wsl -d Ubuntu            # (install one first if needed: `wsl --install -d Ubuntu`)

# inside WSL, at the repo (Windows drives are under /mnt):
cd /mnt/d/projects/BreakQ
sudo apt-get update && sudo apt-get install -y python3 python3-venv build-essential patchelf
python3 -m venv .venv-linux
.venv-linux/bin/python -m pip install -r requirements.txt nuitka
```

Then build:

```bash
bash packaging/build_linux.sh
```

> Build on Linux for Linux. Nuitka is **not a cross-compiler** — the Windows `.exe`
> must be built on Windows and the Linux binary inside WSL. Building on the same
> glibc generation as (or older than) the target VPS avoids `GLIBC_x.xx not found`
> errors; Ubuntu 22.04 is a safe baseline for most current VPS images.

## Nuitka flag rationale

Both scripts use the same flags (kept in sync by hand):

| Flag | Why |
|------|-----|
| `--standalone --onefile` | one self-contained executable |
| `--assume-yes-for-downloads` | unattended toolchain fetch |
| `--python-flag=no_docstrings` | smaller binary, less recoverable text |
| `--nofollow-import-to=yfinance` | optional `yahoo` provider is lazy-imported and not installed; excluded |
| `--nofollow-import-to=pytest,tkinter` | dev / GUI deps never used at runtime |
| `--lto=no` | faster, reliable link; revisit for size |
| `--remove-output` | keep only the final binary |

## Shipping to the VPS

The binary needs no Python, but it still reads runtime inputs from the working dir:

- **Config YAMLs** (`config/*.yaml`) are passed with `--config` and are **not**
  embedded — they contain the tuned parameters. If those parameters are also
  sensitive IP, embed your production config into the binary instead of shipping
  the YAML (see the "config embedding" note tracked in the build task / ask the
  maintainer). Otherwise copy only the specific config the VPS will run.
- Writable dirs (`runs/`, `sessions/`, `.cache/`, `*.db`) are created at runtime
  next to wherever the binary is launched.

Smoke test after building:

```bash
./build/dist/breakq --help
./build/dist/breakq backtest --provider synthetic --symbols ALPHA,BETA --bars 4000
```
