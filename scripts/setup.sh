#!/usr/bin/env bash
# A fresh clone to passing unit tests (DECISIONS 2026-11-25, "Slice 4 step list").
#
#     ./scripts/setup.sh
#
# Needs only uv (https://docs.astral.sh/uv/) and network access to PyPI. No AWS account,
# no Neon project, no API keys: unit tests mock every paid or remote dependency. Deploying
# needs those, and stays a runbook (infra/envs/prod/README.md).
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required: https://docs.astral.sh/uv/ (macOS: brew install uv)" >&2
  exit 1
fi

uv sync   # Python 3.12 (.python-version) and the locked dependencies, in .venv

# Settings are read from .env; the example's empty values are enough for unit tests.
# An existing .env is never overwritten.
if [ ! -f .env ]; then
  cp .env.example .env
  echo "created .env from .env.example"
fi

uv run ruff check .
uv run pytest   # unit tests only: pyproject deselects db, paid, corpus, leak, eval and chaos
