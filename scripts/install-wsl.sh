#!/bin/sh
# Install the bridge into a dedicated venv and print a live setup report.
# Does not read or write Grok configuration. Does not install anything on Windows.
# Does not touch $HOME/.venv.
set -eu
WHEEL=${1:?pass the path to the wheel}
VENV=${2:-"$HOME/.local/share/grok-bot-build-bridge/venv"}

case "$VENV" in
  /*) ;;
  *) echo "venv path must be absolute" >&2; exit 2 ;;
esac

if [ -L "$VENV" ]; then
  echo "refusing $VENV: symlink. This script does not follow it or delete it." >&2
  exit 2
fi
if [ -d "$VENV" ]; then
  if [ -f "$VENV/pyvenv.cfg" ] && [ -x "$VENV/bin/python" ]; then
    :
  elif [ -n "$(ls -A "$VENV")" ]; then
    echo "refusing $VENV: exists and is not a venv. This script does not delete it." >&2
    exit 2
  else
    python3 -m venv "$VENV"
  fi
elif [ -e "$VENV" ]; then
  echo "refusing $VENV: not a directory. This script does not delete it." >&2
  exit 2
else
  mkdir -p "$(dirname "$VENV")"
  python3 -m venv "$VENV"
fi

"$VENV/bin/python" -m pip install --upgrade pip
"$VENV/bin/python" -m pip install --force-reinstall "$WHEEL"
"$VENV/bin/grok-bot-build-bridge" --version
"$VENV/bin/grok-bot-build-bridge" setup --live --format text
