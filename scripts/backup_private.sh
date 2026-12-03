#!/usr/bin/env bash
# Snapshot the untracked private project files to a dated archive outside the repo. Local only; no network.
# Usage: scripts/backup_private.sh [dest_dir]   (default ~/Backups/dualpath)
set -euo pipefail
cd "$(dirname "$0")/.."
dest="${1:-$HOME/Backups/dualpath}"
mkdir -p "$dest"
out="$dest/dualpath-private-$(date -u +%Y%m%dT%H%M%SZ).tar.zst"
paths=()
for p in docs benchmarks/results benchmarks/private benchmarks/ground_truth data/original data/cloud \
         institutions README.md AGENTS.md CLAUDE.md .git/hooks/pre-commit; do
  [ -e "$p" ] && paths+=("$p")
done
tar --zstd -cf "$out" "${paths[@]}"
chmod 600 "$out"
( cd "$dest" && sha256sum "$(basename "$out")" >> SHA256SUMS )
tar --zstd -tf "$out" >/dev/null && echo "ok $out ($(du -h "$out" | cut -f1)), listed ${#paths[@]} roots"
