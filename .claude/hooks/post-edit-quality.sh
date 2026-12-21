#!/bin/bash
# PostToolUse (Edit/Write): runs ruff (style, imports, complexity) on the Python file Claude just edited.
# Fast (~1 s) and only on that file. With exit 2, stderr reaches Claude so it fixes the code.
# Thresholds: pyproject.toml ([tool.ruff.lint.*]).

# Path normalised to "/" (on Windows it arrives with "\"; charCode 92 because Git Bash mangles "\\" in -e).
f=$(node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log((JSON.parse(s).tool_input?.file_path||"").split(String.fromCharCode(92)).join("/"))}catch{}})')

case "$f" in
  */.venv/*|*/.claude/worktrees/*|*/artifacts/*|*/data/*) ;;
  *.py)
    out=$(cd "$CLAUDE_PROJECT_DIR" && uv run --quiet ruff check --output-format concise "$f" 2>&1) \
      || { printf 'ruff falla en %s (corrige el código; si es complejidad, divide la función; no subas umbrales ni agregues noqa):\n%s\n' "$f" "$out" >&2; exit 2; } ;;
esac
exit 0
