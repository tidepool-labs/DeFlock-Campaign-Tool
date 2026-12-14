#!/usr/bin/env bash
# Set aside the apt source files that list only packages.microsoft.com, before a job's first `apt-get update`.
#
# Why: hosted images ship that source and no job here installs anything from it, but `apt-get update` exits 100
# when it answers 403, and the job ends before a test runs. Seen on `slice (3.12)` of Records run slice run
# 49218141107 (2026-12-14, step "Local OCR tools"); the 3.11 and 3.13 jobs of that run passed.
#
# A file is set aside only when every source address in it is on packages.microsoft.com, so a file that also
# lists the Ubuntu archive stays where it is. "Set aside" means renamed to <name>.disabled: apt reads only
# *.list and *.sources. Nothing is deleted.
#
# usage: ci_skip_unused_apt_sources.sh <apt sources directory>
set -euo pipefail
dir="${1:?usage: ci_skip_unused_apt_sources.sh <apt sources directory>}"
shopt -s nullglob
for file in "$dir"/*.list "$dir"/*.sources; do
  addresses="$(grep -v '^[[:space:]]*#' "$file" | grep -oE '[a-z+]+://?[^[:space:]]+' || true)"
  if [ -n "$addresses" ] && ! grep -qvE '^https?://packages\.microsoft\.com(/|$)' <<<"$addresses"; then
    mv -- "$file" "$file.disabled"
    echo "set aside $file (lists only packages.microsoft.com)"
  else
    echo "kept $file"
  fi
done
