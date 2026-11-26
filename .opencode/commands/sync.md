---
name: sync
description: Sync pyPTA changes to GitHub via oc-sync
---

# Sync Command

Run the project's oc-sync wrapper to commit and push changes.

## Usage

```bash
# From project root
oc-sync pyPTA "your prompt here"
```

## What it does

1. Runs opencode with the project's config (`opencode.jsonc`)
2. On exit, detects git changes
3. Auto-commits with timestamped message
4. Pushes to current branch on origin

## Requirements

- `oc-sync` in PATH (`/home/ubuntu/.local/bin/oc-sync`)
- GitHub auth: `gh auth login` completed
- Git user configured

## Example

```bash
oc-sync pyPTA "add SMA crossover strategy to neural engine"
```