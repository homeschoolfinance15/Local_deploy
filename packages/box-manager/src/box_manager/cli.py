"""``box-manager`` command line.

    box-manager install --claim CODE [--cc URL] [--release DIR_OR_URL] [--release-pubkey KEY]
    box-manager install --enrollment-key KEY …   generic USB: joins as an unassigned machine
    box-manager install --local CONFIG.json …    no Command Center (BoxConfig as JSON)
    box-manager install --resume                 continue an interrupted install
    box-manager run                              the daemon (systemd runs it)
    box-manager status [--json]

``get.sh`` downloads this bundle and runs ``install --claim``. Runs as root.
"""

import argparse
import asyncio
import hashlib
import logging
import os
import sys
from pathlib import Path

from box_manager import __version__, paths
from box_manager.install.runner import Installer
from box_manager.install.state import InstallState, StateStore
from box_manager.system import System
from remote_deploy_shared import signing
from remote_deploy_shared.device import BoxConfig, InstallResult

# Until the domain is decided (SPEC §18), get.sh passes these explicitly.
DEFAULT_CC_URL = os.environ.get("BOX_CC_URL", "https://cc.<domain>")
DEFAULT_RELEASE = os.environ.get("BOX_RELEASE", "https://get.<domain>/releases/stable/")


def _fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.strip().upper().encode()).hexdigest()[:16]


class AlreadyInstalled(Exception):
    pass


def new_state(args: argparse.Namespace, store: StateStore) -> InstallState:
    """Fresh state, unless the same command is re-run after an interrupted or failed install
    (the claim code is used up by then, so we must resume instead of enrolling again)."""
    old = store.load()
    secret = args.claim or args.enrollment_key or (str(args.local) if args.local else "")
    fp = _fingerprint(secret)
    if old and old.credential == fp:
        if old.result in (None, InstallResult.failed):
            return old
        raise AlreadyInstalled(old.config.box_name if old.config else "this box")
    if args.local:
        config = BoxConfig.model_validate_json(Path(args.local).read_text())
        state = InstallState(mode="local", release=args.release, config=config)
    else:
        if "<domain>" in args.cc:
            sys.exit("Pass --cc https://cc.example.com (the Command Center's address).")
        state = InstallState(
            mode="claim" if args.claim else "unassigned",
            cc_url=args.cc,
            release=args.release,
            claim_code=args.claim,
            enrollment_key=args.enrollment_key,
        )
    state.credential = fp
    return state


def install(args: argparse.Namespace, system: System) -> int:
    store = StateStore(system)
    if args.resume:
        state = store.load()
        if state is None:
            print("Nothing to resume: no install in progress.", file=sys.stderr)
            return 1
    else:
        if "<domain>" in args.release:
            sys.exit("Pass --release DIR_OR_URL (where the release manifest is).")
        try:
            state = new_state(args, store)
        except AlreadyInstalled as e:
            print(f"Already installed as {e}. To retry steps that failed: "
                  "box-manager install --resume")  # fmt: skip
            return 0
    if args.release_pubkey:
        trust_release_keys(system, args.release_pubkey)
    print(f"Remote Deploy box-manager {__version__}: installing")
    result = asyncio.run(Installer(system, state).run())
    if result == InstallResult.ready:
        print("\n✅ Ready to ship.")
    elif result == InstallResult.ready_with_warnings:
        print("\n⚠️  Ready, with warnings:")
        for w in state.warnings():
            print(f"   - {w}")
    elif state.reboot_pending:
        return 0
    else:
        failed = [n for n, r in state.steps.items() if r.status == "failed" and r.required]
        print(f"\n✗ Install failed at: {', '.join(failed) or '?'}.", file=sys.stderr)
        print("  Fix the problem, then run: box-manager install --resume", file=sys.stderr)
        return 1
    return 0


def trust_release_keys(system: System, keys: list[str]) -> None:
    """Extra release public keys for this box (dev, the test container). Kept with the
    install, root-owned; updates are then verified with them too."""
    try:
        keys = [signing.check_public_key(k) for k in keys]
    except signing.SignatureError as e:
        sys.exit(f"--release-pubkey: {e}")
    old = (system.read(paths.RELEASE_KEYS) or "").split()
    system.mkdir(paths.KEYS_DIR, 0o755)
    system.write(paths.RELEASE_KEYS, "".join(f"{k}\n" for k in dict.fromkeys(old + keys)))
    for k in keys:
        print(f"Trusting release key {signing.key_id(k)} (given with --release-pubkey)")


def status(args: argparse.Namespace, system: System) -> int:
    from box_manager.daemon import Manager

    st = Manager(system).status()
    if args.json:
        print(st.model_dump_json(indent=2))
        return 0
    print(f"box-manager {st.version}; install: {st.install_result or 'not finished'}")
    print(f"tunnel: {st.tunnel}  support access: {st.support_access}")
    for name, state in st.services.items():
        print(f"  {name:<12} {state}")
    for name, comp in st.components.items():
        print(f"  {name:<12} {comp.state}  {comp.detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="box-manager", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    i = sub.add_parser("install", help="set this machine up as a box")
    how = i.add_mutually_exclusive_group(required=True)
    how.add_argument("--claim", metavar="CODE", help="claim code from the Command Center")
    how.add_argument("--enrollment-key", metavar="KEY", help="generic USB: unassigned")
    how.add_argument("--local", metavar="CONFIG", help="BoxConfig JSON; no Command Center")
    how.add_argument("--resume", action="store_true", help="continue an interrupted install")
    i.add_argument("--cc", default=DEFAULT_CC_URL, help="Command Center URL")
    i.add_argument("--release", default=DEFAULT_RELEASE, help="release directory or URL")
    i.add_argument(
        "--release-pubkey",
        action="append",
        metavar="KEY",
        help="also trust this release signing key (base64; dev and testing)",
    )
    sub.add_parser("run", help="run the daemon (admin socket, check-in, health)")
    s = sub.add_parser("status", help="install, tunnel, support access, services")
    s.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if os.geteuid() != 0:
        print("box-manager must run as root (sudo).", file=sys.stderr)
        return 1
    system = System()
    if args.command == "install":
        return install(args, system)
    if args.command == "status":
        return status(args, system)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    from box_manager.daemon import Manager

    asyncio.run(Manager(system).run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
