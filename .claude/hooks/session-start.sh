#!/bin/bash
# Installs the dependencies (uv) when a Claude Code session opens in the cloud, so pytest and the linters work.
set -euo pipefail

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

cd "$CLAUDE_PROJECT_DIR"
uv sync --locked
