#!/usr/bin/env python3
"""Build a self-contained bundle of a Python component for THIS machine's platform.

    uv run build/bundle.py boxd [--skip-ui] [--version V] [--out build/out]
    uv run build/bundle.py box-manager [--version V] [--out build/out]
    uv run build/bundle.py open-webui [--version V] [--out build/out]

Output: build/out/<component>-<version>-<os>-<arch>.tar.gz (+ .sha256), containing

    python/        standalone CPython 3.12 (python-build-standalone, via uv)
    bin/<name>     launcher (boxd: python3 -I -m boxd "$@"; box-manager: box-manager + boxctl;
                   open-webui: see below)
    BUNDLE.json    component, version, platform key
    licenses/      (open-webui) its LICENSE files + third-party licenses

boxd's dependencies come from uv.lock (--frozen). Open WebUI's come from upstream's own
lock for the pinned version (build/open-webui/), installed without PyTorch. Every package is
hash-checked. A box never uses the system Python and never installs from PyPI. CI runs this
once per platform on a native runner (linux-amd64, linux-arm64, darwin-arm64); it does not
cross-build.
"""

import argparse
import contextlib
import email
import filecmp
import hashlib
import json
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = "3.12"
COMPONENTS = {
    # component -> (workspace package, workspace deps to build as wheels, launchers)
    # launcher name -> python -m target
    "boxd": ("boxd", ["remote-deploy-shared", "boxd"], {"boxd": "boxd"}),
    "box-manager": (
        "box-manager",
        ["remote-deploy-shared", "box-manager"],
        {"box-manager": "box_manager", "boxctl": "box_manager.boxctl"},
    ),
}
OPEN_WEBUI = ROOT / "build" / "open-webui"
# Never installed into the Open WebUI bundle: all AI runs in Ollama through boxd.
EXCLUDED = re.compile(r"^(torch|torchvision|torchaudio|triton|nvidia-[a-z0-9-]+)==", re.I)


def run(*cmd: str | Path, cwd: Path = ROOT) -> str:
    print("+", " ".join(map(str, cmd)), flush=True)
    return subprocess.run(
        list(map(str, cmd)), cwd=cwd, check=True, text=True, stdout=subprocess.PIPE
    ).stdout


def platform_key() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}[platform.system()]
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[
        platform.machine().lower()
    ]
    return f"{os_name}-{arch}"


# A bundle's version: our packages' pyproject version, or the release version CI passes
# (--version, from the v* tag). Same character rule as box-manager's safe_name().
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")


def package_version(package: str) -> str:
    out = run("uv", "version", "--package", package, "--short")
    return out.strip()


@contextlib.contextmanager
def versioned(package: str, version: str | None):
    """Build ``package`` as ``version``: sets it in pyproject.toml (lock untouched) and puts
    the file back afterwards, so a local build doesn't leave the tree modified."""
    if not version or version == package_version(package):
        yield
        return
    pyproject = ROOT / "packages" / package / "pyproject.toml"
    original = pyproject.read_bytes()
    try:
        run("uv", "version", "--frozen", "--package", package, version)
        yield
    finally:
        pyproject.write_bytes(original)


def build_ui() -> None:
    ui = ROOT / "web" / "box-ui"
    run("npm", "ci", "--no-fund", "--no-audit", cwd=ui)
    run("npm", "run", "build", cwd=ui)


def install_python(dest: Path) -> Path:
    with tempfile.TemporaryDirectory() as tmp:
        run("uv", "python", "install", PYTHON, "--install-dir", tmp, "--no-bin", "--force")
        [installed] = [
            p
            for p in Path(tmp).iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.startswith("cpython")
        ]
        shutil.copytree(installed, dest, symlinks=True)
    return dest / "bin" / "python3"


def pip_install(python: Path, *args: str | Path) -> None:
    run(
        "uv",
        "pip",
        "install",
        "--python",
        python,
        "--break-system-packages",
        "--link-mode=copy",
        *args,
    )


