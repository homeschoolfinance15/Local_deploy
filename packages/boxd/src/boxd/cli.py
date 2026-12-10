"""``boxd`` command line.

    boxd serve [--dev[=NAME] | --config PATH]
    boxd users create EMAIL [--admin] [--password-stdin] [--if-no-admin]
    boxd users list | users reset-password EMAIL
    boxd apps create NAME [--preset P] | apps list | apps disable NAME
    boxd aliases list | aliases set ALIAS MODEL [--category chat]
    boxd policy [default_only|any_installed]
    boxd selftest     (box-manager's install check: one chat through the running gateway)
    boxd addons register --id ID --name N --version V --source cc|local [--summary S]
                [--icon FILE] [--open-service SVC --upstream-port P] [--no-ai]
                [--groups "A,B"] [--rotate-key]          → JSON {port, api_key, unknown_groups}
    boxd addons set-status ID installing|updating|running|failed|stopped [--message M]
    boxd addons unregister ID | addons list

``--dev`` reads ./dev/box1.toml (``--dev=box2`` → ./dev/box2.toml). Without --dev/--config,
the installed settings file is used if present, else defaults.
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from sqlalchemy import select

from boxd.auth.api_keys import PRESETS, create_app, rotate_key
from boxd.auth.users import create_user, get_user_by_email, reset_password, temp_password
from boxd.db import Database, migrate
from boxd.db.tables import App, User
from boxd.engines import EngineError, make_engine
from boxd.models.aliases import (
    DefaultNotLoaded,
    ModelNotAllowed,
    ModelPolicy,
    get_policy,
    list_aliases,
    set_default,
    set_policy,
)
from boxd.settings import DEFAULT_CONFIG, Settings, dev_config_path


def load_settings(args: argparse.Namespace) -> Settings:
    if args.config:
        return Settings.load(args.config)
    if args.dev:
        return Settings.load(dev_config_path(args.dev))
    return Settings.load(DEFAULT_CONFIG if DEFAULT_CONFIG.is_file() else None)


def serve(settings: Settings) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(_serve(settings))


async def _serve(settings: Settings) -> None:
    """Run the main server (UI, API, gateway), the chat gate and the add-on gate (every
    port of ``addon_ports``) in one process.

    They share one app state (database, engine). Signals are handled here, not by each
    uvicorn server, so Ctrl-C / SIGTERM stops them all cleanly.
    """
    import signal
    from contextlib import contextmanager

    import uvicorn

    from boxd.appgate.addons import bind_addon_ports, create_addon_gate
    from boxd.chatgate.proxy import create_chat_gate
    from boxd.main import create_app as create_fastapi_app

    class Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            yield

    main_app = create_fastapi_app(settings)
    # Nothing proxies to boxd: never take the client address from X-Forwarded-For (uvicorn
    # trusts it from 127.0.0.1 by default), or a local process could dodge the login limits.
    servers = [
        Server(
            uvicorn.Config(main_app, host=settings.host, port=settings.port, proxy_headers=False)
        ),
        Server(
            uvicorn.Config(
                create_chat_gate(main_app),
                host=settings.host,
                port=settings.chat_port,
                ws="websockets-sansio",
                proxy_headers=False,
            )
        ),
    ]

    tasks = [asyncio.create_task(servers[0].serve()), asyncio.create_task(servers[1].serve())]
    addon_sockets = bind_addon_ports(settings.host, settings.addon_port_range)
    if addon_sockets:
        servers.append(
            Server(
                uvicorn.Config(
                    create_addon_gate(main_app), ws="websockets-sansio", proxy_headers=False
                )
            )
        )
        tasks.append(asyncio.create_task(servers[2].serve(sockets=addon_sockets)))
        logging.getLogger("boxd").info(
            "add-on gate on %d ports (%s)", len(addon_sockets), settings.addon_ports
        )

    def stop() -> None:
        for s in servers:
            s.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    stop()  # one server failed to start (port in use…) or exited: stop the others
    await asyncio.gather(*tasks, return_exceptions=True)
    for sock in addon_sockets:
        sock.close()
    if any(t.exception() for t in tasks):
        raise SystemExit(1)


async def run_db_command(settings: Settings, args: argparse.Namespace) -> int:
    migrate(settings.box_db_path)
    db = Database(settings.box_db_path)
    try:
        async with db.session() as s:
            match (args.command, getattr(args, "action", None)):
                case ("apps", "create"):
                    try:
                        app, key = await create_app(s, args.name, args.preset)
                    except ValueError as e:
                        print(e, file=sys.stderr)
                        return 1
                    await s.commit()
                    print(f"Created app '{app.name}'. API key (shown once):\n{key}")
                case ("apps", "list"):
                    for app in await s.scalars(select(App).order_by(App.name)):
                        state = "disabled" if app.disabled else "enabled"
                        print(f"{app.name:<24} {app.preset:<10} {app.key_prefix}…  {state}")
                case ("apps", "disable"):
                    app = await s.scalar(select(App).where(App.name == args.name))
                    if app is None:
                        print(f"No app named '{args.name}'", file=sys.stderr)
                        return 1
                    app.disabled = True
                    await s.commit()
                    print(f"Disabled '{args.name}'")
                case ("users", "create"):
                    role = "admin" if args.admin else "user"
                    if args.if_no_admin and await s.scalar(
                        select(User.id).where(User.role == "admin").limit(1)
                    ):
                        print("An admin already exists; nothing changed.")
                        return 0
                    # box-manager passes the CC's temp password (shown on the setup card).
                    password = sys.stdin.readline().strip() if args.password_stdin else ""
                    password = password or temp_password()
                    try:
                        user = await create_user(s, args.email, password, role)
                    except ValueError as e:
                        print(e, file=sys.stderr)
                        return 1
                    await s.commit()
                    print(
                        f"Created {role} {user.email}. Temporary password (must be changed "
                        f"at first login):\n{password}"
                    )
                case ("users", "list"):
                    for user in await s.scalars(select(User).order_by(User.email)):
                        flag = "  (temp password)" if user.must_change_password else ""
                        print(f"{user.email:<32} {user.role:<6}{flag}")
                case ("users", "reset-password"):
                    user = await get_user_by_email(s, args.email)
                    if user is None:
                        print(f"No user with email {args.email}", file=sys.stderr)
                        return 1
                    password = await reset_password(s, user)
                    await s.commit()
                    print(f"New temporary password for {user.email}:\n{password}")
                case ("aliases", "list"):
                    for a in await list_aliases(s):
                        print(f"{a.name:<16} {a.category:<8} → {a.model}")
                case ("aliases", "set"):
                    engine = make_engine(settings)
                    try:
                        await set_default(s, engine, args.alias, args.model, args.category)
                        print(f"{args.alias} → {args.model} (loaded and pinned)")
                    except ModelNotAllowed as e:
                        print(e.reason, file=sys.stderr)
                        return 1
                    except DefaultNotLoaded as e:
                        print(
                            f"{args.alias} → {args.model} saved, but it could not be loaded now "
                            f"({e.error.message}). boxd keeps retrying while it runs.",
                            file=sys.stderr,
                        )
                    except EngineError as e:
                        print(f"Nothing changed: {e.message}", file=sys.stderr)
                        return 1
                    finally:
                        await engine.aclose()
                case ("addons", _):
                    return await _addons_command(s, settings, args)
                case ("selftest", _):
                    return await _selftest(s, settings)
                case ("policy", _):
                    if args.value:
                        await set_policy(s, ModelPolicy(args.value))
                        await s.commit()
                    print((await get_policy(s)).value)
    finally:
        await db.dispose()
    return 0


async def _addons_command(s, settings: Settings, args: argparse.Namespace) -> int:
    """box-manager keeps the add-on registry up to date with these (SPEC §19.2)."""
    import json

    from boxd.addons import registry
    from remote_deploy_shared.addons import ICON_TYPES, AddonError, check_icon

    try:
        match args.action:
            case "register":
                icon = icon_type = None
                if args.icon:
                    icon = args.icon.read_bytes()[: 1 << 20]
                    check_icon(icon, args.icon.name)
                    icon_type = ICON_TYPES[args.icon.suffix.lower()]
                info = registry.AddonInfo(
                    id=args.id, name=args.name, version=args.version, source=args.source,
                    summary=args.summary, icon=icon, icon_type=icon_type,
                    open_service=args.open_service, upstream_port=args.upstream_port,
                    ai=not args.no_ai,
                )  # fmt: skip
                groups = args.groups.split(",") if args.groups else None
                reg = await registry.register(
                    s, info, settings.addon_port_range, groups, args.rotate_key
                )
                await s.commit()
                print(json.dumps({"port": reg.port, "api_key": reg.api_key,
                                  "unknown_groups": reg.unknown_groups}))  # fmt: skip
            case "set-status":
                await registry.set_status(s, args.id, args.status, args.message)
                await s.commit()
            case "unregister":
                await registry.unregister(s, args.id)
                await s.commit()
            case "list":
                rows = [
                    {"id": a.id, "name": a.name, "version": a.version, "source": a.source,
                     "status": a.status, "enabled": a.enabled, "port": a.port}
                    for a in await registry.list_addons(s)
                ]  # fmt: skip
                print(json.dumps(rows))
    except (registry.RegistryError, AddonError, OSError, ValueError) as e:
        print(e, file=sys.stderr)
        return 1
    return 0


SELFTEST_APP = "Installer self-test"


async def _selftest(s, settings: Settings) -> int:
    """Chat once through the running gateway with a throwaway key, then disable it.
    Prints one JSON line: {"ok", "detail", "latency_ms"}."""
    import json
    import time

    import httpx

    app = await s.scalar(select(App).where(App.name == SELFTEST_APP))
    if app is None:
        app, key = await create_app(s, SELFTEST_APP, "other")
    else:
        key = rotate_key(app)
    app.disabled, app.recording = False, False
    await s.commit()
    body = {
        "model": "assistant",
        "messages": [{"role": "user", "content": "Reply with the word OK."}],
        "max_tokens": 8,
    }
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=300) as http:
            r = await http.post(
                f"{settings.local_url}/v1/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
            )
        ok = r.status_code == 200 and bool(r.json()["choices"][0]["message"]["content"])
        detail = "answered" if ok else f"HTTP {r.status_code}: {r.text[:200]}"
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    finally:
        app.disabled = True
        await s.commit()
    ms = int((time.monotonic() - t0) * 1000)
    print(json.dumps({"ok": ok, "detail": detail, "latency_ms": ms}))
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    where = common.add_mutually_exclusive_group()
    where.add_argument("--config", type=Path, help="settings TOML file")
    where.add_argument(
        "--dev", nargs="?", const="box1", metavar="NAME", help="use ./dev/NAME.toml (default box1)"
    )

    parser = argparse.ArgumentParser(prog="boxd", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", parents=[common], help="run the service")

    apps = sub.add_parser("apps", help="manage app API keys").add_subparsers(
        dest="action", required=True
    )
    p = apps.add_parser("create", parents=[common])
    p.add_argument("name")
    p.add_argument("--preset", default="other", choices=sorted(PRESETS))
    apps.add_parser("list", parents=[common])
    p = apps.add_parser("disable", parents=[common])
    p.add_argument("name")

    users = sub.add_parser("users", help="control panel logins").add_subparsers(
        dest="action", required=True
    )
    p = users.add_parser("create", parents=[common], help="prints a temporary password")
    p.add_argument("email")
    p.add_argument("--admin", action="store_true", help="full control panel (default: user)")
    p.add_argument("--password-stdin", action="store_true", help="temp password from stdin")
    p.add_argument("--if-no-admin", action="store_true", help="skip if an admin exists")
    users.add_parser("list", parents=[common])
    p = users.add_parser("reset-password", parents=[common], help="prints a new temp password")
    p.add_argument("email")

    aliases = sub.add_parser("aliases", help="default models").add_subparsers(
        dest="action", required=True
    )
    aliases.add_parser("list", parents=[common])
    p = aliases.add_parser("set", parents=[common], help="point an alias at an installed model")
    p.add_argument("alias")
    p.add_argument("model")
    p.add_argument("--category", default="chat")

    addons = sub.add_parser("addons", help="the add-on registry (box-manager uses it)")
    addons = addons.add_subparsers(dest="action", required=True)
    p = addons.add_parser("register", parents=[common], help="add or update; prints JSON")
    p.add_argument("--id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--source", required=True, choices=["cc", "local"])
    p.add_argument("--summary", default="")
    p.add_argument("--icon", type=Path)
    p.add_argument("--open-service")
    p.add_argument("--upstream-port", type=int)
    p.add_argument("--no-ai", action="store_true", help="no key to the box AI")
    p.add_argument("--groups", help="comma-separated group names (only when new)")
    p.add_argument("--rotate-key", action="store_true", help="print a new API key")
    p = addons.add_parser("set-status", parents=[common])
    p.add_argument("id")
    p.add_argument("status", choices=["installing", "updating", "running", "failed", "stopped"])
    p.add_argument("--message", default="")
    p = addons.add_parser("unregister", parents=[common])
    p.add_argument("id")
    addons.add_parser("list", parents=[common], help="JSON")

    sub.add_parser("selftest", parents=[common], help="one chat through the running gateway")
    p = sub.add_parser("policy", parents=[common], help="show or set the model policy")
    p.add_argument("value", nargs="?", choices=[m.value for m in ModelPolicy])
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
