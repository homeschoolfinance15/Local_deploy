#!/usr/bin/env python3
"""Check, pack and seal add-ons (SPEC §19, ``remote_deploy_shared.addons``).

    uv run build/addon.py check ./my-app                  # a folder or a .boxaddon file
    uv run build/addon.py pack ./my-app [--images] [--out DIR]
    uv run build/addon.py sign my-app-1.0.0.boxaddon.sha256 --key-file ~/release-signing.key

``pack`` writes ``<id>-<version>.boxaddon`` and ``<id>-<version>.boxaddon.sha256`` (default:
the current folder). With ``--images`` it also builds and pulls every service's image with
Podman and puts them in the package (``images.tar``), so boxes without internet can install
it. ``sign`` seals the package for Command Center installs: it writes ``….sha256.sig`` with a
release key the boxes trust (as ``build/sign.py sign``; the key comes from ``--key-file`` or
RELEASE_SIGNING_KEY). Installs over SSH (``sudo boxctl addon install``) need no seal.
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from remote_deploy_shared import addons, signing
from remote_deploy_shared.addons import AddonError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sign import private_key  # build/sign.py, next to this file

Runner = Callable[[Sequence[str]], None]


def run(cmd: Sequence[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def describe(folder: Path) -> addons.AddonFolder:
    checked = addons.check_folder(folder)
    m = checked.manifest
    print(f"{m.id} {m.version}: {m.name}")
    services = ", ".join(
        f"{name} ({'build ' + s.build.context if s.build else s.image})"
        for name, s in checked.compose.services.items()
    )
    print(f"  services: {services}")
    print(f"  opens: {m.open or 'nothing (runs in the background)'}")
    p = m.permissions
    print(f"  network: {p.network}, box AI: {'yes' if p.ai else 'no'}, "
          f"memory: {p.memory_mb} MB, cpus: {p.cpus}")  # fmt: skip
    return checked


def check(target: Path, pubkeys: list[str]) -> int:
    if target.is_dir():
        describe(target)
        print("OK: the folder is a valid add-on.")
        return 0
    manifest = addons.read_manifest(target)
    with tempfile.TemporaryDirectory(prefix="addon-check-") as tmp:
        addons.safe_unpack(target, Path(tmp) / "pkg")
        describe(Path(tmp) / "pkg")
    checksum = target.with_name(target.name + addons.CHECKSUM_SUFFIX)
    sha = addons.sha256_file(target)
    if checksum.is_file():
        expected, _ = addons.parse_checksum_text(checksum.read_text())
        if expected != sha:
            raise AddonError(f"{checksum.name} doesn't match the package (pack it again)")
        print(f"  checksum: matches {checksum.name}")
    sig = target.with_name(target.name + addons.SIGNATURE_SUFFIX)
    if sig.is_file() and pubkeys:
        kid = addons.verify_seal(sha, manifest, sig.read_text(), pubkeys)
        print(f"  seal: good (key {kid})")
    elif sig.is_file():
        print(f"  seal: {sig.name} present (pass --pubkey to check it)")
    else:
        print("  seal: none (fine for SSH installs; Command Center installs need `sign`)")
    print("OK: the package is a valid add-on.")
    return 0


def build_images(folder: Path, out: Path, runner: Runner = run) -> Path:
    """Build or pull every service's image and save them all into ``out/images.tar``."""
    checked = addons.check_folder(folder)
    m = checked.manifest
    refs: list[str] = []
    for name, svc in checked.compose.services.items():
        if svc.build:
            tag = addons.image_tag(m.id, name, m.version)
            context = folder / svc.build.context
            cmd = ["podman", "build", "-t", tag]
            if svc.build.dockerfile:
                cmd += ["-f", str(context / svc.build.dockerfile)]
            runner([*cmd, str(context)])
            refs.append(tag)
        else:
            assert svc.image is not None
            runner(["podman", "pull", svc.image])
            refs.append(svc.image)
    archive = out / addons.IMAGES_ARCHIVE
    refs = list(dict.fromkeys(refs))
    runner(["podman", "save", "--multi-image-archive", "-o", str(archive), *refs])
    return archive


def pack(folder: Path, out: Path, with_images: bool, runner: Runner = run) -> int:
    if with_images and not shutil.which("podman") and runner is run:
        raise AddonError("--images needs Podman (https://podman.io) on this computer")
    with tempfile.TemporaryDirectory(prefix="addon-images-", dir=out if out.is_dir() else None
                                     ) as tmp:  # fmt: skip
        images = build_images(folder, Path(tmp), runner) if with_images else None
        package = addons.pack(folder, out, images)
    size = package.stat().st_size
    print(f"Packed {package} ({size / 1e6:.1f} MB) and {package.name}{addons.CHECKSUM_SUFFIX}")
    print("Install it over SSH:  sudo boxctl addon install " + package.name)
    print(f"Seal it for the Command Center:  uv run build/addon.py sign "
          f"{package}{addons.CHECKSUM_SUFFIX} --key-file KEY")  # fmt: skip
    return 0


def sign(checksum: Path, key_file: Path | None) -> int:
    sha, name = addons.parse_checksum_text(checksum.read_text())
    package = checksum.with_name(name)
    if not checksum.name.endswith(addons.PACKAGE_SUFFIX + addons.CHECKSUM_SUFFIX):
        raise AddonError(f"{checksum.name}: expected the package's .sha256 file")
    if package.is_file() and addons.sha256_file(package) != sha:
        raise AddonError(f"{checksum.name} doesn't match {name} (pack it again)")
    key = private_key(key_file)
    sig = signing.sign(checksum.read_bytes(), key)
    out = checksum.with_name(checksum.name + signing.SIGNATURE_SUFFIX)
    out.write_text(sig)
    print(f"Sealed {name}: wrote {out} (key {signing.key_id(signing.public_key(key))})")
    print("Upload the .boxaddon file and this .sig file on the Command Center's Add-ons page.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate an add-on folder or package")
    c.add_argument("target", type=Path)
    c.add_argument("--pubkey", action="append", default=[], help="check the seal with this key")
    p = sub.add_parser("pack", help="pack a folder into a .boxaddon file")
    p.add_argument("folder", type=Path)
    p.add_argument("--images", action="store_true", help="include the images (for offline boxes)")
    p.add_argument("--out", type=Path, default=Path.cwd())
    s = sub.add_parser("sign", help="seal a package for Command Center installs")
    s.add_argument("checksum", type=Path, help="the package's .sha256 file")
    s.add_argument("--key-file", type=Path)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "check":
            return check(args.target, args.pubkey)
        if args.cmd == "pack":
            return pack(args.folder, args.out, args.images)
        return sign(args.checksum, args.key_file)
    except (AddonError, signing.SignatureError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"error: {e.cmd[0]} {e.cmd[1]} failed (exit {e.returncode})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
