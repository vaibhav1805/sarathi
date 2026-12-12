#!/usr/bin/env bash
# Run a command with model access taken from SECRET_* variables.
# Exports only what is set, so an empty variable never overrides another option,
# and drops the SECRET_* copies before the command starts. Never prints a value.
set -euo pipefail
[ -n "${SECRET_API_KEY:-}" ] && export ANTHROPIC_API_KEY="$SECRET_API_KEY"
[ -n "${SECRET_BASE_URL:-}" ] && export ANTHROPIC_BASE_URL="$SECRET_BASE_URL"
[ -n "${SECRET_AUTH_TOKEN:-}" ] && export ANTHROPIC_AUTH_TOKEN="$SECRET_AUTH_TOKEN"
[ -n "${MODEL:-}" ] && export SARATHI_MODEL="$MODEL"
unset SECRET_API_KEY SECRET_BASE_URL SECRET_AUTH_TOKEN
exec "$@"
