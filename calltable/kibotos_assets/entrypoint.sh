#!/bin/sh
# calltable Kibotos executor entrypoint.
#
# Runs inside a Kibotos Workspace, started by the hub (calltable/kibotos.py).
# Works from a Pack (/opt/kibotos/packs/<mount>/bin, read-only) and from a
# self-contained Template (/usr/local/bin + /opt/calltable), as any user.
#
# Environment (passed by the hub in the ProcessService/Start request):
#   CALLTABLE_JOB_ID     job reserved for this workspace
#   CALLTABLE_HUB_URL    hub URL
#   CALLTABLE_TOKEN      hub bearer token
#   CALLTABLE_EXEC_HOST  calltable host name (default: kibotos)
#   TS_AUTHKEY           optional Tailscale auth key; when set, a userspace
#                        tailscaled carries the executor's hub traffic
#   CALLTABLE_GIT_URL, CALLTABLE_GIT_REFS, CALLTABLE_GIT_TOKEN
#                        set when the hub relays the code through a git remote
# Optional, from the Template:
#   CALLTABLE_ROOT       directory holding the calltable package when the script
#                        is not in a Pack (default /opt/calltable)
#   CALLTABLE_WORK_DIR   work root (default: $HOME). Not /tmp: that is a tmpfs on
#                        Kibotos and would eat the workspace's memory.
#   CALLTABLE_MIRROR_ROOT  git mirrors baked into the Template
#                        (default /opt/calltable/mirrors); used when writable
set -eu
umask 077

: "${CALLTABLE_JOB_ID:?CALLTABLE_JOB_ID is required}"
: "${CALLTABLE_HUB_URL:?CALLTABLE_HUB_URL is required}"
: "${CALLTABLE_TOKEN:?CALLTABLE_TOKEN is required}"
HOST="${CALLTABLE_EXEC_HOST:-kibotos}"
SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"

if [ -f "$SCRIPT_DIR/../calltable/__main__.py" ]; then
  ROOT="$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)"
else
  ROOT="${CALLTABLE_ROOT:-/opt/calltable}"
fi
if [ ! -f "$ROOT/calltable/__main__.py" ]; then
  echo "calltable: no calltable package in $ROOT" >&2
  exit 4
fi
for tool in git python3; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "calltable: the template has no $tool" >&2; exit 4; }
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
  echo "calltable: the template needs python3 >= 3.12" >&2; exit 4; }

STATE="$(mktemp -d "${TMPDIR:-/tmp}/calltable-state.XXXXXX")"
TAILSCALED=""
CHILD=""
SIGNALLED=0

cleanup() {
  code=$?
  trap - EXIT
  trap '' TERM INT
  if [ -n "$TAILSCALED" ]; then
    kill "$TAILSCALED" 2>/dev/null || true
    wait "$TAILSCALED" 2>/dev/null || true
  fi
  rm -rf "$STATE"
  exit "$code"
}
forward() {
  SIGNALLED=1
  if [ -z "$CHILD" ]; then exit 143; fi
  kill -TERM "$CHILD" 2>/dev/null || true
}
trap cleanup EXIT
trap forward TERM INT

# ---- work directories
BASE="${CALLTABLE_WORK_DIR:-${HOME:-}}"
if [ -n "${CALLTABLE_WORK_DIR:-}" ]; then
  mkdir -p "$BASE"
elif [ -z "$BASE" ] || [ ! -d "$BASE" ] || [ ! -w "$BASE" ]; then
  BASE="$STATE"
fi
WORK="$BASE/calltable-work"
mkdir -p "$WORK"
MIRRORS="${CALLTABLE_MIRROR_ROOT:-/opt/calltable/mirrors}"
# The executor fetches into its mirrors, so a read-only directory is no use.
if [ ! -d "$MIRRORS" ] || [ ! -w "$MIRRORS" ]; then
  MIRRORS="$WORK/mirrors"
fi

# ---- git defaults
# Test fixtures and build scripts commit to throwaway repositories. A private
# system-level file ranks below the user's and the repository's own settings and
# needs no write access outside $STATE.
SYSTEM_GIT="$(git var GIT_CONFIG_SYSTEM 2>/dev/null | head -n 1 || true)"
SYSTEM_GIT="${SYSTEM_GIT:-/etc/gitconfig}"
cat >"$STATE/gitconfig" <<GIT
[user]
	name = calltable kibotos
	email = kibotos@calltable.invalid
