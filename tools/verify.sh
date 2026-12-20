#!/usr/bin/env bash
# Runs offline after setup. The full profile intentionally fails on missing services.
set -euo pipefail
cd "$(dirname "$0")/.."
source "${PLANFERRY_VENV:-.venv}/bin/activate"
case "${1:-cloud}" in
  full)
    : "${PLANFERRY_TEST_POSTGRES_DSN:?Set an isolated test database DSN}"
    docker version >/dev/null
    docker image inspect "${PLANFERRY_IMAGE:-planferry-worker:local}" >/dev/null
    export PLANFERRY_DOCKER_TEST=1
    ;;
  cloud)
    unset PLANFERRY_DOCKER_TEST PLANFERRY_TEST_POSTGRES_DSN
    ;;
  *) echo "Usage: $0 [cloud|full]" >&2; exit 2 ;;
esac
ruff check .
ruff format --check .
planferry sim run --iterations 300 --seed 42 --json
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
