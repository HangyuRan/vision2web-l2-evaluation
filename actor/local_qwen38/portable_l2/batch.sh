#!/usr/bin/env bash
# Slurm copies this script to a spool. The submission passes the checkout paths.
set -euo pipefail
site="${1:?Missing absolute shard site.env path}"
[[ "$site" == /* && -f "$site" ]] || { echo "Missing absolute site.env" >&2; exit 2; }
set -a
source "$site"
set +a
here="${V2W_ROOT:?Missing Actor root}/local_qwen38/portable_l2"
output="${V2W_OUTPUT:?Missing inference output}"
receipt="$output/_control/submissions/${SLURM_JOB_ID:-local-$$}.exit"
mkdir -p "$(dirname "$receipt")"
job_tmp=
save_exit_code() {
  local status=$?
  # Rootless vfs layers can contain files owned by subordinate UIDs.
  # Every command here operates on this batch's private mktemp directory.
  if [[ -n "$job_tmp" ]]; then
    if [[ "$V2W_CONTAINER_ENGINE" == podman && -d "$job_tmp/storage" ]]; then
      "$here/bin/docker" rm --force --all >/dev/null 2>&1 || true
      "$here/bin/docker" unshare rm -rf -- "$job_tmp/storage" || true
    fi
    rm -rf -- "$job_tmp" || echo "Cleanup incomplete at $job_tmp" >&2
  fi
  case "$status" in 0|75) ;; *) status=2 ;; esac
  printf '%s\n' "$status" > "$receipt.tmp"
  mv "$receipt.tmp" "$receipt"
  exit "$status"
}
trap save_exit_code EXIT

supervisor=''
pending_signal=''
signal_count=0
forward_signal() {
  signal_count=$((signal_count + 1))
  pending_signal="$1"
  if [[ -n "$supervisor" ]]; then kill -s "$1" "$supervisor" 2>/dev/null || true; fi
}
trap 'forward_signal USR1' USR1
trap 'forward_signal TERM' TERM
trap 'forward_signal INT' INT
trap 'forward_signal HUP' HUP

export V2W_ALLOCATION_STARTED_AT="$(date +%s)"
export V2W_CONFIG="${V2W_CONFIG:-$here/config.json}"
export V2W_CONTAINER_ENGINE="${V2W_CONTAINER_ENGINE:-podman}"
[[ "$V2W_CONTAINER_ENGINE" != podman || "$EUID" != 0 ]] || { echo "Rootless Podman is required" >&2; exit 2; }
export V2W_PODMAN_STORAGE_DRIVER=vfs
export V2W_CONTAINER_BIN="${V2W_CONTAINER_BIN:-$(command -v "$V2W_CONTAINER_ENGINE")}"
export PATH="$here/bin:$PATH"
export PYTHONPATH="$V2W_ROOT${PYTHONPATH:+:$PYTHONPATH}"
scratch="${SLURM_TMPDIR:-/tmp}"
runroot_example="$scratch/v2w-b-XXXXXXXX/run"
if [[ "$V2W_CONTAINER_ENGINE" == podman && $(LC_ALL=C printf %s "$runroot_example" | wc -c) -gt 50 ]]; then scratch=/tmp; fi
job_tmp="$(mktemp -d -- "$scratch/v2w-b-XXXXXXXX")"
export V2W_SCRATCH="$job_tmp" PYTHONDONTWRITEBYTECODE=1
export V2W_PODMAN_ROOT="$job_tmp/storage" V2W_PODMAN_RUNROOT="$job_tmp/run"
cd "$V2W_ROOT"
"$V2W_PYTHON" -u "$here/inference.py" --config "$V2W_CONFIG" &
supervisor=$!
if [[ -n "$pending_signal" ]]; then forward_signal "$pending_signal"; fi
while :; do
  before=$signal_count
  if wait "$supervisor"; then exit 0; else status=$?; fi
  if ((status > 128 && signal_count != before)); then continue; fi
  exit "$status"
done
