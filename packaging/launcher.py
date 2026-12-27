"""Installed Windows application entry point."""

import sys

from autoclip.cli import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["gui"]))
