#!/usr/bin/env python3
"""Assemble a release directory: a signed manifest.json and our bundles, as box-manager reads it.

    uv run build/release.py 0.2.0 --platforms linux-amd64,linux-arm64 --sign \\
        [--bundles build/out] [--out build/out/releases/0.2.0] [--notes-file NOTES.md]

Our bundles (box-manager, boxd: version = the release; open-webui: build/open-webui/VERSION
or --open-webui-version) come from ``--bundles``, one per platform (``uv run
build/bundle.py … --version 0.2.0`` on each platform; CI does this). Ollama and Tailscale are
upstream's official builds, pinned in build/upstream.toml: the manifest points at upstream's
URL with the pinned SHA-256 and size, and boxes download them from there.

For a dev release built on one machine, ``--ollama FILE:VERSION`` / ``--tailscale
FILE:VERSION`` put a local file in the release instead (e.g. a small CPU-only Ollama).

The box-manager bundle is stored as ``box-manager-<os>-<arch>.tar.gz`` (+ ``.sha256``), a
fixed name, so get.sh finds it without reading JSON. ``--sign`` signs manifest.json and those
``.sha256`` files (ed25519, SPEC §11.1) with the key in RELEASE_SIGNING_KEY or ``--key-file``.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import sys
import tomllib
import urllib.request
from pathlib import Path

from remote_deploy_shared import signing
from remote_deploy_shared.release import ReleaseManifest, is_release_version

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "build" / "out"
UPSTREAM = ROOT / "build" / "upstream.toml"
OPEN_WEBUI_VERSION = ROOT / "build" / "open-webui" / "VERSION"
OURS = ("box-manager", "boxd", "open-webui")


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


def private_key(key_file: Path | None) -> str:
    key = key_file.read_text().strip() if key_file else os.environ.get("RELEASE_SIGNING_KEY", "")
    if not key.strip():
        sys.exit("No signing key: set RELEASE_SIGNING_KEY or pass --key-file")
    return key.strip()


def verify_upstream(name: str, entry: dict) -> None:
    """Download an upstream build and check it against the pin (slow: Ollama is ~1.7 GB)."""
    print(f"checking {entry['url']} …", flush=True)
    h, size = hashlib.sha256(), 0
    with urllib.request.urlopen(entry["url"], timeout=60) as r:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    if h.hexdigest() != entry["sha256"] or size != entry["size"]:
        sys.exit(f"{name}: {entry['url']} doesn't match build/upstream.toml")


def local_override(spec: str) -> tuple[Path, str]:
    file, _, version = spec.rpartition(":")
    if not file or not version or not Path(file).is_file():
        sys.exit(f"Expected FILE:VERSION with an existing file, got {spec!r}")
    return Path(file), version


def build(args: argparse.Namespace) -> dict:
    platforms = args.platforms.split(",") if args.platforms else [platform_key()]
    if (args.ollama or args.tailscale) and len(platforms) != 1:
        sys.exit("--ollama / --tailscale FILE:VERSION are for a single-platform dev release")
    owui = args.open_webui_version or OPEN_WEBUI_VERSION.read_text().strip()
    upstream = tomllib.loads(UPSTREAM.read_text())
    args.out.mkdir(parents=True, exist_ok=True)
    components: dict[str, dict[str, dict]] = {}

    def add(component: str, keys: list[str], version: str, url: str, digest: str, size: int):
        entry = {"version": version, "url": url, "sha256": digest, "size": size}
        components.setdefault(component, {}).update({k: entry for k in keys})
        print(f"{component:<12} {version:<10} {','.join(keys):<34} {url}")

    def add_file(component: str, keys: list[str], version: str, src: Path, name: str | None):
        f = place(src, args.out, name)
        add(component, keys, version, f.name, sha256(f), f.stat().st_size)
        return f

    for key in platforms:
        for component in OURS:
            version = owui if component == "open-webui" else args.release
            src = args.bundles / f"{component}-{version}-{key}.tar.gz"
            if not src.is_file():
                sys.exit(
                    f"Missing {src}: uv run build/bundle.py {component} --version {version} "
                    f"(on {key})"
                )
            # box-manager under a fixed name: get.sh downloads it by platform alone.
            name = f"box-manager-{key}.tar.gz" if component == "box-manager" else None
            f = add_file(component, [key], version, src, name)
            if component == "box-manager":
                (args.out / f"{f.name}.sha256").write_text(f"{sha256(f)}  {f.name}\n")

        for component, override in (("ollama", args.ollama), ("tailscale", args.tailscale)):
            if component == "tailscale" and args.no_tailscale:
                continue
            pinned = upstream[component]
            entry = pinned.get(key)
            if override:
                src, version = local_override(override)
                keys = entry["keys"] if entry else [key]
                add_file(component, keys, version, src, None)
            elif entry:
                if args.verify_upstream:
                    verify_upstream(component, entry)
                add(
                    component,
                    entry["keys"],
                    pinned["version"],
                    entry["url"],
                    entry["sha256"],
                    entry["size"],
                )
            else:
                sys.exit(f"build/upstream.toml has no {component} build for {key}")

    notes = args.notes_file.read_text().strip() if args.notes_file else ""
    manifest = {
        "release": args.release,
        "components": components,
        "catalog": "seed-1",
        "min_protocol": 1,
        "notes": notes,
    }
    ReleaseManifest.model_validate(manifest)  # what boxes will check, before anything is signed
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("release", help="release version (semver), e.g. 0.2.0 or 0.3.0-rc.1")
    ap.add_argument(
        "--platforms",
        help="comma-separated, e.g. linux-amd64,linux-arm64 (default: this machine's)",
    )
    ap.add_argument("--bundles", type=Path, default=OUT, help="where the bundles are")
    ap.add_argument("--out", type=Path, help="default: build/out/releases/<release>")
    ap.add_argument("--open-webui-version", help="default: build/open-webui/VERSION")
    ap.add_argument("--notes-file", type=Path, help="release notes (Markdown) for the manifest")
    ap.add_argument("--ollama", metavar="FILE:VERSION", help="dev: a local Ollama build")
    ap.add_argument("--tailscale", metavar="FILE:VERSION", help="dev: a local Tailscale build")
    ap.add_argument("--no-tailscale", action="store_true")
    ap.add_argument(
        "--verify-upstream",
        action="store_true",
        help="download the pinned upstream builds and check them",
    )
    ap.add_argument("--sign", action="store_true", help="sign (RELEASE_SIGNING_KEY or --key-file)")
    ap.add_argument("--key-file", type=Path)
    ap.add_argument(
        "--require-trusted",
        action="store_true",
        help="fail unless the signing key is one boxes trust (CI)",
    )
    args = ap.parse_args(argv)

    if not is_release_version(args.release):
        sys.exit(f"Not a release version: {args.release!r} (semver, e.g. 0.2.0)")
    args.out = args.out or OUT / "releases" / args.release
    key = private_key(args.key_file) if args.sign else None
    if key and args.require_trusted:
        public = signing.public_key(key)
        if public not in signing.RELEASE_PUBLIC_KEYS:
            sys.exit(
                f"Signing key {signing.key_id(public)} is not in RELEASE_PUBLIC_KEYS "
                "(remote_deploy_shared/signing.py): boxes would refuse this release"
            )

    manifest = build(args)
    path = args.out / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    if key:
        for f in [path, *sorted(args.out.glob("box-manager-*.tar.gz.sha256"))]:
            f.with_name(f.name + signing.SIGNATURE_SUFFIX).write_text(
                signing.sign(f.read_bytes(), key)
            )
        print(f"\n{path} signed (key {signing.key_id(signing.public_key(key))})")
    else:
        print(f"\n{path} (unsigned: boxes refuse it until it is signed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
