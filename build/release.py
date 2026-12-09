#!/usr/bin/env python3
"""Assemble a release directory: manifest.json + every artifact, as box-manager reads it.

    uv run build/release.py 0.1.0 --ollama ollama-linux-arm64.tgz:0.13.0 \\
        [--tailscale tailscale_1.90.0_arm64.tgz:1.90.0] [--out build/out/releases/stable]

Bundles (box-manager, boxd, open-webui) are the newest ones for this platform in build/out
(``uv run build/bundle.py …``). Ollama and Tailscale are their official static builds,
version-pinned here (SPEC §4). ``--ollama-keys`` says which accelerators an Ollama build
serves (default: this platform's ``-cpu`` and ``-cuda``).

Also writes ``box-manager-<os>-<arch>.tar.gz`` (+ .sha256) under a fixed name, so get.sh
can find the installer without parsing JSON. Milestone 7: CI signs manifest.json.
"""

import argparse
import hashlib
import json
import platform
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "out"


def platform_key() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}[platform.system()]
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[
        platform.machine().lower()
    ]
    return f"{os_name}-{arch}"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def newest_bundle(component: str, key: str) -> Path:
    found = sorted(OUT.glob(f"{component}-*-{key}.tar.gz"), key=lambda p: p.stat().st_mtime)
    if not found:
        sys.exit(f"No {component} bundle for {key} in {OUT}: uv run build/bundle.py {component}")
    return found[-1]


def bundle_version(path: Path, component: str, key: str) -> str:
    return path.name.removeprefix(f"{component}-").removesuffix(f"-{key}.tar.gz")


def place(src: Path, dest_dir: Path, name: str | None = None) -> Path:
    dest = dest_dir / (name or src.name)
    if dest.exists() and dest.stat().st_size == src.stat().st_size and sha256(dest) == sha256(src):
        return dest
    try:
        dest.unlink(missing_ok=True)
        dest.hardlink_to(src)  # big files: no copy when on the same disk
    except OSError:
        shutil.copyfile(src, dest)
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("release", help="release version, e.g. 0.1.0")
    ap.add_argument("--ollama", required=True, metavar="FILE:VERSION")
    ap.add_argument("--ollama-keys", help="comma-separated platform keys for that build")
    ap.add_argument("--tailscale", metavar="FILE:VERSION", help="optional; remote access")
    ap.add_argument("--out", type=Path, default=OUT / "releases" / "stable")
    ap.add_argument("--notes", default="")
    args = ap.parse_args()

    key = platform_key()
    args.out.mkdir(parents=True, exist_ok=True)
    components: dict[str, dict[str, dict[str, str]]] = {}

    def add(component: str, src: Path, version: str, keys: list[str]) -> Path:
        f = place(src, args.out)
        entry = {"version": version, "url": f.name, "sha256": sha256(f)}
        components.setdefault(component, {}).update({k: entry for k in keys})
        print(f"{component:<12} {version:<10} {f.name}")
        return f

    for component in ("box-manager", "boxd", "open-webui"):
        b = newest_bundle(component, key)
        f = add(component, b, bundle_version(b, component, key), [key])
        if component == "box-manager":  # fixed name for get.sh
            alias = place(f, args.out, f"box-manager-{key}.tar.gz")
            (args.out / f"{alias.name}.sha256").write_text(f"{sha256(alias)}  {alias.name}\n")

    file, _, version = args.ollama.rpartition(":")
    keys = args.ollama_keys.split(",") if args.ollama_keys else [f"{key}-cpu", f"{key}-cuda"]
    add("ollama", Path(file), version, keys)
    if args.tailscale:
        file, _, version = args.tailscale.rpartition(":")
        add("tailscale", Path(file), version, [key])

    manifest = {
        "release": args.release,
        "components": components,
        "catalog": "seed-1",
        "min_protocol": 1,
        "notes": args.notes,
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"\n{args.out / 'manifest.json'} (unsigned until milestone 7)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
