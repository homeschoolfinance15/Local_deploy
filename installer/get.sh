#!/bin/sh
# Remote Deploy installer bootstrap (SPEC §6.3, ARCHITECTURE §6).
#
#   curl -fsSL https://get.<domain> | sudo sh -s -- ACME-7K2Q-M4XD      # a box from the wizard
#   curl -fsSL https://get.<domain> | sudo sh -s -- --unassigned uek_…  # generic machine
#
# Detects OS + CPU, downloads this platform's box-manager bundle, checks its SHA-256 and
# runs `box-manager install`. All real logic is in box-manager (tested Python).
# Milestone 7 adds the ed25519 signature check (public key built into this script).
#
# The server fills in GET_URL and CC_URL when it serves this file; the BOX_* environment
# variables override them (dev, e2e tests).
set -eu

GET_URL="${BOX_GET_URL:-https://get.<domain>}"
CC_URL="${BOX_CC_URL:-https://cc.<domain>}"
CHANNEL="${BOX_CHANNEL:-stable}"
RELEASE="${BOX_RELEASE:-$GET_URL/releases/$CHANNEL/}"

say() { printf '%s\n' "$*"; }
die() { printf 'Install stopped: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
    "") die "give the claim code from the Command Center: … | sudo sh -s -- ACME-XXXX-XXXX" ;;
    --unassigned)
        [ -n "${2:-}" ] || die "--unassigned needs the USB enrollment key"
        set -- --enrollment-key "$2" ;;
    --resume) set -- --resume ;;
    -*) die "unknown option $1" ;;
    *) set -- --claim "$1" ;;
esac

[ "$(id -u)" -eq 0 ] || die "run it with sudo: curl -fsSL $GET_URL | sudo sh -s -- CODE"

case "$(uname -s)" in
    Linux) os=linux ;;
    Darwin) os=darwin; die "macOS support comes later (milestone 10)" ;;
    *) die "unsupported operating system $(uname -s)" ;;
esac
case "$(uname -m)" in
    x86_64 | amd64) arch=amd64 ;;
    aarch64 | arm64) arch=arm64 ;;
    *) die "unsupported processor $(uname -m)" ;;
esac
command -v curl >/dev/null 2>&1 || die "curl is missing"
command -v tar >/dev/null 2>&1 || die "tar is missing"
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "no sha256sum or shasum"; fi

name="box-manager-$os-$arch.tar.gz"
work="$(mktemp -d /tmp/remote-deploy.XXXXXX)"
trap 'rm -rf "$work"' EXIT INT TERM

say "Remote Deploy: downloading the installer for $os-$arch…"
curl -fsSL --retry 3 -o "$work/$name" "${RELEASE%/}/$name" || die "download failed: ${RELEASE%/}/$name"
curl -fsSL --retry 3 -o "$work/$name.sha256" "${RELEASE%/}/$name.sha256" || die "checksum download failed"
want="$(cut -d' ' -f1 < "$work/$name.sha256")"
got="$(sha "$work/$name")"
[ "$want" = "$got" ] || die "checksum mismatch for $name (expected $want, got $got)"

mkdir "$work/bm"
tar -xzf "$work/$name" -C "$work/bm" --strip-components=1
# The bundle installs itself into /opt/remote-deploy; this copy is only the bootstrap.
"$work/bm/bin/box-manager" install "$@" --cc "$CC_URL" --release "$RELEASE"
