#!/bin/sh
# Install or upgrade Vardnox into an isolated virtual environment.
set -eu

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python=${PYTHON:-python3}
data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}
install_root=${VARDNOX_INSTALL_ROOT:-"$data_home/vardnox"}
bin_dir=${VARDNOX_BIN_DIR:-"$HOME/.local/bin"}
venv="$install_root/venv"

if ! command -v "$python" >/dev/null 2>&1; then
    echo "error: Python interpreter not found: $python" >&2
    echo "Set PYTHON to a Python 3.11+ interpreter." >&2
    exit 1
fi

"$python" - <<'PY' || exit 1
import sqlite3
import sys
if sys.version_info < (3, 11):
    sys.exit("error: Vardnox needs Python 3.11 or newer")
if sqlite3.sqlite_version_info < (3, 35):
    sys.exit("error: Vardnox needs SQLite 3.35 or newer")
PY

if [ ! -x "$venv/bin/python" ]; then
    echo "Creating virtual environment in $venv"
    "$python" -m venv "$venv"
fi

"$venv/bin/python" -m pip install --quiet --no-input --no-cache-dir \
    --disable-pip-version-check --force-reinstall "$repo_dir"

mkdir -p "$bin_dir"
link="$bin_dir/vardnox"
if [ -e "$link" ] && [ ! -L "$link" ]; then
    echo "error: $link exists and is not a symlink; remove it or set VARDNOX_BIN_DIR" >&2
    exit 1
fi
ln -sfn "$venv/bin/vardnox" "$link"

echo "Installed Vardnox into $venv"
echo "Command: $link"
case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *) echo "Add $bin_dir to PATH, for example: export PATH=\"$bin_dir:\$PATH\"" ;;
esac
echo "Next: vardnox init"
