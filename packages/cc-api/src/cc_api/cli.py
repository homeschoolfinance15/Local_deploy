"""``cc-api`` command line.

    cc-api serve [--dev | --config PATH]
    cc-api migrate
    cc-api operators create EMAIL [--name NAME] | operators list
    cc-api operators reset-password EMAIL       (also turns 2FA off: lost phone)
    cc-api usb-key                               new enrollment key for the generic USB

``--dev`` reads ./dev/cc.toml. Otherwise settings come from CC_* environment variables.
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from sqlalchemy import select

from cc_api.auth import create_operator, get_operator_by_email, reset_password, temp_password
from cc_api.db import Database, migrate
from cc_api.db.tables import Operator
from cc_api.provisioning import rotate_usb_key
from cc_api.settings import Settings, dev_config_path


def load_settings(args: argparse.Namespace) -> Settings:
    if args.config:
        return Settings.load(args.config)
    if args.dev:
        return Settings.load(dev_config_path())
    return Settings()


def serve(settings: Settings) -> None:
    import uvicorn

    from cc_api.main import create_app

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )


async def run_db_command(settings: Settings, args: argparse.Namespace) -> int:
    await migrate(settings.database_url)
    if args.command == "migrate":
        print("Database is up to date.")
        return 0
    db = Database(settings.database_url)
    try:
        async with db.session() as s:
            match (args.command, getattr(args, "action", None)):
                case ("operators", "create"):
                    password = temp_password()
                    try:
                        op = await create_operator(s, args.email, password, args.name)
                    except ValueError as e:
                        print(e, file=sys.stderr)
                        return 1
                    await s.commit()
                    print(f"Created operator {op.email}. Temporary password:\n{password}")
                case ("operators", "list"):
                    for op in await s.scalars(select(Operator).order_by(Operator.email)):
                        flags = [f for f, on in [("2FA", op.totp_enabled),
                                                 ("disabled", op.disabled)] if on]  # fmt: skip
                        print(f"{op.email:<32} {op.name:<20} {' '.join(flags)}")
                case ("operators", "reset-password"):
                    op = await get_operator_by_email(s, args.email)
                    if op is None:
                        print(f"No operator with email {args.email}", file=sys.stderr)
                        return 1
                    password = await reset_password(s, op)
                    op.totp_enabled, op.totp_secret = False, None
                    await s.commit()
                    print(f"New temporary password for {op.email} (2FA turned off):\n{password}")
                case ("usb-key", _):
                    key = await rotate_usb_key(s)
                    await s.commit()
                    print(
                        f"USB enrollment key (shown once; the previous key stops working):\n{key}"
                    )
    finally:
        await db.dispose()
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    where = common.add_mutually_exclusive_group()
    where.add_argument("--config", type=Path, help="settings TOML file")
    where.add_argument("--dev", action="store_true", help="use ./dev/cc.toml")

    parser = argparse.ArgumentParser(prog="cc-api", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", parents=[common], help="run the Command Center")
    sub.add_parser("migrate", parents=[common], help="create / upgrade the database")
    ops = sub.add_parser("operators", help="operator accounts").add_subparsers(
        dest="action", required=True
    )
    p = ops.add_parser("create", parents=[common], help="prints a temporary password")
    p.add_argument("email")
    p.add_argument("--name", default="")
    ops.add_parser("list", parents=[common])
    p = ops.add_parser("reset-password", parents=[common])
    p.add_argument("email")
    sub.add_parser("usb-key", parents=[common], help="new generic-USB enrollment key")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings(args)
    if args.command == "serve":
        serve(settings)
        return 0
    return asyncio.run(run_db_command(settings, args))


if __name__ == "__main__":
    sys.exit(main())
