#!/bin/sh
# Fetch the C6 netstack flash bundle (AGPL: never commit it) into $HITL_BUNDLE_DIR (default ./bundles).
#   fetch_bundle.sh <pr-number|main>   prints the path of the .tar
# PR: the `esp32c6-flashbundle` artifact of the latest test.yaml run on that PR's head (fughilli/splanc).
# main: the latest firmware release asset esp32c6-netstack-*.tar.
set -e
REPO=${SPLANC_UPSTREAM:-fughilli/splanc}
out=${HITL_BUNDLE_DIR:-bundles}/${1:?usage: fetch_bundle.sh <pr-number|main>}
rm -rf "$out"; mkdir -p "$out"
if [ "$1" = main ]; then
  tag=$(gh release list -R "$REPO" --limit 50 --json tagName -q '[.[]|select(.tagName|startswith("firmware-v"))][0].tagName')
  gh release download "$tag" -R "$REPO" -p 'esp32c6-netstack-*.tar' -D "$out" >&2
else
  sha=$(gh pr view "$1" -R "$REPO" --json headRefOid -q .headRefOid)
  run=$(gh run list -R "$REPO" -w test.yaml -c "$sha" --json databaseId,conclusion -q '.[0].databaseId')
  [ -n "$run" ] || { echo "no test.yaml run for PR $1 ($sha)" >&2; exit 1; }
  gh run download "$run" -R "$REPO" -n esp32c6-flashbundle -D "$out" >&2
fi
ls "$out"/*.tar
