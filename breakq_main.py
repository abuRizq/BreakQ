"""Frozen-binary entry point for BreakQ.

This is the single module Nuitka compiles into the standalone executable. It is a
thin shim around the real CLI (`breakq.interface.cli:main`) — identical in behaviour
to `python -m breakq`, but living at the repo root so Nuitka's `--standalone` import
follower can resolve the whole `breakq` package and bundle it into one binary.

Build with the scripts in `packaging/` (see `packaging/README.md`).
"""
import sys

from breakq.interface.cli import main

if __name__ == "__main__":
    sys.exit(main())