def write_launcher(path: Path, body: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def build_python_component(
    component: str, bundle: Path, tmp: Path, skip_ui: bool, version: str
) -> None:
    package, wheels, launchers = COMPONENTS[component]
    if component == "boxd":
        if not skip_ui:
            build_ui()
        if not (ROOT / "packages/boxd/src/boxd/static/index.html").is_file():
            sys.exit("box-ui is not built; run without --skip-ui")
    python = install_python(bundle / "python")
    reqs = tmp / "requirements.txt"
    run(
        "uv",
        "export",
        "--package",
        package,
        "--frozen",
        "--no-dev",
        "--no-emit-workspace",
        "--output-file",
        reqs,
    )
    dist = tmp / "dist"
    for pkg in wheels:
        with versioned(pkg, version if pkg == package else None):
            run("uv", "build", "--package", pkg, "--wheel", "--out-dir", dist)
    pip_install(python, "--require-hashes", "-r", reqs)
    pip_install(python, "--no-deps", *sorted(dist.glob("*.whl")))
    # Code is read-only on a box (root-owned, run by "box"): compile now, not at first start.
    run(python, "-I", "-m", "compileall", "-q", "-j0", bundle / "python" / "lib", cwd=tmp)
    for name, module in launchers.items():
        write_launcher(
            bundle / "bin" / name,
            'HERE="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"\n'
            f'exec "$HERE/python/bin/python3" -I -m {module} "$@"\n',
        )
        run(bundle / "bin" / name, "--help", cwd=tmp)  # imports and runs with no help from the host


def filtered_lock(src: Path, dest: Path) -> list[str]:
    """Copy a pip-compile lock without the EXCLUDED packages (each entry is a requirement
    line plus indented hash / comment lines). Returns the names it dropped."""
    out, dropped, skipping = [], [], False
    for line in src.read_text().splitlines(keepends=True):
        if line[:1] not in (" ", "\t", "#", "\n", ""):
            skipping = bool(EXCLUDED.match(line))
            if skipping:
                dropped.append(line.split("==", 1)[0])
        if not skipping:
            out.append(line)
    dest.write_text("".join(out))
    return dropped


OPEN_WEBUI_LAUNCHER = """\
# Run Open WebUI with the settings boxd generated (SPEC §13.1).
# Usage: open-webui /path/to/data/open-webui/open-webui.env
set -eu
HERE="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
ENV_FILE="${1:-${OPEN_WEBUI_ENV:-}}"
if [ -z "$ENV_FILE" ] || [ ! -f "$ENV_FILE" ]; then
    echo "usage: open-webui ENV_FILE (written by boxd)" >&2
    exit 2
fi
case "$ENV_FILE" in /*) ;; *) ENV_FILE="$PWD/$ENV_FILE" ;; esac
set -a
. "$ENV_FILE"
set +a
mkdir -p "$DATA_DIR"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$DATA_DIR/cache}"
cd "$DATA_DIR"
if [ -n "${OPEN_WEBUI_SOCKET:-}" ]; then
    # Open WebUI trusts boxd's identity headers, so it listens only on a unix socket.
    # uvicorn makes the socket 0666; its directory (data/open-webui, 0700, owned by box)
    # keeps everyone but boxd's chat gate out, so the gate's X-Forwarded-* are trusted.
    exec "$HERE/python/bin/python3" -I -m uvicorn open_webui.main:app \\
        --uds "$OPEN_WEBUI_SOCKET" --forwarded-allow-ips '*'
fi
exec "$HERE/python/bin/python3" -I -m uvicorn open_webui.main:app \\
    --host "$OPEN_WEBUI_HOST" --port "$OPEN_WEBUI_PORT"
"""


def collect_licenses(site: Path, dest: Path) -> int:
    """Copy each installed distribution's license files and write an index."""
    rows = []
    for info in sorted(site.glob("*.dist-info")):
        meta = email.message_from_string((info / "METADATA").read_text(errors="replace"))
        name, version = meta["Name"], meta["Version"]
        license_name = meta.get("License-Expression") or meta.get("License") or ""
        if not license_name or len(license_name) > 80:  # some put the whole text here
            classifiers = [c for c in meta.get_all("Classifier") or [] if c.startswith("License")]
            license_name = classifiers[0].split(" :: ")[-1] if classifiers else "see files"
        if (info / "licenses").is_dir():  # PEP 639 layout keeps relative paths
            base = info / "licenses"
            files = [p for p in base.rglob("*") if p.is_file()]
        else:
            base = info
            pattern = re.compile(r"(LICEN[CS]E|COPYING|NOTICE)", re.I)
            files = [p for p in info.iterdir() if p.is_file() and pattern.match(p.name)]
        for f in files:
            target = dest / f"{name}-{version}" / f.relative_to(base)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
        rows.append(f"| {name} | {version} | {license_name.strip()} |")
    (dest / "THIRD_PARTY.md").write_text(
        "# Third-party packages in this bundle\n\n| Package | Version | License |\n|---|---|---|\n"
        + "\n".join(rows)
        + "\n"
    )
    return len(rows)


def build_open_webui(bundle: Path, tmp: Path) -> None:
    version = (OPEN_WEBUI / "VERSION").read_text().strip()
    python = install_python(bundle / "python")
    lock = tmp / "requirements.lock"
    dropped = filtered_lock(OPEN_WEBUI / "requirements.lock", lock)
    if dropped:
        print(f"leaving out: {', '.join(dropped)}")
    # Upstream's lock pins every dependency; --no-deps keeps anything else (torch) out.
    pip_install(python, "--no-deps", "--require-hashes", "-r", lock)
    pip_install(python, "--no-deps", "--require-hashes", "-r", OPEN_WEBUI / "open-webui.txt")

    site = next((bundle / "python" / "lib").glob("python3.*/site-packages"))
    pkg = site / "open_webui"
    for source_map in pkg.joinpath("frontend").rglob("*.map"):
        source_map.unlink()

    # License: ship it, and refuse to build if it differs from the reviewed copy.
    reviewed = OPEN_WEBUI / "licenses"
    shipped = site / f"open_webui-{version}.dist-info" / "licenses"
    licenses = bundle / "licenses"
    (licenses / "open-webui").mkdir(parents=True)
    for f in sorted(reviewed.iterdir()):
        if not filecmp.cmp(f, shipped / f.name, shallow=False):
            sys.exit(
                f"Open WebUI's {f.name} changed upstream: review it (build/open-webui/README.md)"
            )
        shutil.copy2(f, licenses / "open-webui" / f.name)
    count = collect_licenses(site, licenses / "third-party")
    print(f"licenses collected for {count} packages")

    # Read-only on a box: compile now so every start doesn't recompile (quietly; a few
    # upstream test files don't compile and that's fine).
    subprocess.run(
        [bundle / "python" / "bin" / "python3", "-I", "-m", "compileall", "-q", "-j0",
         bundle / "python" / "lib"],
        cwd=tmp, check=False, stdout=subprocess.DEVNULL,
    )  # fmt: skip
    launcher = bundle / "bin" / "open-webui"
    write_launcher(launcher, OPEN_WEBUI_LAUNCHER)
    run(
        bundle / "python" / "bin" / "python3",
        "-I",
        "-c",
        "import importlib.util as u, open_webui, chromadb, pypdf;"
        "assert u.find_spec('torch') is None, 'torch must not be in the bundle';"
        "print('open-webui bundle imports ok')",
        cwd=tmp,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("component", choices=[*sorted(COMPONENTS), "open-webui"])
    ap.add_argument("--skip-ui", action="store_true", help="boxd: reuse the existing box-ui build")
    ap.add_argument("--out", type=Path, default=ROOT / "build" / "out")
    ap.add_argument(
        "--version",
        help="bundle version (CI: the release tag). Default: the package's pyproject "
        "version; open-webui: build/open-webui/VERSION. Change it (e.g. 0.14.0-1) whenever "
        "the open-webui launcher changes, or boxes keep the old bundle.",
    )
    args = ap.parse_args()

    if args.version:
        version = args.version
    elif args.component == "open-webui":
        version = (OPEN_WEBUI / "VERSION").read_text().strip()
    else:
        version = package_version(COMPONENTS[args.component][0])
    if not VERSION_RE.match(version):
        sys.exit(f"Not a usable version: {version!r}")
    key = platform_key()
    name = f"{args.component}-{version}-{key}"

    args.out.mkdir(parents=True, exist_ok=True)
    # Work next to the output: the Open WebUI bundle is ~2 GB, too big for a tmpfs /tmp.
    with tempfile.TemporaryDirectory(dir=args.out, prefix=".work-") as tmp:
        tmp = Path(tmp)
        bundle = tmp / name
        bundle.mkdir()
        if args.component == "open-webui":
            build_open_webui(bundle, tmp)
        else:
            build_python_component(args.component, bundle, tmp, args.skip_ui, version)
        (bundle / "BUNDLE.json").write_text(
            json.dumps({"component": args.component, "version": version, "platform": key}, indent=2)
        )
        archive = args.out / f"{name}.tar.gz"
        print(f"packing {archive.name}…", flush=True)
        with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
            tar.add(bundle, arcname=name)
    digest = sha256_file(archive)
    (args.out / f"{name}.tar.gz.sha256").write_text(f"{digest}  {archive.name}\n")
    print(f"\n{archive} ({archive.stat().st_size / 1e6:.1f} MB)\nsha256 {digest}")
    return 0


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


if __name__ == "__main__":
    sys.exit(main())
