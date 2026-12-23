#!/usr/bin/env bash
# Tests of the Claude server.
#   run.sh test [pytest args]   in a venv: install the dev requirements, run the tests and measure the line coverage (CI)
set -euo pipefail
dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$dir"

venv() {
    local py=python3.12
    command -v "$py" >/dev/null 2>&1 || py=python3
    [[ -x .venv/bin/python ]] || "$py" -m venv .venv
    # The bytecode caches of each Python of the runtime go into .local_assets/.
    .venv/bin/python -c 'import pathlib, sys, sysconfig; pathlib.Path(sysconfig.get_paths()["purelib"], "local-assets-pycache.pth").write_text(f"import sys; sys.pycache_prefix = {sys.argv[1]!r}\n")' "$dir/.local_assets/pycache"
    if ! cmp -s requirements.txt .venv/requirements.txt 2>/dev/null; then
        .venv/bin/python -m pip install --quiet --upgrade pip
        .venv/bin/python -m pip install --quiet -r requirements.txt
        cp requirements.txt .venv/requirements.txt
    fi
}

case "${1:-}" in
    test)
        shift
        venv
        .venv/bin/python -m pip install --quiet -r requirements-dev.txt
        # Line coverage of src/ with pytest-cov (in requirements-dev.txt). The data file and the reports stay
        # in .local_assets/coverage/: html/index.html and coverage.json.
        cov="$dir/.local_assets/coverage"
        mkdir -p "$cov"
        export COVERAGE_FILE="$cov/.coverage"
        exec .venv/bin/python -m pytest tests --cov="$dir/src" --cov-report=term \
            --cov-report="html:$cov/html" --cov-report="json:$cov/coverage.json" "$@" ;;
    *)
        echo "usage: run.sh test [pytest args]" >&2
        exit 2 ;;
esac
