#!/bin/sh
# Remote Deploy installer bootstrap (SPEC §6.3, ARCHITECTURE §6).
#
#   curl -fsSL https://get.<domain> | sudo sh -s -- ACME-7K2Q-M4XD      # a box from the wizard
#   curl -fsSL https://get.<domain> | sudo sh -s -- --unassigned uek_…  # generic machine
#
# Detects OS + CPU, downloads this platform's box-manager bundle and its SHA-256 file,
# checks the file's ed25519 signature against the release keys below (SPEC §11.1) and the
# bundle against the SHA-256, then runs `box-manager install`. All real logic is in
# box-manager (tested Python); it checks the signed release manifest again for everything
# else it downloads.
#
# GET_URL / CC_URL: placeholders until the domain is decided (SPEC §18 Q2). The BOX_*
# environment variables override them (dev, e2e tests). BOX_RELEASE_PUBKEY adds a release
# key (dev releases signed with a dev key); box-manager is told to trust it too.
set -eu

GET_URL="${BOX_GET_URL:-https://get.<domain>}"
CC_URL="${BOX_CC_URL:-https://cc.<domain>}"
CHANNEL="${BOX_CHANNEL:-stable}"
RELEASE="${BOX_RELEASE:-$GET_URL/releases/$CHANNEL/}"
# The operator's release public keys (base64, as in remote_deploy_shared/signing.py
# RELEASE_PUBLIC_KEYS; keep the two lists the same). Space-separated.
RELEASE_KEYS=""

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
command -v openssl >/dev/null 2>&1 || die "openssl is missing (apt install openssl)"
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "no sha256sum or shasum"; fi

pubkey_args=""
if [ -n "${BOX_RELEASE_PUBKEY:-}" ]; then
    case "$BOX_RELEASE_PUBKEY" in *[!A-Za-z0-9+/=]*) die "BOX_RELEASE_PUBKEY is not a base64 key" ;; esac
    [ "${#BOX_RELEASE_PUBKEY}" -eq 44 ] || die "BOX_RELEASE_PUBKEY is not a 32-byte key"
    RELEASE_KEYS="$RELEASE_KEYS $BOX_RELEASE_PUBKEY"
    pubkey_args="--release-pubkey $BOX_RELEASE_PUBKEY"
fi
[ -n "${RELEASE_KEYS# }" ] || die "this installer has no release key yet (set BOX_RELEASE_PUBKEY for a dev release)"

name="box-manager-$os-$arch.tar.gz"
work="$(mktemp -d /tmp/remote-deploy.XXXXXX)"
trap 'rm -rf "$work"' EXIT INT TERM

# signed FILE: is FILE.sig a good ed25519 signature of FILE by one of RELEASE_KEYS?
# A key is 32 raw bytes in base64; "MCowBQYDK2VwAyEA" is the DER header that makes it a
# PEM public key (SubjectPublicKeyInfo, Ed25519).
signed() {
    openssl base64 -d -A -in "$1.sig" -out "$1.sig.bin" 2>/dev/null || return 1
    for key in $RELEASE_KEYS; do
        case "$key" in *[!A-Za-z0-9+/=]*) continue ;; esac
        [ "${#key}" -eq 44 ] || continue
        printf '%s\n' "-----BEGIN PUBLIC KEY-----" "MCowBQYDK2VwAyEA$key" \
            "-----END PUBLIC KEY-----" > "$work/key.pem"
        if openssl pkeyutl -verify -pubin -inkey "$work/key.pem" -rawin \
            -in "$1" -sigfile "$1.sig.bin" >/dev/null 2>&1; then
            return 0
        fi
    done
    return 1
}

say "Remote Deploy: downloading the installer for $os-$arch…"
fetch() { curl -fsSL --retry 3 -o "$work/$1" "${RELEASE%/}/$1" || die "download failed: ${RELEASE%/}/$1"; }
fetch "$name.sha256"
fetch "$name.sha256.sig"
signed "$work/$name.sha256" || die "the installer's signature is not valid (not a release we published)"
want="$(cut -d' ' -f1 < "$work/$name.sha256")"
[ "$(cut -d' ' -f3 < "$work/$name.sha256")" = "$name" ] || die "the checksum file is for another file"
fetch "$name"
got="$(sha "$work/$name")"
[ "$want" = "$got" ] || die "checksum mismatch for $name (expected $want, got $got)"

mkdir "$work/bm"
tar -xzf "$work/$name" -C "$work/bm" --strip-components=1
# The bundle installs itself into /opt/remote-deploy; this copy is only the bootstrap.
# shellcheck disable=SC2086 # pubkey_args: empty, or the option and a checked key
"$work/bm/bin/box-manager" install "$@" --cc "$CC_URL" --release "$RELEASE" $pubkey_args
