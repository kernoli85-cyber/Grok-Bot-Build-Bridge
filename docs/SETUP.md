# Install and setup

The bridge installs inside an already running WSL distro. Windows does not get a copy of the package, `PATH` is not changed on Windows, and nothing writes Grok's configuration (`~/.grok` is not read or written).

`gbbbdemo`, `<distro>`, `<user>`, and `<path-ending-in-grok>` below are placeholders. Use the distro, user, and wheel you already have.

## One command inside WSL

From the distro, as the non-root user who will run grok:

```bash
sh scripts/install-wsl.sh /path/to/grok_bot_build_bridge-0.38.0-py3-none-any.whl
```

That creates `$HOME/.venv`, installs the wheel, prints the version, and runs `setup --live`. The same steps by hand:

```bash
python3 -m venv "$HOME/.venv"
"$HOME/.venv/bin/python" -m pip install --upgrade pip
"$HOME/.venv/bin/python" -m pip install /path/to/grok_bot_build_bridge-0.38.0-py3-none-any.whl
"$HOME/.venv/bin/grok-bot-build-bridge" setup --live
```

## What setup prints

`setup` without `--live` is a fixture. Its invoke plan uses placeholders and does not look at this machine.

`setup --live` (add `--format text` for the short summary) reports:

- whether this process is WSL, a Windows host, or another Linux
- the Grok path doctor's `wsl_grok` check found, when `which grok` did not
- whether this interpreter can run `python -m pytest --version`, and which interpreter that was
- a ready-to-paste argv

The text summary ends with a `Paste:` line. A WSL process prints a `wsl.exe -d <distro> -u <user> --exec <venv>/bin/grok-bot-build-bridge invoke` command. Pipe one JSON object into it. Do not wrap it in `bash -lc` or `bash -c`.

`setup --save` writes only `$XDG_CONFIG_HOME/grok-bot-build-bridge/preferences.json` (or `~/.config/grok-bot-build-bridge/preferences.json`). It does not start a distro and does not install Grok.

## Pytest for task-check

`task-check` runs `python -m pytest`. The bridge's own venv often does not have pytest. Set the envelope field `python` to an absolute interpreter that can import pytest, including a system interpreter whose pytest lives in the user site. `setup --live` says whether the interpreter it just used can. If the preflight fails, the check returns `check_unavailable` with reason `pytest not importable` and a short stderr tail. It does not return an empty success.

## Learning the modelUsage key

There is no cheaper check than one model call. `setup --probe-alias <alias> --live` plans that call and does not run it. Repeat it with `--confirm-probe` and `--executable <path-ending-in-grok>` to run one call and receive `reported_usage_keys`. Put those names into the model's `expect_usage_keys`. A mismatch on a task call is the error code `model_identity_mismatch`, with the same hint. A timeout is the error code `timeout`.

## Windows detection, without installing

From PowerShell, list distros only. This does not install the bridge and does not edit Grok configuration:

```powershell
powershell -NoProfile -File .\scripts\show-invoke.ps1
```

Install and `setup --live` still run inside the distro. The paste line from that setup is the Windows command.

## Task directories

Each task keeps one `0700` directory under `$XDG_STATE_HOME/grok-bot-build-bridge/task-cwd/<16 hex>` (or `~/.local/state/grok-bot-build-bridge/task-cwd/<16 hex>`). It survives a reboot. `task-close`, and a task older than 24 hours, deletes it. If it is already gone, the error is `session_cwd_missing` and the next step is a new `task-open`. One-shot `ask` still uses a fresh `/tmp/gbbb-ask-<hex>` directory and removes it.
