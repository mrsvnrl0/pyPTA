#!/usr/bin/env bash
# Auto-sync script: commits all changes and pushes to GitHub
# Usage: ./sync.sh "optional commit message"

set -e

REPO_DIR="/home/ubuntu/projects/pyPTA"
cd "$REPO_DIR"

# Check for changes (including untracked)
if git diff --quiet && git diff --cached --quiet && [[ -z "$(git ls-files --others --exclude-standard)" ]]; then
    echo "No changes to sync."
    exit 0
fi

# Get commit message or use default
MSG="${1:-Auto-sync: $(date '+%Y-%m-%d %H:%M:%S')}"

echo "Committing changes..."
git add -A
git commit -m "$MSG"

echo "Pushing to GitHub..."
git push origin forex-stock-smc

echo "✅ Sync complete"