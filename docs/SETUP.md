# Install and setup

The bridge installs inside an already running WSL distro. Windows does not get a copy of the package, `PATH` is not changed on Windows, and nothing writes Grok's configuration (`~/.grok` is not read or written). The installer does not read or delete `$HOME/.venv`.

`gbbbdemo`, `<distro>`, `<user>`, and `<path-ending-in-grok>` below are placeholders. Use the distro and user that are already running.

## Get the wheel

The anonymous download is the GitHub Release. No GitHub login is required. PyPI is not used.

`https://github.com/kernoli85-cyber/Grok-Bot-Build-Bridge/releases/download/v0.49.0/grok_bot_build_bridge-0.49.0-py3-none-any.whl`

`https://github.com/kernoli85-cyber/Grok-Bot-Build-Bridge/releases/download/v0.49.0/grok_bot_build_bridge-0.49.0-py3-none-any.whl.sha256`

The Release asset and its `.sha256` are authoritative. The release job uploads the Linux package job's wheel bytes unchanged. A pull-request CI artifact is a separate build of the same commit: the contents match the source, and the hash can differ. Do not check the Release file against a pull-request artifact hash.

Run the check from the directory that contains both files:

```bash
sha256sum -c grok_bot_build_bridge-0.49.0-py3-none-any.whl.sha256
```

A local rebuild, or a wheel built by `pip install` from git, can have a different hash. Do not compare those builds to the Release `.sha256`.

Install from the git tag with no separate wheel file:

```bash
python3 -m pip install "git+https://github.com/kernoli85-cyber/Grok-Bot-Build-Bridge.git@v0.49.0"
```

## One command inside WSL

From the distro, as the non-root user who will run grok:

```bash
sh scripts/install-wsl.sh /path/to/grok_bot_build_bridge-0.49.0-py3-none-any.whl
```

The default venv is `$HOME/.local/share/grok-bot-build-bridge/venv`. A second argument is an absolute venv path. The script creates a missing directory. It reuses a directory that is already a venv. It refuses a symlink, a file, and a non-empty directory that is not a venv, and it does not delete that directory. The same steps by hand:

```bash
python3 -m venv "$HOME/.local/share/grok-bot-build-bridge/venv"
"$HOME/.local/share/grok-bot-build-bridge/venv/bin/python" -m pip install --upgrade pip
"$HOME/.local/share/grok-bot-build-bridge/venv/bin/python" -m pip install /path/to/grok_bot_build_bridge-0.49.0-py3-none-any.whl
"$HOME/.local/share/grok-bot-build-bridge/venv/bin/grok-bot-build-bridge" setup --live --format text
```

## What setup prints

`setup` without `--live` is a fixture. Its invoke plan uses placeholders and does not look at this machine.

`setup --live` (add `--format text` for the short summary) reports:

- whether this process is WSL, a Windows host, or another Linux
- the Grok path doctor's `wsl_grok` check found, when `which grok` did not
- whether this interpreter can run `python -m pytest --version`, and which interpreter that was
- `Suggested task-check python:` when this interpreter or `/usr/bin/python3` (then `/usr/bin/python`) can import pytest for this user. A clean HOME can have none, and then the line is absent
- a ready-to-paste argv

The text summary ends with a `Paste:` line. A WSL process prints a `wsl.exe -d <distro> -u <user> --exec <venv>/bin/grok-bot-build-bridge invoke` command. Pipe one JSON object into it. Do not wrap it in `bash -lc` or `bash -c`.

`setup --save` writes only `$XDG_CONFIG_HOME/grok-bot-build-bridge/preferences.json` (or `~/.config/grok-bot-build-bridge/preferences.json`). It does not start a distro and does not install Grok.

`setup` also deletes spool files that are not an in-progress turn. The JSON report includes `orphan_spools`. `grok-bot-build-bridge cleanup` does only that deletion. Neither calls a model or writes the project.

## Pytest for task-check

`task-check` runs `python -m pytest`. The bridge's own venv often does not have pytest. Set the envelope field `python` to the absolute interpreter on the `Suggested task-check python:` line when that line is present. The suggestion is an interpreter for which pytest imports as this user. A clean HOME can have no such interpreter, and then setup does not invent one. `/usr/bin/python3` is suggested when pytest imports there and the bridge venv cannot. A system interpreter can see pytest installed in the user site. If the preflight fails, the check returns `check_unavailable` with reason `pytest not importable` and a short stderr tail. The tail keeps the interpreter basename and does not include its directory. The test command does not start.

## Learning the modelUsage key

There is no cheaper check than one model call. `setup --probe-alias <alias> --live` plans that call and does not run it. Repeat it with `--confirm-probe` and `--executable <path-ending-in-grok>` to run one call and receive `reported_usage_keys`. `--confirm-probe` without `--probe-alias` is an error. After the call, the notice does not ask you to repeat it. Put the names into the model's `expect_usage_keys`. A mismatch on a task call is the error code `model_identity_mismatch`, with the same hint. A timeout is the error code `timeout`.

## Windows detection, without installing

From PowerShell, list distros only. This does not install the bridge and does not edit Grok configuration:

```powershell
powershell -NoProfile -File .\scripts\show-invoke.ps1
```

Install and `setup --live` still run inside the distro. The paste line from that setup is the Windows command.

## Task directories

Each task keeps one `0700` directory under `$XDG_STATE_HOME/grok-bot-build-bridge/task-cwd/<16 hex>` (or `~/.local/state/grok-bot-build-bridge/task-cwd/<16 hex>`). It survives a reboot. `task-close`, and a task older than 24 hours, deletes it. If it is already gone, the error is `session_cwd_missing` and the next step is a new `task-open`. One-shot `ask` still uses a fresh `/tmp/gbbb-ask-<hex>` directory and removes it.
