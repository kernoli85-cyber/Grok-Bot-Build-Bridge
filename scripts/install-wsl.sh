#!/bin/sh
# Install the bridge into $HOME/.venv and print a live setup report.
# Does not read or write Grok configuration. Does not install anything on Windows.
set -eu
WHEEL=${1:?pass the path to the wheel}
python3 -m venv "$HOME/.venv"
"$HOME/.venv/bin/python" -m pip install --upgrade pip
"$HOME/.venv/bin/python" -m pip install --force-reinstall "$WHEEL"
"$HOME/.venv/bin/grok-bot-build-bridge" --version
"$HOME/.venv/bin/grok-bot-build-bridge" setup --live --format text
