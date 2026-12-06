# List WSL distros and point at the in-distro install.
# Does not install the bridge. Does not edit Grok configuration. Does not start a login shell.
$ErrorActionPreference = "Stop"
Write-Output "WSL distros (names only):"
wsl.exe -l -q
Write-Output "Install inside the distro with scripts/install-wsl.sh. setup --live prints the invoke command."
