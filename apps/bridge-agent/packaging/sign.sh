#!/usr/bin/env bash
# The release manifest, and a cosign signature (`sign-blob`) beside every file of the release.
#   packaging/sign.sh <version> <folder> <the https:// address the files will have>
# COSIGN_KEY is the release key, and COSIGN_PASSWORD its password.
set -euo pipefail
version=$1 base=$3
cd "$2"
{
  printf '{"version":"%s","files":{' "$version"
  comma=
  for platform in linux-amd64 linux-arm64 windows-amd64; do
    file=horizon-agent-$platform
    if [ "$platform" = windows-amd64 ]; then file+=.exe; fi
    printf '%s"%s":{"url":"%s/%s","sha256":"%s"}' "$comma" "$platform" "$base" "$file" "$(sha256sum < "$file" | cut -d' ' -f1)"
    comma=,
  done
  printf '}}\n'
} > agent-manifest.json
cosign public-key --key env://COSIGN_KEY > cosign.pub
for file in agent-manifest.json horizon-agent*; do
  case $file in *.sig) continue ;; esac
  cosign sign-blob --yes --tlog-upload=false --key env://COSIGN_KEY --output-signature "$file.sig" "$file"
  cosign verify-blob --insecure-ignore-tlog --key cosign.pub --signature "$file.sig" "$file"
done
