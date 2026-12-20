#!/usr/bin/env bash
# Runs offline after setup. The full profile intentionally fails on missing services.
set -euo pipefail
cd "$(dirname "$0")/.."
source "${FORGECRUISE_VENV:-.venv}/bin/activate"
case "${1:-cloud}" in
  full)
    : "${FORGECRUISE_TEST_POSTGRES_DSN:?Set an isolated test database DSN}"
    docker version >/dev/null
    docker image inspect "${FORGECRUISE_IMAGE:-forgecruise-worker:local}" >/dev/null
    export FORGECRUISE_DOCKER_TEST=1
    ;;
  cloud)
    unset FORGECRUISE_DOCKER_TEST FORGECRUISE_TEST_POSTGRES_DSN
    ;;
  *) echo "Usage: $0 [cloud|full]" >&2; exit 2 ;;
esac
ruff check .
ruff format --check .
forgecruise sim run --iterations 300 --seed 42 --json
report=$(mktemp)
trap 'rm -f "$report"' EXIT
python -m pytest -q --junitxml="$report"
if [[ "${1:-cloud}" == full ]]; then
  python -c 'import sys,xml.etree.ElementTree as ET
if ET.parse(sys.argv[1]).findall(".//skipped"):
    sys.exit("Unexpected skipped tests in full verification")' "$report"
fi
cd web
npm run generate
git diff --exit-code -- src/schema.d.ts
npm test
