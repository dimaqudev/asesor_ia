#!/bin/bash
# Stop: before Claude calls the task done, checks lint, complexity, import layers and types when Python changed.
# Lax mode: blocks once (if it still fails on the retry, Claude may stop and tells the user).
# With exit 2, stderr reaches Claude and it keeps working.

input=$(cat)
[[ "$input" == *'"stop_hook_active":true'* || "$input" == *'"stop_hook_active": true'* ]] && exit 0

cd "$CLAUDE_PROJECT_DIR" || exit 0
changed=$(git status --porcelain 2>/dev/null | grep -E '\.py$|pyproject\.toml$')
[ -z "$changed" ] && exit 0

report=""
fail=0
run() {  # run <title> <command...>
  local title=$1; shift
  local out
  if ! out=$("$@" 2>&1); then
    fail=1
    report+=$'\n'"### $title"$'\n'"$out"$'\n'
  fi
}

run "Lint y complejidad por función (ruff)" uv run --quiet ruff check . --output-format concise
run "Capas (import-linter)" uv run --quiet lint-imports --no-cache
run "Tipos (basedpyright)" uv run --quiet basedpyright
run "Complejidad global (xenon)" uv run --quiet xenon --max-absolute D --max-modules C --max-average A \
  advisor api common evaluator knowledge ops rag scripts

if [ $fail -ne 0 ]; then
  printf 'Chequeos de arquitectura/calidad fallaron. Corrige el código (no edites umbrales, contratos ni baselines, ni regeneres el baseline de tipos con --writebaseline); si la regla no tiene sentido aquí, explícaselo al usuario.\n%s' "$report" >&2
  exit 2
fi
exit 0
