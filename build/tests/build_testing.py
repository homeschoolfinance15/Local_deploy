"""Test helpers for build/ (on pytest's pythonpath): build/release.py and build/addon.py
loaded as modules."""

import importlib.util
from pathlib import Path

BUILD = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("release_builder", BUILD / "release.py")
release_builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_builder)

OWUI = (BUILD / "open-webui" / "VERSION").read_text().strip()

_spec = importlib.util.spec_from_file_location("addon_tool", BUILD / "addon.py")
addon_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(addon_tool)
