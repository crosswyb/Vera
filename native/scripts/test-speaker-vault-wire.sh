#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
if [[ $# != 2 ]]; then
  print -u2 "Pass Python for Vera and the isolated checkout containing the synthetic speaker profile API."
  exit 64
fi
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-vault-wire.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT
swiftc -parse-as-library -swift-version 5 -DVERA_SPEAKER_VAULT_LAB -target arm64-apple-macos26.0 \
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerVaultLabBridge.swift" \
  "$root/scripts/SpeakerVaultWireSmoke.swift" -o "$tmp/vault-wire"
cd "$2"
PYTHONPATH="$2" "$1" "$root/scripts/SpeakerVaultWireSmoke.py" "$tmp/vault-wire"
