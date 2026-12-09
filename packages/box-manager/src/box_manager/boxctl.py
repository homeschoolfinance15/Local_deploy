"""``boxctl``: structured answers about a box for the operator, their AI agent and the
client's IT person (SPEC §7.4). Every command takes ``--json``.

    boxctl status | health | logs SERVICE [-n N] | gpu | disk | models
    boxctl restart SERVICE        (root: support account via sudo)
    boxctl update [--now]         the latest update attempt; --now (root): check in and apply
                                  the release the CC wants, outside the update window

``support-ro`` logs in with a forced command (``boxctl --ssh-restricted``) that allows the
read-only commands only: ``ssh support-ro@box boxctl status --json``.
"""

import argparse
import json
import os
import shlex
import shutil
import socket
import sys
from typing import Any

import httpx

from box_manager import health, paths
from box_manager.release import installed_version
from box_manager.system import System
from remote_deploy_shared.detect import nvidia_usage

SERVICES = {"boxd", "ollama", "open-webui", "box-manager", "tailscaled"}
READ_ONLY = {"status", "health", "logs", "gpu", "disk", "models"}


def _status(system: System) -> dict[str, Any]:
    raw = system.read(paths.PUBLIC_STATUS)
    data: dict[str, Any] = json.loads(raw) if raw else {}
    versions = {c: installed_version(system, c) for c in paths.COMPONENTS}
    services = {
        s: system.run("systemctl", "is-active", f"{s}.service", check=False).stdout.strip()
        or "unknown"
        for s in sorted(SERVICES)
    }
    return {
        "install_result": data.get("install_result"),
        "tunnel": data.get("tunnel", "unknown"),
        "tailscale_ip": data.get("tailscale_ip"),
        "support_access": data.get("support_access", "unknown"),
        "components": data.get("components", {}),
        "services": services,
        "versions": versions,
        "release": data.get("release"),
        "update": data.get("update"),
        "status_updated": "from box-manager" if raw else "box-manager has not reported yet",
    }


def _update_now(system: System) -> dict[str, Any]:
    """Ask the daemon over its socket (root may connect to the box-owned 0600 socket)."""
    req = {"jsonrpc": "2.0", "id": 1, "method": "update_now"}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        try:
            s.connect(str(system.path(paths.SOCKET)))
        except OSError as e:
            return {"ok": False, "detail": f"box-manager isn't running ({e.strerror})"}
        s.sendall(json.dumps(req).encode() + b"\n")
        with s.makefile("rb") as f:
            resp = json.loads(f.readline() or b"{}")
    if "error" in resp:
        return {"ok": False, "detail": resp["error"].get("message", "")}
    return {"ok": True, "detail": resp.get("result", {}).get("message", "")}


def _health(system: System) -> dict[str, Any]:
    sock = system.path(paths.OPEN_WEBUI_SOCKET)
    checks = health.check_all(open_webui_socket=sock)
    if not health.socket_reachable(sock):
        # support-ro can't open Open WebUI's socket (box-owned 0700 dir): report the unit.
        state = system.run("systemctl", "is-active", "open-webui.service", check=False)
        active = state.stdout.strip() or "unknown"
        checks[-1] = health.Check("open-webui", active == "active",
                                  f"service {active} (HTTP check needs root)")  # fmt: skip
    return {
        "ok": all(c.ok for c in checks),
        "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in checks],
    }


def _gpu() -> dict[str, Any]:
    if shutil.which("nvidia-smi") is None:
        rocm = os.path.exists("/dev/kfd")
        return {"gpus": [], "note": "AMD GPU (ROCm)" if rocm else "no NVIDIA GPU tools"}
    return {"gpus": [g.model_dump() for g in nvidia_usage()]}


def _disk(system: System) -> dict[str, Any]:
    out = {}
    for name, path in (("data", paths.DATA), ("models", paths.MODELS)):
        p = system.path(path)
        while not p.exists() and p != p.parent:
            p = p.parent
        u = shutil.disk_usage(p)
        out[name] = {
            "path": str(path),
            "total_bytes": u.total,
            "used_bytes": u.used,
            "free_bytes": u.free,
            "percent": round(100 * u.used / u.total, 1) if u.total else 0,
        }
    return out


