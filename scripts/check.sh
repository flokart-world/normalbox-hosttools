#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
ruff=ruff@0.17.6
uvx "$ruff" check .
uvx "$ruff" format --check .
uvx --from shellcheck-py==0.11.0.1 shellcheck normalbox/images/image/entrypoint.sh \
    normalbox/features/vscode/image/app.sh tests/systemd/run.sh scripts/check.sh
python3 -m unittest discover -s tests -t .
