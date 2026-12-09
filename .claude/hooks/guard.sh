#!/usr/bin/env bash
# PreToolUse guard for Bash (AGENTS.md rule 1, ADR 0006): keep private files, real data and
# volumes safe. Reads the hook JSON on stdin; prints a deny decision or nothing.
# It guards Claude's commands only; your own terminal commits are not checked.
set -euo pipefail

cmd=$(jq -r '.tool_input.command // empty')
[[ -z "$cmd" ]] && exit 0
repo="${CLAUDE_PROJECT_DIR:-$(pwd)}"

deny() {
  jq -n --arg r "campnet guard: $1" \
    '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "deny",
      permissionDecisionReason: $r}}'
  exit 0
}

# Deleting volumes deletes the local database and media.
if grep -qE 'docker[ -]compose\b[^;&|]*\bdown\b[^;&|]*(\s-v\b|\s--volumes\b|\s-[a-zA-Z]*v)' <<<"$cmd"; then
  deny "'docker compose down -v' deletes the local database and media volumes. Ask the maintainer to run it themselves."
fi

# Forcing past .gitignore is how private files get staged.
git_add='(^|[;&|(]|\s)git(\s+-C\s+\S+)?\s+add\b'
if grep -qE "${git_add}[^;&|]*\s(-f|--force|-[a-zA-Z]*f[a-zA-Z]*)\b" <<<"$cmd"; then
  deny "'git add --force' bypasses .gitignore (docs/private/, .env). Stage files without --force."
fi

grep -qE 'git\b[^;&|]*\bcommit\b' <<<"$cmd" || exit 0

# The staged set is only known once 'git add' has run: keep them in separate commands.
if grep -qE "$git_add" <<<"$cmd"; then
  deny "stage files and commit in two separate commands, so the guard can check what is staged."
fi

files=$(git -C "$repo" diff --cached --name-only --diff-filter=ACMR)
if grep -qE '\scommit\b[^;&|]*\s(-a|--all|-[a-zA-Z]*a[a-zA-Z]*)\b' <<<"$cmd"; then
  files+=$'\n'$(git -C "$repo" diff --name-only --diff-filter=ACMR)
fi

bad=()
while IFS= read -r f; do
  [[ -z "$f" ]] && continue
  base=${f##*/}
  lower=${f,,}
  if [[ "$base" == .env || ( "$base" == .env.* && "$base" != .env.example ) ]]; then
    bad+=("$f (environment file: secrets)")
  elif [[ "$f" == docs/private/* || "$base" == DEVELOPER_DOCUMENTATION.md ]]; then
    bad+=("$f (private design document)")
  elif [[ "$lower" =~ \.(dump|sql|sql\.gz|backup|bak|sqlite|db)$ ]]; then
    bad+=("$f (database dump or backup)")
  elif [[ "$lower" =~ \.(png|jpe?g|gif|webp|bmp|tiff?|heic|heif|avif|mp4|mov|webm|mkv|avi|mp3|wav|ogg|m4a)$ ]] \
    && [[ "$f" != backend/tests/fixtures/* ]]; then
    bad+=("$f (media outside backend/tests/fixtures/)")
  elif [[ "$lower" =~ \.(jsonl|ndjson|csv|tsv)$ ]] && [[ "$f" != backend/tests/fixtures/* ]]; then
    bad+=("$f (record data outside backend/tests/fixtures/)")
  elif [[ "$lower" == *.json && "$f" != backend/tests/fixtures/* && "$base" != package-lock.json ]]; then
    size=$(git -C "$repo" cat-file -s ":$f" 2>/dev/null || stat -c %s "$repo/$f" 2>/dev/null || echo 0)
    if (( size > 262144 )); then
      bad+=("$f (JSON over 256 KiB outside backend/tests/fixtures/)")
    fi
  fi
done < <(sort -u <<<"$files")

if (( ${#bad[@]} )); then
  deny "refusing to commit files that may hold private data or secrets (AGENTS.md rule 1): ${bad[*]}. Unstage them (git restore --staged <file>); if one is a reviewed synthetic fixture, move it under backend/tests/fixtures/ or ask the maintainer to commit it."
fi
exit 0
