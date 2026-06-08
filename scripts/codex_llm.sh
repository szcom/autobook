#!/usr/bin/env bash
set -euo pipefail

prompt_file="$(mktemp "${TMPDIR:-/tmp}/bookforge-codex-prompt.XXXXXX")"
output_file="$(mktemp "${TMPDIR:-/tmp}/bookforge-codex-output.XXXXXX")"
log_file="$(mktemp "${TMPDIR:-/tmp}/bookforge-codex-log.XXXXXX")"

cleanup() {
  rm -f "$prompt_file" "$output_file" "$log_file"
}
trap cleanup EXIT

cat > "$prompt_file"

if [[ -n "${BOOKFORGE_CODEX_MODEL:-}" ]]; then
  codex exec \
    --ephemeral \
    --cd "${BOOKFORGE_CODEX_CWD:-$PWD}" \
    --sandbox read-only \
    -c approval_policy='"never"' \
    --model "$BOOKFORGE_CODEX_MODEL" \
    --output-last-message "$output_file" \
    - < "$prompt_file" > "$log_file" 2>&1
else
  codex exec \
    --ephemeral \
    --cd "${BOOKFORGE_CODEX_CWD:-$PWD}" \
    --sandbox read-only \
    -c approval_policy='"never"' \
    --output-last-message "$output_file" \
    - < "$prompt_file" > "$log_file" 2>&1
fi

cat "$output_file"
