#!/usr/bin/env bash
# opencode wrapper: runs opencode then auto-syncs to GitHub
# Usage: ./ocode.sh [opencode args...]

set -e

REPO_DIR="/home/ubuntu/projects/pyPTA"
cd "$REPO_DIR"

# Run opencode with all passed arguments
opencode "$@"

# After opencode exits, check for changes and sync
if ! git diff --quiet || ! git diff --cached --quiet; then
    echo ""
    echo "🔄 Changes detected — auto-syncing to GitHub..."
    ./sync.sh "Auto-sync after opencode: $(date '+%Y-%m-%d %H:%M:%S')"
else
    echo "No changes to sync."
fi