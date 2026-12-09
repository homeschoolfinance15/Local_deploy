"""box-manager: installer, root admin actions, boxctl (ARCHITECTURE §4)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("box-manager")  # the release version in a bundle (build/bundle.py)
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0"
