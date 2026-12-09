#!/usr/bin/env python3
"""Release signing keys and signatures (SPEC §11.1, ``remote_deploy_shared.signing``).

    uv run build/sign.py keygen --out ~/release-signing.key   # once, on the operator's laptop
    uv run build/sign.py sign build/out/releases/stable/manifest.json …   # CI
    uv run build/sign.py verify FILE --pubkey BASE64
    uv run build/sign.py pem BASE64                             # the PEM block for get.sh

``sign`` reads the private key from the RELEASE_SIGNING_KEY environment variable (the CI
secret) or ``--key-file``, and writes ``FILE.sig`` next to each file. The private key never
goes into the repo or the Command Center.
"""

import argparse
import os
import sys
from pathlib import Path

from remote_deploy_shared import signing


def keygen(out: Path) -> int:
    if out.exists():
        sys.exit(f"{out} exists; not overwriting a key")
    private, public = signing.generate()
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(private + "\n")
    print(f"Private key written to {out} (0600). Keep it offline; put it in the CI secret:")
    print(f"    gh secret set RELEASE_SIGNING_KEY < {out}")
    print("Public key (add it to RELEASE_PUBLIC_KEYS in remote_deploy_shared/signing.py):")
    print(f"    {public}")
    print("and this PEM block to installer/get.sh:")
    print(signing.public_pem(public), end="")
    return 0


def private_key(key_file: Path | None) -> str:
    if key_file:
        return key_file.read_text().strip()
    key = os.environ.get("RELEASE_SIGNING_KEY", "").strip()
    if not key:
        sys.exit("No signing key: set RELEASE_SIGNING_KEY or pass --key-file")
    return key


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("--out", type=Path, required=True)
    s = sub.add_parser("sign")
    s.add_argument("files", type=Path, nargs="+")
    s.add_argument("--key-file", type=Path)
    v = sub.add_parser("verify")
    v.add_argument("file", type=Path)
    v.add_argument("--pubkey", action="append", required=True)
    p = sub.add_parser("pem")
    p.add_argument("pubkey")
    args = ap.parse_args()

    if args.cmd == "keygen":
        return keygen(args.out)
    if args.cmd == "sign":
        key = private_key(args.key_file)
        public = signing.public_key(key)
        for f in args.files:
            sig = signing.sign(f.read_bytes(), key)
            f.with_name(f.name + signing.SIGNATURE_SUFFIX).write_text(sig)
            print(f"signed {f} (key {signing.key_id(public)})")
        return 0
    if args.cmd == "verify":
        sig = args.file.with_name(args.file.name + signing.SIGNATURE_SUFFIX).read_text()
        try:
            kid = signing.verify(args.file.read_bytes(), sig, args.pubkey)
        except signing.SignatureError as e:
            sys.exit(f"{args.file}: {e}")
        print(f"{args.file}: good signature (key {kid})")
        return 0
    print(signing.public_pem(args.pubkey), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
