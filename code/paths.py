"""Filesystem layout: project root, config, and runtime data directories."""

from __future__ import annotations

from pathlib import Path

# Parent of the `code` package = project root (where app.py lives)
APP_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = APP_ROOT / "config"
DATA_DIR = APP_ROOT / "data"
