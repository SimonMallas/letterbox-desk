#!/bin/bash
# One-command Mac setup for Letterbox Desk. Safe to run again.
# Usage: ./install-mac.sh [--letterbox-dir DIR] [--helper PATH] [--foreground]
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
state="$HOME/.bell-desk"
letterbox_dir=""
helper=""
foreground=false
while [ $# -gt 0 ]; do
  case "$1" in
    --letterbox-dir) letterbox_dir="${2:?--letterbox-dir needs a folder}"; shift ;;
    --helper) helper="${2:?--helper needs a path}"; shift ;;
    --foreground) foreground=true ;;
    *) echo "usage: $0 [--letterbox-dir DIR] [--helper PATH] [--foreground]" >&2; exit 2 ;;
  esac
  shift
done
step() { printf '\n▸ %s\n' "$1"; }
bell() { "$here/mac/.venv/bin/bell-desk" "$@"; }
# On cmux a login item cannot ring the agents: cmux only lets a process started inside it reach its panes.
on_cmux() {
  "$here/mac/.venv/bin/python" -c 'import json, sys
from bell_desk import letterbox
sys.exit(letterbox.edition(json.load(open(sys.argv[1])).get("helper", "")) != "cmux")' "$state/config.json" 2>/dev/null
}

step "Installing Letterbox Desk"
cd "$here/mac"
if [ ! -x .venv/bin/python ]; then
  if command -v uv >/dev/null; then
    uv venv -q --python ">=3.11" .venv
  elif command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    python3 -m venv .venv
  else
    echo "  Letterbox Desk needs Python 3.11 or newer. Install uv (https://docs.astral.sh/uv/) and run this again." >&2
    exit 1
  fi
fi
if command -v uv >/dev/null; then
  uv pip install -q --python .venv/bin/python -e .
else
  .venv/bin/python -m pip install -q -e .
fi
if "$here/mac/Tools/build-window.sh" 2>/dev/null; then
  rm -f build/window-unavailable
  echo "  Mac window bundle built"
else
  mkdir -p build
  touch build/window-unavailable
  echo "  Mac windows not built; plain pop-ups will be used"
fi

# `letterbox desk` finds the Desk by this name on the path. A real file of that name is never replaced.
launcher="$HOME/.local/bin/letterbox-desk"
if [ -L "$launcher" ] || [ ! -e "$launcher" ]; then
  mkdir -p "$HOME/.local/bin"
  ln -sfn "$here/mac/.venv/bin/letterbox-desk" "$launcher"
  echo "  letterbox desk will start it ($launcher)"
else
  echo "  $launcher is not a link, so it was left alone; letterbox desk will not find this install" >&2
fi

step "Connecting to your letterbox"
if [ -z "$letterbox_dir$helper" ] && [ -f "$state/config.json" ] && grep -q helper_sha256 "$state/config.json"; then
  echo "  already set up, left as it is (pass --letterbox-dir or --helper to set it up again)"
else
  args=()
  [ -n "$letterbox_dir" ] && args+=(--letterbox-dir "$letterbox_dir")
  [ -n "$helper" ] && args+=(--helper "$helper")
  bell setup ${args[@]+"${args[@]}"}
fi

step "Pictures"
# A picture problem must not stop the listener below from restarting on the new version.
"$here/mac/Tools/setup-pictures.sh" "$here/mac/.venv/bin/bell-desk" || echo "  Pictures were not set up. Set them up later with: $here/mac/.venv/bin/bell-desk attachments setup"

step "Starting the listener"
# A listener that was already running keeps running the old version until it restarts.
rc=0; updated="$(bell service update 2>&1)" || rc=$?
if [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ]; then
  echo "  $updated"
elif [ "$rc" -ne 4 ] && [ "$rc" -ne 5 ]; then
  echo "  $updated" >&2
  echo "  Letterbox Desk did not restart. Fix the problem above, then run: $here/mac/.venv/bin/bell-desk service install" >&2
  exit 1
else
  # Nothing from this install is running (another install's login item may be): start it the usual way.
  if [ "$rc" -eq 5 ]; then echo "  $updated"; fi
  if $foreground; then
    echo "  Run this in a terminal and keep it open:  $here/mac/.venv/bin/bell-desk serve"
    echo "  To pair your iPhone, type pair in that window, then open Letterbox Bell on the phone."
  elif [ "$rc" -eq 4 ] && on_cmux; then
    bell launch || echo "  Not started. Start it from a cmux pane with:  letterbox desk"
  elif [ "$rc" -eq 5 ]; then
    read -r -p "  Replace it, so this install starts at login instead? The other one stops. [y/N] " answer || answer=""
    case "${answer:-n}" in
      [Yy]*) if ! bell service install; then echo "  Letterbox Desk did not start. Fix the problem above, then run: $here/mac/.venv/bin/bell-desk service install" >&2; exit 1; fi ;;
      *) echo "  Left as it is. To switch later, run:  $here/mac/.venv/bin/bell-desk service install" ;;
    esac
  else
    read -r -p "  Start Letterbox Desk now and every time you log in? [Y/n] " answer || answer=n
    case "${answer:-y}" in
      [Yy]*) if ! bell service install; then echo "  Letterbox Desk did not start. Fix the problem above, then run: $here/mac/.venv/bin/bell-desk service install" >&2; exit 1; fi ;;
      *) echo "  Not started. Start it any time with:  $here/mac/.venv/bin/bell-desk service install" ;;
    esac
  fi
fi

printf '\nDone. Letterbox Desk is ready. To pair your iPhone, choose Pair a phone… in the bell menu (or run: %s pair), then open Letterbox Bell on the phone.\n' "$here/mac/.venv/bin/bell-desk"