def _models() -> dict[str, Any]:
    try:
        with httpx.Client(base_url=health.OLLAMA_URL, timeout=10) as c:
            tags = c.get("/api/tags").json().get("models", [])
            loaded = c.get("/api/ps").json().get("models", [])
    except (httpx.HTTPError, ValueError) as e:
        return {"error": f"Ollama not reachable ({type(e).__name__})"}
    return {
        "installed": [{"name": m["name"], "size_bytes": m.get("size", 0)} for m in tags],
        "loaded": [{"name": m["name"], "size_bytes": m.get("size", 0)} for m in loaded],
    }


def _print(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    _human(data)


def _human(data: Any, indent: int = 0) -> None:
    pad = "  " * indent
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)) and v:
                print(f"{pad}{k}:")
                _human(v, indent + 1)
            else:
                print(f"{pad}{k}: {v if v not in (None, {}, []) else '-'}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                print(f"{pad}- " + ", ".join(f"{k}={v}" for k, v in item.items()))
            else:
                print(f"{pad}- {item}")
    else:
        print(f"{pad}{data}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="boxctl", description=__doc__.split("\n")[0])
    p.add_argument("--ssh-restricted", action="store_true", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    helps = {
        "status": "services, versions, tunnel, support access",
        "health": "boxd, Ollama, Open WebUI checks",
        "gpu": "GPU usage",
        "disk": "disk usage",
        "models": "installed and loaded models",
    }
    for name, text in helps.items():
        sub.add_parser(name, parents=[common], help=text)
    logs = sub.add_parser("logs", parents=[common], help="recent log lines of a service")
    logs.add_argument("service", choices=sorted(SERVICES))
    logs.add_argument("-n", "--lines", type=int, default=100)
    logs.add_argument("--since", help='journalctl --since, e.g. "1 hour ago"')
    r = sub.add_parser("restart", parents=[common], help="restart a service (root)")
    r.add_argument("service", choices=sorted(SERVICES - {"box-manager"}))
    u = sub.add_parser("update", parents=[common], help="update status; --now applies (root)")
    u.add_argument("--now", action="store_true", help="check in now, ignore the update window")
    return p


def run(args: argparse.Namespace, system: System) -> int:
    as_json = getattr(args, "json", False)
    match args.command:
        case "status":
            _print(_status(system), as_json)
        case "health":
            data = _health(system)
            _print(data, as_json)
            return 0 if data["ok"] else 1
        case "gpu":
            _print(_gpu(), as_json)
        case "disk":
            _print(_disk(system), as_json)
        case "models":
            _print(_models(), as_json)
        case "logs":
            cmd = ["journalctl", "--no-pager", "-u", f"{args.service}.service",
                   "-n", str(min(args.lines, 5000))]  # fmt: skip
            if args.since:
                cmd.append(f"--since={args.since}")
            if as_json:
                cmd += ["-o", "json"]
            r = system.run(*cmd, check=False, timeout=60)
            sys.stdout.write(r.stdout or r.stderr)
            return r.returncode
        case "restart":
            if os.geteuid() != 0:
                print("restart needs root: sudo boxctl restart …", file=sys.stderr)
                return 1
            r = system.run("systemctl", "restart", f"{args.service}.service", check=False)
            _print({"service": args.service, "restarted": r.ok, "detail": r.stderr.strip()},
                   as_json)  # fmt: skip
            return 0 if r.ok else 1
        case "update":
            if not args.now:
                st = _status(system)
                _print({"release": st["release"], "update": st["update"] or "none yet"},
                       as_json)  # fmt: skip
                return 0
            if os.geteuid() != 0:
                print("update --now needs root: sudo boxctl update --now", file=sys.stderr)
                return 1
            result = _update_now(system)
            _print(result, as_json)
            return 0 if result["ok"] else 1
        case _:
            build_parser().print_help()
    return 0


def restricted(system: System) -> int:
    """Forced command for ``support-ro`` (SPEC §7.3): read-only boxctl only."""
    words = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if words and words[0] == "boxctl":
        words = words[1:]
    if not words:
        print("Read-only support account. Try: boxctl status | health | logs boxd | gpu | "
              "disk | models (add --json)\n")  # fmt: skip
        return run(build_parser().parse_args(["status"]), system)
    if words[0] not in READ_ONLY or "--ssh-restricted" in words:
        print(f"Not allowed on the read-only account: {' '.join(words)}", file=sys.stderr)
        return 1
    try:
        args = build_parser().parse_args(words)
    except SystemExit as e:
        return int(e.code or 1)
    return run(args, system)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    system = System()
    if args.ssh_restricted:
        return restricted(system)
    return run(args, system)


if __name__ == "__main__":
    sys.exit(main())