[init]
	defaultBranch = main
[advice]
	detachedHead = false
[include]
	path = "$SYSTEM_GIT"
GIT
export GIT_CONFIG_SYSTEM="$STATE/gitconfig"

# ---- optional userspace Tailscale
PROXY=""
if [ -n "${TS_AUTHKEY:-}" ]; then
  # A Pack's bin comes after the template's own tools in PATH.
  TS_BIN="$SCRIPT_DIR"
  if [ ! -x "$TS_BIN/tailscaled" ]; then
    TS_BIN="$(dirname -- "$(command -v tailscaled || echo /usr/local/bin/tailscaled)")"
  fi
  printf '%s' "$TS_AUTHKEY" >"$STATE/ts-authkey"
  # Before tailscaled starts: its environment is readable by the job's user.
  unset TS_AUTHKEY
  SOCK="$STATE/tailscaled.sock"
  # --state=mem: makes this an ephemeral node that disappears after exit.
  (
    unset CALLTABLE_TOKEN CALLTABLE_GIT_TOKEN
    exec "$TS_BIN/tailscaled" --tun=userspace-networking --state=mem: \
      --socket="$SOCK" --outbound-http-proxy-listen=127.0.0.1:1055
  ) >"$STATE/tailscaled.log" 2>&1 &
  TAILSCALED=$!
  TS_NAME="ct-$(printf '%s' "$HOST-$CALLTABLE_JOB_ID" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9-' '-' | cut -c1-50)"
  i=0
  until "$TS_BIN/tailscale" --socket="$SOCK" up \
      --auth-key="file:$STATE/ts-authkey" --hostname="$TS_NAME" \
      --accept-dns=false >"$STATE/tailscale-up.log" 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 10 ] || ! kill -0 "$TAILSCALED" 2>/dev/null; then
      echo "calltable: tailscale up failed" >&2
      cat "$STATE/tailscale-up.log" "$STATE/tailscaled.log" >&2 || true
      exit 4
    fi
    sleep 2
  done
  rm -f "$STATE/ts-authkey"
  PROXY="http://127.0.0.1:1055"
  echo "calltable: joined tailnet as $TS_NAME"
fi
unset TS_AUTHKEY

# ---- executor
# The token stays in the environment; "token": "" keeps it off the disk.
python3 - "$STATE/config.json" "$CALLTABLE_HUB_URL" "$PROXY" "$HOST" "$WORK" \
  "$MIRRORS" <<'PY'
import json, os, sys
path, hub_url, proxy, host, work, mirrors = sys.argv[1:]
with open(path, "w", encoding="utf-8") as handle:
    json.dump({
        "token": "", "hub_url": hub_url, "hub_proxy": proxy, "exec_host": host,
        "data_dir": f"{work}/data", "runs_root": f"{work}/runs",
        "mirror_root": mirrors, "max_jobs": 1, "poll_interval": 3,
        "use_systemd": False, "min_free_gb": 0, "runs_max_gb": 0,
        "shell": "/bin/bash" if os.access("/bin/bash", os.X_OK) else "/bin/sh",
    }, handle, indent=2)
PY

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1
umask 022
# `python -m` looks in the current directory first; $HOME may hold a calltable/.
cd "$WORK"
# Not `exec`: the EXIT trap has to run. A background command of a
# non-interactive shell starts with SIGINT and SIGQUIT ignored, and every process
# of the job would inherit that, so restore them first.
python3 -c '
import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
signal.signal(signal.SIGQUIT, signal.SIG_DFL)
os.execv(sys.executable, [sys.executable, "-m", "calltable", *sys.argv[1:]])
' exec --config "$STATE/config.json" --once --job-id "$CALLTABLE_JOB_ID" &
CHILD=$!
while :; do
  SIGNALLED=0
  code=0
  wait "$CHILD" || code=$?
  # A trapped signal interrupts `wait`; the executor is still shutting down.
  [ "$SIGNALLED" = 1 ] || break
done
exit "$code"
