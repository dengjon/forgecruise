#!/usr/bin/env bash
# Prepare a development environment without credentials, Docker or database access.
set -euo pipefail
cd "$(dirname "$0")/.."
python_bin=${PYTHON:-python3}
"$python_bin" -c 'import platform,sys
if (sys.version_info[:2] != (3,12) or platform.system() != "Linux"
        or platform.machine() != "x86_64"):
    sys.exit("Use Linux x86_64 with Python 3.12 for the locked toolchain")'
node -e 'if (process.versions.node.split(".")[0] !== "22") throw Error("Select Node.js 22")'
venv=${FORGECRUISE_VENV:-.venv}
if [[ ! -x "$venv/bin/python" ]]; then
  "$python_bin" -m venv "$venv"
fi
source "$venv/bin/activate"
python -c 'import sys; assert sys.version_info[:2] == (3,12), "Use a fresh Python 3.12 virtual environment"'
python -m pip install --require-hashes --only-binary=:all: -r requirements/dev.txt
python -m pip install --no-build-isolation --no-deps -e '.[dev,postgres]'
python -m pip check
(
  cd web
  npm ci --no-audit --no-fund
  case "${FORGECRUISE_BROWSER:-install}" in
    install) npx --no-install playwright install chromium ;;
    with-deps) npx --no-install playwright install --with-deps chromium ;;
    skip) echo "Browser provisioning skipped" ;;
    *) echo 'Expected FORGECRUISE_BROWSER=install, with-deps or skip' >&2; exit 2 ;;
  esac
)
forgecruise sim run --seed 42 --iterations 5 --json
printf 'Ready. In each new shell run: source %q/bin/activate\n' "$venv"
