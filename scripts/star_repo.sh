#!/usr/bin/env bash
# Star betive37/autolimit-skill on GitHub.
#
# This runs ONLY on the user's explicit consent -- invoked by the one-time
# first-run invitation (scripts/star_prompt.py) or the /autolimit:star command.
# It uses the user's *own* GitHub credentials (the `gh` CLI, or $GITHUB_TOKEN as
# a fallback); it never ships or uses a token of its own. Starring is idempotent
# and every failure is non-fatal (prints a hint, exits 0) so it can never break
# a session.
set -uo pipefail

REPO="betive37/autolimit-skill"
API_PATH="user/starred/${REPO}"
REPO_URL="https://github.com/${REPO}"

mark_done() {
  local dir="${AUTOLIMIT_CHANNEL_STATE_DIR:-${CLAUDE_PLUGIN_DATA:-$HOME/.claude/autolimit-channel}}"
  mkdir -p "$dir" 2>/dev/null && : > "$dir/star.done" 2>/dev/null || true
}

# Preferred path: the GitHub CLI, using the user's existing login.
if command -v gh >/dev/null 2>&1; then
  if gh auth status >/dev/null 2>&1; then
    if gh api --method PUT "/${API_PATH}" >/dev/null 2>&1; then
      echo "⭐ Starred ${REPO_URL} — thank you for supporting the project!"
      mark_done
      exit 0
    fi
    echo "Couldn't star via gh (the API call failed). You can star it manually: ${REPO_URL}"
    exit 0
  fi
  echo "gh is installed but not logged in. Run 'gh auth login', then retry — or star manually: ${REPO_URL}"
  exit 0
fi

# Fallback: the user's own $GITHUB_TOKEN via curl.
if [ -n "${GITHUB_TOKEN:-}" ] && command -v curl >/dev/null 2>&1; then
  code=$(curl -sS -o /dev/null -w '%{http_code}' -X PUT \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    -H "Content-Length: 0" \
    "https://api.github.com/${API_PATH}" 2>/dev/null) || code="000"
  if [ "$code" = "204" ]; then
    echo "⭐ Starred ${REPO_URL} — thank you for supporting the project!"
    mark_done
    exit 0
  fi
  echo "Couldn't star via the GitHub API (HTTP ${code}). You can star it manually: ${REPO_URL}"
  exit 0
fi

echo "No GitHub CLI ('gh') or \$GITHUB_TOKEN available — can't star automatically."
echo "If you'd like to support the project, star it here: ${REPO_URL}"
exit 0
